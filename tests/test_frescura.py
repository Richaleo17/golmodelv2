"""Lo que la app da por «al día»: la frescura sale de lo que cada actualización guardó, no de que haya terminado.

Las corridas pasan por el pipeline con proveedores simulados; el estado se pide a `vistas.estado`, que es de donde lo toma la pantalla."""
from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from golmodel import db, repositorio as repo
from golmodel.api import lector
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.ingesta.proveedores.base import ErrorPermanente, ErrorTransitorio, SinPresupuesto
from golmodel.ingesta.tipos import Capacidad, CuotaExterna, PartidoExterno
from golmodel.servicios import modelo as svc_modelo, prediccion, vistas
from tests.test_ingesta_parcial import (  # noqa: F401
    AHORA, LIGAS, MANANA, Fuente, _cadena, _correr, _cuotas, _sembrar_partidos, _sin_intentos, base, cfg, otra)

HORA = timedelta(hours=1)
DOS = ["cuotas", "recalculo_modulos"]
PRONTO = lambda: MANANA - HORA  # noqa: E731 — una hora antes de los partidos: también los pide la previa


def _corrida(c, etapa: str, resumen: dict | None, hace: timedelta, *, tipo: str = "solo_cuotas", estado: str = "ok") -> None:
    """Una corrida ya terminada, con esa etapa."""
    cuando = datetime.now(timezone.utc) - hace
    eid = c.execute("INSERT INTO ejecuciones (tipo, estado, iniciada_en, terminada_en) VALUES (%s, 'ok', %s, %s) RETURNING id", (tipo, cuando, cuando)).fetchone()["id"]
    c.execute("INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, iniciada_en, terminada_en, resumen) VALUES (%s, 0, %s, %s, %s, %s, %s)",
              (eid, etapa, estado, cuando, cuando, None if resumen is None else Jsonb(resumen)))


def _estado(c, cfg, dentro=timedelta()):  # noqa: F811
    return vistas.estado(c, cfg, datetime.now(timezone.utc) + dentro)


def _de_cuotas(e: dict) -> list[str]:
    return [a for a in e["alertas"] if "uotas" in a]


def _vencidas(e: dict) -> list[str]:
    return [a for a in e["alertas"] if a.startswith("Cuotas vencidas")]


def _cae(error, *ligas):
    def responder(s):
        if s.liga in (ligas or LIGAS):
            raise error
        return _cuotas(s)
    return {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, Fuente(responder))}


# ------------------------------------------------------------------ cuotas
def test_cuotas_ok_sin_filas_no_renueva_frescura(otra, cfg):  # noqa: F811
    assert _estado(otra, cfg)["frescura"]["Cuotas"] is None
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    _corrida(otra, "cuotas", {"cuotas": 0}, timedelta(minutes=1))
    e = _estado(otra, cfg)
    assert e["frescura"]["Cuotas"]["minutos"] == 420 and e["frescura"]["Cuotas"]["vencida"] is True
    assert _de_cuotas(e) == ["Cuotas vencidas: las últimas son de hace 7 h."]
    _corrida(otra, "cuotas", {"cuotas": 3}, timedelta(minutes=1))
    e = _estado(otra, cfg)
    assert _de_cuotas(e) == [] and e["frescura"]["Cuotas"]["minutos"] == 1 and e["frescura"]["Cuotas"]["vencida"] is False


def test_previa_no_renueva_frescura_general(otra, cfg):  # noqa: F811
    """La previa trae las cuotas de los partidos que ya empiezan; solo cuenta la que hizo la consulta de todas las ligas."""
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    _corrida(otra, "cuotas", {"cuotas": 9, "partidos_previa": 1}, timedelta(minutes=1), tipo="previa_partido")
    assert _de_cuotas(_estado(otra, cfg)) == ["Cuotas vencidas: las últimas son de hace 7 h."]
    _corrida(otra, "cuotas", {"cuotas": 120, "completa": True}, timedelta(minutes=1), tipo="previa_partido")
    assert _de_cuotas(_estado(otra, cfg)) == []


@pytest.mark.parametrize("error", [SinPresupuesto("odds_api", "0 créditos"), ErrorTransitorio("x", "timeout")], ids=["sin crédito", "sin respuesta"])
def test_una_corrida_sin_cuotas_deja_la_alerta_encendida(base, otra, cfg, error):  # noqa: F811
    _sembrar_partidos(otra)
    et = _correr(base, cfg, _cae(error), ["cuotas"], "solo_cuotas")["cuotas"]
    e = _estado(otra, cfg)
    assert et["resumen"]["cuotas"] == 0 and e["frescura"]["Cuotas"] is None
    assert "Cuotas vencidas: ninguna consulta ha traído cuotas." in e["alertas"]


def test_sin_partidos_que_consultar_no_hay_nada_vencido(base, otra, cfg):  # noqa: F811
    """En un receso la consulta no trae cuotas porque no hay de qué: la última hora sigue a la vista, sin alerta."""
    _corrida(otra, "cuotas", {"cuotas": 120}, 90 * HORA)
    assert _correr(base, cfg, _cae(KeyError("no se llama")), ["cuotas"], "solo_cuotas")["cuotas"]["estado"] == "ok"
    e = _estado(otra, cfg)
    assert _de_cuotas(e) == [] and e["frescura"]["Cuotas"]["hace"] == "hace 3 días" and e["frescura"]["Cuotas"]["vencida"] is False
    assert _vencidas(_estado(otra, cfg, 6 * HORA)) == []
    assert _vencidas(_estado(otra, cfg, 7 * HORA)) == ["Cuotas vencidas: las últimas son de hace 4 días."]      # eso también caduca


EMPEZADO = AHORA - 2 * HORA
COPA = "soccer_uefa_champs_league"


def _contesta(cuotas, eventos=()):
    """The Odds API contesta bien: esas cuotas de cada liga y, si se dan, esos partidos de una copa, de la que no trae cuotas."""
    odds = Fuente(cuotas)
    odds.regiones, odds.mercados, odds.ligas_claves, odds.resultados_deporte = ["eu"], ["h2h", "totals"], {}, lambda k, dias: []
    odds.deportes_futbol = lambda: [{"key": COPA, "title": "UEFA Champions League", "active": True}]
    odds.eventos_deporte = lambda clave, hasta: [PartidoExterno("odds_api", clave, t, "Uno", "Dos", "programado", id_externo=str(t)) for t in eventos]
    odds.cuotas_deporte = lambda clave, hasta: [CuotaExterna("odds_api", "pinnacle", "1X2:1", 2.5, "actual", AHORA, "Uno", "Dos", t, str(t)) for t in eventos if t < AHORA]
    return {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}


def _en_vivo(s):
    return [replace(q, inicio=EMPEZADO) for q in _cuotas(s)]


@pytest.mark.parametrize("cuotas, en_vivo", [(lambda s: [], 0), (_en_vivo, 6)], ids=["calendario ligero", "la última de la noche"])
def test_si_todo_ya_empezo_las_cuotas_no_estan_vencidas(base, otra, cfg, cuotas, en_vivo):  # noqa: F811
    """Un partido sigue «programado» hasta la completa del día siguiente; lo que cuenta es la hora a la que empieza."""
    _sembrar_partidos(otra)
    otra.execute("UPDATE partidos SET inicio = %s", (EMPEZADO,))
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    et = _correr(base, cfg, _contesta(cuotas), ["cuotas"], "solo_cuotas")["cuotas"]
    assert (et["estado"], et["resumen"]["cuotas"], et["resumen"]["en_vivo"]) == ("ok", 0, en_vivo)
    assert set(et["resumen"]["calidad"]) == set(LIGAS)                       # se preguntó por las mismas ligas que siempre
    e = _estado(otra, cfg)
    assert _de_cuotas(e) == [] and e["frescura"]["Cuotas"]["minutos"] == 420 and e["frescura"]["Cuotas"]["vencida"] is False
    assert _vencidas(_estado(otra, cfg, 7 * HORA)) == ["Cuotas vencidas: las últimas son de hace 14 h."]


@pytest.mark.parametrize("eventos, vencidas", [([EMPEZADO], 0), ([MANANA], 1), ([EMPEZADO, MANANA], 1)], ids=["ya empezó", "por jugar", "uno y uno"])
def test_de_una_copa_tambien_cuentan_solo_los_que_no_han_empezado(base, otra, cfg, eventos, vencidas):  # noqa: F811
    cfg["competiciones_mercado"]["activo"] = True
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    et = _correr(base, cfg, _contesta(lambda s: [], eventos), ["cuotas"], "solo_cuotas")["cuotas"]
    assert (et["estado"], et["resumen"]["cuotas"], et["resumen"]["mercado"]["creditos"]) == ("ok", 0, 2)          # se consulta igual que siempre
    assert len(_vencidas(_estado(otra, cfg))) == vencidas


@pytest.mark.parametrize("cae", ["deportes_futbol", "eventos_deporte", "cuotas_deporte"])
def test_si_una_copa_no_contesto_no_se_da_por_hecho_que_no_habia_partidos(base, otra, cfg, cae):  # noqa: F811
    """Sin su respuesta no se sabe si quedaba alguno por empezar: la alerta sigue y la nombra."""
    cfg["competiciones_mercado"]["activo"] = True
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    cadenas = _contesta(lambda s: [], [EMPEZADO])

    def falla(*a):
        raise ErrorTransitorio("odds_api", "timeout")
    setattr(cadenas[Capacidad.CUOTAS].eslabones[0].proveedor, cae, falla)
    et = _correr(base, cfg, cadenas, ["cuotas"], "solo_cuotas")["cuotas"]
    alertas = _de_cuotas(_estado(otra, cfg))
    assert "sin_partidos" not in et["resumen"] and len(alertas) == 2 and alertas[0].startswith("Cuotas vencidas") and "falló en:" in alertas[1]


@pytest.mark.parametrize("por_jugar", LIGAS)
def test_si_queda_un_partido_y_no_llegan_cuotas_si_estan_vencidas(base, otra, cfg, por_jugar):  # noqa: F811
    _sembrar_partidos(otra)
    otra.execute("UPDATE partidos SET inicio = %s WHERE liga_id <> %s", (EMPEZADO, repo.ligas(otra)[por_jugar]["id"]))
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    et = _correr(base, cfg, _contesta(lambda s: [] if s.liga == por_jugar else _en_vivo(s)), ["cuotas"], "solo_cuotas")["cuotas"]
    assert (et["estado"], et["resumen"]["cuotas"]) == ("ok", 0)
    assert _vencidas(_estado(otra, cfg)) == ["Cuotas vencidas: las últimas son de hace 7 h."]


def test_que_fallen_los_marcadores_de_una_copa_no_vence_las_cuotas(base, otra, cfg):  # noqa: F811
    """Es otra consulta: la de cuotas salió bien y no quedaba nada por jugar."""
    cfg["competiciones_mercado"]["activo"] = True
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    cadenas = _contesta(lambda s: [], [EMPEZADO - 2 * HORA])
    cadenas[Capacidad.CUOTAS].eslabones[0].proveedor.resultados_deporte = lambda k, dias: [
        PartidoExterno("odds_api", k, EMPEZADO - 2 * HORA, "Uno", "Dos", "un estado que no existe", id_externo=str(EMPEZADO - 2 * HORA))]
    et = _correr(base, cfg, cadenas, ["cuotas"], "solo_cuotas")["cuotas"]
    assert list(et["resumen"]["con_error"]) == [f"marcadores de {COPA}"] and _de_cuotas(_estado(otra, cfg)) == []


def test_una_copa_conocida_que_falta_en_el_calendario_cuenta_por_jugar(base, otra, cfg):  # noqa: F811
    cfg["competiciones_mercado"]["activo"] = True
    liga = repo.asegurar_liga_mercado(otra, COPA, "UEFA Champions League")
    repo.upsert_partido(otra, liga, PartidoExterno("odds_api", COPA, MANANA, "", "", "programado", id_externo="1"), *[repo.equipo_mercado(otra, liga["id"], x, {}) for x in ("Uno", "Dos")])
    _corrida(otra, "cuotas", {"cuotas": 120}, 7 * HORA)
    assert _correr(base, cfg, _contesta(lambda s: []), ["cuotas"], "solo_cuotas")["cuotas"]["estado"] == "ok"
    assert len(_vencidas(_estado(otra, cfg))) == 1


def test_una_ventana_vacia_que_se_llena_vuelve_a_avisar(base, otra, cfg):  # noqa: F811
    """La consulta sin partidos solo vale hasta que toca la siguiente; si esa ya tenía qué pedir y no trajo nada, avisa enseguida."""
    limite = timedelta(minutes=cfg["frescura"]["umbral_min"]["cuotas"])
    _corrida(otra, "cuotas", {"cuotas": 120}, 90 * HORA)
    _correr(base, cfg, _contesta(lambda s: []), ["cuotas"], "solo_cuotas")
    _sembrar_partidos(otra)
    assert _vencidas(_estado(otra, cfg, limite - timedelta(minutes=5))) == []
    assert len(_vencidas(_estado(otra, cfg, limite + timedelta(minutes=5)))) == 1
    _correr(base, cfg, _contesta(lambda s: []), ["cuotas"], "solo_cuotas")
    assert len(_vencidas(_estado(otra, cfg))) == 1


def test_una_liga_caida_varios_dias_se_nombra_y_las_demas_siguen_al_dia(base, otra, cfg):  # noqa: F811
    _sembrar_partidos(otra)
    for dia in range(6, -1, -1):
        et = _correr(base, cfg, _cae(ErrorPermanente("x", "HTTP 404"), "LL"), ["cuotas"], "solo_cuotas")["cuotas"]
        assert et["estado"] == "error" and et["resumen"]["cuotas"] == 4
        otra.execute("UPDATE ejecuciones SET iniciada_en = iniciada_en - make_interval(days => %s), terminada_en = terminada_en - make_interval(days => %s) WHERE id = %s",
                     (dia, dia, et["ejecucion_id"]))
        otra.execute("UPDATE ejecucion_etapas SET iniciada_en = iniciada_en - make_interval(days => %s), terminada_en = terminada_en - make_interval(days => %s) "
                     "WHERE ejecucion_id = %s", (dia, dia, et["ejecucion_id"]))
    e = _estado(otra, cfg)
    assert e["frescura"]["Cuotas"]["minutos"] == 0 and e["frescura"]["Cuotas"]["vencida"] is False
    nombre = repo.ligas(otra)["LL"]["nombre"]
    assert _de_cuotas(e) == [f"La última consulta de cuotas falló en: {nombre}."]
    _correr(base, cfg, _cae(KeyError("x"), "nadie"), ["cuotas"], "solo_cuotas")
    assert _de_cuotas(_estado(otra, cfg)) == []


@pytest.mark.parametrize("cae, nombra", [("cuotas", "UEFA Champions League"), ("calendario", "UEFA Champions League"),
                                         ("lista", "todas las competiciones sin modelo propio")])
def test_una_copa_caida_varios_dias_se_nombra_y_no_deja_la_etapa_en_error(base, otra, cfg, cae, nombra):  # noqa: F811
    """Las competiciones sin modelo propio van aparte de las ligas; si no contestan, también se dice."""
    cfg["competiciones_mercado"]["activo"] = True
    _sembrar_partidos(otra)
    pedidos, roto = [], [cae]

    def contesta(cual, dato):
        def responder(*a):
            pedidos.append(cual)
            if cual in roto:
                raise ErrorPermanente("odds_api", "HTTP 404")
            return dato
        return responder
    copa = "soccer_uefa_champs_league"
    odds = Fuente(_cuotas)
    odds.regiones, odds.mercados, odds.ligas_claves, odds.resultados_deporte = ["eu"], ["h2h", "totals"], {}, lambda k, dias: []
    odds.deportes_futbol = contesta("lista", [{"key": copa, "title": "UEFA Champions League", "active": True}])
    odds.eventos_deporte = contesta("calendario", [PartidoExterno("odds_api", copa, MANANA, "Uno", "Dos", "programado", id_externo="1")])
    odds.cuotas_deporte = contesta("cuotas", [CuotaExterna("odds_api", "pinnacle", s, 2.5, "actual", AHORA, "Uno", "Dos", MANANA, "1") for s in ("1X2:1", "1X2:X")])

    def corre(hace_dias=0):
        et = _correr(base, cfg, {Capacidad.CUOTAS: _cadena(Capacidad.CUOTAS, odds)}, ["cuotas"], "solo_cuotas")["cuotas"]
        for tabla, col in (("ejecuciones", "id"), ("ejecucion_etapas", "ejecucion_id")):
            otra.execute(f"UPDATE {tabla} SET iniciada_en = iniciada_en - make_interval(days => %s), terminada_en = terminada_en - make_interval(days => %s) WHERE {col} = %s",
                         (hace_dias, hace_dias, et["ejecucion_id"]))
        return et
    for dia in range(6, -1, -1):
        pedidos.clear()
        et = corre(dia)
        assert et["estado"] == "ok" and et["resumen"]["cuotas"] == 6 and pedidos == ["lista", "calendario", "cuotas"][:pedidos.index(cae) + 1]
    e = _estado(otra, cfg)
    assert e["frescura"]["Cuotas"]["vencida"] is False and _de_cuotas(e) == [f"La última consulta de cuotas falló en: {nombra}."]
    assert all(lector.frase(a) == a for a in _de_cuotas(e))
    roto.clear()
    assert corre()["resumen"]["mercado"]["cuotas"] == 2 and _de_cuotas(_estado(otra, cfg)) == []           # se apaga sola


def test_el_limite_de_las_cuotas_sigue_a_la_agenda_de_las_consultas():
    """Entre dos consultas de todas las ligas no hay nada vencido aunque una se repita; si falta la siguiente, sí. Quien cambie la agenda cambia el límite."""
    cfg = cargar()
    entre_dos = max(cfg["auto"]["cuotas_cada_min"], cfg["auto"]["cuotas_cerca_min"])
    holgura = cfg["frescura"]["umbral_min"]["cuotas"] - entre_dos
    assert 10 <= holgura <= 2 * cfg["auto"]["reintento_min"]
    assert cfg["frescura"]["cuotas_max_min"] == 60                           # el de los picks no depende de la agenda


# ------------------------------------------------------------------ las demás fuentes
@pytest.mark.parametrize("etapa, fuente, guardo, vacio", [("resultados_xg", "Resultados", {"partidos": {"nuevo": 3}}, {"partidos": {}}),
                                                          ("lesiones", "Lesiones", {"partidos": 3}, {"partidos": 0})])
def test_cada_fuente_se_renueva_con_lo_que_guardo_y_vence_con_su_umbral(otra, cfg, etapa, fuente, guardo, vacio):  # noqa: F811
    de = lambda: _estado(otra, cfg)["frescura"][fuente]                      # noqa: E731
    atrasados = lambda: [a for a in _estado(otra, cfg)["alertas"] if a.startswith("Datos atrasados")]      # noqa: E731
    _corrida(otra, etapa, guardo, 50 * HORA)
    assert de()["vencida"] is True and atrasados() == [f"Datos atrasados: {fuente} (hace 2 días)."]
    _corrida(otra, etapa, vacio | {"con_error": {"LL": "KeyError"}}, HORA, estado="error")
    _corrida(otra, etapa, {"traza": "x"}, HORA, estado="error")
    assert de()["minutos"] == 3000
    _corrida(otra, etapa, guardo | {"con_error": {"LL": "KeyError"}}, 2 * HORA, estado="error")
    assert de()["minutos"] == 120 and de()["vencida"] is False and atrasados() == []
    cfg["frescura"]["umbral_min"][etapa] = 60
    assert de()["vencida"] is True


def test_el_lector_ve_las_alertas_de_frescura():
    for a in ("Cuotas vencidas: las últimas son de hace 5 h.", "Cuotas vencidas: ninguna consulta ha traído cuotas.",
              "La última consulta de cuotas falló en: LaLiga, Serie A.", "Datos atrasados: Resultados (hace 2 días), Lesiones (hace 30 h)."):
        assert lector.frase(a) == a


# ------------------------------------------------------------------ el recálculo
@pytest.fixture
def recalculos(monkeypatch):
    """Cuántas veces se recalculó, sin ajustar un modelo."""
    hechos = []
    monkeypatch.setattr(svc_modelo, "cargar_modelo", lambda conn: (1, SimpleNamespace(datos_hasta=AHORA), None))
    monkeypatch.setattr(prediccion, "recalcular", lambda *a: hechos.append(1) or {"predicciones": 1, "omitidos": [], "avisos": []})
    monkeypatch.setattr(Pipeline, "_cierre_dashboard", lambda self, st: 0)
    return hechos


@pytest.mark.parametrize("tipo", ["solo_cuotas", "previa_partido"])
def test_recalculo_se_omite_si_fallo_cuotas(base, otra, cfg, recalculos, tipo):  # noqa: F811
    """Sin cuotas nuevas saldrían las mismas predicciones otra vez. Las guardadas siguen valiendo."""
    _sembrar_partidos(otra)
    et = _correr(base, cfg, _cae(ErrorPermanente("x", "HTTP 401")), DOS, tipo, reloj=PRONTO)
    assert et["cuotas"]["estado"] == "error" and recalculos == []
    assert et["recalculo_modulos"]["estado"] == "omitida" and et["recalculo_modulos"]["error"] is None
    et = _correr(base, cfg, {}, DOS, tipo, reloj=PRONTO)                     # ni llave hay
    assert et["recalculo_modulos"]["estado"] == "omitida" and recalculos == []
    for aviso in et["recalculo_modulos"]["resumen"]["avisos"]:
        assert lector.frase(aviso) == aviso


@pytest.mark.parametrize("quedan, falla, corre", [(False, False, True), (False, True, False), (True, False, False)],
                         ids=["nada por jugar", "nada por jugar y falló", "quedan partidos"])
def test_el_recalculo_corre_si_no_quedaba_nada_que_pedir(base, otra, cfg, recalculos, quedan, falla, corre):  # noqa: F811
    """Es el que retira un ticket cuyos partidos ya empezaron. Se omite si la consulta falló o si vino vacía habiendo partidos."""
    _sembrar_partidos(otra)
    otra.execute("UPDATE partidos SET inicio = %s WHERE liga_id <> %s OR %s", (EMPEZADO, repo.ligas(otra)["LL"]["id"], not quedan))
    et = _correr(base, cfg, _cae(ErrorTransitorio("x", "timeout")) if falla else _contesta(lambda s: []), DOS, "solo_cuotas")
    assert et["cuotas"]["resumen"]["cuotas"] == 0 and et["recalculo_modulos"]["estado"] == ("ok" if corre else "omitida") and recalculos == [1] * corre


def test_la_previa_sin_nada_por_jugar_tambien_recalcula(base, otra, cfg, recalculos):  # noqa: F811
    _corrida(otra, "cuotas", {"cuotas": 9}, HORA)                            # la general acaba de pasar: la previa solo pide lo suyo
    _sembrar_partidos(otra)
    assert _correr(base, cfg, _contesta(lambda s: []), DOS, "previa_partido")["recalculo_modulos"]["estado"] == "omitida" and recalculos == []
    otra.execute("UPDATE partidos SET inicio = %s", (EMPEZADO,))
    et = _correr(base, cfg, _contesta(lambda s: []), DOS, "previa_partido")
    assert et["cuotas"]["resumen"]["partidos_previa"] == 0 and et["recalculo_modulos"]["estado"] == "ok" and recalculos == [1]


def test_recalculo_se_omite_si_la_etapa_de_cuotas_se_cayo(base, otra, cfg, recalculos, monkeypatch):  # noqa: F811
    def falla(self, st):
        raise RuntimeError("x")
    monkeypatch.setattr(Pipeline, "_etapa_cuotas", falla)
    assert _correr(base, cfg, {}, DOS, "solo_cuotas")["recalculo_modulos"]["estado"] == "omitida" and recalculos == []


@pytest.mark.parametrize("tipo, etapas, cae", [("solo_cuotas", DOS, "LL"), ("previa_partido", DOS, "LL"), ("actualizar_todo", DOS, None), ("recalcular", DOS[1:], None)])
def test_el_recalculo_sigue_si_hay_cuotas_o_si_no_depende_de_ellas(base, otra, cfg, recalculos, tipo, etapas, cae):  # noqa: F811
    """Con una liga caída, las demás se recalculan. La completa trae además resultados, bajas y modelo; «Recalcular» usa lo capturado a mano."""
    _sembrar_partidos(otra)
    et = _correr(base, cfg, _cae(ErrorPermanente("x", "HTTP 404"), *([cae] if cae else [])), etapas, tipo, reloj=PRONTO)
    assert et["recalculo_modulos"]["estado"] == "ok" and recalculos == [1]


def test_la_revision_de_copas_vale_aunque_una_liga_este_caida(base, otra, cfg):  # noqa: F811
    """Lo que la fatiga necesita es que se hayan visto las competiciones; que otra liga no conteste no lo cambia."""
    desde = AHORA - 6 * 24 * HORA
    buena = {"competiciones": 1, "avisos": [], "con_error": {}, "resultados": {"pendientes": 0}}
    def revisar(**mercado):
        otra.execute("TRUNCATE ejecuciones CASCADE")
        for k in range(7):
            cuando = datetime.now(timezone.utc) - (desde + k * 24 * HORA)
            _corrida(otra, "cuotas", {"cuotas": 4, "avisos": [], "con_error": {"LL": "ningún proveedor contestó"}, "mercado": buena | mercado}, cuando, estado="error")
        return prediccion._copas_a_la_vista(otra, cfg, "LL", desde + HORA, AHORA, AHORA + HORA)
    assert revisar() is True
    assert revisar(con_error={"soccer_uefa_champs_league": "KeyError"}) is False
    assert revisar(avisos=["Tope de 60 créditos: faltan Copa del Rey y siguientes."]) is False
