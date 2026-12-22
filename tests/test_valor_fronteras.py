"""Bordes exactos de `motor/valor.py`: umbral, cero y entradas inválidas."""
from __future__ import annotations

import math

import pytest

from golmodel.config import cargar
from golmodel.motor.valor import Umbral, clasificar, cuota_minima, ev, p_suficiente, umbral_efectivo
from tests.impuestos import SIN

CFG = cargar()


@pytest.mark.parametrize("kw, esperado", [
    ({}, 0.04),
    ({"alpha_calibrado": False}, 0.06),
    ({"referencia_sustituta": True}, 0.06),
    ({"alpha_calibrado": False, "referencia_sustituta": True}, 0.08),
    ({"piso": 0.08}, 0.08),
    ({"piso": 0.08, "alpha_calibrado": False, "referencia_sustituta": True}, 0.12),
    ({"piso": 0.12}, 0.12),
    ({"piso": 0.12, "alpha_calibrado": False, "referencia_sustituta": True}, 0.16),
])
def test_umbral_efectivo_y_clasificar_en_el_borde_exacto(kw, esperado):
    """`piso`: otro `valor.umbral_edge` en la configuración. Sin él, el del repo."""
    recargos = {k: v for k, v in kw.items() if k != "piso"}
    u = umbral_efectivo({**CFG, "valor": {"umbral_edge": kw["piso"]}} if "piso" in kw else CFG, **recargos)
    assert u.valor == esperado                                              # igualdad exacta: el borde no se corre por redondeo
    assert clasificar(esperado, u) == "valor"
    assert clasificar(math.nextafter(esperado, 0.0), u) == "marginal"


def test_la_configuracion_trae_un_solo_piso():
    """Lo que está en `valor` gobierna algo: un umbral aparte para combinadas no lo leía nadie."""
    assert set(CFG["valor"]) == {"umbral_edge"}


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


# ------------------------------------------------------------------ p mínima y cuota mínima

def test_p_minima_en_el_borde_exacto():
    p_min = CFG["sugerencias"]["valor_p_min"]
    assert p_min == 0.30
    assert p_suficiente(CFG, p_min) and not p_suficiente(CFG, math.nextafter(p_min, 0.0))


def test_sin_p_minima_no_hay_valor_con_ningun_ev():
    u = Umbral(0.04, ())
    assert clasificar(0.50, u, p_ok=False) == "sin_valor" and clasificar(0.50, u, p_ok=True) == "valor"


@pytest.mark.parametrize("p", [0.05, 0.30, 0.5, 0.97])
@pytest.mark.parametrize("umbral", [0.04, 0.06, 0.08])
def test_en_la_cuota_minima_el_ev_es_el_umbral(p, umbral):
    assert ev(p, cuota_minima(p, umbral, perfil=SIN)) == pytest.approx(umbral, abs=1e-12)


def test_sin_probabilidad_no_hay_cuota_minima():
    assert cuota_minima(0.0, 0.04, perfil=SIN) is None
