"""Tope de 5u por día entre dos corridas del mismo día, con PostgreSQL real y el mundo simulado de `test_integracion`."""
from __future__ import annotations

import copy
from datetime import timedelta

import pytest

from tests.test_integracion import AHORA, cargado, cfg, correr, dsn, mundo  # noqa: F401  (fixtures de la BD real)


def _picks(conn) -> list[dict]:
    return conn.execute("SELECT partido_id, stake_u FROM picks").fetchall()


def test_segunda_corrida_solo_usa_lo_que_queda_del_tope(dsn, cfg, mundo, cargado):  # noqa: F811
    # Primera corrida con tope de 2.5u: compromete una parte del día y deja partidos con valor sin apostar
    chico = copy.deepcopy(cfg)
    chico["bankroll"]["exposicion_diaria_max_u"] = 2.5
    conn, _, etapas = correr(dsn, chico, mundo, "actualizar_todo", AHORA)
    assert not [e for e in etapas.values() if e["estado"] == "error"], etapas
    antes = _picks(conn)
    conn.close()
    assert sum(float(p["stake_u"]) for p in antes) == pytest.approx(2.5)

    # Segunda corrida con el tope normal: los picks abiertos ya cuentan, así que solo caben otras 2.5u
    assert cfg["bankroll"]["exposicion_diaria_max_u"] == 5.0
    conn, _, etapas = correr(dsn, cfg, mundo, "solo_cuotas", AHORA + timedelta(minutes=30))
    assert not [e for e in etapas.values() if e["estado"] == "error"], etapas
    despues = _picks(conn)
    conn.close()
    assert len(despues) > len(antes)
    assert sum(float(p["stake_u"]) for p in despues) == pytest.approx(5.0)
    assert len({p["partido_id"] for p in despues}) == len(despues)           # una simple por partido
