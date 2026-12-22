"""Laboratorio por KPI con PostgreSQL real: qué se guarda, qué estado se muestra y qué partidos entran al ajuste."""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone

import pytest

from golmodel.config import cargar
from golmodel.servicios import calibracion_kpi as ck
from tests.test_calibracion_kpi import _datos
from tests.test_ligas_excluidas import _partido, bd  # noqa: F401

CFG = cargar()
ACTIVO = copy.deepcopy(CFG)
ACTIVO["calibracion_kpi"]["modo"] = "activo"


def _registrar(c, liga, datos, dia0=date(2026, 11, 1)):
    pid = _partido(c, liga, datetime(2026, 11, 1, 18, tzinfo=timezone.utc), "finalizado", (1, 0))
    lid, a, b = c.execute("SELECT liga_id, local_id, visitante_id FROM partidos WHERE id = %s", (pid,)).fetchone().values()
    for i, (dia, p, acierto) in enumerate(datos):
        x = c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                         VALUES (%s, '2026', %s, %s, %s, 'finalizado', 1, 0) RETURNING id""",
                      (lid, datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(days=3 * i), a, b)).fetchone()["id"]
        c.execute("""INSERT INTO dashboard_registro (partido_id, kpi, fuente, dia, prediccion_id, pick, p, acierto, grupo)
                     VALUES (%s, 'Ganador', 'decision', %s, 1, 'x', %s, %s, 'g')""", (x, dia, p, acierto))


def _guardadas(c):
    return c.execute("SELECT * FROM calibracion_kpi WHERE kpi = 'Ganador' ORDER BY version").fetchall()


def test_en_sombra_se_calcula_y_se_guarda_pero_no_se_aplica(bd):  # noqa: F811
    _registrar(bd, "EPL", _datos(600))
    lab = ck.correr(bd, CFG)
    assert [x["estado"] for x in lab] == ["sombra"] * len(ck.KPIS)
    f, = _guardadas(bd)
    assert f["n"] == 600 and f["b"] < 0.8 and f["brier_despues"] < f["brier_antes"]        # la medición completa queda guardada
    assert f["estado"] != "activa" and "sombra" in f["lectura"].lower()
    ck.correr(bd, CFG)
    assert len(_guardadas(bd)) == 1                                                       # sin datos nuevos no hay versión nueva

    vig = ck.vigentes(bd, CFG)
    assert set(vig) == set(ck.KPIS) and {v["estado"] for v in vig.values()} == {"sombra"}
    assert {v["estado"] for v in ck.vigentes(bd).values()} == {"sombra"}                   # sin cfg usa la del repositorio
    assert ck.aplicables(bd, CFG) == {}


def test_modo_activo_exige_una_version_que_paso_la_prueba(bd):  # noqa: F811
    _registrar(bd, "EPL", _datos(600))
    ck.correr(bd, CFG)
    assert ck.aplicables(bd, ACTIVO) == {}                                                # lo guardado en sombra no se activa solo
    ck.correr(bd, ACTIVO)
    assert set(ck.aplicables(bd, ACTIVO)) == {"Ganador"} and _guardadas(bd)[-1]["estado"] == "activa"
    assert ck.aplicables(bd, CFG) == {}                                                   # volver a sombra la deja de aplicar al momento


def test_una_fila_activa_guardada_antes_queda_como_historial(bd):  # noqa: F811
    bd.execute("""INSERT INTO calibracion_kpi (kpi, version, n, n_ajuste, n_prueba, a, b, estado, lectura)
                  VALUES ('Ganador', 1, 114, 80, 34, 0.349, 1.022, 'activa', 'Ajuste activo.')""")
    assert ck.vigentes(bd, CFG)["Ganador"]["estado"] == "sombra" and ck.aplicables(bd, CFG) == {}
    ck.correr(bd, CFG)
    filas = _guardadas(bd)
    assert (filas[0]["estado"], filas[0]["a"]) == ("activa", 0.349) and len(filas) == 2 and filas[1]["estado"] != "activa"


def test_el_ajuste_no_usa_partidos_solo_mercado(bd):  # noqa: F811
    _registrar(bd, "EPL", _datos(30))
    _registrar(bd, "LL", _datos(40, semilla=2))
    bd.execute("UPDATE ligas SET solo_mercado = true WHERE codigo = 'LL'")
    assert {x["kpi"]: x["n"] for x in ck.correr(bd, CFG)}["Ganador"] == 30


@pytest.mark.parametrize("cfg, estado", [(CFG, "sombra"), (ACTIVO, "insuficiente")])
def test_sin_partidos_terminados(bd, cfg, estado):  # noqa: F811
    assert {x["estado"] for x in ck.correr(bd, cfg)} == {estado}


# ------------------------------------------------------------------ /diag/calibracion

@pytest.fixture()
def diag_kpi(bd, monkeypatch):  # noqa: F811
    """GET /diag/calibracion contra la base de la prueba."""
    from fastapi.testclient import TestClient
    from psycopg.conninfo import make_conninfo

    from golmodel import diag
    monkeypatch.setenv("DATABASE_URL", make_conninfo(bd.info.dsn, password=bd.info.password))
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
    cli = TestClient(diag.app)

    def pedir():
        r = cli.get("/diag/calibracion", headers={"Authorization": "Bearer " + "x" * 24})
        assert r.status_code == 200, r.text
        return r.json()
    return pedir


def test_diag_muestra_sombra_en_todos_los_kpi(bd, diag_kpi):  # noqa: F811
    _registrar(bd, "EPL", _datos(600))
    ck.correr(bd, CFG)
    bd.commit()
    antes = bd.execute("SELECT * FROM calibracion_kpi ORDER BY kpi, version").fetchall()
    r = diag_kpi()
    assert r["kpi"] == {k: "sombra" for k in ck.KPIS} and r["1X2_local"] == []
    assert bd.execute("SELECT * FROM calibracion_kpi ORDER BY kpi, version").fetchall() == antes


def test_diag_sin_filas_de_calibracion_responde_sin_estado(bd, diag_kpi):  # noqa: F811
    assert diag_kpi()["kpi"] == {k: None for k in ck.KPIS}


def test_diag_lee_los_kpi_en_una_sesion_de_solo_lectura(diag_kpi, monkeypatch):
    real, modos = ck.vigentes, []

    def espia(conn, *a, **k):
        modos.append(conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"])
        return real(conn, *a, **k)
    monkeypatch.setattr(ck, "vigentes", espia)
    diag_kpi()
    assert modos == ["on"]
