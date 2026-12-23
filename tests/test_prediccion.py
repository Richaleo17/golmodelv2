"""Un partido que ya empezó no es previa (R31): ni cuota vigente, ni predicción, ni pick. Decide la hora que hoy tiene el partido, no su
`estado`. Y nada se decide con información posterior a su hora; si la base rechaza una fila, lo demás se guarda. Con PostgreSQL real y el
mundo simulado de `test_integracion`."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.integracion.mercados_extendidos import candidatas_dia
from golmodel.servicios import modelo as svc_modelo, prediccion, vistas
from tests.impuestos import paga
from tests.test_integracion import AHORA, JORNADA, Mundo, cadenas, cargado, cfg, correr, dsn, mundo  # noqa: F401  (fixtures de la BD real)

INICIO = JORNADA.to_pydatetime()
MIN = timedelta(minutes=1)


@pytest.fixture
def bd(dsn, cfg, mundo, cargado):  # noqa: F811
    conn = db.conectar(dsn)
    if not conn.execute("SELECT 1 FROM predicciones LIMIT 1").fetchone():
        mundo.sobrepago = False                                   # la casa no paga de más: el día queda con predicciones y sin picks
        correr(dsn, cfg, mundo, "actualizar_todo", AHORA)[0].close()
    yield conn
    conn.rollback()
    conn.close()


def _jornada(conn) -> list[int]:
    return [r["id"] for r in conn.execute("SELECT id FROM partidos WHERE estado = 'programado' ORDER BY id")]


# ------------------------------------------------------------------ lectura: qué cuota es la vigente

@pytest.fixture
def leer(bd):
    """(guardar la cuota de Pinnacle capturada a los `m` minutos del inicio, leer la vigente, poner el inicio `m` minutos después)."""
    pid = _jornada(bd)[0]
    casa = repo.casa_id(bd, "pinnacle")

    def vigente():
        df = repo.cuotas_vigentes(bd, pid)
        return dict(zip(df[df["casa"] == "pinnacle"]["seleccion"], df[df["casa"] == "pinnacle"]["cuota"])).get("1X2:1") if not df.empty else None
    return (lambda m, c: repo.insertar_cuotas(bd, pid, casa, [("1X2:1", c)], "actual", "odds_api", INICIO + m * MIN), vigente,
            lambda m: bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (INICIO + m * MIN, pid)))


def test_la_cuota_vigente_es_la_ultima_de_antes_del_inicio(leer):
    guardar, vigente, _ = leer
    guardar(-10, 2.5)
    guardar(0, 1.9)                                               # a la hora exacta ya no es previa
    guardar(40, 1.2)
    assert vigente() == 2.5


def test_la_hora_que_cuenta_es_la_que_hoy_tiene_el_partido(leer):
    guardar, vigente, mover = leer
    guardar(-10, 2.5)
    guardar(40, 2.2)
    mover(90)                                                     # se retrasó: lo capturado antes de su nueva hora sí es previa
    assert vigente() == 2.2
    mover(20)                                                     # se retrasó menos
    assert vigente() == 2.5
    mover(-7 * 24 * 60)                                           # se jugó antes de todo lo guardado
    assert vigente() is None


@pytest.mark.parametrize("minutos, vale", [(1, True), (0, False), (-1, False), (-60, False)])
def test_con_el_partido_empezado_ninguna_cuota_esta_vigente(minutos, vale):
    ahora = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
    assert prediccion.vigente(ahora - 5 * MIN, ahora + minutos * MIN, ahora, cargar()) is vale


@pytest.mark.parametrize("estado, minutos, empezo", [("programado", 1, False), ("programado", 0, True), ("programado", -1, True), ("pospuesto", 1, False),
                                                     ("en_juego", 30, True), ("finalizado", 30, True)])
def test_que_es_un_partido_empezado(estado, minutos, empezo):
    """El estado puede adelantar el inicio (se jugó antes de la hora guardada), pero nunca atrasarlo."""
    assert repo.ya_empezo(INICIO + minutos * MIN, INICIO, estado) is empezo


# ------------------------------------------------------------------ la corrida

class _Lento(Mundo):
    """La consulta de cuotas llega un minuto antes del inicio, con valor de sobra, y los partidos empiezan antes del recálculo."""

    def __init__(self):
        super().__init__()
        self.ahora = INICIO - MIN

    def cuotas(self, s, tipo="actual", ahora=None):
        out = super().cuotas(s, tipo, ahora)
        self.ahora = INICIO + 4 * MIN
        return out


def test_no_hay_prediccion_ni_pick_tras_el_inicio(bd, dsn, cfg):  # noqa: F811
    ids = _jornada(bd)
    retrasado = ids[0]
    assert len(ids) == 10 and bd.execute("SELECT count(*) AS n FROM picks").fetchone()["n"] == 0
    bd.execute("UPDATE partidos SET inicio = inicio + interval '1 hour' WHERE id = %s", (retrasado,))
    ultima = bd.execute("SELECT max(id) AS id FROM predicciones").fetchone()["id"]
    bd.commit()

    lento = _Lento()
    Pipeline(cfg, cadenas(lento, cfg), dsn=dsn, reloj=lambda: lento.ahora).ejecutar("solo_cuotas")
    assert not bd.execute("SELECT 1 FROM ejecucion_etapas WHERE estado = 'error'").fetchall()
    nuevas = bd.execute("SELECT partido_id, info_hasta FROM predicciones WHERE id > %s", (ultima,)).fetchall()
    assert [(n["partido_id"], n["info_hasta"]) for n in nuevas] == [(retrasado, INICIO + 4 * MIN)]      # el que se retrasó conserva su previa
    assert {k["partido_id"] for k in bd.execute("SELECT partido_id FROM picks")} <= {retrasado}
    assert bd.execute("SELECT count(*) AS n FROM cuotas WHERE capturada_en = %s", (INICIO - MIN,)).fetchone()["n"] == 100   # sí eran previas

    dia = {p["partido_id"]: p for p in vistas.dia(bd, cfg, INICIO.date(), lento.ahora)}
    for pid in ids:                                               # el detalle tampoco ofrece valor en un partido empezado
        assert (dia[pid]["mejor"] is not None) is (pid == retrasado)
        assert {m["cuota_vigente"] for m in dia[pid]["mercados"] if "cuota_vigente" in m} == {pid == retrasado}


# ------------------------------------------------------------------ la hora de lo que se guarda

def _recalcular(conn, cfg, ahora) -> dict:  # noqa: F811
    vid, modelo, hp = svc_modelo.cargar_modelo(conn)
    return prediccion.recalcular(conn, cfg, modelo, vid, hp, [ahora.date()], ahora)


def test_v3_ve_las_cuotas_de_su_corrida(bd, dsn, cfg):  # noqa: F811
    """La consulta tarda 15 s y el recálculo empieza 5 s después. Las cuotas de la corrida anterior ya vencieron: o usa las nuevas, o nada."""
    arranque, m = INICIO - 45 * MIN, Mundo()
    recibidas, m.ahora, m.sobrepago = arranque + timedelta(seconds=15), arranque, False
    antes = bd.execute("SELECT max(id) AS id FROM predicciones").fetchone()["id"]
    originales = m.cuotas

    def cuotas(s):
        m.ahora = arranque + timedelta(seconds=20)
        return originales(s, ahora=recibidas)
    m.cuotas = cuotas
    bd.commit()
    eid = Pipeline(cfg, cadenas(m, cfg), dsn=dsn, reloj=lambda: m.ahora).ejecutar("solo_cuotas")
    try:
        resumen = bd.execute("SELECT resumen FROM ejecucion_etapas WHERE ejecucion_id = %s AND etapa = 'recalculo_modulos'", (eid,)).fetchone()["resumen"]
        assert resumen["tickets_v3"][0]["n_candidatas"] > 0
        nuevas = bd.execute("""SELECT pr.id, pr.info_hasta, max(q.capturada_en) AS capturada FROM predicciones pr
                               LEFT JOIN cuotas q ON q.lote = pr.lote_cuotas AND q.partido_id = pr.partido_id WHERE pr.id > %s GROUP BY pr.id""",
                            (antes,)).fetchall()
        assert len(nuevas) == 10 and {(n["capturada"], n["info_hasta"]) for n in nuevas} == {(recibidas, arranque + timedelta(seconds=20))}
    finally:
        bd.rollback()


def _cuotas(*filas) -> pd.DataFrame:
    """Filas (casa, selecciones, minuto de la captura): cada una es un lote, que se llama como su casa y su minuto."""
    return pd.DataFrame([{"casa": casa, "seleccion": s, "cuota": 2.9 if g == "1X2" else 1.95, "capturada_en": INICIO + m * MIN, "lote": f"{casa}{m}"}
                         for casa, g, m in filas for s in (("1X2:1", "1X2:X", "1X2:2") if g == "1X2" else ("OU:2.5:over", "OU:2.5:under"))])


@pytest.mark.parametrize("filas, lote", [
    ([("pinnacle", "1X2", -30), ("pinnacle", "OU", -20), ("bet365", "1X2", -5), ("manual", "1X2", -1)], "pinnacle-20"),
    ([("pinnacle", "1X2", -30), ("a", "OU", -9), ("b", "OU", -8), ("c", "OU", -7), ("manual", "OU", -1)], "c-7"),
    ([("bet365", "1X2", -5), ("manual", "1X2", -1)], None), ([], None)], ids=["pinnacle", "mixta", "sin_mercado", "sin_cuotas"])
def test_la_prediccion_dice_la_captura_mas_reciente_que_uso(filas, lote):
    """La de la casa de referencia; donde no cotiza, la de las casas del consenso. La cuota de la persona no da `p_mercado`."""
    cuotas = _cuotas(*filas) if filas else pd.DataFrame()
    p_mk, sust, q_push = prediccion.probs_mercado(cuotas, cargar())
    assert bool(p_mk) is (lote is not None)
    assert prediccion._lote_referencia(cuotas, {*p_mk, *q_push}, sust, cargar()) == lote


def _favoritos(bd, n: int) -> list[dict]:
    """Los `n` partidos sin pick donde el local tiene más probabilidad: con la de otros ningún precio da valor (piden 0.30)."""
    filas = bd.execute("""SELECT * FROM (SELECT DISTINCT ON (pr.partido_id) pr.partido_id AS id, s.p_adj AS p FROM predicciones pr
                              JOIN predicciones_seleccion s ON s.prediccion_id = pr.id AND s.seleccion = '1X2:1' ORDER BY pr.partido_id, pr.id DESC) u
                          WHERE NOT EXISTS (SELECT 1 FROM picks k WHERE k.partido_id = u.id) ORDER BY p DESC LIMIT %s""", (n,)).fetchall()
    assert len(filas) == n and all(f["p"] > 0.35 for f in filas)
    return filas


def _capturar(bd, f: dict, paga_de_mas: float, cuando: datetime) -> float:
    """La persona guarda para el local un precio que paga de más, después de impuestos."""
    cuota = round(paga(paga_de_mas / f["p"]), 3)
    repo.insertar_cuotas(bd, f["id"], repo.casa_id(bd, "manual"), [("1X2:1", cuota)], "actual", "manual", cuando)
    return cuota


def test_una_cuota_que_llega_durante_el_recalculo_es_del_siguiente(bd, cfg):  # noqa: F811
    """La persona captura mientras corre: esa corrida decide con lo que había a su hora."""
    (f,), ahora = _favoritos(bd, 1), INICIO - 90 * MIN
    antes = _capturar(bd, f, 1.12, ahora - 10 * MIN)
    _capturar(bd, f, 1.25, ahora + MIN)
    r = _recalcular(bd, cfg, ahora)
    assert r["omitidos"] == [] and not any("rechaz" in a for a in r["avisos"])
    assert [k["c"] for k in bd.execute("SELECT cuota_sugerida::float8 AS c FROM picks WHERE partido_id = %s", (f["id"],))] == [antes]


def test_un_pick_que_la_base_rechaza_no_detiene_a_los_demas(bd, cfg, monkeypatch):  # noqa: F811
    ahora = INICIO - 80 * MIN
    filas = _favoritos(bd, 2)
    for f in filas:
        _capturar(bd, f, 1.08, ahora)
    malo, bueno = (f["id"] for f in filas)
    ajena = bd.execute("SELECT id FROM cuotas WHERE partido_id = %s ORDER BY id DESC LIMIT 1", (bueno,)).fetchone()["id"]
    originales = prediccion.simples

    def simples(ctx, *a, **k):
        return [{**s, "cuota_id": ajena} if ctx.partido["id"] == malo else s for s in originales(ctx, *a, **k)]
    monkeypatch.setattr(prediccion, "simples", simples)
    previos = bd.execute("SELECT count(*) AS n, max(id) AS id FROM picks").fetchone()
    r = _recalcular(bd, cfg, ahora)
    nuevos = bd.execute("SELECT partido_id FROM picks WHERE id > %s", (previos["id"] or 0,)).fetchall()
    assert [f["partido_id"] for f in nuevos] == [bueno] and r["picks_nuevos"] == 1
    assert [a for a in r["avisos"] if "rechaz" in a] == [f"Partido {malo} · 1X2:1: la base rechazó el pick; no se guardó."]
    assert r["predicciones"] == 10 and r["omitidos"] == []


def test_un_partido_que_se_adelanta_durante_el_recalculo_se_omite_solo(bd, cfg, monkeypatch):  # noqa: F811
    """Otra corrida le guarda una hora ya pasada después de que esta leyó sus partidos: la base rechaza su predicción y las demás se guardan."""
    ahora, adelantado = INICIO - 70 * MIN, _jornada(bd)[2]
    original = prediccion.construir

    def construir(conn, *a):
        conn.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (ahora - MIN, adelantado))
        return original(conn, *a)
    monkeypatch.setattr(prediccion, "construir", construir)
    r = _recalcular(bd, cfg, ahora)
    assert [o["partido_id"] for o in r["omitidos"]] == [adelantado] and r["predicciones"] == 9


def test_las_jugadas_de_corners_y_props_son_de_partidos_por_empezar(bd, cfg):  # noqa: F811
    """El que ya empezó puede seguir «programado» hasta que una fuente lo diga: tampoco se propone."""
    ids, ahora = _jornada(bd), INICIO - 60 * MIN
    assert {c.partido_id for c in candidatas_dia(bd, ahora.date(), cfg, ahora)[0]} == set(ids)
    bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (ahora, ids[3]))
    cands, partidos, _ = candidatas_dia(bd, ahora.date(), cfg, ahora)
    assert {c.partido_id for c in cands} == {p.partido_id for p in partidos} == set(ids) - {ids[3]}
