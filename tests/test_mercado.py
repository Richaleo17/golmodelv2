"""Competiciones SIN modelo propio (Champions, selecciones…): partidos y cuotas desde The Odds API, probabilidades
del mercado sin margen, sin picks, y visibles en el panel con la etiqueta «solo mercado»."""
import math
import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.casas import perfil_activo
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Estado, Pipeline, cargar_historico
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.tipos import Capacidad, CuotaExterna, PartidoExterno, Solicitud
from golmodel.servicios import sugerencias
from golmodel.servicios.modelo import cargar_modelo
from golmodel.servicios.parlays_usuario import candidatos_de_panel
from golmodel.servicios.prediccion import recalcular
from tests.mundo_multiliga import LIGAS, Mundo, cadenas, configuracion

RAIZ = Path(__file__).resolve().parents[1]
UCL = "soccer_uefa_champs_league"


def _instalar_mercado(prov, mundo, *, con_eventos=True):
    """Le agrega al proveedor simulado de Odds API el descubrimiento y las cuotas por competición."""
    inicio = mundo.jornada.to_pydatetime() + timedelta(hours=2)
    partidos = [("Barcelona FC", "Aston Villa", (0.55, 0.23, 0.22), 0.62), ("Real Madrid", "Inter Milan", (0.48, 0.27, 0.25), 0.55)]
    prov.llamadas_mercado = []
    prov.regiones, prov.mercados = ["eu"], ["h2h", "totals"]
    prov.ligas_claves = {}
    prov.deportes_futbol = lambda: [
        {"key": "soccer_epl", "title": "EPL", "active": True},                       # ya modelada: se ignora
        {"key": UCL, "title": "UEFA Champions League", "active": True},
        {"key": "soccer_uefa_nations_league", "title": "UEFA Nations League", "active": True},   # sin partidos
        {"key": "soccer_fifa_world_cup_winner", "title": "World Cup Winner", "active": True},    # excluida (outright)
        {"key": "soccer_epl_x", "title": "otra", "active": True}]

    def eventos(clave, hasta):
        prov.llamadas_mercado.append(("eventos", clave))
        return [PartidoExterno("odds_api", clave, inicio, l, v, "programado", id_externo=f"{clave}-{k}")
                for k, (l, v, _, _) in enumerate(partidos)] if (clave == UCL and con_eventos) else []

    def cuotas(clave, hasta):
        prov.llamadas_mercado.append(("cuotas", clave))
        out = []
        for k, (l, v, (p1, px, p2), po) in enumerate(partidos):
            for sel, p in (("1X2:1", p1), ("1X2:X", px), ("1X2:2", p2), ("OU:2.5:over", po), ("OU:2.5:under", 1 - po)):
                out.append(CuotaExterna("odds_api", "pinnacle", sel, round(1 / (p * 1.04), 3), "actual", mundo.ahora, l, v,
                                        inicio, f"{clave}-{k}"))
        return out
    prov.eventos_deporte, prov.cuotas_deporte = eventos, cuotas


@pytest.fixture(scope="module")
def corrida(admin_dsn):
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_mk_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute((RAIZ / "db/schema.sql").read_text())
        c.execute("SET search_path TO golmodel, public")
        c.execute((RAIZ / "db/seed.sql").read_text())
        migraciones.aplicar(c)
    mundo = Mundo()
    cfg = configuracion(cargar())
    conn = db.conectar(dsn)
    for liga in LIGAS:
        cargar_historico(conn, liga, mundo.hist[liga], mundo.cuotas_prepartido(liga))
    conn.commit()
    conn.close()
    prov = cadenas(mundo)
    odds = next(e.proveedor for e in prov[next(iter(prov))].eslabones if e.proveedor.nombre == "odds_api")
    _instalar_mercado(odds, mundo)
    pipe = Pipeline(cfg, prov, dsn=dsn, reloj=lambda: mundo.ahora)
    eid = pipe.ejecutar("actualizar_todo")
    conn = db.conectar(dsn)
    yield mundo, cfg, conn, eid, odds
    conn.close()
    admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
    admin.close()


def test_se_crean_la_competicion_los_equipos_y_los_partidos(corrida):
    mundo, cfg, conn, eid, odds = corrida
    liga = conn.execute("SELECT * FROM ligas WHERE solo_mercado").fetchall()
    assert [l["codigo"] for l in liga] == [f"MK:{UCL}"] and liga[0]["nombre"] == "UEFA Champions League"
    n = conn.execute("SELECT count(*) AS n FROM partidos p JOIN ligas l ON l.id = p.liga_id WHERE l.solo_mercado").fetchone()["n"]
    assert n == 2
    # Cuotas pedidas SOLO de la competición con partidos (2 créditos), no de Nations League ni de la excluida
    assert [x for x in odds.llamadas_mercado if x[0] == "cuotas"] == [("cuotas", UCL)]
    assert not any("winner" in x[1] or x[1] == "soccer_epl" for x in odds.llamadas_mercado)
    et = {r["etapa"]: r for r in conn.execute("SELECT etapa, estado, resumen FROM ejecucion_etapas WHERE ejecucion_id = %s", (eid,))}
    assert et["cuotas"]["estado"] == "ok" and et["cuotas"]["resumen"]["mercado"]["competiciones"] == 1
    assert et["cuotas"]["resumen"]["mercado"]["creditos"] == 2


def test_la_prediccion_es_el_mercado_sin_margen_y_no_hay_picks(corrida):
    mundo, cfg, conn, *_ = corrida
    filas = conn.execute("""SELECT ps.seleccion, ps.p_modelo, ps.p_mercado, ps.p_adj, ps.alpha, pr.crs_alerta
        FROM predicciones pr JOIN partidos p ON p.id = pr.partido_id JOIN ligas l ON l.id = p.liga_id
        JOIN equipos e ON e.id = p.local_id JOIN predicciones_seleccion ps ON ps.prediccion_id = pr.id
        WHERE l.solo_mercado AND e.nombre = 'Barcelona FC'""").fetchall()
    d = {f["seleccion"]: f for f in filas}
    assert filas[0]["crs_alerta"] == "INSUFICIENTE" and all(f["alpha"] == 0 for f in filas)
    uno = [d[s]["p_adj"] for s in ("1X2:1", "1X2:X", "1X2:2")]
    assert math.fsum(uno) == pytest.approx(1.0, abs=1e-9)
    assert d["1X2:1"]["p_adj"] == pytest.approx(0.55, abs=0.02)            # ≈ lo que tenía el mercado, ya sin margen
    assert d["BTTS:si"]["p_adj"] is None and d["BTTS:si"]["p_modelo"] > 0   # derivado de la matriz implícita
    assert conn.execute("""SELECT count(*) AS n FROM picks k JOIN partidos p ON p.id = k.partido_id
                           JOIN ligas l ON l.id = p.liga_id WHERE l.solo_mercado""").fetchone()["n"] == 0


def test_solo_mercado_con_equipo_con_historial_no_genera_picks(corrida):
    """Dos equipos con modelo y una cuota con valor: en su liga hay pick; el mismo cruce en una competición «solo mercado», no."""
    mundo, cfg, conn, *_ = corrida
    vid, modelo, hp = cargar_modelo(conn)
    con_valor = conn.execute("""SELECT p.*, l.codigo FROM picks k JOIN partidos p ON p.id = k.partido_id JOIN ligas l ON l.id = p.liga_id
                                ORDER BY k.id LIMIT 1""").fetchone()
    propia, mercado = con_valor["codigo"], f"MK:{UCL}"
    inicio = con_valor["inicio"] + timedelta(days=1)                       # otro día: su tope diario está libre
    picks, predicciones = {}, {}
    for codigo in (propia, mercado):
        pid = conn.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                              SELECT id, %s, %s, %s, %s FROM ligas WHERE codigo = %s RETURNING id""",
                           (con_valor["temporada"], inicio, con_valor["local_id"], con_valor["visitante_id"], codigo)).fetchone()["id"]
        conn.execute("""INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                        SELECT %s, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote FROM cuotas WHERE partido_id = %s""", (pid, con_valor["id"]))
        r = recalcular(conn, cfg, modelo, vid, hp, [inicio.astimezone(ZoneInfo(cfg["zona_horaria"])).date()], mundo.ahora)
        assert r["omitidos"] == []
        for guardado, tabla in ((picks, "picks"), (predicciones, "predicciones")):
            guardado[codigo] = conn.execute(f"SELECT count(*) AS n FROM {tabla} WHERE partido_id = %s", (pid,)).fetchone()["n"]
        conn.rollback()
    assert predicciones == {propia: 1, mercado: 1}
    assert picks[propia] >= 1 and picks[mercado] == 0


def test_el_panel_las_muestra_como_solo_mercado(corrida):
    mundo, cfg, conn, *_ = corrida
    dia = mundo.jornada.tz_convert("America/Mexico_City").date()
    pan = sugerencias.panel(conn, cfg, dia, mundo.ahora)
    mk = [p for p in pan["partidos"] if p["solo_mercado"]]
    assert len(mk) == 2 and all(p["prediccion"] and p["fuente"] == "solo mercado" for p in mk)
    assert pan["resumen"]["nombres_liga"][f"MK:{UCL}"] == "UEFA Champions League"
    for p in mk:
        g = p["gana"]
        assert g["p"] + g["empate"] + g["p_rival"] == pytest.approx(1.0, abs=1e-9)
        assert p["primer_gol"]["p"] > 0 and any("sin dato de historial" in r for r in p["razones"])
        assert "rompe" not in p                                           # sin modelo no se acusa al favorito
    jugadas = [x for x in pan["mejores"] if f"MK:{UCL}" == x["liga"]]
    for x in jugadas:
        assert x["p_modelo"] is None and any("Solo mercado" in r for r in x["porque"])
    assert "Barcelona" in sugerencias.texto_panel(pan) or not jugadas


def test_el_tope_de_creditos_se_respeta(corrida):
    mundo, cfg, conn, _, odds = corrida
    cfg2 = {**cfg, "competiciones_mercado": {**cfg["competiciones_mercado"], "max_creditos_por_actualizacion": 0}}
    pipe = Pipeline(cfg2, cadenas(mundo), dsn=None, reloj=lambda: mundo.ahora)
    odds2 = next(e.proveedor for e in pipe.cadenas[next(iter(pipe.cadenas))].eslabones if e.proveedor.nombre == "odds_api")
    _instalar_mercado(odds2, mundo)

    class St:                                    # estado mínimo que usa _competiciones_mercado
        ahora = mundo.ahora
        def hoy(self): return mundo.ahora.date()
    St.conn = conn
    res = pipe._competiciones_mercado(St())
    assert res["competiciones"] == 0 and res["creditos"] == 0 and any("Tope" in a for a in res["avisos"])
    assert [x for x in odds2.llamadas_mercado if x[0] == "cuotas"] == []


def test_los_precios_en_vivo_se_consultan_pero_no_se_guardan(corrida):
    """La competición ya empezó: mismos créditos, ninguna cuota nueva. Si el proveedor retrasa el partido, su precio vuelve a ser previa."""
    mundo, cfg, conn, _, _ = corrida
    pipe = Pipeline(cfg, cadenas(mundo), dsn=None, reloj=lambda: mundo.ahora)
    odds = next(e.proveedor for e in pipe.cadenas[next(iter(pipe.cadenas))].eslabones if e.proveedor.nombre == "odds_api")
    inicio = mundo.jornada.to_pydatetime() + timedelta(hours=2)
    en_juego, retrasado = inicio + timedelta(minutes=20), timedelta(minutes=45)
    _instalar_mercado(odds, mundo)
    originales = odds.cuotas_deporte
    odds.cuotas_deporte = lambda clave, hasta: [
        replace(q, capturada_en=en_juego, inicio=q.inicio + (retrasado if q.local == "Real Madrid" else timedelta())) for q in originales(clave, hasta)]
    st = Estado(conn, cfg, en_juego, None, {})
    res = pipe._competiciones_mercado(st)
    guardadas = conn.execute("""SELECT e.nombre, count(*) AS n FROM cuotas q JOIN partidos p ON p.id = q.partido_id JOIN equipos e ON e.id = p.local_id
                                WHERE q.capturada_en = %s GROUP BY 1""", (en_juego,)).fetchall()
    conn.rollback()
    assert (res["creditos"], res["partidos"], res["cuotas"], res["en_vivo"]) == (2, 2, 5, 5)
    assert [(g["nombre"], g["n"]) for g in guardadas] == [("Real Madrid", 5)]


@pytest.mark.parametrize("ahora", ["2026-11-18T15:00:00-06:00", "2026-11-18T23:30:00-06:00"])
def test_ventana_de_cuotas_llega_al_fin_del_dia_local(corrida, monkeypatch, ahora):
    """La app muestra hoy y tres días más en su hora: el último entra completo, también los partidos de la noche."""
    conn, cfg, pedidos = corrida[2], cargar(), {}

    def manejar(p):
        pedidos[p.url.path] = p.url.params.get("commenceTimeTo")
        ev = {"id": "1", "home_team": "Uno", "away_team": "Dos", "commence_time": "2026-11-22T03:00:00Z", "bookmakers": []}
        return httpx.Response(200, json=[{"key": UCL, "title": "Champions", "active": True}] if p.url.path.endswith("/sports") else [ev])
    odds = OddsApi("LLAVE", regiones=["eu"], mercados=["h2h", "totals"], transport=httpx.MockTransport(manejar))
    pipe = Pipeline(cfg, {Capacidad.CUOTAS: Cadena(Capacidad.CUOTAS, [Eslabon(odds)], interruptor=Interruptor())}, dsn=None)
    monkeypatch.setattr(pipe, "_resultados_selecciones", lambda *a: {})
    monkeypatch.setattr(repo, "partidos_de_dias", lambda conn, dias: [{"liga": "EPL"}])
    try:
        pipe._etapa_cuotas(Estado(conn, cfg, datetime.fromisoformat(ahora), None, repo.ligas(conn)))
    finally:
        conn.rollback()
    fin = "2026-11-22T06:00:00Z"                                             # la medianoche del día 21 en la Ciudad de México
    assert pedidos == {"/v4/sports": None, "/v4/sports/soccer_epl/odds": fin, f"/v4/sports/{UCL}/events": fin, f"/v4/sports/{UCL}/odds": fin}


def test_la_ventana_del_mercado_sin_hora_sigue_siendo_el_dia_utc():
    """El calendario de la liga se pide por día, con una semana de sobra."""
    pedidos = []
    odds = OddsApi("LLAVE", regiones=["eu"], mercados=["h2h"], transport=httpx.MockTransport(lambda p: pedidos.append(p.url.params) or httpx.Response(200, json=[])))
    odds.obtener(Solicitud(Capacidad.FIXTURES, "EPL", hasta=date(2026, 11, 21)))
    assert pedidos[0]["commenceTimeTo"] == "2026-11-22T00:00:00Z"


def test_prediccion_congelada_se_marca(corrida):
    """Si el mercado de ahora no da una predicción usable, la anterior se sigue viendo, pero dice de cuándo es y no se recomienda nada con ella."""
    mundo, cfg, conn, *_ = corrida
    vid, modelo, hp = cargar_modelo(conn)
    dia, luego = mundo.jornada.tz_convert("America/Mexico_City").date(), mundo.ahora + timedelta(hours=3)
    pid = conn.execute("""SELECT p.id FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos e ON e.id = p.local_id
                          WHERE l.solo_mercado AND e.nombre = 'Barcelona FC'""").fetchone()["id"]

    def ver():
        r = recalcular(conn, cfg, modelo, vid, hp, [dia], luego)
        eid = repo.nueva_ejecucion(conn, "recalcular", ["recalculo_modulos"], {})
        repo.etapa(conn, eid, "recalculo_modulos", "ok", resumen=r)
        repo.cerrar_ejecucion(conn, eid)
        pan = sugerencias.panel(conn, cfg, dia, luego)
        return r, pan, next(p for p in pan["partidos"] if p["partido_id"] == pid)
    try:
        conn.execute("UPDATE partidos SET estado = 'programado' WHERE id = %s", (pid,))
        r, pan, tarjeta = ver()
        assert r["omitidos"] == [] and not tarjeta["prediccion_vieja"] and tarjeta["prediccion_texto"] is None and tarjeta["jugadas"]
        repo.insertar_cuotas(conn, pid, repo.casa_id(conn, "pinnacle"),
                             [("1X2:1", 1.02), ("1X2:X", 30.0), ("1X2:2", 60.0), ("OU:2.5:over", 40.0), ("OU:2.5:under", 1.01)], "actual", "odds_api", luego)
        luego += timedelta(hours=14)
        conn.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (luego + timedelta(hours=2), pid))
        dia = (luego + timedelta(hours=2)).astimezone(ZoneInfo(cfg["zona_horaria"])).date()
        r, pan, tarjeta = ver()
        assert [o["partido_id"] for o in r["omitidos"]] == [pid] and not r["omitidos"][0]["motivo"].startswith("error")
        assert tarjeta["prediccion"] and tarjeta["prediccion_vieja"] and tarjeta["prediccion_texto"] == "predicción de hace 14 h"
        assert tarjeta["jugadas"] == [] and pid not in {x["partido_id"] for x in pan["mejores"] + pan["valor"]}
        assert pid not in {c["partido_id"] for c in candidatos_de_panel(pan | {"rompe": []}, dia, luego, cfg, perfil=perfil_activo())}
        # Un recálculo que se omite no la cambia, ni marca las demás
        eid = repo.nueva_ejecucion(conn, "solo_cuotas", ["recalculo_modulos"], {})
        repo.etapa(conn, eid, "recalculo_modulos", "omitida", resumen={"omitida": "x"})
        assert [p["partido_id"] for p in sugerencias.panel(conn, cfg, dia, luego)["partidos"] if p.get("prediccion_vieja")] == [pid]
    finally:
        conn.rollback()
