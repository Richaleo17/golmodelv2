"""La ingesta tolera fallas parciales: lo que falla se deshace solo, lo demás se guarda, y la etapa no se da por hecha."""
from __future__ import annotations

import contextlib
import copy
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta import estadisticas, historico_api, pipeline as pl
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.proveedores.api_football import ApiFootball
from golmodel.ingesta.proveedores.base import ErrorFormato, ErrorPermanente, ErrorPlan, ErrorTransitorio, Proveedor
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Intento, Interruptor, ResultadoCadena
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.tipos import CalendarioExterno, Calidad, Capacidad, CuotaExterna, PartidoExterno, XgJugador, XgPartido
from golmodel.jobs import automatico
from golmodel.servicios import alineaciones

RAIZ = Path(__file__).resolve().parents[1]
AHORA = datetime(2026, 11, 18, 7, 10, tzinfo=ZoneInfo("America/Mexico_City")).astimezone(timezone.utc)
MANANA = AHORA + timedelta(days=1)
LIGAS = ["EPL", "LL", "SA"]


# ------------------------------------------------------------------ armado
@pytest.fixture
def base(admin_dsn):
    nombre = f"golmodel_parcial_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute((RAIZ / "db/seed.sql").read_text())
        with contextlib.closing(db.conectar(dsn)) as c:
            migraciones.aplicar(c)
            for codigo in LIGAS:
                liga = repo.ligas(c)[codigo]
                for lado in ("Uno", "Dos"):
                    repo.equipo_canonico(c, f"{codigo} {lado}", liga["pais"], liga["id"], repo.temporada_de(liga, AHORA))
            c.commit()
        yield dsn
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.fixture
def otra(base):
    """Solo ve lo confirmado."""
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        yield c


@pytest.fixture
def cfg():
    c = copy.deepcopy(cargar())
    c["ligas_activas"] = list(LIGAS)
    c["competiciones_mercado"]["activo"] = False
    return c


@pytest.fixture(autouse=True)
def _sin_intentos():
    for m in (historico_api, estadisticas):
        m._INTENTOS.clear()
    yield
    for m in (historico_api, estadisticas):
        m._INTENTOS.clear()


class Fuente(Proveedor):
    """Contesta con `responder(solicitud)`; anota a quién se le pidió qué."""
    capacidades = frozenset(Capacidad)

    def __init__(self, responder, nombre="odds_api", familia_xg=None):
        self.responder, self.nombre, self.familia_xg, self.pedidas = responder, nombre, familia_xg, []

    def obtener(self, s):
        self.pedidas.append(s.liga)
        return self.responder(s)


def _cadena(cap, *fuentes):
    return Cadena(cap, [Eslabon(f) for f in fuentes], interruptor=Interruptor(),
                  familia_xg="understat" if cap in (Capacidad.XG, Capacidad.XG_JUGADORES) else None)


def _partido(s, estado="programado", **kw):
    return PartidoExterno("odds_api", s.liga, MANANA, f"{s.liga} Uno", f"{s.liga} Dos", estado, id_externo=f"ev-{s.liga}", **kw)


def _cuotas(s, seleccion="1X2:1"):
    return [CuotaExterna("odds_api", "pinnacle", x, 2.1, "actual", AHORA, f"{s.liga} Uno", f"{s.liga} Dos", MANANA, f"ev-{s.liga}")
            for x in ("1X2:X", seleccion)]


def _sembrar_partidos(conn):
    for codigo in LIGAS:
        liga = repo.ligas(conn)[codigo]
        ids = [conn.execute("SELECT id FROM equipos WHERE nombre = %s", (f"{codigo} {x}",)).fetchone()["id"] for x in ("Uno", "Dos")]
        repo.upsert_partido(conn, liga, PartidoExterno("x", codigo, MANANA, "", "", "programado"), *ids)


def _correr(base, cfg, cadenas, etapas, tipo="actualizar_todo", reloj=lambda: AHORA, **kw):
    """Corre esas etapas y devuelve cómo quedó cada una."""
    eid = Pipeline(cfg, cadenas, dsn=base, reloj=reloj, **kw).ejecutar(tipo, etapas=etapas)
    with contextlib.closing(db.conectar(base)) as c:
        return {r["etapa"]: r for r in c.execute("SELECT * FROM ejecucion_etapas WHERE ejecucion_id = %s", (eid,))}


def _correr_job(base, cfg, cadenas, etapas, ahora=AHORA, por="job", **kw):
    """La completa como la lanza el automático (o `por="usuario"`, el botón)."""
    with contextlib.closing(db.conectar(base)) as c:
        eid = repo.nueva_ejecucion(c, "actualizar_todo", etapas, {}, por)
        c.execute("UPDATE ejecuciones SET iniciada_en = %s WHERE id = %s", (ahora, eid))
        c.commit()
        Pipeline(cfg, cadenas, dsn=base, reloj=lambda: ahora, **kw).ejecutar("actualizar_todo", ejecucion_id=eid, etapas=etapas)
        return {r["etapa"]: r for r in c.execute("SELECT * FROM ejecucion_etapas WHERE ejecucion_id = %s", (eid,))}


def _por_liga(c, tabla):
    sql = {"cuotas": "SELECT l.codigo, count(*) AS n FROM cuotas q JOIN partidos p ON p.id = q.partido_id JOIN ligas l ON l.id = p.liga_id GROUP BY 1",
           "partidos": "SELECT l.codigo, count(*) AS n FROM partidos p JOIN ligas l ON l.id = p.liga_id GROUP BY 1",
           "contexto_lesiones": """SELECT l.codigo, count(*) AS n FROM contexto_lesiones x JOIN partidos p ON p.id = x.partido_id
                                   JOIN ligas l ON l.id = p.liga_id WHERE x.vigente GROUP BY 1""",
           "alineaciones": """SELECT l.codigo, count(*) AS n FROM alineaciones x JOIN partidos p ON p.id = x.partido_id
                              JOIN ligas l ON l.id = p.liga_id GROUP BY 1"""}[tabla]
    return {r["codigo"]: r["n"] for r in c.execute(sql)}


# ------------------------------------------------------------------ cuotas
@pytest.mark.parametrize("mala", LIGAS)
def test_una_liga_que_falla_no_borra_las_anteriores(base, otra, cfg, mala):
    """La base rechaza una fila de una liga: las otras quedan guardadas, en cualquier orden, y la etapa no se da por hecha."""
    _sembrar_partidos(otra)
    odds = Fuente(lambda s: _cuotas(s, "no existe" if s.liga == mala else "1X2:1"))
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}, ["cuotas"], "solo_cuotas")["cuotas"]
    buenas = {x: 2 for x in LIGAS if x != mala}
    assert odds.pedidas == LIGAS and _por_liga(otra, "cuotas") == buenas
    assert et["estado"] == "error" and et["error"].startswith("parcial:") and mala in et["error"] and et["terminada_en"]
    assert et["resumen"]["cuotas"] == 4 and list(et["resumen"]["con_error"]) == [mala]                  # solo cuenta lo que quedó
    assert et["resumen"]["calidad"] == dict.fromkeys(buenas, "optima")
    ids = {r["codigo"]: r["odds_api_id"] for r in otra.execute("SELECT l.codigo, p.odds_api_id FROM partidos p JOIN ligas l ON l.id = p.liga_id")}
    assert ids == {x: f"ev-{x}" if x != mala else None for x in LIGAS}
    assert automatico.ultima_general_cuotas(otra) is not None                                         # ya gastó: no se repite antes de su turno
    assert [c["etapas"] for c in repo.corridas(otra, ["solo_cuotas"])] == [{"cuotas": "fallida"}]


def test_respuesta_mal_formada_sin_respaldo_no_deja_la_etapa_en_ok(base, otra, cfg):
    _sembrar_partidos(otra)
    def responder(s):
        return {}["away_team"] if s.liga == "LL" else _cuotas(s)
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, Fuente(responder))}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert _por_liga(otra, "cuotas") == {"EPL": 2, "SA": 2}
    assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == ["LL"]
    respaldo = _cadena(Capacidad.CUOTAS, Fuente(responder), Fuente(_cuotas, "api_football"))
    et = _correr(base, cfg, {Capacidad.CUOTAS: respaldo}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert et["estado"] == "ok" and et["resumen"]["con_error"] == {} and _por_liga(otra, "cuotas")["LL"] == 2


SIN_RESPUESTA = [ErrorTransitorio("x", "timeout"), ErrorTransitorio("x", "HTTP 429"), ErrorTransitorio("x", "HTTP 500"), ErrorPermanente("x", "HTTP 404"),
                 ErrorPlan("x", "HTTP 401")]


@pytest.mark.parametrize("error", SIN_RESPUESTA, ids=str)
def test_cuotas_que_nadie_contesto_no_quedan_ok(base, otra, cfg, error):
    """Tampoco se repiten antes de su turno: la consulta general ya se hizo."""
    _sembrar_partidos(otra)
    def responder(s):
        if s.liga == "SA":
            raise error
        return _cuotas(s)
    et = _correr_job(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, Fuente(responder))}, ["cuotas"])["cuotas"]
    assert et["estado"] == "error" and et["error"].startswith("parcial:") and list(et["resumen"]["con_error"]) == ["SA"]
    assert _por_liga(otra, "cuotas") == {"EPL": 2, "LL": 2} and et["resumen"]["cuotas"] == 4
    assert "cuotas" not in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(hours=1))
    sin_cuotas = _cadena(Capacidad.CUOTAS, Fuente(lambda s: [] if s.liga == "SA" else _cuotas(s)))
    assert _correr(base, cfg, {Capacidad.CUOTAS: sin_cuotas}, ["cuotas"], "solo_cuotas")["cuotas"]["estado"] == "ok"      # «no hay» sí es una respuesta


@pytest.mark.parametrize("corte", [psycopg.errors.QueryCanceled, psycopg.errors.DeadlockDetected, db.SinRespuesta, psycopg.OperationalError])
def test_un_corte_de_la_base_si_termina_la_etapa(base, otra, cfg, monkeypatch, corte):
    """Con la base cortando sentencias no se siguen pagando consultas que no se van a poder guardar."""
    _sembrar_partidos(otra)
    odds, real = Fuente(_cuotas), repo.insertar_cuotas
    def insertar(*a, **k):
        if odds.pedidas[-1] == "LL":
            raise corte("x")
        return real(*a, **k)
    monkeypatch.setattr(repo, "insertar_cuotas", insertar)
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert odds.pedidas == ["EPL", "LL"] and _por_liga(otra, "cuotas") == {}
    assert et["estado"] == "error" and et["error"].startswith(corte.__name__)


def test_cuotas_con_lista_y_sin_cadena_no_termina_ok(base, otra, cfg):
    _sembrar_partidos(otra)
    et = _correr(base, cfg, {}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert et["estado"] == "error" and "llave" in et["error"]
    cfg["cadenas"]["cuotas"] = []                                          # apagada a propósito
    assert _correr(base, cfg, {}, ["cuotas"], "solo_cuotas")["cuotas"]["estado"] == "ok"


def test_cada_llamada_pagada_se_anota_una_vez_aunque_su_liga_se_deshaga(base, otra, cfg, monkeypatch):
    _sembrar_partidos(otra)
    def manejar(p):
        ev = {"home_team": "x", "away_team": "y", "commence_time": MANANA.isoformat(), "id": "1", "bookmakers": []}
        return httpx.Response(200, json=[{**ev, "away_team": None} if "epl" in p.url.path else ev],
                              headers={"x-requests-last": "2", "x-requests-remaining": "90"})
    registrador = repo.RegistradorApi(base)
    odds = OddsApi("LLAVE", regiones=["eu"], mercados=["h2h", "totals"], transport=httpx.MockTransport(manejar), registrar=registrador)
    real = odds.obtener
    def obtener(s):                                                        # la segunda liga trae algo que la base no acepta
        return real(s) and [] or _cuotas(s, "no existe" if s.liga == "LL" else "1X2:1")
    monkeypatch.setattr(odds, "obtener", obtener)
    try:
        et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}, ["cuotas"], "solo_cuotas")["cuotas"]
    finally:
        registrador._conn.close()
    assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == ["LL"]
    assert [(r["costo"], r["http_status"], r["ejecucion_id"]) for r in otra.execute("SELECT * FROM llamadas_api ORDER BY id")] == \
        [(2, 200, et["ejecucion_id"])] * 3


def test_una_competicion_que_falla_no_borra_las_demas(base, otra, cfg):
    """Tampoco deja en memoria equipos que se deshicieron: el mismo equipo vuelve a salir al pedir los marcadores."""
    cfg["competiciones_mercado"].update(activo=True, patrones=["soccer_uefa_champs_league", "soccer_uefa_europa_league"])
    champions, europa = "soccer_uefa_champs_league", "soccer_uefa_europa_league"

    class Odds(Fuente):
        regiones, mercados, ligas_claves = ["eu"], ["h2h"], {}

        def deportes_futbol(self):
            return [{"key": k, "title": k, "active": True} for k in (champions, europa)]

        def eventos_deporte(self, clave, hasta):
            return [PartidoExterno("odds_api", clave, MANANA, f"A {clave}", f"B {clave}", "programado", id_externo=f"ev-{clave}")]

        def cuotas_deporte(self, clave, hasta):
            return [CuotaExterna("odds_api", "pinnacle", "no existe" if clave == champions else "1X2:1", 2.0, "actual", AHORA, f"A {clave}", f"B {clave}",
                                 MANANA, f"ev-{clave}")]

        def resultados_deporte(self, clave, dias):
            return []
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, Odds(_cuotas))}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert _por_liga(otra, "partidos") == {f"MK:{europa}": 1} == _por_liga(otra, "cuotas")
    assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == [champions] and et["resumen"]["mercado"]["cuotas"] == 1


def test_los_marcadores_de_una_competicion_cuyas_cuotas_fallaron_si_se_guardan(base, otra, cfg):
    """Con un equipo que solo salía en las cuotas que se deshicieron."""
    champions = "soccer_uefa_champs_league"
    cfg["competiciones_mercado"].update(activo=True, patrones=[champions])
    with contextlib.closing(db.conectar(base)) as c:                       # ya existía, con un partido jugado sin resultado
        liga = repo.asegurar_liga_mercado(c, champions, champions)
        ids = [repo.equipo_mercado(c, liga["id"], x, {}) for x in "AB"]
        repo.upsert_partido(c, liga, PartidoExterno("odds_api", champions, AHORA - timedelta(hours=30), "", "", "programado", id_externo="ev-1"), *ids)
        c.commit()
    odds = Fuente(_cuotas)
    odds.regiones, odds.mercados, odds.ligas_claves = ["eu"], ["h2h"], {}
    odds.deportes_futbol = lambda: [{"key": champions, "title": champions, "active": True}]
    odds.eventos_deporte = lambda clave, hasta: [PartidoExterno("odds_api", clave, MANANA, "Nuevo Uno", "Nuevo Dos", "programado", id_externo="ev-2")]
    odds.cuotas_deporte = lambda clave, hasta: [CuotaExterna("odds_api", "pinnacle", "no existe", 2.0, "actual", AHORA, "Nuevo Uno", "Nuevo Dos", MANANA, "ev-2")]
    odds.resultados_deporte = lambda clave, dias: [PartidoExterno("odds_api", clave, AHORA - timedelta(hours=20), "Nuevo Uno", "Nuevo Dos", "finalizado",
                                                                  goles_local=1, goles_visitante=0, id_externo="ev-3")]
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert list(et["resumen"]["con_error"]) == [champions] and et["resumen"]["mercado"]["resultados"]["guardados"] == 1


def test_los_marcadores_que_fallan_no_se_llevan_las_cuotas(base, otra, cfg):
    """Se deshacen solo los de esa competición, y se dice; sus equipos nuevos no se quedan en memoria para la siguiente."""
    cfg["competiciones_mercado"].update(activo=True, patrones=["soccer_uefa_champs_league", "soccer_uefa_europa_league"])
    champions, europa = "soccer_uefa_champs_league", "soccer_uefa_europa_league"
    with contextlib.closing(db.conectar(base)) as c:                       # las dos tienen un partido jugado sin resultado
        for clave in (champions, europa):
            liga = repo.asegurar_liga_mercado(c, clave, clave)
            ids = [repo.equipo_mercado(c, liga["id"], f"{x} {clave}", {}) for x in "AB"]
            repo.upsert_partido(c, liga, PartidoExterno("odds_api", clave, AHORA - timedelta(hours=30), "", "", "programado", id_externo=f"ev-{clave}"), *ids)
        c.commit()

    class Odds(Fuente):
        regiones, mercados, ligas_claves = ["eu"], ["h2h"], {}

        def deportes_futbol(self):
            return [{"key": k, "title": k, "active": True} for k in (champions, europa)]

        def eventos_deporte(self, clave, hasta):
            return [PartidoExterno("odds_api", clave, MANANA, "Nuevo Uno", "Nuevo Dos", "programado", id_externo="ev-nuevo")] if clave == champions else []

        def cuotas_deporte(self, clave, hasta):
            return [CuotaExterna("odds_api", "pinnacle", "1X2:1", 2.0, "actual", AHORA, "Nuevo Uno", "Nuevo Dos", MANANA, "ev-nuevo")]

        def resultados_deporte(self, clave, dias):
            def jugado(local, estado="finalizado"):
                return PartidoExterno("odds_api", clave, AHORA - timedelta(hours=30), local, "Recién Llegado", estado, goles_local=1, goles_visitante=0,
                                      id_externo=f"m-{clave}-{local}")
            return [jugado("Otro Más"), jugado("Y Otro", "un estado que no existe")] if clave == champions else [jugado("Otro Más")]
    et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, Odds(_cuotas))}, ["cuotas"], "solo_cuotas")["cuotas"]
    assert list(et["resumen"]["con_error"]) == [f"marcadores de {champions}"] and et["estado"] == "error"
    assert _por_liga(otra, "cuotas") == {f"MK:{champions}": 1}
    assert _por_liga(otra, "partidos") == {f"MK:{champions}": 2, f"MK:{europa}": 2}
    assert et["resumen"]["mercado"]["resultados"]["guardados"] == 1


# ------------------------------------------------------------------ resultados
def _fixtures(mala=None):
    def responder(s):
        if s.liga == mala:
            return [_partido(s), _partido(s, "un estado que no existe")]
        return [_partido(s)]
    return Fuente(responder)


def test_un_proveedor_que_falla_en_una_liga_deja_escritas_las_demas(base, otra, cfg):
    et = _correr(base, cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures("LL"))}, ["resultados_xg"])["resultados_xg"]
    assert _por_liga(otra, "partidos") == {"EPL": 1, "SA": 1}
    r = et["resumen"]
    assert et["estado"] == "error" and list(r["con_error"]) == ["LL"] and r["partidos"] == {"nuevo": 2} and r["hechas"] == ["EPL", "SA"]


def test_el_reintento_automatico_no_repite_lo_que_ya_salio_bien(base, otra, cfg):
    calendario = Fuente(lambda s: [CalendarioExterno("odds_api", "EPL Uno", AHORA, "Copa", None, True)], "api_football")
    fijas = {Capacidad.CALENDARIO: _cadena(Capacidad.CALENDARIO, calendario)}
    def corre(mala, por="job", ahora=AHORA):
        fuente = _fixtures(mala)
        with contextlib.closing(db.conectar(base)) as c:
            eid = repo.nueva_ejecucion(c, "actualizar_todo", ["resultados_xg"], {}, por)
            c.execute("UPDATE ejecuciones SET iniciada_en = %s WHERE id = %s", (ahora, eid))
            c.commit()
        Pipeline(cfg, {**fijas, Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, fuente)}, dsn=base, reloj=lambda: ahora).ejecutar(
            "actualizar_todo", ejecucion_id=eid, etapas=["resultados_xg"])
        return fuente.pedidas, otra.execute("SELECT * FROM ejecucion_etapas WHERE ejecucion_id = %s", (eid,)).fetchone()
    pedidas, et = corre("LL")
    assert pedidas == LIGAS and len(calendario.pedidas) == 1
    assert "resultados_xg" in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(hours=1))
    pedidas, et = corre("LL", ahora=AHORA + timedelta(minutes=20))
    assert pedidas == ["LL"] and et["estado"] == "error"
    pedidas, et = corre(None, por="usuario", ahora=AHORA + timedelta(minutes=30))                     # quien pulsa el botón pide todo
    assert pedidas == LIGAS and len(calendario.pedidas) == 2 and et["estado"] == "ok"


def _falla_en(liga, error, buenas=lambda s: [_partido(s)]):
    def responder(s):
        if s.liga == liga:
            raise error
        return buenas(s)
    return Fuente(responder, "api_football")


@pytest.mark.parametrize("error, motivo", [*((e, "contestó") for e in SIN_RESPUESTA[:-1]), (KeyError("x"), "entendió"), (ErrorFormato("x", "JSON"), "entendió")], ids=str)
def test_una_liga_de_la_que_no_se_supo_nada_deja_la_etapa_a_medias(base, otra, cfg, error, motivo):
    """Se repite solo ella. Si el respaldo contesta, aunque sea que no hay partidos, no hace falta."""
    af = _falla_en("LL", error)
    et = _correr_job(base, cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, af)}, ["resultados_xg"])["resultados_xg"]
    r = et["resumen"]
    assert et["estado"] == "error" and et["error"].startswith("parcial:") and list(r["con_error"]) == ["LL"] and motivo in r["con_error"]["LL"]
    assert r["hechas"] == ["EPL", "SA"] and _por_liga(otra, "partidos") == {"EPL": 1, "SA": 1}
    assert "resultados_xg" in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(hours=1))
    af = _fixtures()
    et = _correr_job(base, cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, af)}, ["resultados_xg"], AHORA + timedelta(minutes=20))["resultados_xg"]
    assert af.pedidas == ["LL"] and et["estado"] == "ok"


@pytest.mark.parametrize("error, estado", [(ErrorTransitorio("x", "timeout"), "ok"), (ErrorPlan("x", "plan"), "ok"), (KeyError("x"), "error")], ids=str)
def test_un_respaldo_que_dice_que_no_hay_partidos_si_contesto(base, cfg, error, estado):
    cadena = _cadena(Capacidad.FIXTURES, _falla_en("LL", error), Fuente(lambda s: [], "thesportsdb"))
    assert _correr(base, cfg, {Capacidad.FIXTURES: cadena}, ["resultados_xg"])["resultados_xg"]["estado"] == estado


@pytest.mark.parametrize("error, motivo", [(KeyError("x"), "entendió"), (ErrorTransitorio("x", "timeout"), "contestó"), (ErrorPlan("x", "plan"), None)], ids=str)
def test_el_calendario_que_falla_deja_la_etapa_a_medias(base, cfg, error, motivo):
    """Con un plan que no lo cubre no: repetirlo hoy no sirve, y la fatiga ya cuenta con los partidos guardados."""
    af = _falla_en("EPL", error)
    cadenas = {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures()), Capacidad.CALENDARIO: _cadena(Capacidad.CALENDARIO, af)}
    et = _correr_job(base, cfg, cadenas, ["resultados_xg"])["resultados_xg"]
    con_error, r = et["resumen"]["con_error"], et["resumen"]
    assert r["hechas"] == LIGAS and "sin datos" in r["calendario"]["estado"]
    if motivo is None:
        assert et["estado"] == "ok" and con_error == {}
        return
    assert et["estado"] == "error" and list(con_error) == ["calendario"] and motivo in con_error["calendario"]
    af = Fuente(lambda s: [CalendarioExterno("api_football", "EPL Uno", AHORA, "Copa", None, True)], "api_football")
    fijas = _fixtures()
    cadenas = {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, fijas), Capacidad.CALENDARIO: _cadena(Capacidad.CALENDARIO, af)}
    et = _correr_job(base, cfg, cadenas, ["resultados_xg"], AHORA + timedelta(minutes=20))["resultados_xg"]
    assert et["estado"] == "ok" and af.pedidas == ["EPL"] and fijas.pedidas == []


def _xg(s, xg=1.2):
    if s.capacidad is Capacidad.XG:
        return [XgPartido("understat", "understat", s.liga, MANANA, f"{s.liga} Uno", f"{s.liga} Dos", xg, 0.4)]
    return [XgJugador("understat", "understat", s.liga, s.temporada, nombre, f"{s.liga} Uno", 900, x, 0.0, f"{s.liga}-{nombre}")
            for nombre, x in (("Jugador EPL", 3.0), ("Otro", xg))]


def test_un_xg_que_la_base_rechaza_no_se_lleva_a_su_liga(base, otra, cfg):
    """El xG tiene sustituto: se deshace solo, se avisa y la etapa sigue «ok»."""
    xg = Fuente(lambda s: _xg(s, 1e9 if s.liga == "EPL" else 1.2), "understat", "understat")
    cadenas = {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures()), Capacidad.XG: _cadena(Capacidad.XG, xg)}
    et = _correr(base, cfg, cadenas, ["resultados_xg"])["resultados_xg"]
    assert et["estado"] == "ok" and et["resumen"]["hechas"] == LIGAS and _por_liga(otra, "partidos") == dict.fromkeys(LIGAS, 1)
    assert [a for a in et["resumen"]["avisos"] if a.startswith("xG EPL: ")]
    con_xg = {r["codigo"] for r in otra.execute("SELECT l.codigo FROM partidos p JOIN ligas l ON l.id = p.liga_id WHERE p.xg_local IS NOT NULL")}
    assert con_xg == {x for x in xg.pedidas if x != "EPL"} and con_xg


# ------------------------------------------------------------------ bajas y alineaciones: cada partido va aparte
POR_PARTIDO = [("lesiones", Capacidad.LESIONES, "contexto_lesiones"), ("alineaciones", Capacidad.ALINEACIONES, "alineaciones")]


@pytest.fixture
def con_id(otra):
    """Un partido por liga, que empieza en menos de dos horas, con el id de API-Football 1, 2 y 3. Da la clave de cada uno en el resumen."""
    _sembrar_partidos(otra)
    claves = {}
    for k, codigo in enumerate(LIGAS, 1):
        pid = otra.execute("UPDATE partidos SET api_football_id = %s, inicio = %s WHERE liga_id = %s RETURNING id",
                           (k, AHORA + timedelta(minutes=80 + k), repo.ligas(otra)[codigo]["id"])).fetchone()["id"]
        claves[codigo] = f"{codigo} #{pid}"
    return claves


def _af(malas=(), como=""):
    """API-Football de verdad con respuestas simuladas; `.pedidas` dice de qué liga era cada partido."""
    def manejar(p):
        liga = LIGAS[int(p.url.params["fixture"]) - 1]
        af.pedidas.append(liga)
        filas = [{"player": {"id": k, "name": f"{x} {liga}", "type": "Missing Fixture", "reason": "Knee"}, "team": {"name": f"{liga} Uno"},
                  "startXI": [{"player": {"id": k, "name": f"{x} {liga}"}}]} for k, x in enumerate(("Jugador", "Suplente"))]
        if liga in malas:
            if como in ("404", "500"):
                return httpx.Response(int(como))
            if como == "red":
                raise httpx.ReadTimeout("x")
            if como == "json roto":
                return httpx.Response(200, text="[{")
            if como == "sin equipo":
                filas[-1].pop("team")
            if como == "nombre nulo":                                      # el parser lo acepta; lo rechaza la base, con el primero ya escrito
                filas[-1]["player"]["name"] = filas[-1]["startXI"][0]["player"]["name"] = None
            if como == "vacia":
                filas = []
            if como == "plan":
                return httpx.Response(200, json={"errors": {"plan": "Free plans do not have access"}, "response": []})
        return httpx.Response(200, json={"errors": [], "response": filas})
    af = ApiFootball("LLAVE", transport=httpx.MockTransport(manejar), dormir=lambda s: None)
    af.pedidas = []
    return af


@pytest.mark.parametrize("etapa, cap, tabla", POR_PARTIDO)
@pytest.mark.parametrize("malas", [["LL"], LIGAS])
@pytest.mark.parametrize("como", ["sin equipo", "json roto", "nombre nulo", "404", "500", "red"])
def test_un_partido_que_falla_no_se_lleva_a_los_demas_ni_se_calla(base, otra, cfg, con_id, etapa, cap, tabla, malas, como):
    cfg["contexto"]["ligas_con_ajuste"] = []
    et = _correr(base, cfg, {cap: _cadena(cap, _af(malas, como))}, [etapa])[etapa]
    buenas = [x for x in LIGAS if x not in malas]
    r = et["resumen"]
    assert et["estado"] == "error" and et["error"].startswith("parcial:") and sorted(r["con_error"]) == sorted(con_id[x] for x in malas)
    assert _por_liga(otra, tabla) == dict.fromkeys(buenas, 2)
    assert r["partidos"] == len(buenas) and sum(r[k] for k in ("bajas", "jugadores") if k in r) == 2 * len(buenas)
    assert r["hechas"] == [con_id[x] for x in buenas]


@pytest.mark.parametrize("etapa, cap, tabla", POR_PARTIDO)
def test_un_partido_sin_bajas_o_sin_alineacion_todavia_no_es_una_falla(base, cfg, con_id, etapa, cap, tabla):
    cfg["contexto"]["ligas_con_ajuste"] = []
    et = _correr(base, cfg, {cap: _cadena(cap, _af(["LL"], "vacia"))}, [etapa])[etapa]
    assert et["estado"] == "ok" and et["resumen"]["con_error"] == {} and et["resumen"]["avisos"] == []


@pytest.mark.parametrize("etapa, cap, tabla", POR_PARTIDO)
@pytest.mark.parametrize("como", ["nombre nulo", "sin equipo", "404"])
def test_el_reintento_solo_paga_los_partidos_que_faltan(base, otra, cfg, con_id, etapa, cap, tabla, como):
    cfg["contexto"]["ligas_con_ajuste"] = []
    def corre(minutos, malas=(), por="job"):
        af = _af(malas, como)
        return af, _correr_job(base, cfg, {cap: _cadena(cap, af)}, [etapa], AHORA + timedelta(minutes=minutos), por)[etapa]["estado"]
    af, estado = corre(0, ["LL"])
    assert (af.pedidas, estado) == (LIGAS, "error") and etapa in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(minutes=19))
    af, estado = corre(20, ["LL"])
    assert (af.pedidas, estado) == (["LL"], "error")
    af, estado = corre(40)
    assert (af.pedidas, estado) == (["LL"], "ok") and etapa not in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(minutes=59))
    assert _por_liga(otra, tabla) == dict.fromkeys(LIGAS, 2)
    af, estado = corre(60, por="usuario")
    assert af.pedidas == LIGAS                                             # quien pulsa el botón lo pide todo


def test_las_bajas_de_un_partido_entran_completas_con_la_hora_en_que_llegaron(base, otra, cfg, con_id):
    """La lista que falla a la mitad no reemplaza a la anterior, y la hora es la del reloj, no la del arranque."""
    cfg["contexto"]["ligas_con_ajuste"] = []
    def corre(ahora, malas=()):
        minuto = iter(range(100))
        reloj = lambda: ahora + timedelta(minutes=next(minuto))  # noqa: E731
        return _correr(base, cfg, {Capacidad.LESIONES: _cadena(Capacidad.LESIONES, _af(malas, "nombre nulo"))}, ["lesiones"], reloj=reloj)["lesiones"]
    assert corre(AHORA)["estado"] == "ok"

    def horas():
        return {r["codigo"]: r["horas"] for r in otra.execute("""
            SELECT l.codigo, array_agg(DISTINCT x.capturado_en) AS horas FROM contexto_lesiones x JOIN partidos p ON p.id = x.partido_id
            JOIN ligas l ON l.id = p.liga_id WHERE x.vigente GROUP BY 1""")}
    antes = horas()
    assert all(len(h) == 1 and h[0] > AHORA for h in antes.values()) and antes["EPL"] < antes["LL"] < antes["SA"]
    corre(AHORA + timedelta(minutes=30), ["LL"])
    assert horas()["LL"] == antes["LL"] and horas()["EPL"] > antes["EPL"] and _por_liga(otra, "contexto_lesiones") == dict.fromkeys(LIGAS, 2)


@pytest.mark.parametrize("etapa, cap, tabla", POR_PARTIDO)
@pytest.mark.parametrize("corte", db.CORTES)
def test_un_corte_de_la_base_termina_tambien_las_etapas_por_partido(base, otra, cfg, con_id, monkeypatch, etapa, cap, tabla, corte):
    cfg["contexto"]["ligas_con_ajuste"] = []
    af, real = _af(), ResolverEquipos.resolver
    def resolver(self, *a):
        if af.pedidas[-1:] == ["LL"]:
            raise corte("x")
        return real(self, *a)
    monkeypatch.setattr(ResolverEquipos, "resolver", resolver)
    et = _correr(base, cfg, {cap: _cadena(cap, af)}, [etapa])[etapa]
    assert af.pedidas == ["EPL", "LL"] and _por_liga(otra, tabla) == {} and et["error"].startswith(corte.__name__)


def test_la_produccion_de_una_liga_que_la_base_rechaza_no_se_lleva_las_bajas(base, otra, cfg, con_id):
    cfg["contexto"]["ligas_con_ajuste"] = ["EPL", "SA"]
    xg = _cadena(Capacidad.XG_JUGADORES, Fuente(lambda s: _xg(s, 1e9 if s.liga == "SA" else 1.0), "understat", "understat"))
    et = _correr(base, cfg, {Capacidad.LESIONES: _cadena(Capacidad.LESIONES, _af()), Capacidad.XG_JUGADORES: xg}, ["lesiones"])["lesiones"]
    assert et["estado"] == "ok" and _por_liga(otra, "contexto_lesiones") == dict.fromkeys(LIGAS, 2)
    assert [a for a in et["resumen"]["avisos"] if a.startswith("xG de jugadores SA: ")] and et["resumen"]["produccion_jugadores"] == 2
    peso = {r["jugador_nombre"]: r["participacion"] for r in otra.execute("SELECT jugador_nombre, participacion FROM contexto_lesiones")}
    assert float(peso["Jugador EPL"]) == 0.75 and peso["Jugador SA"] is None


class _FotMob:
    """Contesta las bajas de cada partido por su id; `malas`: las que la base rechaza, con la primera ya escrita."""

    def __init__(self, malas=(), corte=None):
        self.malas, self.corte, self.pedidas = malas, corte, []

    def partidos(self, liga_id):
        return []

    def bajas(self, partido):
        self.pedidas.append(partido)
        return {"local": [{"id": "", "nombre": n, "tipo": "lesión", "regreso": None} for n in ("Uno", None if partido in self.malas else "Dos")], "visitante": []}


def test_las_bajas_de_un_partido_que_la_base_rechaza_no_se_llevan_las_demas(base, otra, cfg, con_id, monkeypatch):
    cfg["calendario_espn"]["activo"] = False
    monkeypatch.setattr(alineaciones, "_partido_fotmob", lambda r, p, calendario: {"id": f"{p['codigo']} #{p['id']}"})
    def corre(malas, minutos):
        f, ahora = _FotMob(malas), AHORA + timedelta(minutes=minutos)
        et = _correr(base, cfg, {}, ["alineaciones"], reloj=lambda: ahora, fotmob=f)["alineaciones"]
        guardadas = {r["clave"]: (r["n"], r["horas"]) for r in otra.execute("""
            SELECT l.codigo || ' #' || p.id AS clave, count(*) AS n, array_agg(DISTINCT b.capturado_en) AS horas
            FROM bajas_partido b JOIN partidos p ON p.id = b.partido_id JOIN ligas l ON l.id = p.liga_id GROUP BY 1""")}
        return f.pedidas, et, guardadas
    mala = con_id["LL"]
    buenas = [con_id[x] for x in LIGAS if x != "LL"]
    pedidas, et, guardadas = corre([mala], 0)
    assert len(pedidas) == 3 and guardadas == {x: (2, [AHORA]) for x in buenas}
    assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == [f"FotMob {mala}"] and et["resumen"]["fotmob"]["bajas"] == 4
    pedidas, et, guardadas = corre([], 5)                                  # la siguiente vuelta solo pide la que falta
    assert pedidas == [mala] and et["estado"] == "ok" and guardadas[mala] == (2, [AHORA + timedelta(minutes=5)]) and len(guardadas) == 3


def test_la_alineacion_de_espn_que_la_base_rechaza_no_se_lleva_las_demas(base, otra, cfg, con_id, monkeypatch):
    cfg["calendario_espn"]["activo"] = False
    lado = lambda *nombres: SimpleNamespace(formacion="", jugadores=[SimpleNamespace(id=str(k), nombre=n, titular=True, posicion="")  # noqa: E731
                                                                     for k, n in enumerate(nombres)])
    espn = SimpleNamespace(eventos=lambda liga, dia: [], plantilla=lambda *a: [], calendario=lambda *a: [],
                           alineacion=lambda liga, ev: {"local": lado("Uno", None if ev == con_id["LL"] else "Dos"), "visitante": lado("Tres")})
    monkeypatch.setattr(alineaciones, "_evento_de", lambda conn, r, p, eventos: SimpleNamespace(
        id=f"{p['codigo']} #{p['id']}", local_id=f"{p['codigo']} 1", visitante_id=f"{p['codigo']} 2"))
    et = _correr(base, cfg, {}, ["alineaciones"], espn=espn)["alineaciones"]
    assert _por_liga(otra, "alineaciones") == {"EPL": 3, "SA": 3} and et["resumen"]["espn"]["alineaciones"] == 2
    assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == [f"ESPN {con_id['LL']}"]


@pytest.mark.parametrize("malo", ["plantilla", "partido jugado"])
@pytest.mark.parametrize("nombre", ["Du\x00o", {"a": 1}], ids=["nulo", "objeto"])
def test_lo_que_acompana_a_la_alineacion_no_se_la_lleva(base, otra, cfg, con_id, monkeypatch, malo, nombre):
    """La plantilla y los partidos ya jugados de un equipo se guardan aparte de las alineaciones de hoy y de lo de los demás equipos."""
    cfg["calendario_espn"]["activo"] = False
    monkeypatch.setattr(alineaciones, "_INTENTOS", {})
    llama = lambda cual, eq: nombre if (cual, eq) == (malo, "LL 1") else "Uno"  # noqa: E731
    lado = SimpleNamespace(formacion="", jugadores=[SimpleNamespace(id="1", nombre="Uno", titular=True, posicion="")])
    ficha = dict(id="1", posicion="", apariciones=1, titularidades=1, goles=0, asistencias=0, tiros_arco=0, rojas=0, amarillas=0, estado="")
    espn = SimpleNamespace(eventos=lambda liga, dia: [], alineacion=lambda liga, ev: {"local": lado, "visitante": lado},
                           plantilla=lambda liga, eq: [SimpleNamespace(nombre=llama("plantilla", eq), **ficha)], calendario=lambda liga, eq: [(AHORA, f"jugó {eq}")],
                           participacion=lambda liga, ev: {ev: {"1": {"nombre": llama("partido jugado", ev.removeprefix("jugó ")), "titular": True, "jugo": True, "roja": False}}})
    monkeypatch.setattr(alineaciones, "_evento_de", lambda conn, r, p, eventos: SimpleNamespace(
        id=f"{p['codigo']} #{p['id']}", local_id=f"{p['codigo']} 1", visitante_id=f"{p['codigo']} 2"))
    et = _correr(base, cfg, {}, ["alineaciones"], espn=espn)["alineaciones"]
    assert _por_liga(otra, "alineaciones") == dict.fromkeys(LIGAS, 2)
    assert et["estado"] == "error" and [k.startswith(f"ESPN {malo} ") for k in et["resumen"]["con_error"]] == [True]
    cuentas = {t: otra.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in ("plantilla_jugadores", "participaciones_espn")}
    assert cuentas == {"plantilla_jugadores": 6 - (malo == "plantilla"), "participaciones_espn": 6 - (malo != "plantilla")}
    assert (et["resumen"]["espn"]["plantillas"], et["resumen"]["espn"]["participaciones"]) == tuple(cuentas.values())


@pytest.mark.parametrize("quien, escribe", [("espn", "sincronizar"), ("fotmob", "_guardar_bajas")])
def test_un_corte_de_la_base_en_una_fuente_gratuita_termina_la_etapa(base, otra, cfg, con_id, monkeypatch, quien, escribe):
    cfg["calendario_espn"]["activo"] = False
    monkeypatch.setattr(alineaciones, "_partido_fotmob", lambda r, p, calendario: {"id": f"{p['codigo']} #{p['id']}"})
    def corta(*a, **k):
        raise psycopg.errors.QueryCanceled("x")
    monkeypatch.setattr(alineaciones, escribe, corta)
    fuente = _FotMob()
    et = _correr(base, cfg, {}, ["alineaciones"], **{quien: fuente})["alineaciones"]
    assert et["estado"] == "error" and et["error"].startswith("QueryCanceled") and len(fuente.pedidas) == (quien == "fotmob")


@pytest.mark.parametrize("quien", ["espn", "fotmob"])
def test_una_fuente_gratuita_que_la_base_rechaza_no_deja_la_etapa_en_ok(base, otra, cfg, con_id, monkeypatch, quien):
    """Lo de API-Football queda guardado. Si fue un corte de la base, sí termina la etapa."""
    nombre = {"espn": "sincronizar", "fotmob": "sincronizar_fotmob"}[quien]
    cadenas = {Capacidad.ALINEACIONES: _cadena(Capacidad.ALINEACIONES, _af())}
    cfg["calendario_espn"]["activo"] = False
    for error, empieza in ((psycopg.errors.CheckViolation("x"), "parcial:"), (psycopg.errors.QueryCanceled("x"), "QueryCanceled")):
        def falla(*a, **k):
            raise error
        monkeypatch.setattr(alineaciones, nombre, falla)
        et = _correr(base, cfg, cadenas, ["alineaciones"], **{quien: object()})["alineaciones"]
        assert et["estado"] == "error" and et["error"].startswith(empieza)
        assert _por_liga(otra, "alineaciones") == dict.fromkeys(LIGAS, 2)


@pytest.mark.parametrize("error", [ErrorTransitorio("x", "HTTP 500"), ErrorTransitorio("x", "timeout"), KeyError("x")], ids=str)
def test_una_liga_caida_todo_el_dia_cuesta_una_consulta_por_corrida(base, otra, cfg, error):
    """El proveedor que no contestó los partidos no se vuelve a pagar para los marcadores; su respaldo sí se consulta. Lo demás se pide una vez al día."""
    af, otro = _falla_en("LL", error), Fuente(lambda s: [], "thesportsdb")
    cal = Fuente(lambda s: [CalendarioExterno("api_football", "EPL Uno", AHORA, "Copa", None, True)], "api_football")
    pedidas = []
    for minutos in (0, 20, 40, 60):
        inter = Interruptor()
        cadenas = {cap: Cadena(cap, [Eslabon(f) for f in fuentes], interruptor=inter) for cap, fuentes in (
            (Capacidad.FIXTURES, (af,)), (Capacidad.RESULTADOS, (af, otro)), (Capacidad.CALENDARIO, (cal,)))}
        et = _correr_job(base, cfg, cadenas, ["resultados_xg"], AHORA + timedelta(minutes=minutos))["resultados_xg"]
        assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == ["LL"], et["error"]
        pedidas.append(list(af.pedidas))
        af.pedidas.clear()
    assert pedidas == [LIGAS, ["LL"], ["LL"], ["LL"]] and otro.pedidas == ["LL"] * 4 and len(cal.pedidas) == 1


@pytest.mark.parametrize("etapa, cap, tabla", POR_PARTIDO)
def test_lo_que_el_plan_no_cubre_se_avisa_y_no_se_repite_hoy(base, cfg, con_id, etapa, cap, tabla):
    """Repetirlo no sirve: el proveedor queda en pausa hasta mañana. La etapa no queda a medias, pero lo dice."""
    cfg["contexto"]["ligas_con_ajuste"] = []
    af = _af(LIGAS, "plan")
    et = _correr(base, cfg, {cap: _cadena(cap, af)}, [etapa])[etapa]
    assert et["estado"] == "ok" and len(af.pedidas) == 1 and et["resumen"]["hechas"] == [] and et["resumen"]["partidos"] == 0
    assert {a for a in et["resumen"]["avisos"]} == {f"Ningún proveedor entregó {cap.value} para {x}." for x in LIGAS}


def test_el_segundo_reintento_termina_la_etapa(base, otra, cfg):
    def corre(mala, ahora):
        fuente = _fixtures(mala)
        with contextlib.closing(db.conectar(base)) as c:
            eid = repo.nueva_ejecucion(c, "actualizar_todo", ["resultados_xg"], {}, "job")
            c.execute("UPDATE ejecuciones SET iniciada_en = %s WHERE id = %s", (ahora, eid))
            c.commit()
        Pipeline(cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, fuente)}, dsn=base, reloj=lambda: ahora).ejecutar(
            "actualizar_todo", ejecucion_id=eid, etapas=["resultados_xg"])
        return fuente.pedidas
    assert [corre(m, AHORA + timedelta(minutes=k)) for m, k in (("LL", 0), ("LL", 20), (None, 40))] == [LIGAS, ["LL"], ["LL"]]
    assert "resultados_xg" not in automatico.etapas_por_hacer(otra, cfg, AHORA + timedelta(hours=1))
    assert _por_liga(otra, "partidos") == dict.fromkeys(LIGAS, 1)
    assert corre(None, AHORA + timedelta(days=1)) == LIGAS                                            # al día siguiente, todas


def test_xg_caido_deja_aviso(base, otra, cfg):
    """La caída del xG no le quita el «ok» a la etapa (hay sustituto), pero se ve quién falló y por qué."""
    def caido(s):
        raise ErrorTransitorio("understat", "en mantenimiento")
    und = {c: _cadena(c, Fuente(caido, "understat", "understat")) for c in (Capacidad.XG, Capacidad.XG_JUGADORES)}
    cfg["contexto"]["ligas_con_ajuste"] = ["EPL"]
    et = _correr(base, cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures()), **und}, ["resultados_xg", "lesiones"])
    con_xg = {x for x in LIGAS if repo.ligas(otra)[x]["usa_xg"]}
    assert "EPL" in con_xg
    for etapa, ligas in (("resultados_xg", con_xg), ("lesiones", {"EPL"})):
        r = et[etapa]["resumen"]
        assert et[etapa]["estado"] == "ok" and len([a for a in r["avisos"] if "xg" in a]) == len(ligas)
        assert set(r["intentos_xg"]) == ligas and "mantenimiento" in str(r["intentos_xg"]["EPL"])


# ------------------------------------------------------------------ estadísticas e histórico
CSV = "Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,HC,AC\nE0,01/11/2026,15:00,EPL Uno,EPL Dos,1,0,{},3\n"


def _csv(corners):
    """La fuente de football-data de la cadena, con un archivo donde los córners del local son `corners`."""
    fuente = Fuente(lambda s: [], "football_data_csv")
    fuente.http = SimpleNamespace(pedidas=[], get=lambda ruta, costo=0: fuente.http.pedidas.append(ruta) or SimpleNamespace(text=CSV.format(corners)))
    return fuente


def test_estadisticas_con_error_sql_no_aborta_resultados(base, otra, cfg):
    liga = repo.ligas(otra)["EPL"]
    ids = [otra.execute("SELECT id FROM equipos WHERE nombre = %s", (f"EPL {x}",)).fetchone()["id"] for x in ("Uno", "Dos")]
    repo.upsert_partido(otra, liga, PartidoExterno("x", "EPL", datetime(2026, 11, 1, 15, tzinfo=timezone.utc), "", "", "programado"), *ids)
    cadenas = {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures()), Capacidad.RESULTADOS: _cadena(Capacidad.RESULTADOS, _csv(-1))}
    et = _correr(base, cfg, cadenas, ["resultados_xg"])["resultados_xg"]
    assert any("CheckViolation" in a for a in et["resumen"]["avisos"]) and not any("InFailedSql" in a for a in et["resumen"]["avisos"])
    assert et["estado"] == "ok" and _por_liga(otra, "partidos") == {"EPL": 2, "LL": 1, "SA": 1}


def test_estadisticas_un_corte_de_la_base_no_se_calla(base, cfg, monkeypatch):
    def corta(*a):
        raise psycopg.errors.QueryCanceled("x")
    monkeypatch.setattr(estadisticas, "guardar", corta)
    with contextlib.closing(db.conectar(base)) as c, pytest.raises(psycopg.errors.QueryCanceled):
        estadisticas.autocargar(c, _csv(1).http, cfg, repo.ligas(c)["EPL"], date(2026, 11, 18), AHORA)


@pytest.mark.parametrize("como", ["se revierte la etapa", "se deshace su liga", "queda guardado"])
def test_intento_diario_de_historico_no_se_gasta_si_se_revierte(base, otra, cfg, monkeypatch, como):
    """Los intentos del día (histórico y estadísticas) se anotan cuando lo que cargaron ya quedó guardado."""
    cfg["ligas_activas"] = ["EPL"]
    monkeypatch.setattr(historico_api, "necesita_historico_api", lambda codigo: True)
    jugado = PartidoExterno("api_football", "EPL", datetime(2025, 9, 1, 15, tzinfo=timezone.utc), "EPL Uno", "EPL Dos", "finalizado",
                            goles_local=1, goles_visitante=0)
    csv = _csv(4)
    csv.responder = lambda s: [jugado] if s.desde is None else []
    if como == "se revierte la etapa":
        def falla(self, st):
            raise RuntimeError("x")
        monkeypatch.setattr(Pipeline, "_calendario_espn", lambda self, st, forzar=False: falla(self, st))
    fuente = _fixtures("EPL" if como == "se deshace su liga" else None)
    et = _correr(base, cfg, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, fuente), Capacidad.RESULTADOS: _cadena(Capacidad.RESULTADOS, csv)},
                 ["resultados_xg"])["resultados_xg"]
    queda = como == "queda guardado"
    assert (et["estado"] == "ok") is queda and csv.http.pedidas
    assert bool(_por_liga(otra, "partidos")) is queda
    assert set(historico_api._INTENTOS) == set(estadisticas._INTENTOS) == ({"EPL"} if queda else set())


@pytest.mark.parametrize("archivo", ["no contesta", "la base lo rechaza", "queda guardado"])
def test_el_intento_diario_de_estadisticas_solo_se_gasta_si_quedaron(base, cfg, archivo):
    csv = _csv(-1 if archivo == "la base lo rechaza" else 4)
    with contextlib.closing(db.conectar(base)) as c:
        liga = repo.ligas(c)["EPL"]
        ids = [c.execute("SELECT id FROM equipos WHERE nombre = %s", (f"EPL {x}",)).fetchone()["id"] for x in ("Uno", "Dos")]
        repo.upsert_partido(c, liga, PartidoExterno("x", "EPL", datetime(2026, 11, 1, 15, tzinfo=timezone.utc), "", "", "programado"), *ids)
        if archivo == "no contesta":
            def get(ruta, costo=0):
                raise ErrorTransitorio("football_data_csv", "timeout")
            csv.http.get = get
        assert estadisticas.autocargar(c, csv.http, cfg, liga, date(2026, 11, 18), AHORA)
    assert set(estadisticas._INTENTOS) == ({"EPL"} if archivo == "queda guardado" else set())


RIVAL = {"2024": "Abeto", "2025": "Cedro", "2026": "Olivar"}


def _historico(cfg, monkeypatch, falla):
    """La EPL sin histórico, con tres temporadas: 2025 pasa por `falla` y las otras dos traen un partido cada una."""
    cfg["ligas_activas"], cfg["historico"]["temporadas"] = ["EPL"], 2
    monkeypatch.setattr(historico_api, "necesita_historico_api", lambda codigo: True)
    monkeypatch.setattr(historico_api, "anios_temporada", lambda n: [2024, 2025, 2026])
    def responder(s):
        if s.desde is not None:
            return []
        temporadas.append(s.temporada[:4])
        jugado = PartidoExterno("api_football", "EPL", datetime(int(s.temporada[:4]), 9, 1, 15, tzinfo=timezone.utc), "EPL Uno", RIVAL[s.temporada[:4]],
                                "finalizado", goles_local=1, goles_visitante=0)
        return falla(jugado) if s.temporada.startswith("2025") else [jugado]
    temporadas = []
    fuente = Fuente(responder, "api_football")
    return temporadas, {Capacidad.FIXTURES: _cadena(Capacidad.FIXTURES, _fixtures()), Capacidad.RESULTADOS: _cadena(Capacidad.RESULTADOS, fuente)}


def _lanza(error):
    def falla(jugado):
        raise error
    return falla


@pytest.mark.parametrize("falla, dice, se_repite", [
    (_lanza(KeyError("x")), "no se entendió", True), (_lanza(ErrorTransitorio("x", "timeout")), "contestó", True),
    (lambda j: [j, replace(j, visitante="Nogal", goles_local=-1)], "CheckViolation", True),
    (_lanza(ErrorPlan("x", "plan")), "sin datos", False), (lambda j: [], "sin datos", False)],
    ids=["mal formada", "sin respuesta", "la base la rechaza", "fuera del plan", "no hay"])
def test_una_temporada_que_falla_se_dice_y_no_se_lleva_a_las_demas(base, otra, cfg, monkeypatch, falla, dice, se_repite):
    """El automático no la vuelve a pagar hoy; quien pulsa el botón sí la pide otra vez."""
    temporadas, cadenas = _historico(cfg, monkeypatch, falla)
    et = _correr_job(base, cfg, cadenas, ["resultados_xg"])["resultados_xg"]
    r = et["resumen"]
    assert dice in r["historico_api"]["EPL"]["2025"] and et["estado"] == "ok"
    assert [a for a in r["avisos"] if a.startswith("Histórico EPL 2025: ") and dice in a] or not se_repite
    assert temporadas == ["2024", "2025", "2026"]
    assert {f["nombre"] for f in otra.execute("SELECT nombre FROM equipos WHERE nombre = ANY(%s)", ([*RIVAL.values(), "Nogal"],))} == {"Abeto", "Olivar"}
    assert bool(historico_api._INTENTOS) is not se_repite
    otra.execute("UPDATE ejecucion_etapas SET estado = 'error'")            # como si hubiera fallado otra cosa: la completa se repite
    cadenas[Capacidad.FIXTURES] = _cadena(Capacidad.FIXTURES, _fixtures())
    _correr_job(base, cfg, cadenas, ["resultados_xg"], AHORA + timedelta(minutes=20))
    assert len(temporadas) == 3
    _correr_job(base, cfg, cadenas, ["resultados_xg"], AHORA + timedelta(minutes=40), "usuario")
    assert len(temporadas) == (6 if se_repite else 3)


def test_el_equipo_de_una_temporada_que_se_deshizo_se_da_de_alta_en_la_siguiente(base, otra, cfg, monkeypatch):
    monkeypatch.setitem(RIVAL, "2026", "Nogal")
    _, cadenas = _historico(cfg, monkeypatch, lambda j: [replace(j, visitante="Nogal"), replace(j, visitante="Cedro", goles_local=-1)])
    r = _correr_job(base, cfg, cadenas, ["resultados_xg"])["resultados_xg"]["resumen"]["historico_api"]["EPL"]
    assert "CheckViolation" in r["2025"] and r["2026"].startswith("1 partidos")
    assert otra.execute("SELECT count(*) AS n FROM partidos p JOIN equipos e ON e.id = p.visitante_id WHERE e.nombre = 'Nogal'").fetchone()["n"] == 1


def test_si_la_liga_falla_el_reintento_no_vuelve_a_pagar_su_historico(base, otra, cfg, monkeypatch):
    temporadas, cadenas = _historico(cfg, monkeypatch, _lanza(KeyError("x")))
    cadenas[Capacidad.FIXTURES] = _cadena(Capacidad.FIXTURES, _falla_en("EPL", KeyError("x")))
    for minutos in (0, 20, 40):
        et = _correr_job(base, cfg, cadenas, ["resultados_xg"], AHORA + timedelta(minutes=minutos))["resultados_xg"]
        assert et["estado"] == "error" and list(et["resumen"]["con_error"]) == ["EPL"]
    assert len(temporadas) == 3 and _por_liga(otra, "partidos") == {"EPL": 2}


@pytest.mark.parametrize("resultado, sin_respuesta", [("vacio", False), ("omitido_liga", False), ("error", True), ("omitido_interruptor", True),
                                                      ("sin_presupuesto", True)])
def test_una_liga_sin_respuesta_no_es_una_liga_sin_partidos(resultado, sin_respuesta):
    r = ResultadoCadena(Capacidad.FIXTURES, [], Calidad.SIN_DATOS, None, [Intento("x", resultado)], [])
    assert r.sin_respuesta is sin_respuesta


def test_lo_que_va_por_separado_no_confirma_por_su_cuenta(base, otra, cfg):
    with contextlib.closing(db.conectar(base)) as c:
        st = Estado(c, cfg, AHORA, None, {})
        with pl.por_separado(st, {}, "EPL"):
            c.execute("INSERT INTO equipos (nombre, pais) VALUES ('Sin confirmar', '')")
        assert otra.execute("SELECT count(*) AS n FROM equipos WHERE nombre = 'Sin confirmar'").fetchone()["n"] == 0


def test_lo_que_se_deshizo_no_se_queda_en_el_resolvedor(base, cfg):
    """Un equipo creado en una liga que se deshizo ya no existe: las etapas siguientes no lo pueden usar."""
    with contextlib.closing(db.conectar(base)) as c:
        st = Estado(c, cfg, AHORA, ResolverEquipos(c), repo.ligas(c))
        errores = {}
        with pl.por_separado(st, errores, "EPL"):
            liga = st.ligas["EPL"]
            historico_api._equipo(c, st.resolver, "api_football", "Club Nuevo", liga, "2026-2027")
            assert st.resolver._alias[("api_football", "Club Nuevo")]
            raise KeyError("x")
        assert errores == {"EPL": "KeyError"} and ("api_football", "Club Nuevo") not in st.resolver._alias
        assert c.execute("SELECT 1 AS x").fetchone()
