"""Picks simples (`servicios/prediccion.simples`): qué se apuesta y cuánto. Sin base de datos.

Los valores esperados están calculados a mano con la política de `config.yaml`: umbral de EV 4%, +2 puntos si α no está
calibrado y +2 si no hay casa de referencia, un cuarto de Kelly, 1u = 1% de la banca y tope de 2u por simple.

Las cuentas usan lo que se cobra: `_cuota(2.0)` es la cuota de la casa que deja 2.00 después de impuestos. Cada prueba corre con el
perfil del repo (7 % sobre el pago) y sin impuestos, donde la cuota publicada es la que se cobra: el resultado tiene que ser el mismo.
"""
from __future__ import annotations

import copy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from golmodel.config import cargar
from golmodel.modelos import crs as crs_mod
from golmodel.motor.bankroll import Apuesta, asignar_exposicion
from golmodel.servicios import prediccion
from tests.impuestos import MX, SIN, paga
from tests.test_fase4 import _entrada

CFG = cargar()
SIN_RIESGO = crs_mod.ResultadoCRS(version="crs_v1", favorito="local", p_favorito_referencia=0.60, total=0, alerta="BAJA")
PERFIL = MX


@pytest.fixture(autouse=True, params=[MX, SIN], ids=["neto", "sin impuestos"])
def perfil(request, monkeypatch):
    monkeypatch.setitem(globals(), "PERFIL", request.param)
    return request.param


def simples(ctx, cfg=CFG, avisos=None) -> list[dict]:
    return prediccion.simples(ctx, cfg, avisos, perfil=PERFIL)


def _cuota(neta: float, vigente: bool = True) -> dict:
    return _publicada(paga(neta, PERFIL), vigente)


def _publicada(cuota: float, vigente: bool = True) -> dict:
    return {"cuota": cuota, "cuota_id": 1, "casa_id": 1, "vigente": vigente, "casa": "manual"}


def _sel(p: float | None, pierde: float | None = None, calibrado: bool = True) -> dict:
    return {"p_adj": p, "p_adj_pierde": pierde, "alpha_calibrado": calibrado}


def _ctx(sel: dict, cuotas: dict, *, crs=SIN_RIESGO, sustitutas=()) -> SimpleNamespace:
    return SimpleNamespace(crs=crs, sustitutas=set(sustitutas), sel=sel, cuotas_ejec=cuotas)


def _uno(p: float, cuota: float, *, s: str = "1X2:1", calibrado: bool = True, **kw) -> list[dict]:
    return simples(_ctx({s: _sel(p, calibrado=calibrado)}, {s: _cuota(cuota)}, **kw), CFG)


# ------------------------------------------------------------------ stake

def test_stake_es_un_cuarto_de_kelly():
    # b = 1: Kelly = 0.53 − 0.47 = 0.06; 0.25 · 0.06 / 0.01 = 1.5u
    (x,) = _uno(0.53, 2.0)
    assert x["ev"] == pytest.approx(0.06) and x["kelly"] == pytest.approx(0.06)
    assert x["stake_u"] == 1.5


def test_stake_con_cuota_distinta_de_2():
    # b = 2: Kelly = (2 · 0.36 − 0.64) / 2 = 0.04; 0.25 · 0.04 / 0.01 = 1u
    (x,) = _uno(0.36, 3.0)
    assert x["ev"] == pytest.approx(0.08) and x["kelly"] == pytest.approx(0.04)
    assert x["stake_u"] == 1.0


def test_stake_nunca_pasa_de_2u():
    # Kelly = 0.20; un cuarto serían 5u
    (x,) = _uno(0.60, 2.0)
    assert x["kelly"] == pytest.approx(0.20) and x["stake_u"] == 2.0


def test_stake_con_devolucion():
    # AH −1.0: gana 0.45, devuelve 0.20, pierde 0.35. EV = 0.45 · 0.9 − 0.35 = 0.055; Kelly = 0.055 / (0.9 · 0.80)
    s = "AH:local:-1.0"
    (x,) = simples(_ctx({s: _sel(0.45, pierde=0.35)}, {s: _cuota(1.9)}), CFG)
    assert x["ev"] == pytest.approx(0.055) and x["kelly"] == pytest.approx(0.0763889, abs=1e-6)
    assert x["stake_u"] == 1.91


def test_el_crecimiento_que_ordena_los_picks_es_el_de_lo_que_se_cobra():
    # 1.5u es 1.5 % de la banca: 0.53 · ln(1.015) + 0.47 · ln(0.985). Con devolución, 1.91u: 0.45 · ln(1 + 0.9 · 0.0191) + 0.35 · ln(0.9809)
    (x,) = _uno(0.53, 2.0)
    assert x["log_crec"] == pytest.approx(0.000787555, abs=1e-9)
    s = "AH:local:-1.0"
    (x,) = simples(_ctx({s: _sel(0.45, pierde=0.35)}, {s: _cuota(1.9)}), CFG)
    assert x["log_crec"] == pytest.approx(0.000920099, abs=1e-9)


def test_un_ev_bruto_de_6_por_ciento_no_es_pick(perfil):
    """p 0.50 a 2.12: sin impuestos deja 6 %; con 7 % se cobra 1.9716 y deja −1.42 %."""
    r = simples(_ctx({"1X2:1": _sel(0.50)}, {"1X2:1": _publicada(2.12)}))
    assert [(x["ev"], x["cuota"]) for x in r] == ([] if perfil is MX else [(pytest.approx(0.06), 2.12)])


def test_el_pick_guarda_la_cuota_que_publica_la_casa_y_el_valor_neto():
    # p 0.55 a 2.10: neta 1.953; EV = 0.55 · 1.953 − 1 = 0.07415; Kelly = 0.07415 / 0.953 = 0.0778; un cuarto, 1.945u
    (x,) = prediccion.simples(_ctx({"1X2:1": _sel(0.55)}, {"1X2:1": _publicada(2.10)}), CFG, perfil=MX)
    assert x["cuota"] == 2.10 and x["ev"] == pytest.approx(0.07415) and x["kelly"] == pytest.approx(0.0778069, abs=1e-6)
    assert x["stake_u"] == 1.945


@pytest.mark.parametrize("cuota", [1.01, 1.05, 1.07, 1 / 0.93])
def test_si_ni_ganando_se_recupera_lo_apostado_no_hay_pick_ni_aviso(cuota):
    """Cuota neta de 1 o menos: el dato es válido, solo que no hay apuesta."""
    avisos = []
    for s, sel in (("1X2:1", _sel(0.98)), ("AH:local:-1.0", _sel(0.90, pierde=0.05))):
        assert prediccion.simples(_ctx({s: sel}, {s: _publicada(cuota)}), CFG, avisos, perfil=MX) == []
    assert avisos == []


def test_ninguna_simple_tiene_ev_neto_bajo_su_umbral():
    vistas = 0
    for i in range(6, 19):
        for k in range(0, 60):
            p, cuota = i / 20, 1.02 + 0.07 * k
            for calibrado in (True, False):
                neto = p * cuota * 0.93 - 1
                r = prediccion.simples(_ctx({"1X2:1": _sel(p, calibrado=calibrado)}, {"1X2:1": _publicada(cuota)}), CFG, perfil=MX)
                assert bool(r) is (neto >= (0.04 if calibrado else 0.06)), (p, cuota)
                vistas += bool(r)
    assert vistas > 100


def _guardado(p: float, push: float, cuota: float, s: str, cuenta) -> dict:
    """Un pick como queda en la tabla: el EV exacto y la cuota con tres decimales."""
    ev = prediccion.ev_neto(p, cuota, cuenta, p_pierde=None if s == "1X2:1" else 1 - p - push)
    return {"seleccion": s, "p_adj": p, "p_push": push, "cuota_sugerida": Decimal(str(round(cuota, 3))), "ev": ev}


def test_se_reconoce_con_que_cuenta_se_registro_cada_pick():
    """El EV guardado, con su propia probabilidad y su propia cuota, dice si se registró neto o antes de descontar impuestos."""
    vistos = {"neto": 0, "bruto": 0}
    for i in range(30, 98, 2):
        for k in range(1, 40):
            for s, push in (("1X2:1", 0.0), ("AH:local:-1.0", 0.4 * (1 - i / 100))):
                p, cuota = i / 100, 1.02 + 0.0977 * k
                for nombre, cuenta in (("neto", MX), ("bruto", prediccion.EN_BRUTO)):
                    pk = _guardado(p, push, cuota, s, cuenta)
                    if pk["ev"] >= 0.04:                                             # solo se guardan los que tienen valor
                        assert prediccion._cuenta_del_pick(pk, MX) is cuenta, (p, push, cuota, nombre)
                        vistos[nombre] += 1
    assert min(vistos.values()) > 500


# ------------------------------------------------------------------ umbral y recargos

@pytest.mark.parametrize("calibrado, sustituta, umbral, p_fuera, p_dentro", [
    (True, False, 0.04, 0.515, 0.525),       # EV 3% fuera, 5% dentro
    (False, False, 0.06, 0.525, 0.535),      # EV 5% fuera, 7% dentro
    (True, True, 0.06, 0.525, 0.535),
    (False, True, 0.08, 0.535, 0.545),       # los dos recargos se suman: EV 7% fuera, 9% dentro
])
def test_umbral_y_recargos(calibrado, sustituta, umbral, p_fuera, p_dentro):
    kw = {"calibrado": calibrado, "sustitutas": {"1X2:1"} if sustituta else ()}
    assert _uno(p_fuera, 2.0, **kw) == []
    (x,) = _uno(p_dentro, 2.0, **kw)
    assert x["umbral"] == pytest.approx(umbral)


def test_recargo_por_referencia_es_de_cada_seleccion():
    # Solo «Más de 2.5» usa consenso: su EV de 5% no alcanza; el mismo EV en 1X2 sí
    r = simples(_ctx({"1X2:1": _sel(0.525), "OU:2.5:over": _sel(0.525)},
                     {"1X2:1": _cuota(2.0), "OU:2.5:over": _cuota(2.0)}, sustitutas={"OU:2.5:over"}), CFG)
    assert [x["seleccion"] for x in r] == ["1X2:1"]


def test_doble_oportunidad_lleva_recargo_aunque_alpha_este_calibrado():
    assert _uno(0.75, 1.40, s="DC:1X") == []              # EV 5% < 6%
    (x,) = _uno(0.75, 1.44, s="DC:1X")                    # EV 8%
    assert x["umbral"] == pytest.approx(0.06)


def test_ev_igual_al_umbral_entra():
    cfg = copy.deepcopy(CFG)
    cfg["valor"]["umbral_edge"] = 0.0625                  # exacto en binario, igual que 0.53125 · 2 − 1
    (x,) = simples(_ctx({"1X2:1": _sel(0.53125)}, {"1X2:1": _cuota(2.0)}), cfg)
    assert x["ev"] == x["umbral"] == 0.0625


def test_simples_aplica_valor_p_min():
    """La misma p mínima que el panel: con menos de 30% no hay pick aunque el EV sea alto."""
    assert _uno(0.25, 4.80) == []                         # EV 20%
    assert _uno(0.299, 4.0) == []                         # EV 19.6%
    (x,) = _uno(0.30, 4.0)                                # justo en el mínimo, EV 20%
    assert x["ev"] == pytest.approx(0.20)


def test_p_minima_con_devolucion_usa_la_p_de_ganar():
    s = "AH:local:-1.0"
    assert simples(_ctx({s: _sel(0.28, pierde=0.50)}, {s: _cuota(3.2)})) == []                 # EV 11.6%
    assert len(simples(_ctx({s: _sel(0.32, pierde=0.50)}, {s: _cuota(3.2)}), CFG)) == 1


def test_sin_cuota_vigente_o_sin_probabilidad_de_decision_no_hay_pick():
    assert simples(_ctx({"1X2:1": _sel(0.60)}, {"1X2:1": _cuota(2.0, vigente=False)})) == []
    assert simples(_ctx({"1X2:1": _sel(None)}, {"1X2:1": _cuota(2.0)})) == []


# ------------------------------------------------------------------ datos no válidos

NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize("s, sel, cuota", [
    ("1X2:1", _sel(1.0), 2.0), ("1X2:1", _sel(0.0), 2.0), ("1X2:1", _sel(NAN), 2.0), ("1X2:1", _sel(1.2), 2.0),
    ("1X2:1", _sel(0.6), 1.0), ("1X2:1", _sel(0.6), NAN), ("1X2:1", _sel(0.6), INF),
    ("AH:local:-1.0", _sel(0.6, pierde=NAN), 1.9), ("AH:local:-1.0", _sel(0.6, pierde=0.0), 1.9), ("AH:local:-1.0", _sel(0.6, pierde=0.3), INF),
])
def test_una_seleccion_con_datos_no_validos_se_omite_con_aviso_y_las_demas_siguen(s, sel, cuota):
    avisos = []
    ctx = _ctx({s: sel, "OU:2.5:over": _sel(0.60)}, {s: _publicada(cuota), "OU:2.5:over": _cuota(2.0)})
    ctx.partido = {"id": 7}
    r = simples(ctx, CFG, avisos)
    assert [(x["seleccion"], x["stake_u"]) for x in r] == [("OU:2.5:over", 2.0)]
    assert avisos == [f"Partido 7 · {s}: cuota o probabilidad no válida; no se evaluó."]


def test_no_tener_valor_no_deja_aviso():
    avisos = []
    assert simples(_ctx({"1X2:1": _sel(0.40)}, {"1X2:1": _cuota(2.0)}), CFG, avisos) == [] and avisos == []


# ------------------------------------------------------------------ veto CRS

def _crs_con_total(total: int) -> crs_mod.ResultadoCRS:
    """CRS real con todos los parámetros medidos y solo la brecha sin activar: el total es 100 menos el peso de la brecha."""
    cfg = copy.deepcopy(CFG)
    cfg["crs"]["pesos"] = {"divergencia_xpts": total - 50, "brecha_probabilidad": 100 - total, "fatiga": 20,
                           "motivacion": 10, "fragilidad_defensiva": 20}
    r = crs_mod.calcular(_entrada(p_mercado_local=0.52, p_mercado_visitante=0.22), cfg)
    assert r.total == total and r.favorito == "local"
    return r


@pytest.mark.parametrize("total, esperadas", [(69, {"1X2:1", "OU:2.5:over"}), (70, {"OU:2.5:over"})])
def test_veto_crs_desde_70_saca_solo_las_selecciones_del_favorito(total, esperadas):
    r = simples(_ctx({"1X2:1": _sel(0.60), "OU:2.5:over": _sel(0.60)},
                     {"1X2:1": _cuota(2.0), "OU:2.5:over": _cuota(2.0)}, crs=_crs_con_total(total)), CFG)
    assert {x["seleccion"] for x in r} == esperadas


# ------------------------------------------------------------------ una simple por partido

def test_una_simple_por_partido_la_de_mayor_crecimiento():
    r = simples(_ctx({"1X2:1": _sel(0.53), "OU:2.5:over": _sel(0.60)},
                     {"1X2:1": _cuota(2.0), "OU:2.5:over": _cuota(2.0)}), CFG)
    assert len(r) == 2
    b = CFG["bankroll"]
    asign = asignar_exposicion([Apuesta(x["seleccion"], "simple", frozenset({7}), x["stake_u"], x["log_crec"]) for x in r],
                               max_diaria_u=b["exposicion_diaria_max_u"],
                               max_simples_por_partido=b["max_simples_con_stake_por_partido"])
    assert [(a.id, a.stake_final_u) for a in asign.apuestas] == [("OU:2.5:over", 2.0)]
    assert [a.id for a in asign.excluidas] == ["1X2:1"]
