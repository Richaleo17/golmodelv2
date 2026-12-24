"""Decisión del panel (`sugerencias.analizar_partido`) con valores a mano: EV, cuota mínima, «valor», veto y categoría.

Sin base de datos. Solo se ofrecen las selecciones que cada prueba pone en `sels` con su probabilidad de decisión.

Las cuentas usan lo que se cobra: `_paga(2.14)` es la cuota de la casa que deja 2.14 después de impuestos. Cada prueba corre con el
perfil del repo (7 % sobre el pago) y sin impuestos, donde la cuota publicada es la que se cobra: las cifras netas son las mismas.
"""
from __future__ import annotations

import copy
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from golmodel.config import cargar
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios import frescura, sugerencias
from golmodel.servicios.parlays_usuario import candidatos_de_panel
from golmodel.servicios.sugerencias import _calibrar_tarjetas, _puntaje, analizar_partido, texto_panel
from tests.impuestos import MX, SIN, paga

CFG = cargar()
PERFIL = MX
ZONA = ZoneInfo("America/Mexico_City")
MATRIZ = matriz_marcadores(1.6, 1.1, -0.05)
OVER = "OU:2.5:over"


@pytest.fixture(autouse=True, params=[MX, SIN], ids=["neto", "sin impuestos"])
def perfil(request, monkeypatch):
    monkeypatch.setitem(globals(), "PERFIL", request.param)
    return request.param


def _paga(neta: float) -> float:
    return paga(neta, PERFIL)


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
              sin_mercado=(), cfg=CFG, pesos=None, **partido) -> dict[str, object]:
    """Piernas por selección. 1X2 fijo en 0.50 / 0.26 / 0.24 (favorito local) salvo que `extra` lo cambie.

    `consenso`: todas (bool) o solo las selecciones dadas. `sin_mercado`: filas sin p de mercado ni de decisión propias."""
    ps = {"1X2:1": 0.50, "1X2:X": 0.26, "1X2:2": 0.24} | extra
    sels = {s: _fila(p, calibrado, consenso if isinstance(consenso, bool) else s in consenso) for s, p in ps.items()}
    for s in sin_mercado:
        sels[s] |= {"p_adj": None, "p_mercado": None}
    casa = {s: {"cuota": c, "casa_nombre": "Caliente"} for s, c in (cuotas or {}).items()}
    info = analizar_partido(_partido(**partido), sels, {10: 30.0, 20: 30.0} if pesos is None else pesos, {}, casa, cfg, ZONA,
                            perfil=PERFIL)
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
    assert x.cuota_justa == pytest.approx(2.0) and x.cuota_min == pytest.approx(_paga(cuota_min))


def test_la_cuota_minima_es_la_que_hay_que_buscar_en_la_casa(perfil):
    # p 0.50 con umbral de 4 %: hay que cobrar 2.08 y la casa debe publicar 2.08 / 0.93 = 2.2366; se muestra 2.24, que deja 4.16 %
    x = _analizar({OVER: 0.50}, {OVER: 2.24})[OVER]
    assert (x.cuota_min_mostrar, x.momio_min) == ((2.24, 124) if perfil is MX else (2.08, 108))
    assert x.valor is True and x.ev == pytest.approx(0.0416 if perfil is MX else 0.12)
    assert _analizar({OVER: 0.50}, {OVER: 2.23})[OVER].valor is (perfil is SIN)                      # deja 3.695 %

def test_doble_oportunidad_es_derivada_y_lleva_recargo():
    x = _analizar({"DC:1X": 0.75})["DC:1X"]
    assert x.derivada and x.umbral == pytest.approx(0.06) and x.cuota_min == pytest.approx(_paga(1.06 / 0.75))


UNO_X_DOS = {"1X2:1", "1X2:X", "1X2:2"}
DE_CONSENSO = {OVER, "OU:2.5:under"}
MERCADO = {"lambda_mercado_local": 1.5, "lambda_mercado_visitante": 1.2}      # λ que salen de 1X2 y Más/Menos 2.5


def test_panel_umbral_por_seleccion():
    """Cada jugada lleva el recargo de SU fuente: 1X2 de Pinnacle y Más de 2.5 de consenso, con α sin calibrar."""
    r = _analizar({OVER: 0.50}, {OVER: _paga(2.14), "1X2:1": _paga(2.14)}, calibrado=False, consenso=DE_CONSENSO)
    assert r[OVER].umbral == pytest.approx(0.08) and r[OVER].cuota_min == pytest.approx(_paga(2.16))
    assert r["1X2:1"].umbral == pytest.approx(0.06) and r["1X2:1"].cuota_min == pytest.approx(_paga(2.12))
    assert r[OVER].ev == r["1X2:1"].ev == pytest.approx(0.07)
    assert (r[OVER].valor, r["1X2:1"].valor) == (False, True)


def test_el_consenso_del_1x2_no_encarece_lo_que_viene_de_pinnacle():
    r = _analizar({OVER: 0.50, "DC:1X": 0.76}, calibrado=False, consenso=UNO_X_DOS | {"DC:1X"})
    assert [r[s].umbral for s in ("1X2:1", "DC:1X", OVER)] == pytest.approx([0.08, 0.08, 0.06])


@pytest.mark.parametrize("consenso, umbral", [
    (set(), 0.06),
    (DE_CONSENSO, 0.08),                                  # basta con uno de los dos insumos
    (UNO_X_DOS, 0.08),
    (UNO_X_DOS | DE_CONSENSO, 0.08),
])
@pytest.mark.parametrize("con_fila", [True, False])
def test_derivada_hereda_el_consenso_de_sus_insumos(consenso, umbral, con_fila):
    extra = {OVER: 0.50} | ({"BTTS:si": 0.55} if con_fila else {})
    x = _analizar(extra, consenso=consenso, sin_mercado=["BTTS:si"] if con_fila else [], **MERCADO)["BTTS:si"]
    assert x.umbral == pytest.approx(umbral) and x.cuota_min == pytest.approx(_paga((1 + umbral) / x.p))


def test_derivada_va_etiquetada_y_sin_bandera_de_valor():
    """Sin p de mercado propia el motor no apuesta: el panel la enseña como estimación y nunca «con valor»."""
    cfg = CFG | {"sugerencias": CFG["sugerencias"] | {"max_por_partido": 99}}
    r = _analizar({OVER: 0.50, "BTTS:si": 0.55}, {"BTTS:si": _paga(2.40), OVER: _paga(2.40)}, sin_mercado=["BTTS:si"], cfg=cfg, **MERCADO)
    x = r["BTTS:si"]
    assert x.ev > x.umbral and x.p > CFG["sugerencias"]["valor_p_min"]        # lo único que le falta es mercado propio
    assert x.derivada is True and x.valor is False and x.cuota_min_estimada is True
    assert r[OVER].derivada is False and r[OVER].valor is True and r[OVER].cuota_min_estimada is False
    fila = next(j for j in r["_info"]["jugadas"] if j["seleccion"] == "BTTS:si")
    assert fila["derivada"] is True and fila["cuota_min_estimada"] is True


def test_doble_oportunidad_con_mercado_puede_tener_valor():
    """Su p es la suma del 1X2 de mercado y el motor sí la apuesta: panel y motor dicen lo mismo."""
    x = _analizar({"DC:1X": 0.75}, {"DC:1X": _paga(1.44)})["DC:1X"]
    assert x.derivada and x.valor is True and x.cuota_min_estimada is False


def test_el_texto_del_panel_marca_la_cuota_estimada(perfil):
    r = _analizar({OVER: 0.58, "BTTS:si": 0.55}, sin_mercado=["BTTS:si"], **MERCADO)
    pan = {"fecha": "2026-11-08", "rompe": [], "v3": None}
    con, sin = (texto_panel(pan | {"mejores": [asdict(r[s])]}) for s in ("BTTS:si", OVER))
    assert f"mín {r['BTTS:si'].cuota_min_mostrar:.2f} (estimada)" in con and "estimada" not in sin
    minima, mostrada = (1.9281, "mín 1.93 ·") if perfil is MX else (1.7931, "mín 1.80 ·")          # 1.04 / 0.58, y eso entre 0.93
    assert r[OVER].cuota_min == pytest.approx(minima, abs=1e-4) and mostrada in sin                # nunca menos de lo que hace falta


def test_el_texto_del_panel_dice_que_el_valor_es_neto():
    x = asdict(_analizar({OVER: 0.50}, {OVER: _paga(2.14)})[OVER])
    texto = texto_panel({"fecha": "2026-11-08", "mejores": [x], "rompe": [], "v3": None})
    assert f"Caliente {_paga(2.14):.2f} (EV neto +7.0%)" in texto and "cuota mínima, con los impuestos ya descontados" in texto


TODAS = {OVER: 0.56, "OU:1.5:over": 0.78, "OU:3.5:under": 0.72, "BTTS:si": 0.55, "DC:1X": 0.76, "ANOTA:visitante:si": 0.70}
EN_TARJETA = {"ganador": "1X2:1", "ambos": "BTTS:si", "mas15": "OU:1.5:over", "mas25": OVER, "menos35": "OU:3.5:under"}
EN_PARLAY = EN_TARJETA | {"dc": "DC:1X", "otro": "ANOTA:visitante:si"}
CAMPOS_MINIMA = ("cuota_min", "cuota_min_mostrar", "momio_min")


def _tarjetas_y_piernas(r: dict) -> tuple[dict, dict]:
    info = r["_info"]
    piernas = candidatos_de_panel({"partidos": [info]}, date(2026, 11, 8), _partido()["inicio"] - timedelta(hours=5), CFG,
                                  perfil=PERFIL)
    return {m["clave"]: m for m in info["mercados"]}, {x["tipo"]: x for x in piernas}


@pytest.mark.parametrize("calibrado", [True, False])
@pytest.mark.parametrize("consenso", [set(), DE_CONSENSO, UNO_X_DOS | {"DC:1X"}])
@pytest.mark.parametrize("sin_mercado", [(), ("BTTS:si", "OU:1.5:over", "OU:3.5:under", "ANOTA:visitante:si")], ids=["propia", "derivada"])
def test_una_sola_cuota_minima_por_seleccion(calibrado, consenso, sin_mercado):
    """La tarjeta del Diario, la jugada sugerida y la pierna de parlay piden lo mismo a la misma selección."""
    r = _analizar(TODAS, calibrado=calibrado, consenso=consenso, sin_mercado=sin_mercado, **MERCADO)
    tarjetas, piernas = _tarjetas_y_piernas(r)
    for clave, s in EN_PARLAY.items():
        jugada = asdict(r[s])
        for otra in (tarjetas.get(clave), piernas[clave]):
            if otra is not None:
                assert otra["p"] == pytest.approx(jugada["p"]), clave
                assert [otra[k] for k in CAMPOS_MINIMA] == [pytest.approx(jugada[k]) for k in CAMPOS_MINIMA], clave
    assert set(EN_TARJETA) < set(tarjetas) and set(EN_PARLAY) < set(piernas)


def test_la_tarjeta_lleva_el_recargo_de_su_seleccion(perfil):
    # p 0.819 con α sin calibrar: 1.06 / 0.819 = 1.2943, que se muestra 1.30 y −339 (−340 paga 1.2941). Con impuestos, 1.2943 / 0.93 =
    # 1.3917: 1.40 y −255 (−256 paga 1.3906)
    mostradas = (1.40, -255) if perfil is MX else (1.30, -339)
    r = _analizar({"1X2:1": 0.819, "1X2:X": 0.10, "1X2:2": 0.081}, calibrado=False)
    g = {m["clave"]: m for m in r["_info"]["mercados"]}["ganador"]
    assert g["cuota_min"] == pytest.approx(_paga(1.06 / 0.819)) and (g["cuota_min_mostrar"], g["momio_min"]) == mostradas
    assert (r["1X2:1"].cuota_min_mostrar, r["1X2:1"].momio_min) == mostradas


def test_el_lado_contrario_lleva_el_recargo_de_su_mercado():
    """«Más de 2.5: No» pide lo mismo que «Menos de 2.5»."""
    r = _analizar({OVER: 0.44, "OU:2.5:under": 0.56}, consenso=DE_CONSENSO)
    t = {m["clave"]: m for m in r["_info"]["mercados"]}["mas25"]
    assert t["pick"] == "No" and t["cuota_min"] == pytest.approx(r["OU:2.5:under"].cuota_min) == pytest.approx(_paga(1.06 / 0.56))


def test_sin_precio_de_mercado_la_cuota_minima_lleva_todos_los_recargos():
    """El primer gol sale solo del modelo, y sin cuotas de referencia todo sale solo del modelo: 4 % + 2 % + 2 %."""
    con = {m["clave"]: m for m in _analizar(TODAS, **MERCADO)["_info"]["mercados"]}
    assert con["primer_gol"]["cuota_min"] == pytest.approx(_paga(1.08 / con["primer_gol"]["p"])) and con["primer_gol"]["cuota_min_estimada"] is True
    assert con["ganador"]["cuota_min_estimada"] is False
    r = _analizar(TODAS, sin_mercado=[*TODAS, *UNO_X_DOS])
    tarjetas, piernas = _tarjetas_y_piernas(r)
    for x in (*tarjetas.values(), *piernas.values()):
        assert x["cuota_min"] == pytest.approx(_paga(1.08 / x["p"]))
    assert all(m["cuota_min_estimada"] is True for m in tarjetas.values())


def test_la_recalibracion_por_kpi_conserva_el_recargo_de_la_tarjeta():
    info = _analizar(TODAS, calibrado=False)["_info"]
    _calibrar_tarjetas(info, {"Más de 2.5": {"version": 3, "a": -0.10, "b": 0.90}}, CFG, perfil=PERFIL)
    t = {m["clave"]: m for m in info["mercados"]}["mas25"]
    assert t["p"] != t["p_original"] and t["cuota_min"] == pytest.approx(_paga(1.06 / t["p"]))
    assert t["cuota_min"] <= t["cuota_min_mostrar"] < t["cuota_min"] + 0.01


# ------------------------------------------------------------------ EV y marca de valor

@pytest.mark.parametrize("cuota, ev, valor", [
    (1.90, -0.05, False),
    (2.10, 0.05, False),            # EV positivo que no alcanza el 6%
    (2.14, 0.07, True),
])
def test_valor_exige_ev_sobre_el_umbral(cuota, ev, valor):
    x = _analizar({OVER: 0.50}, {OVER: _paga(cuota)}, calibrado=False)[OVER]
    assert x.ev == pytest.approx(ev) and x.valor is valor
    assert x.cuota_casa == _paga(cuota) and x.valor is (x.cuota_casa >= x.cuota_min)


def test_ninguna_jugada_con_ev_neto_bajo_su_umbral_sale_con_valor():
    con_valor = 0
    for i in range(6, 19):
        for k in range(40):
            p, cuota = i / 20, 1.03 + 0.11 * k
            x = _analizar({OVER: p}, {OVER: cuota}, calibrado=bool(k % 2)).get(OVER)
            if x is not None:                                                        # fuera quedan las que pagan menos de lo que se ofrece
                neto = p * cuota * PERFIL.factor - 1
                assert x.ev == pytest.approx(neto) and x.valor is (neto >= x.umbral)
                con_valor += x.valor
    assert con_valor > 50


def test_un_ev_muy_alto_se_mide_sin_impuestos(perfil):
    """Es una duda del dato (la cuota queda lejos de la probabilidad), no del dinero: no depende del perfil."""
    altas = _analizar({OVER: 0.50, "BTTS:si": 0.50}, {OVER: 2.42, "BTTS:si": 2.38})      # 21 % y 19 % sin impuestos
    assert (altas[OVER].ev_sospechoso, altas["BTTS:si"].ev_sospechoso) == (True, False)
    assert altas[OVER].ev == pytest.approx(0.1253 if perfil is MX else 0.21)


@pytest.mark.parametrize("cuota", [1.04, 1.07])
def test_una_cuota_que_ni_ganando_devuelve_lo_apostado_no_es_valor(cuota):
    cfg = CFG | {"sugerencias": CFG["sugerencias"] | {"cuota_justa_minima": 1.0}}
    x = _analizar({"OU:1.5:over": 0.96}, {"OU:1.5:over": cuota}, cfg=cfg)["OU:1.5:over"]
    assert x.valor is (x.ev >= x.umbral) and (PERFIL is SIN or (x.ev < 0 and x.valor is False))


def test_ev_igual_al_umbral_es_valor():
    cfg = copy.deepcopy(CFG)
    cfg["valor"]["umbral_edge"] = 0.0625                  # exacto en binario, igual que 0.53125 · 2 − 1
    x = _analizar({OVER: 0.53125}, {OVER: _paga(2.0)}, cfg=cfg)[OVER]
    assert x.ev == x.umbral == 0.0625 and x.valor is True


def test_sin_cuota_de_la_casa_no_hay_ev_ni_valor():
    x = _analizar({OVER: 0.50})[OVER]
    assert x.ev is None and x.cuota_casa is None and x.valor is False


def test_valor_exige_probabilidad_minima():
    # EV de 10% en los dos; solo pasa la que tiene al menos 30% de probabilidad
    r = _analizar({OVER: 0.25, "BTTS:si": 0.40}, {OVER: _paga(4.40), "BTTS:si": _paga(2.75)})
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
    _calibrar_tarjetas(info, subramas, CFG, perfil=PERFIL)
    assert info["mercados"] == antes and antes[0]["p"] == pytest.approx(0.50)


# ------------------------------------------------------------------ CRS y orden

def test_el_crs_solo_cambia_el_orden_por_la_confianza():
    """El CRS baja la confianza y con ella el puntaje; la p mostrada es la misma y ningún texto promete otro descuento."""
    por_alerta = {}
    for alerta, total in (("BAJA", 10), ("MEDIA", 50), ("ALTA", 80)):
        r = _analizar({OVER: 0.55}, crs_total=total, crs_alerta=alerta)
        por_alerta[alerta] = r["1X2:1"]
        assert not any("credibilidad" in x or "ordenar" in x for pierna in r["_info"]["_piernas"] for x in pierna.porque)
        assert "crs_factor" not in asdict(r["1X2:1"])
        assert any(x.startswith(f"CRS {total}") for x in r["1X2:1"].porque)
    assert {x.p for x in por_alerta.values()} == {0.50}
    assert por_alerta["BAJA"].puntaje > por_alerta["MEDIA"].puntaje > por_alerta["ALTA"].puntaje
    assert "factor_credibilidad" not in CFG["crs"]


# ------------------------------------------------------------------ un partido que ya empezó no se recomienda (R31)

class _Conn:
    """Conexión mínima para `sugerencias.panel`: la predicción 7, de la versión 3."""
    P = {"1X2:1": 0.62, "1X2:X": 0.22, "1X2:2": 0.16, OVER: 0.60}

    def execute(self, sql, params=None):
        if "FROM predicciones_seleccion" in sql:
            return _Filas({"prediccion_id": 7, "seleccion": s} | _fila(p) for s, p in self.P.items())
        return _Filas({"version_id": 3, "equipo_id": e, "peso_efectivo": 30.0} for e in (10, 20) if "SELECT version_id" in sql)


class _Filas(list):
    def fetchall(self):
        return self

    def fetchone(self):
        return self[0] if self else None


@pytest.mark.parametrize("minutos, estado, jugable", [(1, "programado", True), (0, "programado", False), (-11, "programado", False),
                                                      (-11, "en_juego", False), (90, "en_juego", False)])
def test_panel_no_recomienda_partido_iniciado(monkeypatch, minutos, estado, jugable):
    """El partido empieza a los `minutos` de la consulta. La fuente tarda en cambiar su estado: también decide la hora."""
    ahora = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)
    fila = _partido(inicio=ahora + timedelta(minutes=minutos), estado=estado, liga_id=1, arbitro=None, prediccion_id=7, version_id=3)
    casa = pd.DataFrame([{"casa": "manual", "seleccion": OVER, "cuota": _paga(2.0), "capturada_en": ahora - timedelta(minutes=12)}])
    monkeypatch.setattr(sugerencias, "_cargar", lambda conn, d: [fila])
    monkeypatch.setattr(sugerencias, "perfil_activo", lambda: PERFIL)
    monkeypatch.setattr(sugerencias, "panel_v3", lambda conn, d, zona: None)
    monkeypatch.setattr(sugerencias, "riesgo_del_favorito", lambda info, cfg: {"partido_id": info["partido_id"]})
    monkeypatch.setattr(sugerencias.repo, "tiene_tabla", lambda conn, nombre: False)
    monkeypatch.setattr(sugerencias.repo, "cuotas_vigentes", lambda conn, pid: casa)
    dia = fila["inicio"].astimezone(ZONA).date()
    pan = sugerencias.panel(_Conn(), CFG, dia, ahora)
    (p,) = pan["partidos"]
    assert p["prediccion"] and p["estado"] == ("programado" if jugable else "en_juego")      # sigue en el Diario, y dice que ya empezó
    assert [bool(pan[k]) for k in ("mejores", "valor", "rompe")] == [jugable] * 3
    assert bool(candidatos_de_panel(pan | {"rompe": []}, dia, ahora, CFG, perfil=PERFIL)) is jugable


@pytest.fixture
def tarjeta(monkeypatch):
    """`tarjeta(hace, inicia, **partido)`: la del panel, con cuotas de esos minutos por casa y el partido a `inicia` minutos."""
    ahora = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sugerencias, "panel_v3", lambda conn, d, zona: None)
    monkeypatch.setattr(sugerencias.repo, "tiene_tabla", lambda conn, nombre: False)

    def ver(hace: dict[str, int], inicia: int = 600, **partido):
        fila = _partido(inicio=ahora + timedelta(minutes=inicia), liga_id=1, arbitro=None, prediccion_id=7, version_id=3) | partido
        filas = [{"casa": c, "seleccion": s, "cuota": 2.0, "capturada_en": ahora - timedelta(minutes=m)} for c, m in hace.items() for s in ("1X2:1", OVER)]
        monkeypatch.setattr(sugerencias, "_cargar", lambda conn, d: [fila])
        monkeypatch.setattr(sugerencias.repo, "cuotas_vigentes", lambda conn, pid: pd.DataFrame(filas))
        return sugerencias.panel(_Conn(), CFG, fila["inicio"].astimezone(ZONA).date(), ahora)["partidos"][0]
    return ver


@pytest.mark.parametrize("hace, inicia, edad, texto, vencida", [
    ({"pinnacle": 40, "bet365": 200}, 600, 40, "cuotas de hace 40 min", False),        # la más reciente
    ({"pinnacle": 40}, 60, 40, "cuotas de hace 40 min", True),                         # cerca del inicio se les pide ser más nuevas
    ({"pinnacle": 200, "manual": 1}, 600, 200, "cuotas de hace 3 h", True),            # la capturada a mano no es la de la probabilidad
    ({"manual": 1}, 600, None, None, None), ({}, 600, None, None, None)])
def test_tarjeta_trae_edad_de_su_cuota(tarjeta, hace, inicia, edad, texto, vencida):
    p = tarjeta(hace, inicia)
    assert (p["edad_cuota_min"], p["cuota_texto"], p["cuota_vencida"]) == (edad, texto, vencida)
    empezado = tarjeta(hace, -5)
    assert (empezado["edad_cuota_min"], empezado["cuota_texto"], empezado["cuota_vencida"]) == (None, None, None)


@pytest.mark.parametrize("fuente, etapa, alerta", [("Cuotas", "cuotas", "Cuotas vencidas: las últimas son de hace 2 h."),
                                                   ("Resultados", "resultados_xg", "Datos atrasados: Resultados (hace 2 h)."), ("Lesiones", "lesiones", "Datos atrasados: Lesiones (hace 2 h).")])
def test_alerta_de_cuotas_vencidas_por_fuente(monkeypatch, fuente, etapa, alerta):
    """Cada fuente vence con su propio límite."""
    ahora, cfg = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc), copy.deepcopy(CFG)
    monkeypatch.setattr(frescura, "_ultimas", lambda conn: dict.fromkeys(frescura.ETIQUETA_FUENTE, ahora - timedelta(minutes=120)))
    for minutos, sale in ((119, True), (120, False)):
        cfg["frescura"]["umbral_min"] = {"resultados_xg": 9999, "lesiones": 9999, "cuotas": 9999} | {etapa: minutos}
        estado, alertas = frescura.fuentes(_Conn(), cfg, ahora)
        assert alertas == ([alerta] if sale else []) and [k for k, v in estado.items() if v["vencida"]] == ([fuente] if sale else [])
