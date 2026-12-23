"""Ligas sin base suficiente: con casi ningún partido en los últimos 12 meses, el modelo no las ajusta y la cobertura lo dice."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from golmodel import repositorio as repo
from golmodel.config import cargar
from golmodel.servicios import modelo as svc
from golmodel.servicios import prediccion, vistas
from tests.test_ligas_excluidas import bd  # noqa: F401

CFG = cargar()
AHORA = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
N_EQUIPOS = 8


def _vueltas(liga: str, desde: datetime, vueltas: int, semilla: int) -> list[tuple]:
    """Todos contra todos, `vueltas` veces: una jornada (4 partidos) cada 7 días."""
    rng = np.random.default_rng(semilla)
    eq = [f"{liga}-{k}" for k in range(N_EQUIPOS)]
    filas = []
    for jornada in range(vueltas * (N_EQUIPOS - 1)):
        fijo, *resto = eq
        g = jornada % (N_EQUIPOS - 1)
        orden = [fijo, *resto[g:], *resto[:g]]
        for a, b in zip(orden[:N_EQUIPOS // 2], orden[N_EQUIPOS // 2:][::-1]):
            loc, vis = (a, b) if jornada % 2 else (b, a)
            filas.append((liga, desde + timedelta(days=7 * jornada), loc, vis, int(rng.poisson(1.5)), int(rng.poisson(1.1))))
    return filas


@pytest.fixture()
def con(bd):  # noqa: F811
    """LL sigue jugando. MXF jugó 112 partidos hasta hace 18 meses; desde entonces, una sola jornada. Las dos tienen un partido mañana."""
    filas = _vueltas("LL", AHORA - timedelta(days=7 * 63), 9, 1) + _vueltas("MXF", AHORA - timedelta(days=548 + 7 * 28), 4, 2)
    filas += [("MXF", AHORA - timedelta(days=30), f"MXF-{k}", f"MXF-{k + 4}", 1, 0) for k in range(4)]
    ligas = {r["codigo"]: r["id"] for r in bd.execute("SELECT id, codigo FROM ligas")}
    ids = {}
    for e in sorted({f[2] for f in filas} | {f[3] for f in filas}):
        ids[e] = bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id", (e,)).fetchone()["id"]
    for liga, ini, loc, vis, gl, gv in filas:
        bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                      VALUES (%s, 't', %s, %s, %s, 'finalizado', %s, %s)""", (ligas[liga], ini, ids[loc], ids[vis], gl, gv))
    for liga in ("LL", "MXF"):
        bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, 't', %s, %s, %s, 'programado')",
                   (ligas[liga], AHORA + timedelta(days=1), ids[f"{liga}-0"], ids[f"{liga}-1"]))
    return bd


def _ligas_del_modelo(conn, vid: int) -> set[str]:
    return {r["codigo"] for r in conn.execute(
        "SELECT l.codigo FROM parametros_liga p JOIN ligas l ON l.id = p.liga_id WHERE p.version_id = %s", (vid,))}


def test_la_liga_sin_base_no_entra_al_modelo_ni_se_predice(con):
    assert con.execute("SELECT count(*) AS n FROM partidos p JOIN ligas l ON l.id = p.liga_id "
                       "WHERE l.codigo = 'MXF' AND p.estado = 'finalizado'").fetchone()["n"] > 100
    vid, modelo, hp = svc.reajustar(con, CFG, AHORA, semanal=False)
    assert modelo.ligas == ["LL"] and _ligas_del_modelo(con, vid) == {"LL"}
    assert hp["sin_base"] == {"MXF": 1.0}
    r = prediccion.recalcular(con, CFG, modelo, vid, hp, [(AHORA + timedelta(days=1)).date()], AHORA)
    assert r["predicciones"] == 1 and len(r["omitidos"]) == 1
    assert {f["codigo"] for f in con.execute("SELECT DISTINCT l.codigo FROM predicciones x JOIN partidos p ON p.id = x.partido_id "
                                             "JOIN ligas l ON l.id = p.liga_id")} == {"LL"}


def test_la_cobertura_avisa_de_la_liga_sin_base(con):
    cfg = {**CFG, "ligas_activas": ["LL", "MXF"]}
    svc.reajustar(con, CFG, AHORA, semanal=False)
    cov = {c["codigo"]: c["problema"] for c in vistas.cobertura_ligas(con, cfg, AHORA)}
    assert cov["LL"] is None
    assert cov["MXF"].startswith("Sin base suficiente") and "1.0 partidos por equipo" in cov["MXF"]


def test_la_liga_vuelve_cuando_junta_partidos(con):
    """No hay nada que reactivar a mano: el siguiente ajuste la vuelve a tomar, y el aviso se quita."""
    svc.reajustar(con, CFG, AHORA, semanal=False)
    con.commit()                                          # `creado_en` es la hora de la transacción: la segunda versión debe quedar después
    cfg = copy.deepcopy(CFG)
    cfg["modelo"]["densidad_min"] = 1
    vid, _, hp = svc.reajustar(con, cfg, AHORA, semanal=False)
    assert hp["sin_base"] == {} and _ligas_del_modelo(con, vid) == {"LL", "MXF"}
    assert all(c["problema"] is None for c in vistas.cobertura_ligas(con, {**cfg, "ligas_activas": ["LL", "MXF"]}, AHORA))


def test_si_ninguna_liga_tiene_base_no_se_guarda_una_version_vacia(con):
    cfg = copy.deepcopy(CFG)
    cfg["modelo"]["densidad_min"] = 99
    with pytest.raises(ValueError, match="base suficiente"):
        svc.reajustar(con, cfg, AHORA, semanal=False)
    assert svc.ultima_version(con) is None


def test_solo_cuentan_los_partidos_jugados_antes_del_ajuste(con):
    h = repo.historial(con)
    futuro = h[h["liga"] == "MXF"].assign(inicio=pd.Timestamp(AHORA + timedelta(days=2)), goles_local=1, goles_visitante=0)
    assert svc.sin_base(pd.concat([h, futuro]), AHORA, 15) == {"MXF": 1.0}
