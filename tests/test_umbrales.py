"""R24, R25 · Los umbrales registrados antes de validar (docs/v3_umbrales_prerregistro.md) son los que aplica el código, y cada corte se prueba justo
en el valor, un paso antes y un paso después. Todo con la configuración real del repo: si un umbral se mueve, falla aquí."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

from golmodel.cerebro2 import parlays as auditor
from golmodel.cerebro2 import riesgo
from golmodel.config import cargar, cargar_v3
from golmodel.servicios import parlays_usuario as pu

CFG, V3 = cargar(), cargar_v3()
DOC = (Path(__file__).resolve().parents[1] / "docs/v3_umbrales_prerregistro.md").read_text(encoding="utf-8")
AHORA = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)

# Dónde vive cada umbral de la tabla §2.1. U7 está en puntos porcentuales en el documento y en fracción en el YAML.
CLAVES = {
    "U1": ["dependencia.percentil_conservador", "calibracion_tickets.q", "incertidumbre.q"],
    "U2": ["calibracion_tickets.sigma_g", "calibracion_tickets.version_provisional.sigma_g"],
    "U3": ["umbrales_provisionales.k_piernas_por_liga"],
    "U4": ["umbrales_provisionales.lift_max"],
    "U5": ["umbrales_provisionales.ic_max_rel"],
    "U6": ["umbrales_provisionales.umbral_ev_cons_ticket"],
    "U7": ["umbrales_provisionales.d_mm_edge_max_pp", "umbrales_provisionales.d_mm_rechazo_pp"],
    "U8": ["umbrales_provisionales.js_degradar_bits"],
    "U9": ["cerebro2.metacalibracion.n_min", "cerebro2.metacalibracion.bootstrap_ic"],
}
SOLO_EN_EL_DOCUMENTO = {"U10": [0.60], "U11": [1, 15]}                # §2.16: nadie los aplica todavía


def _numeros(texto: str) -> list[float]:
    return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", texto)]


def _tabla() -> dict[str, list[str]]:
    """{U1: [parámetro, valor provisional, justificación, muestra mínima, prueba, aceptación]} de §2.1."""
    seccion = DOC.split("### 2.1 ")[1].split("### 2.2 ")[0]
    return {f[0]: f[1:] for f in ([c.strip() for c in ln.strip("|").split("|")] for ln in seccion.splitlines()) if re.fullmatch(r"U\d+", f[0])}


def _yaml(ruta: str):
    v = V3
    for clave in ruta.split("."):
        v = v[clave]
    return v


def test_valores_prerregistrados():
    tabla = _tabla()
    assert set(tabla) == {f"U{k}" for k in range(1, 12)} == set(CLAVES) | set(SOLO_EN_EL_DOCUMENTO)
    escrito = {u: _numeros(tabla[u][1]) for u in tabla}
    escrito["U1"] *= 3                                                # el mismo cuantil en las tres claves
    escrito["U2"] *= 2
    escrito["U7"] = [x / 100 for x in escrito["U7"]]
    assert escrito["U9"] == [0]                                       # la alarma es «> 0»; lo que se configura es su muestra y su intervalo
    escrito["U9"] = [*_numeros(tabla["U9"][3]), _numeros(tabla["U9"][4])[0] / 100]
    assert {u: [_yaml(r) for r in rutas] for u, rutas in CLAVES.items()} == {u: escrito[u] for u in CLAVES}
    assert {u: escrito[u] for u in SOLO_EN_EL_DOCUMENTO} == SOLO_EN_EL_DOCUMENTO
    retirados = DOC.split("### 2.16 ")[1].split("\n## ")[0]
    assert all(re.search(rf"^\| {u} .*\| sin aplicar \|$", retirados, re.M) for u in SOLO_EN_EL_DOCUMENTO)


def test_parametros_fijos_prerregistrados():
    """El párrafo de §2.1 que sigue a la tabla: consenso, devig y Kelly."""
    fijos = DOC.split("Parámetros **estructurales fijos**")[1].split("### 2.2 ")[0]
    assert re.search(r"casas elegibles versionadas \+ Power \+ .*`N_min=3`", fijos, re.S) and re.search(r"Pinnacle \+ Shin", fijos)
    assert re.search(r"= 0\.10 parlay / 0\.25 simple", fijos)
    consenso = V3["cerebro2"]["consenso_mercado"]
    assert (consenso["metodo_devig"], consenso["n_min"]) == ("power", 3)
    assert (CFG["mercado"]["casa_referencia"].lower(), CFG["mercado"]["metodo_devig"]) == ("pinnacle", "shin")
    assert (V3["bankroll"]["kelly_fraccion_parlay"], CFG["bankroll"]["kelly_fraccion_simple"]) == (0.10, 0.25)


# ------------------------------------------------------------------ U3 a U8 en el auditor de riesgo del ticket
U = riesgo._umbrales(V3)


def _ticket(**kw):
    return Obj(**{"p_media": 1.0, "p_independencia": 1.0, "ic": (0.0, 0.5), **kw})


@pytest.mark.parametrize("n, severidad", [(1, "OK"), (2, "OK"), (3, "FALLA")])
def test_u3_piernas_por_liga(n, severidad):
    assert riesgo._g_concentracion(Obj(piernas=[Obj(liga="EPL")] * n + [Obj(liga="LL")]), U).severidad == severidad


@pytest.mark.parametrize("lift, severidad", [(1.145, "OK"), (1.15, "OK"), (1.155, "FALLA")])
def test_u4_lift(lift, severidad):
    assert riesgo._g_lift(_ticket(p_media=lift), U).severidad == severidad


@pytest.mark.parametrize("ancho, severidad", [(0.995, "AVISO"), (1.0, "AVISO"), (1.005, "FALLA")])
def test_u5_ancho_del_intervalo(ancho, severidad):
    assert riesgo._g_ic_ancho(_ticket(ic=(0.0, ancho)), U).severidad == severidad


@pytest.mark.parametrize("ev, severidad", [(0.045, "FALLA"), (0.05 - 1e-9, "FALLA"), (0.05 + 1e-9, "AVISO"), (0.055, "AVISO")])
def test_u6_ev_conservador(ev, severidad):
    """1 + 0.05 no cabe exacto en binario: el corte se prueba a una milmillonésima por cada lado."""
    assert riesgo._g_ev_cons_ticket(_ticket(p_conservadora=0.5, cuota_combinada=2 * (1 + ev)), U).severidad == severidad


@pytest.mark.parametrize("d, severidad", [(0.095, "OK"), (0.10, "OK"), (0.105, "AVISO"), (0.195, "AVISO"), (0.20, "AVISO"), (0.205, "FALLA")])
def test_u7_discrepancia_con_el_mercado(d, severidad):
    assert (2 * d) - d == d                                           # con el doble y el sencillo la resta sale exacta
    assert riesgo._g_d_mm(Obj(p_calibrada=2 * d), Obj(p_mercado=d), U).severidad == severidad


@pytest.mark.parametrize("bits, severidad", [(0.145, "OK"), (0.15, "OK"), (0.155, "AVISO")])
def test_u8_divergencia(monkeypatch, bits, severidad):
    monkeypatch.setattr(riesgo.bm, "js_bits", lambda *a: bits)
    assert riesgo._g_js(Obj(p_calibrada=0.5), Obj(p_mercado=0.5), U).severidad == severidad


# ------------------------------------------------------------------ parlays del usuario (docs/decisiones.md, 2026-11-24 y 2026-11-27)
def _veredicto(d: float, horas: float = 1.0) -> str:
    cons = {"p": {"1X2:1": d}, "casas": {"1X2": 4}, "capturada": AHORA - timedelta(hours=horas)}
    return auditor.veredicto(2 * d, "1X2:1", cons, cons["p"], AHORA, confirmado=True, cfg=CFG)["estado"]


@pytest.mark.parametrize("d, estado", [
    (0.035, "confirmada"), (0.04, "confirmada"), (0.045, "con_reservas"),                    # aviso_pp
    (0.075, "con_reservas"), (0.08, "con_reservas"), (0.085, "vetada")])                     # veto_pp
def test_auditor_de_piernas_en_el_corte(d, estado):
    assert (2 * d) - d == d and _veredicto(d) == estado


@pytest.mark.parametrize("horas, estado", [(11.9, "confirmada"), (12.0, "confirmada"), (12.1, "con_reservas")])
def test_cuotas_viejas_en_el_corte(horas, estado):
    assert _veredicto(0.01, horas) == estado


@pytest.mark.parametrize("p, entra", [(0.645, False), (0.65, True), (0.655, True), (0.925, True), (0.93, True), (0.935, False)])
def test_probabilidad_de_la_pierna_en_el_corte(p, entra):
    pierna = {"partido_id": 1, "tipo": "ganador", "jugada": "Gana A", "p": p}
    assert bool(pu.elegir_por_partido([pierna], CFG)) is entra
