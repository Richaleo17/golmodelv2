"""Banca: Kelly con cuota distinta de 2.0 y límite diario agotado. Valores a mano, sin base de datos."""
from __future__ import annotations

import pytest

from golmodel.motor import bankroll as bk


def test_kelly_divide_entre_la_ganancia_neta():
    # f* = (b·p − q) / b
    assert bk.kelly(0.40, 3.0) == pytest.approx(0.10)          # (2 · 0.40 − 0.60) / 2
    assert bk.kelly(0.70, 1.5) == pytest.approx(0.10)          # (0.5 · 0.70 − 0.30) / 0.5


def test_sexta_apuesta_en_otro_partido_respeta_5u():
    apuestas = [bk.Apuesta(f"a{k}", "simple", frozenset({k}), 1.0, 0.0010 - 0.0001 * k) for k in range(1, 7)]
    r = bk.asignar_exposicion(apuestas, max_diaria_u=5.0)
    assert {a.id: a.stake_final_u for a in r.apuestas} == {f"a{k}": 1.0 for k in range(1, 6)}
    assert r.exposicion_u == 5.0
    (sexta,) = r.excluidas
    assert sexta.id == "a6" and sexta.stake_final_u == 0.0 and sexta.nota == "límite diario alcanzado"


def test_sexta_apuesta_tras_un_recorte_tambien_queda_fuera():
    # 2 + 2 + (2 recortada a 1) = 5u; la siguiente, en otro partido, ya no cabe
    apuestas = [bk.Apuesta(f"a{k}", "simple", frozenset({k}), 2.0, 0.0010 - 0.0001 * k) for k in range(1, 5)]
    r = bk.asignar_exposicion(apuestas, max_diaria_u=5.0)
    assert [a.stake_final_u for a in r.apuestas] == [2.0, 2.0, 1.0]
    assert r.exposicion_u == 5.0 and [a.id for a in r.excluidas] == ["a4"]
