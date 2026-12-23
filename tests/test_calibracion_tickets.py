"""Pruebas de backtest/calibracion_tickets.py (ajuste de τ/σ sobre cestas).

Verificado con SINTÉTICOS: prueban el mecanismo (el ajuste reduce el coste, el gate
discrimina), NO que c/σ sean correctos (eso es validación OOS real, no esta sesión).
"""
import numpy as np
import pytest

from golmodel.backtest import calibracion_tickets as ct
from golmodel.motor import dependencia_v2 as dv2

CFG = {"calibracion_tickets": {"q": 0.25, "delta_cobertura": 0.10, "gate_bins": 6,
                               "gate_n_min_bin": 5, "n_min_cestas_segmento": 10,
                               "n0": 150, "n_draws": 300}}


def _cesta(lambdas, gano, liga="EPL", mercado="OU:2.5", pe=8.0):
    piernas = [ct.PiernaHistorica(liga, (liga, mercado, "medio"), lh, la, 0.0,
                                  ("OU:2.5:over",), pe, pe) for (lh, la) in lambdas]
    return ct.CestaHistorica(piernas, gano)


def _lote(n, seed, c_ref=1.0):
    """n cestas de 2 piernas Over con λ variado; gano ~ Bernoulli(producto base)."""
    rng = np.random.default_rng(seed)
    from golmodel.modelos.matriz import matriz_marcadores
    from golmodel.modelos.mercados import probabilidad
    cestas = []
    for _ in range(n):
        lams = [(rng.uniform(1.0, 1.9), rng.uniform(0.9, 1.4)) for _ in range(2)]
        p = 1.0
        for lh, la in lams:
            p *= probabilidad(matriz_marcadores(lh, la, 0.0), "OU:2.5:over")
        cestas.append(_cesta(lams, bool(rng.uniform() < p)))
    return cestas


def test_ajustar_minimiza_coste():
    cestas = _lote(30, seed=1)
    r = ct.ajustar(cestas, CFG, semilla=10)
    peor = ct.coste(cestas, c=4.0, cfg=CFG, semilla=10)
    assert r.coste <= peor + 1e-9                       # el óptimo no es peor que un c grande
    assert 0.1 <= r.c_global <= 5.0


def test_ajustar_marca_segmentos_calibrados_y_fallback():
    # 12 cestas EPL (≥ n_min=10) y 3 cestas MX1 (< n_min) → EPL calibrado, MX1 fallback.
    cestas = [_cesta([(1.4, 1.1), (1.5, 1.0)], True, liga="EPL") for _ in range(12)]
    cestas += [_cesta([(1.3, 1.2), (1.4, 1.1)], False, liga="MX1") for _ in range(3)]
    r = ct.ajustar(cestas, CFG, semilla=2)
    assert ["EPL", "OU:2.5", "medio"] in r.segmentos_calibrados
    assert ["MX1", "OU:2.5", "medio"] in r.segmentos_fallback


def test_gate_bilateral_monotono_y_ancho():
    cestas = _lote(40, seed=3)
    bajo = ct.gate_cobertura_tickets(cestas, c=0.5, cfg=CFG, semilla=20)
    alto = ct.gate_cobertura_tickets(cestas, c=3.0, cfg=CFG, semilla=20)
    assert alto.cobertura >= bajo.cobertura             # más c → más ancho → más cobertura
    assert alto.modo == "ancho"                         # c enorme → sobre-cobertura


def test_reproducibilidad_coste():
    cestas = _lote(20, seed=4)
    assert ct.coste(cestas, 1.0, CFG, 5) == ct.coste(cestas, 1.0, CFG, 5)


def test_version_serializable_con_calibrado_con():
    from datetime import datetime
    v = ct.VersionCalibradorTickets(
        datos_hasta=datetime(2026, 1, 1), config_hash="h", n_draws=20000, semilla=7,
        metodo="global", segmentos_calibrados=[["EPL", "OU:2.5", "medio"]],
        segmentos_fallback=[["MX1", "OU:2.5", "medio"]], c_global=1.3,
        calibrado_con="sinteticos")
    j = v.a_json()
    assert j["datos_hasta"] == "2026-01-01T00:00:00"
    assert j["calibrado_con"] == "sinteticos"           # NO desactiva modo_experimental
    assert "segmentos_fallback" in j and "c_global" in j


def test_contrato_consumo_tickets():
    from datetime import datetime
    v = ct.VersionCalibradorTickets(datetime(2026, 1, 1), "h", 20000, 7, "global", [], [], 1.3)
    with pytest.raises(ValueError):
        ct.verificar_para_tickets(None, modo_experimental=False)    # fail-closed sin versión
    assert ct.verificar_para_tickets(v, modo_experimental=True) == "CON_RESERVAS"
    assert ct.verificar_para_tickets(v, modo_experimental=False) == "SIN_TOPE"


# --- el ancho se mide contra una probabilidad de referencia (el cierre sin margen), no con el log-loss de la media ----

PESO = 40.0
CFG_ANCHO = {**CFG, "dependencia": {"s_base": 0.0, "tau_max": 1.0, "modo_ancho": "sombra"}}        # el ancho se ajusta para la versión 2 también en sombra


def _mundo_de_referencia(tau, n=900, semilla=3):
    """λ real = λ estimada · exp(N(0, tau²)), por equipo; p_ref = la p con las λ reales."""
    from golmodel.modelos.matriz import matriz_marcadores
    from golmodel.modelos.mercados import probabilidad
    rng = np.random.default_rng(semilla)
    piernas, p_ref = [], []
    for i in range(n):
        lh, la = rng.uniform(1.0, 2.1), rng.uniform(0.7, 1.6)
        sel = ("1X2:1", "OU:2.5:over", "DC:1X")[i % 3]
        dl, dv = np.exp(rng.normal(0.0, tau, 2))
        piernas.append(ct.PiernaHistorica("EPL", ("EPL", sel, "medio"), lh, la, -0.05, (sel,), PESO, PESO, partido_id=i + 1))
        p_ref.append(probabilidad(matriz_marcadores(lh * dl, la * dv, -0.05), sel))
    return piernas, np.array(p_ref)


def test_ajustar_ancho_recupera_tau_del_mundo():
    r = ct.ajustar_ancho(*_mundo_de_referencia(0.15), CFG_ANCHO)
    assert 0.13 <= r.c / PESO ** 0.5 <= 0.17
    assert 0.72 <= r.cobertura_q <= 0.78 and 0.93 <= r.cobertura_ic95 <= 0.97 and 0.44 <= r.cobertura_central <= 0.56
    assert r.n == 900


def test_un_mundo_mas_incierto_pide_un_ancho_mayor():
    chico, grande = (ct.ajustar_ancho(*_mundo_de_referencia(t, n=300), CFG_ANCHO).c for t in (0.08, 0.30))
    assert grande > 2 * chico


def test_ajustar_ancho_marca_el_borde_si_la_referencia_no_lo_identifica():
    piernas, _ = _mundo_de_referencia(0.15, n=60)
    assert ct.ajustar_ancho(piernas, np.zeros(60), CFG_ANCHO).c == pytest.approx(5.0, rel=1e-3)       # nada alcanza la cobertura: borde de arriba
    assert ct.ajustar_ancho(piernas, np.ones(60), CFG_ANCHO).c == pytest.approx(0.1, rel=1e-3)        # siempre sobra: borde de abajo
    with pytest.raises(ValueError, match="referencia"):
        ct.ajustar_ancho([], [], CFG_ANCHO)
    with pytest.raises(ValueError, match="referencia"):
        ct.ajustar_ancho(piernas, np.ones(59), CFG_ANCHO)


def test_en_activo_y_sin_factores_compartidos_el_log_loss_no_fija_el_ancho():
    """Con la versión 2 la media no depende de c: el log-loss no puede elegirlo y el valor sale en el borde, que el backtest ya trata como «sin identificar».
    En sombra el ajuste por log-loss sigue siendo el de siempre."""
    cestas, activo = _lote(20, seed=4), dv2.en_activo(CFG_ANCHO)
    assert ct.coste(cestas, 0.5, activo, 5) == ct.coste(cestas, 3.0, activo, 5) and ct.ajustar(cestas, activo, semilla=5).c_global == 5.0
    assert ct.coste(cestas, 0.5, CFG_ANCHO, 5) == ct.coste(cestas, 0.5, CFG, 5) != ct.coste(cestas, 3.0, CFG_ANCHO, 5)
    assert ct.ajustar(cestas, CFG_ANCHO, semilla=5) == ct.ajustar(cestas, CFG, semilla=5)
