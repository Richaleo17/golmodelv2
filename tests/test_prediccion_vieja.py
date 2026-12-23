"""Un partido con el que no pudo el último recálculo conserva su predicción anterior: se ve con su edad, y nadie arma ni recomienda una jugada con ella.

La regla es una (`repo.con_prediccion_vieja`); aquí se comprueba en cada uno de los que leen la última predicción de un partido por jugar."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from golmodel import repositorio as repo
from golmodel.config import cargar_v3
from golmodel.integracion import benchmark, candidatas, mercados_extendidos, sonadoras
from golmodel.modelos.mercados import probabilidad
from golmodel.servicios import boleto, parlays_usuario, prediccion, sgp, sugerencias, vistas
from golmodel.servicios.modelo import cargar_modelo
from tests.test_mercado import corrida  # noqa: F401

MIN = timedelta(minutes=1)
# Pinnacle ya no cree en el local (antes 55 %) y su Más/Menos 2.5 no cuadra con su 1X2: de estos precios no sale una matriz
NO_CUADRA = [("1X2:1", 2.05), ("1X2:X", 2.05), ("1X2:2", 60.0), ("OU:2.5:over", 1.35), ("OU:2.5:under", 3.2)]


@pytest.fixture
def dia_de_copa(corrida):  # noqa: F811
    """El mundo ya calculado, con lo que hace falta para recalcularlo. Nada de lo que hace una prueba queda para la siguiente."""
    mundo, cfg, conn, *_ = corrida
    vid, modelo, hp = cargar_modelo(conn)
    dia: date = mundo.jornada.tz_convert(ZoneInfo(cfg["zona_horaria"])).date()

    def recalcula(cuando: datetime) -> dict:
        r = prediccion.recalcular(conn, cfg, modelo, vid, hp, [dia], cuando)
        eid = repo.nueva_ejecucion(conn, "recalcular", ["recalculo_modulos"], {})
        repo.etapa(conn, eid, "recalculo_modulos", "ok", resumen=r)
        repo.cerrar_ejecucion(conn, eid)
        return r

    def copa(local: str) -> int:
        return conn.execute("""SELECT p.id FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos e ON e.id = p.local_id
                               WHERE l.solo_mercado AND e.nombre = %s""", (local,)).fetchone()["id"]
    t = mundo.ahora + 30 * MIN
    try:
        assert recalcula(t)["omitidos"] == [] and repo.con_prediccion_vieja(conn, t) == set()
        yield SimpleNamespace(conn=conn, cfg=cfg, dia=dia, t=t, recalcula=recalcula, copa=copa)
    finally:
        conn.rollback()


def _cotiza(m, pid: int, cuotas: list[tuple[str, float]], cuando: datetime, casa: str = "pinnacle") -> None:
    repo.insertar_cuotas(m.conn, pid, repo.casa_id(m.conn, casa), cuotas, "actual", "odds_api", cuando)


def _no_puede_con(monkeypatch, pid: int) -> None:
    real: Callable = prediccion.construir

    def construir(conn, cfg, modelo, vid, hp, p, hist, ahora):
        if p["id"] == pid:
            raise RuntimeError("x")
        return real(conn, cfg, modelo, vid, hp, p, hist, ahora)
    monkeypatch.setattr(prediccion, "construir", construir)


def _omitidos(r: dict) -> list[int]:
    return [o["partido_id"] for o in r["omitidos"]]


def _candidatas(m, cuando: datetime) -> candidatas.ResultadoCandidatas:
    return candidatas.construir_candidatas(m.conn, m.dia, cuando, m.cfg, cargar_v3())


# ------------------------------------------------------------------ el boleto
def _pierna(pid: int, seleccion: str, cuota: float) -> dict:
    return {"partido_id": pid, "seleccion": seleccion, "cuota": cuota}


def test_el_boleto_no_calcula_nada_con_una_prediccion_vieja(dia_de_copa):
    m = dia_de_copa
    pid, luego = m.copa("Barcelona FC"), m.t + 61 * MIN
    leg = _pierna(pid, "1X2:1", 2.05)
    antes = boleto.analizar(m.conn, m.cfg, cargar_v3(), m.t, [leg], cuota_total=2.05)
    assert antes["piernas"][0]["estado"] == "ok" and antes["completo"]["ev_media"] is not None
    _cotiza(m, pid, NO_CUADRA, m.t + 60 * MIN)
    assert _omitidos(m.recalcula(luego)) == [pid]

    r = boleto.analizar(m.conn, m.cfg, cargar_v3(), luego, [leg], cuota_total=2.05)
    fila = r["piernas"][0]
    assert (fila["estado"], fila["cuota"], fila["p_mostrar"]) == ("prediccion_vieja", 2.05, None) and "hace 61 min" in fila["motivo"]
    assert r["conjunta"] is r["independiente"] is r["completo"] is None                   # ni EV ni sugerencias
    assert any("NO entran al cálculo" in a and "anterior" in a for a in r["avisos"])

    # Lo demás del boleto se calcula igual que sin ella, con sus propias cuotas
    otra = _pierna(m.copa("Real Madrid"), "1X2:1", 2.0)
    juntas = boleto.analizar(m.conn, m.cfg, cargar_v3(), luego, [leg, otra], cuota_total=4.1)
    assert [f["estado"] for f in juntas["piernas"]] == ["prediccion_vieja", "ok"]
    assert (juntas["completo"]["n_partidos"], juntas["completo"]["cuota_total"], juntas["completo"]["cuota_parcial"]) == (1, 2.0, True)
    assert {s["partido"] for s in juntas["independiente"]["sugerencias"]} <= {juntas["piernas"][1]["partido"]}


# ------------------------------------------------------------------ el detalle del partido
def test_el_detalle_dice_de_cuando_es_y_no_recomienda(dia_de_copa):
    m = dia_de_copa
    pid, luego = m.copa("Barcelona FC"), m.t + 20 * MIN
    cuota_alta = [("1X2:2", 60.0), ("OU:2.5:over", 40.0)]
    ver = lambda cuando: {p["partido_id"]: p for p in vistas.dia(m.conn, m.cfg, m.dia, cuando)}  # noqa: E731
    _cotiza(m, pid, cuota_alta, m.t, "bet365")
    antes = ver(m.t)
    assert antes[pid]["mejor"] and (antes[pid]["prediccion_vieja"], antes[pid]["prediccion_texto"]) == (False, None)
    _cotiza(m, pid, NO_CUADRA, luego)
    _cotiza(m, pid, cuota_alta, luego, "bet365")
    assert _omitidos(m.recalcula(luego)) == [pid]
    despues = ver(luego)
    p = despues[pid]
    assert p["prediccion"]["id"] == antes[pid]["prediccion"]["id"] and (p["prediccion_vieja"], p["prediccion_texto"]) == (True, "predicción de hace 20 min")
    con_cuota = [f for f in p["mercados"] if f.get("cuota_casa")]
    assert p["mejor"] is None and con_cuota and not any({"ev", "clasificacion"} & f.keys() for f in con_cuota)
    assert [k for k, x in despues.items() if x["prediccion_vieja"]] == [pid]
    texto = vistas.resumen_texto(m.conn, m.cfg, m.dia, luego)
    assert texto.count("predicción de hace 20 min") == 1


# ------------------------------------------------------------------ tickets, soñadoras y combinadas
def test_el_ticket_v3_deja_fuera_lo_que_omitio_su_mismo_recalculo(dia_de_copa, monkeypatch):
    """El ticket se arma dentro del recálculo, antes de que quede guardado a quién omitió."""
    m = dia_de_copa
    t2 = m.t + 20 * MIN
    ps = m.conn.execute("""SELECT DISTINCT ON (p.id) p.id, pr.matriz FROM partidos p JOIN ligas l ON l.id = p.liga_id
                           JOIN predicciones pr ON pr.partido_id = p.id WHERE NOT l.solo_mercado AND p.inicio > %s ORDER BY p.id, pr.creada_en DESC""", (t2,)).fetchall()
    q = {x["id"]: probabilidad(np.array(x["matriz"]).reshape(11, 11), "OU:1.5:over") for x in ps}
    for pid, p in q.items():                                                 # todas pagan más de lo que valen: hay ticket
        for casa, f in (("bet365", 1.45), ("pinnacle", 0.97), ("williamhill", 0.96), ("marathonbet", 0.97)):
            _cotiza(m, pid, [("OU:1.5:over", round(f / p, 3)), ("OU:1.5:under", round(max(1.01, 0.97 / (1 - p)), 3))], t2, casa)
    leer = benchmark.construir_candidatas                                    # el mundo de prueba no trae calendario: se da a todas un riesgo de contexto bajo

    def con_riesgo_bajo(*a, **k):
        r = leer(*a, **k)
        return replace(r, candidatas=tuple(replace(c, crs_total=10, crs_aplica=True) for c in r.candidatas))
    monkeypatch.setattr(benchmark, "construir_candidatas", con_riesgo_bajo)

    def ticket() -> set[int]:
        dec = vistas.decision_v3(m.conn, m.dia)
        assert dec["ticket"], dec["motivo"]
        return {p["partido_id"] for p in dec["ticket"]["piernas"]}
    assert m.recalcula(t2 + MIN)["omitidos"] == []
    victima = max(ticket(), key=q.get)
    _no_puede_con(monkeypatch, victima)
    assert _omitidos(m.recalcula(t2 + 2 * MIN)) == [victima] and victima not in ticket()


def test_nadie_mas_arma_jugadas_con_una_prediccion_vieja(dia_de_copa, monkeypatch):
    m = dia_de_copa
    luego = m.t + 20 * MIN
    con_jugada = lambda r: {c.partido_id for c in r.candidatas}              # noqa: E731
    antes = con_jugada(_candidatas(m, m.t))
    victima = min(antes)
    _no_puede_con(monkeypatch, victima)
    assert _omitidos(m.recalcula(luego)) == [victima]

    r = _candidatas(m, luego)
    assert con_jugada(r) == antes - {victima} and [o.partido_id for o in r.omisiones if o.motivo == "prediccion_vieja"] == [victima]
    vistos = []
    monkeypatch.setattr(sonadoras.sn, "generar_sonadoras", lambda cands, *a, **k: vistos.append({c.partido_id for c in cands}) or SimpleNamespace(sonadora=None, diagnostico={}))
    sonadoras.generar_sonadoras_dia(m.conn, m.dia, luego, m.cfg, cargar_v3())
    assert vistos and all(v == antes - {victima} for v in vistos)

    analiticas = {c.partido_id for c in mercados_extendidos.candidatas_dia(m.conn, m.dia, m.cfg, luego)[0]}
    assert analiticas and victima not in analiticas and antes - {victima} <= analiticas
    assert "predicción es la anterior" in mercados_extendidos.mercados_partido(m.conn, victima, m.cfg, luego)["avisos"][0]
    with pytest.raises(sgp.ErrorSGP, match="predicción es la anterior"):
        sgp.probabilidad(m.conn, m.cfg, victima, ["1X2:1", "OU:1.5:over"], luego)
    assert sgp.probabilidad(m.conn, m.cfg, max(antes), ["1X2:1", "OU:1.5:over"], luego)["p_conjunta"] > 0

    pan = sugerencias.panel(m.conn, m.cfg, m.dia, luego)
    assert [p["partido_id"] for p in pan["partidos"] if p.get("prediccion_vieja")] == [victima]
    assert victima not in {x["partido_id"] for x in pan["mejores"] + pan["valor"]}
    assert all("predicción de hace 20 min" in r["razones"] for r in pan["rompe"] if r["partido_id"] == victima)
    armado = parlays_usuario.armar(m.conn, m.cfg, m.dia, luego)
    assert victima not in {p["partido_id"] for s in ("que_meter", "sonadoras", "boletos") for x in armado[s] for p in x["piernas"]}


# ------------------------------------------------------------------ a quién no se marca
def test_un_partido_empezado_no_se_marca(dia_de_copa):
    """Su predicción ya no iba a cambiar: es la de antes del partido."""
    m = dia_de_copa
    pid, luego = m.copa("Barcelona FC"), m.t + 20 * MIN
    _cotiza(m, pid, NO_CUADRA, luego)
    assert _omitidos(m.recalcula(luego)) == [pid] and repo.con_prediccion_vieja(m.conn, luego) == {pid}
    m.conn.execute("UPDATE partidos SET estado = 'en_juego' WHERE id = %s", (pid,))
    tarjeta = next(p for p in sugerencias.panel(m.conn, m.cfg, m.dia, luego)["partidos"] if p["partido_id"] == pid)
    assert tarjeta["prediccion"] and (tarjeta["prediccion_vieja"], tarjeta["prediccion_texto"]) == (False, None)
    assert not any(p["prediccion_vieja"] for p in vistas.dia(m.conn, m.cfg, m.dia, luego))


def test_la_marca_se_quita_a_la_hora_en_que_empieza(dia_de_copa):
    """La fuente tarda en cambiar el estado: manda la hora."""
    m = dia_de_copa
    pid, luego = m.copa("Barcelona FC"), m.t + 20 * MIN
    _cotiza(m, pid, NO_CUADRA, luego)
    assert _omitidos(m.recalcula(luego)) == [pid]
    inicio = m.conn.execute("SELECT inicio FROM partidos WHERE id = %s AND estado = 'programado'", (pid,)).fetchone()["inicio"]
    for cuando, marcado in ((inicio - MIN, True), (inicio, False)):
        assert repo.con_prediccion_vieja(m.conn, cuando) == ({pid} if marcado else set())
        assert [p["partido_id"] for p in sugerencias.panel(m.conn, m.cfg, m.dia, cuando)["partidos"] if p["prediccion_vieja"]] == [pid] * marcado
        assert [p["partido_id"] for p in vistas.dia(m.conn, m.cfg, m.dia, cuando) if p["prediccion_vieja"]] == [pid] * marcado


def test_una_copa_que_nunca_tuvo_prediccion_no_se_anota(dia_de_copa):
    """No hay ninguna anterior que se pueda tomar por la de ahora: se ve «sin predicción», como siempre."""
    m = dia_de_copa
    luego = m.t + 20 * MIN
    nuevo = m.conn.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                              SELECT liga_id, temporada, inicio, visitante_id, local_id FROM partidos WHERE id = %s RETURNING id""", (m.copa("Barcelona FC"),)).fetchone()["id"]
    _cotiza(m, nuevo, NO_CUADRA, luego)
    assert m.recalcula(luego)["omitidos"] == [] and repo.con_prediccion_vieja(m.conn, luego) == set()
    tarjeta = next(p for p in sugerencias.panel(m.conn, m.cfg, m.dia, luego)["partidos"] if p["partido_id"] == nuevo)
    assert tarjeta["prediccion"] is False


def test_la_marca_se_quita_con_la_siguiente_prediccion_buena(dia_de_copa):
    m = dia_de_copa
    pid, luego = m.copa("Barcelona FC"), m.t + 20 * MIN
    _cotiza(m, pid, NO_CUADRA, luego)
    assert _omitidos(m.recalcula(luego)) == [pid]
    luego += 5 * MIN
    _cotiza(m, pid, [("1X2:1", 1.8), ("1X2:X", 3.9), ("1X2:2", 4.4), ("OU:2.5:over", 1.6), ("OU:2.5:under", 2.4)], luego)
    assert m.recalcula(luego)["omitidos"] == [] and repo.con_prediccion_vieja(m.conn, luego) == set()
    assert boleto.analizar(m.conn, m.cfg, cargar_v3(), luego, [_pierna(pid, "1X2:1", 1.8)])["piernas"][0]["estado"] == "ok"
