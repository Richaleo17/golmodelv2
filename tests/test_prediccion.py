"""Un partido que ya empezó no es previa (R31): ni cuota vigente, ni predicción, ni pick. Decide la hora que hoy tiene el partido, no su
`estado`. Con PostgreSQL real y el mundo simulado de `test_integracion`."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.servicios import prediccion, vistas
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
