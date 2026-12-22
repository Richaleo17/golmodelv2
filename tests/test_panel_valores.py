"""Decisión del panel (`sugerencias.analizar_partido`) con valores a mano: EV, cuota mínima, «valor», veto y categoría.

Sin base de datos. Solo se ofrecen las selecciones que cada prueba pone en `sels` con su probabilidad de decisión.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from golmodel.config import cargar
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios.sugerencias import _calibrar_tarjetas, _puntaje, analizar_partido

CFG = cargar()
ZONA = ZoneInfo("America/Mexico_City")
MATRIZ = matriz_marcadores(1.6, 1.1, -0.05)
OVER = "OU:2.5:over"


def _partido(**kw) -> dict:
    base = dict(partido_id=1, liga="EPL", liga_nombre="Premier League", solo_mercado=False, local_id=10, visitante_id=20,
                local="Local FC", visitante="Visita FC", inicio=datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc),
                estado="programado", goles_local=None, goles_visitante=None, matriz=MATRIZ.aplanada(),
                lambda_local=1.6, lambda_visitante=1.1, rho=-0.05, lambda_mercado_local=None, lambda_mercado_visitante=None,
                ajuste_local=0.0, ajuste_visitante=0.0, crs_total=0, crs_alerta="BAJA", crs_veto=False,
                crs_selecciones_vetadas=[], cr_scores=None)
    return base | kw


def _fila(p: float, calibrado: bool = True, consenso: bool = False) -> dict:
    return {"p_modelo": p, "p_adj": p, "p_mercado": p, "alpha": 0.0, "alpha_calibrado": calibrado, "p_mercado_consenso": consenso}


def _analizar(extra: dict[str, float], cuotas: dict[str, float] | None = None, *, calibrado=True, consenso=False,
              cfg=CFG, pesos=None, **partido) -> dict[str, object]:
    """Piernas por selección. 1X2 fijo en 0.50 / 0.26 / 0.24 (favorito local) salvo que `extra` lo cambie."""
    ps = {"1X2:1": 0.50, "1X2:X": 0.26, "1X2:2": 0.24} | extra
    sels = {s: _fila(p, calibrado, consenso) for s, p in ps.items()}
    casa = {s: {"cuota": c, "casa_nombre": "Caliente"} for s, c in (cuotas or {}).items()}
    info = analizar_partido(_partido(**partido), sels, {10: 30.0, 20: 30.0} if pesos is None else pesos, {}, casa, cfg, ZONA)
    return {x.seleccion: x for x in info["_piernas"]} | {"_info": info}


# ------------------------------------------------------------------ cuota mínima

@pytest.mark.parametrize("calibrado, consenso, umbral, cuota_min", [
    (True, False, 0.04, 2.08),
    (False, False, 0.06, 2.12),
    (True, True, 0.06, 2.12),
    (False, True, 0.08, 2.16),
])
def test_cuota_minima_usa_el_umbral_efectivo(calibrado, consenso, umbral, cuota_min):
    x = _analizar({OVER: 0.50}, calibrado=calibrado, consenso=consenso)[OVER]
    assert x.umbral == pytest.approx(umbral)
    assert x.cuota_justa == pytest.approx(2.0) and x.cuota_min == pytest.approx(cuota_min)


def test_doble_oportunidad_es_derivada_y_lleva_recargo():
    x = _analizar({"DC:1X": 0.75})["DC:1X"]
    assert x.derivada and x.umbral == pytest.approx(0.06) and x.cuota_min == pytest.approx(1.06 / 0.75)


# ------------------------------------------------------------------ EV y marca de valor

@pytest.mark.parametrize("cuota, ev, valor", [
    (1.90, -0.05, False),
    (2.10, 0.05, False),            # EV positivo que no alcanza el 6%
    (2.14, 0.07, True),
])
def test_valor_exige_ev_sobre_el_umbral(cuota, ev, valor):
    x = _analizar({OVER: 0.50}, {OVER: cuota}, calibrado=False)[OVER]
    assert x.ev == pytest.approx(ev) and x.valor is valor
    assert x.cuota_casa == cuota and x.valor is (cuota >= x.cuota_min)


def test_ev_igual_al_umbral_es_valor():
    cfg = copy.deepcopy(CFG)
    cfg["valor"]["umbral_edge"] = 0.0625                  # exacto en binario, igual que 0.53125 · 2 − 1
    x = _analizar({OVER: 0.53125}, {OVER: 2.0}, cfg=cfg)[OVER]
    assert x.ev == x.umbral == 0.0625 and x.valor is True


def test_sin_cuota_de_la_casa_no_hay_ev_ni_valor():
    x = _analizar({OVER: 0.50})[OVER]
    assert x.ev is None and x.cuota_casa is None and x.valor is False


def test_valor_exige_probabilidad_minima():
    # EV de 10% en los dos; solo pasa la que tiene al menos 30% de probabilidad
    r = _analizar({OVER: 0.25, "BTTS:si": 0.40}, {OVER: 4.40, "BTTS:si": 2.75})
    assert r[OVER].ev == pytest.approx(0.10) and r[OVER].valor is False
    assert r["BTTS:si"].ev == pytest.approx(0.10) and r["BTTS:si"].valor is True


# ------------------------------------------------------------------ veto y categoría

def test_seleccion_vetada_por_crs_no_se_sugiere():
    cuotas = {"1X2:1": 2.40, OVER: 2.40}
    assert {"1X2:1", OVER} <= set(_analizar({OVER: 0.50}, cuotas))
    r = _analizar({OVER: 0.50}, cuotas, crs_total=80, crs_alerta="ALTA", crs_veto=True, crs_selecciones_vetadas=["1X2:1", "DC:1X"])
    assert "1X2:1" not in r and OVER in r
    assert "1X2:1" not in {j["seleccion"] for j in r["_info"]["jugadas"]}


def test_categoria_con_datos_confiables():
    r = _analizar({"OU:1.5:over": 0.75, "BTTS:si": 0.60, OVER: 0.50})
    assert r["_info"]["confianza"] >= CFG["sugerencias"]["confianza_min_segura"]
    assert (r["OU:1.5:over"].categoria, r["BTTS:si"].categoria, r[OVER].categoria) == ("segura", "equilibrada", "arriesgada")


def test_categoria_con_poca_confianza_nunca_es_segura():
    r = _analizar({"OU:1.5:over": 0.75}, calibrado=False, consenso=True, pesos={10: 1.0, 20: 1.0}, crs_total=80, crs_alerta="ALTA")
    assert r["_info"]["confianza"] < CFG["sugerencias"]["confianza_min_segura"]
    assert r["OU:1.5:over"].categoria == "equilibrada"


# ------------------------------------------------------------------ orden (solo la monotonía, no la fórmula)

def test_puntaje_crece_con_la_confianza_y_con_la_probabilidad():
    por_confianza = [_puntaje(0.60, c) for c in (0.0, 2.5, 5.0, 7.5, 10.0)]
    por_p = [_puntaje(p, 5.0) for p in (0.1, 0.3, 0.5, 0.7, 0.9)]
    for xs in (por_confianza, por_p):
        assert all(a < b for a, b in zip(xs, xs[1:]))


# ------------------------------------------------------------------ calibración por KPI

def test_solo_mercado_nunca_se_recalibra():
    """En «solo mercado» la p es la del mercado sin margen: ninguna subrama la cambia."""
    subramas = {k: {"version": 1, "a": 0.35, "b": 1.02, "estado": "activa"} for k in ("Ganador", "PA(1) primer gol", "Más de 2.5")}
    info = _analizar({OVER: 0.56}, solo_mercado=True)["_info"]
    antes = copy.deepcopy(info["mercados"])
    _calibrar_tarjetas(info, subramas, CFG)
    assert info["mercados"] == antes and antes[0]["p"] == pytest.approx(0.50)
