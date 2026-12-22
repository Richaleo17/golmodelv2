"""Cuentas de dinero después de impuestos, con boletos hechos a mano (`motor/valor.py` y `motor/bankroll.py`, ADR 0016)."""
from __future__ import annotations

import math

import pytest

from golmodel.casas import PerfilImpuestos, perfil_impuestos
from golmodel.config import cargar_casas
from golmodel.motor.bankroll import kelly, kelly_neto, kelly_push, stake_u
from golmodel.motor.valor import cuota_bruta, cuota_minima, cuota_neta, ev, ev_con_push, ev_neto

MX = perfil_impuestos(cargar_casas(), {})
GANANCIA = PerfilImpuestos("sobre_ganancia", (("isr", 0.01), ("local", 0.06)), "ganancia", "sin_resolver")
SIN = PerfilImpuestos("sin_impuestos", (("isr", 0.0),), "pago_bruto", "verificada")
PERFILES = pytest.mark.parametrize("perfil", [MX, GANANCIA, SIN], ids=lambda p: p.nombre)


# ------------------------------------------------------------------ de bruta a neta y al revés

def test_boleto_de_100_a_150():
    """100 pesos a 1.50: la casa paga 150, retiene 10.50 y entrega 139.50."""
    assert cuota_neta(1.50, MX) == pytest.approx(1.395, abs=1e-12)
    assert 100 * cuota_neta(1.50, MX) == pytest.approx(139.50)
    assert 100 * cuota_neta(1.50, GANANCIA) == pytest.approx(146.50)            # solo sobre los 50 de ganancia: retiene 3.50
    assert cuota_neta(1.50, SIN) == 1.50


@PERFILES
@pytest.mark.parametrize("cuota", [1.01, 1.0752, 1.50, 2.0, 4.75, 18.4, 900.0])
def test_la_inversa_devuelve_la_misma_cuota(perfil, cuota):
    assert cuota_bruta(cuota_neta(cuota, perfil), perfil) == pytest.approx(cuota, rel=1e-12)


@pytest.mark.parametrize("cuota", [1.0, 0.93, 0.0, -2.0, math.inf, math.nan])
def test_una_cuota_de_casa_que_no_es_cuota_se_rechaza(cuota):
    with pytest.raises(ValueError):
        cuota_neta(cuota, MX)


@pytest.mark.parametrize("neta", [0.0, -1.0, math.inf, math.nan])
def test_la_inversa_rechaza_lo_que_no_es_un_pago(neta):
    with pytest.raises(ValueError):
        cuota_bruta(neta, MX)


def test_un_parlay_paga_impuesto_una_sola_vez():
    """100 pesos en dos piernas de 1.50 y 2.00: paga 300 y retiene 21. Por pierna retendría de más."""
    assert 100 * cuota_neta(1.50 * 2.00, MX) == pytest.approx(279.0)
    assert cuota_neta(1.50, MX) * cuota_neta(2.00, MX) < cuota_neta(1.50 * 2.00, MX)


# ------------------------------------------------------------------ EV

def test_ev_neto_a_mano():
    # p 0.50 a 2.12: bruto +6 %; neto 0.50 · 1.9716 − 1 = −1.42 %
    assert ev(0.50, 2.12) == pytest.approx(0.06)
    assert ev_neto(0.50, 2.12, MX) == pytest.approx(-0.0142)
    assert ev_neto(0.50, 2.12, SIN) == pytest.approx(ev(0.50, 2.12), abs=1e-12)


def test_una_devolucion_no_lleva_retencion():
    """Gana 0.50, se devuelve 0.20, pierde 0.30, a 1.90: la parte devuelta regresa entera."""
    esperado = 0.50 * 1.90 * 0.93 + 0.20 * 1.0 - 1.0
    assert ev_neto(0.50, 1.90, MX, p_pierde=0.30) == pytest.approx(esperado)
    assert ev_neto(0.0, 1.90, MX, p_pierde=0.0) == 0.0                          # todo se devuelve: ni gana ni pierde
    assert ev_neto(0.50, 1.90, SIN, p_pierde=0.30) == pytest.approx(ev_con_push(0.50, 0.30, 1.90))


def test_linea_de_cuarto_reparte_medio_push():
    """−0.75: gana entera 0.40, gana media 0.20, pierde 0.40, a 2.00. La media que se devuelve no paga impuesto."""
    neta = 2.00 * 0.93
    esperado = 0.40 * neta + 0.20 * (0.5 * neta + 0.5) - 1.0
    assert ev_neto(0.40 + 0.20 / 2, 2.00, MX, p_pierde=0.40) == pytest.approx(esperado)


@pytest.mark.parametrize("p, pierde", [(-0.01, None), (1.01, None), (math.nan, None), (0.5, -0.1), (0.5, 0.6), (0.5, math.nan)])
def test_ev_neto_rechaza_probabilidades_invalidas(p, pierde):
    with pytest.raises(ValueError):
        ev_neto(p, 2.0, MX, p_pierde=pierde)


# ------------------------------------------------------------------ cuota mínima

@PERFILES
@pytest.mark.parametrize("p", [0.05, 0.30, 0.50, 0.97])
@pytest.mark.parametrize("umbral", [0.0, 0.04, 0.08])
def test_cuota_bruta_min_es_la_inversa(perfil, p, umbral):
    assert cuota_neta(cuota_minima(p, umbral, perfil=perfil), perfil) * p - 1 == pytest.approx(umbral, abs=1e-9)
    assert ev_neto(p, cuota_minima(p, umbral, perfil=perfil), perfil) == pytest.approx(umbral, abs=1e-9)


@PERFILES
@pytest.mark.parametrize("p, pierde", [(0.50, 0.30), (0.40, 0.55), (0.62, 0.10)])
def test_en_la_cuota_minima_con_devolucion_el_ev_es_el_umbral(perfil, p, pierde):
    assert ev_neto(p, cuota_minima(p, 0.04, p_pierde=pierde, perfil=perfil), perfil, p_pierde=pierde) == pytest.approx(0.04, abs=1e-9)


def test_cuota_minima_con_devolucion_a_mano():
    # gana 0.50, pierde 0.30, umbral 4 %: neta 1 + 0.34 / 0.50 = 1.68; en la casa hay que buscar 1.68 / 0.93 = 1.8065
    assert cuota_minima(0.50, 0.04, p_pierde=0.30) == pytest.approx(1.68)
    assert cuota_minima(0.50, 0.04, p_pierde=0.30, perfil=MX) == pytest.approx(1.68 / 0.93)
    assert cuota_minima(0.50, 0.04, p_pierde=0.50, perfil=MX) == pytest.approx(cuota_minima(0.50, 0.04, perfil=MX))
    assert cuota_minima(0.0, 0.04, p_pierde=0.30, perfil=MX) is None


def test_el_impuesto_encarece_la_cuota_minima_lo_mismo_a_toda_probabilidad():
    for p in (0.30, 0.50, 0.80):
        assert cuota_minima(p, 0.06, perfil=MX) / cuota_minima(p, 0.06) == pytest.approx(1 / 0.93)


# ------------------------------------------------------------------ Kelly

def test_kelly_neto_es_el_kelly_de_lo_que_se_cobra():
    # p 0.55 a 2.10: neta 1.953, b = 0.953, f* = (0.953 · 0.55 − 0.45) / 0.953
    assert kelly_neto(0.55, 2.10, MX) == pytest.approx((0.953 * 0.55 - 0.45) / 0.953)
    assert kelly_neto(0.55, 2.10, MX) < kelly(0.55, 2.10)
    assert kelly_neto(0.50, 2.00, MX, p_pierde=0.30) == pytest.approx(kelly_push(0.50, 0.30, 1.86))
    assert kelly_neto(0.55, 2.10, SIN) == pytest.approx(kelly(0.55, 2.10), abs=1e-12)


def test_lo_que_solo_ganaba_en_bruto_no_lleva_stake():
    assert kelly(0.50, 2.12) > 0 > kelly_neto(0.50, 2.12, MX)
    assert stake_u(kelly_neto(0.50, 2.12, MX), fraccion=0.25, max_u=2.0, unidad_pct=0.01) == 0.0


@pytest.mark.parametrize("cuota", [1.01, 1.05, 1.07])
@pytest.mark.parametrize("p, pierde", [(0.99, None), (0.90, 0.01)])
def test_cuota_que_ni_ganando_devuelve_lo_apostado_no_es_apuesta(cuota, p, pierde):
    """Con 7 % sobre el pago, a 1.05 se cobran 97.65 de cada 100: el EV es negativo y el stake es 0, sin error."""
    assert cuota_neta(cuota, MX) < 1.0
    assert ev_neto(p, cuota, MX, p_pierde=pierde) < 0 and kelly_neto(p, cuota, MX, p_pierde=pierde) == 0.0


@pytest.mark.parametrize("cuota", [1.05, 2.0])
@pytest.mark.parametrize("p, pierde", [(0.0, None), (1.0, None), (math.nan, None), (0.6, 0.6), (0.5, 0.0)])
def test_kelly_neto_rechaza_probabilidades_invalidas(cuota, p, pierde):
    with pytest.raises(ValueError):
        kelly_neto(p, cuota, MX, p_pierde=pierde)


@pytest.mark.parametrize("cuota", [1.0, 0.5, math.inf, math.nan])
def test_kelly_neto_rechaza_cuotas_invalidas(cuota):
    with pytest.raises(ValueError):
        kelly_neto(0.5, cuota, MX)
