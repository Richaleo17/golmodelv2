"""Bordes exactos de `motor/valor.py`: umbral, cero y entradas inválidas."""
from __future__ import annotations

import math

import pytest

from golmodel.config import cargar
from golmodel.motor.valor import Umbral, clasificar, ev, umbral_efectivo

CFG = cargar()


@pytest.mark.parametrize("kw, esperado", [
    ({}, 0.04),
    ({"alpha_calibrado": False}, 0.06),
    ({"referencia_sustituta": True}, 0.06),
    ({"alpha_calibrado": False, "referencia_sustituta": True}, 0.08),
    ({"sgp": True}, 0.08),
    ({"sgp": True, "alpha_calibrado": False, "referencia_sustituta": True}, 0.12),
    ({"sgp": True, "sgp_con_mercado": False}, 0.12),
    ({"sgp": True, "sgp_con_mercado": False, "alpha_calibrado": False, "referencia_sustituta": True}, 0.16),
])
def test_umbral_efectivo_y_clasificar_en_el_borde_exacto(kw, esperado):
    u = umbral_efectivo(CFG, **kw)
    assert u.valor == esperado                                              # igualdad exacta: el borde no se corre por redondeo
    assert clasificar(esperado, u) == "valor"
    assert clasificar(math.nextafter(esperado, 0.0), u) == "marginal"


def test_umbral_dice_por_que_sube():
    assert umbral_efectivo(CFG).razones == ()
    assert len(umbral_efectivo(CFG, alpha_calibrado=False, referencia_sustituta=True).razones) == 2


def test_clasificar_en_cero():
    u = Umbral(0.04, ())
    assert clasificar(0.0, u) == "sin_valor"
    assert clasificar(math.nextafter(0.0, 1.0), u) == "marginal"
    assert clasificar(-0.01, u) == "sin_valor"


@pytest.mark.parametrize("p, cuota", [(0.5, 1.0), (0.5, 0.95), (0.5, 0.0), (-0.01, 2.0), (1.01, 2.0)])
def test_ev_rechaza_entradas_invalidas(p, cuota):
    with pytest.raises(ValueError):
        ev(p, cuota)


def test_ev_acepta_los_extremos_de_p():
    assert ev(0.0, 2.0) == -1.0 and ev(1.0, 2.0) == 1.0
