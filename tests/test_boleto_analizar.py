"""«Analizar mi boleto»: se calcula con la p de decisión, el dinero va después de impuestos y el stake solo sale si hay ventaja medible.

PostgreSQL real con el mundo sintético. `_predecir` agrega a un partido una predicción más nueva, con las probabilidades del modelo y del
mercado que pide cada prueba."""
from __future__ import annotations

import dataclasses
import math
import types
from datetime import timedelta

import numpy as np
import pytest

from golmodel.integracion import benchmark as bm
from golmodel.integracion import candidatas as cd
from golmodel.modelos import incertidumbre as inc
from golmodel.modelos import selecciones_modelo as sm
from golmodel.modelos.combinacion import matriz_mercado
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import CONDICIONES, PUSH, probabilidad
from golmodel.momios import momio_minimo
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_v2 as dv2
from golmodel.servicios import boleto as bo
from golmodel.servicios import prediccion as pr
from golmodel.servicios import pronostico_selecciones as nac
from golmodel.servicios import sugerencias as sg
from golmodel.servicios import vistas
from tests.impuestos import MX, despliegue_sin_impuestos
from tests.test_boleto import _clonar_a_mercado, _momento, _partidos
from tests.test_integracion import cadenas, cargado, cfg, dsn, mundo  # noqa: F401
from tests.test_integracion_benchmark import bd, con  # noqa: F401
from tests.test_integracion_candidatas import _dia, poblada  # noqa: F401
from tests.test_tickets import _cfg

RHO = -0.04
UMBRAL = 0.05                                    # umbral_ev_cons_ticket
SIN_VENTAJA = "sin ventaja medible: la probabilidad es la del mercado"


def _mercado(local, empate, over=0.52):
    """1X2 y Más de 2.5 sin margen, con sus derivadas directas (doble oportunidad y Menos de 2.5)."""
    visita = 1.0 - local - empate
    return {"1X2:1": local, "1X2:X": empate, "1X2:2": visita, "OU:2.5:over": over, "OU:2.5:under": 1.0 - over,
            "DC:1X": local + empate, "DC:X2": empate + visita, "DC:12": local + visita}


MODELO, MERCADO = _mercado(0.525, 0.25), _mercado(0.349, 0.27)


def _predecir(con, pid, modelo, mercado, *, alpha=0.0, con_matriz=True, creada=None):
    """Predicción nueva del partido. `mercado` None: ninguna casa lo cotiza. `con_matriz` False: hay cuotas, pero sus λ no ajustan.
    `creada`: cuándo se hizo (si falta, a la hora de la que ya tenía). Devuelve (matriz del modelo, matriz del mercado)."""
    m = matriz_mercado(modelo, RHO).matriz
    mm = matriz_mercado(mercado, RHO).matriz if mercado else None
    lam = (mm.lambda_local, mm.lambda_visitante) if mm is not None and con_matriz else (None, None)
    nuevos = {"lambda_local": m.lambda_local, "lambda_visitante": m.lambda_visitante, "rho": RHO, "matriz": m.aplanada(), "matriz_crs": None,
              "lambda_mercado_local": lam[0], "lambda_mercado_visitante": lam[1],
              **({"creada_en": creada} if creada else {})}
    cols = [r["column_name"] for r in con.execute("""SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema()
                                                     AND table_name = 'predicciones' AND column_name <> 'id' ORDER BY ordinal_position""")]
    vieja = cd._prediccion(con, pid, _momento())["id"]
    nueva = con.execute(f"""INSERT INTO predicciones ({', '.join(cols)}) SELECT {', '.join('%s' if c in nuevos else c for c in cols)}
                            FROM predicciones WHERE id = %s RETURNING id""", [nuevos[c] for c in cols if c in nuevos] + [vieja]).fetchone()["id"]
    for s in CONDICIONES:
        p_mod, p_mk = probabilidad(m, s), (mercado or {}).get(s)
        con.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_push, p_mercado,
                           metodo_devig, p_mercado_consenso, alpha, alpha_calibrado, p_adj) VALUES (%s, %s, 'produccion', %s, %s, 0, %s, %s, false, %s, false, %s)""",
                    (nueva, s, p_mod, p_mod, p_mk, None if p_mk is None else "shin", alpha, None if p_mk is None else alpha * p_mod + (1 - alpha) * p_mk))
    return m, mm


def _analizar(con, cfg, legs, cuota_total=None, **kw):  # noqa: F811
    return bo.analizar(con, cfg, _cfg(), _momento(), legs, cuota_total=cuota_total, **kw)


def _leg(p, sel="1X2:1", cuota=None):
    return {"partido_id": p["id"], "seleccion": sel, "cuota": cuota}


def _motor(con, piernas):
    """La conjunta del motor de dependencia llamado aparte: [(partido, λ local, λ visitante, selecciones)]."""
    ver, semilla = bm.resolver_version(con, _momento(), _cfg()), int(_momento().strftime("%Y%m%d"))
    armadas = []
    for p, ll, lv, sels in piernas:
        equipos = con.execute("SELECT local_id, visitante_id FROM partidos WHERE id = %s", (p["id"],)).fetchone()
        pesos = cd._pesos(con, cd._prediccion(con, p["id"], _momento())["version_id"], list(equipos.values()))
        armadas.append(dep.Pierna(p["id"], p["liga"], ll, lv, RHO, sels, *(inc.tau_idiosincratico(ver.c_global, pesos[e]) for e in equipos.values())))
    return dep.probabilidad_conjunta(armadas, inc.FactorSamplerJerarquico(sigma_g=float(ver.sigma_g), sigma_liga=ver.sigma_liga), _cfg(), semilla)


def _sin_stake(c, motivo):
    assert c["stake_referencia_u"] == 0 and motivo in c["stake_motivo"], c.get("stake_motivo")


# ------------------------------------------------------------------ la p de decisión
def test_boleto_una_pierna_usa_p_de_decision(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _, mm = _predecir(con, p["id"], MODELO, MERCADO)
    r = _analizar(con, cfg, [_leg(p, cuota=2.72)], 2.72)
    c, f = r["conjunta"], r["piernas"][0]
    assert abs(c["p_media"] - 0.349) < 0.02 and c["stake_referencia_u"] == 0
    assert f["p_mostrar"] == pytest.approx(0.349) and f["p_modelo"] == pytest.approx(0.525, abs=0.01)
    assert c["p_independencia"] == pytest.approx(f["p_mostrar"])                          # la tabla y la conjunta hablan de la misma probabilidad
    ref = _motor(con, [(p, mm.lambda_local, mm.lambda_visitante, ("1X2:1",))])
    assert c["p_conservadora"] == pytest.approx(ref.p_conservadora * 0.349 / ref.p_independencia)


def test_boleto_sin_stake_cuando_solo_el_modelo_ve_valor(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], _mercado(0.60, 0.22), _mercado(0.50, 0.26))
    c = _analizar(con, cfg, [_leg(p, cuota=2.30)], 2.30)["conjunta"]
    assert c["ev_media"] > 0                                                              # la media sí es positiva: el stake no sale de ahí
    _sin_stake(c, SIN_VENTAJA)


def test_con_alfa_mayor_que_cero_la_conjunta_sigue_a_p_adj(con, cfg):  # noqa: F811
    ps = _partidos(con, _dia(con))[:2]
    for p in ps:
        _predecir(con, p["id"], MODELO, MERCADO, alpha=0.4)
    r = _analizar(con, cfg, [_leg(p, cuota=2.72) for p in ps], 7.0)
    mezcla = 0.4 * r["piernas"][0]["p_modelo"] + 0.6 * 0.349
    assert all(f["p_mostrar"] == pytest.approx(mezcla) for f in r["piernas"])
    assert r["conjunta"]["p_independencia"] == pytest.approx(mezcla ** 2)
    assert r["conjunta"]["stake_motivo"] == "sin ventaja medible"                         # aquí la probabilidad no es solo la del mercado


def test_dos_selecciones_del_mismo_partido_suman_celdas_del_mercado(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _, mm = _predecir(con, p["id"], MODELO, MERCADO)
    r = _analizar(con, cfg, [_leg(p), _leg(p, "OU:2.5:over")], 5.0)
    celdas = float(mm.p[CONDICIONES["1X2:1"](*np.indices(mm.p.shape)) & CONDICIONES["OU:2.5:over"](*np.indices(mm.p.shape))].sum())
    assert r["piernas"][0]["p_mostrar"] == pytest.approx(celdas) == pytest.approx(r["conjunta"]["p_independencia"])
    assert celdas != pytest.approx(0.349 * 0.52, abs=0.01)                                # no es el producto


def test_las_lineas_extra_usan_la_matriz_del_mercado(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _, mm = _predecir(con, p["id"], _mercado(0.525, 0.25, 0.70), _mercado(0.349, 0.27, 0.45))
    r = _analizar(con, cfg, [_leg(p, "OU:4.5:over", 9.0)], 9.0)
    i, j = np.indices(mm.p.shape)
    assert r["piernas"][0]["p_mostrar"] == pytest.approx(float(mm.p[(i + j) > 4.5].sum())) == pytest.approx(r["completo"]["p_media"])
    assert "modelo" not in r["piernas"][0]["nota"].replace("modelo de dependencia", "")


def test_lo_que_se_sugiere_cambiar_tambien_va_con_la_p_de_decision(con, cfg):  # noqa: F811
    ps = _partidos(con, _dia(con))[:2]
    for p in ps:
        _predecir(con, p["id"], MODELO, MERCADO)
    c = _analizar(con, cfg, [_leg(p, cuota=2.72) for p in ps], 7.0)["conjunta"]
    bajar = [s for s in c["sugerencias"] if s["tipo"] == "bajar"]
    assert bajar and all(s["a"] == "DC:1X" and s["p_pierna_antes"] == pytest.approx(0.349) and s["p_pierna_despues"] == pytest.approx(0.619) for s in bajar)
    assert all(abs(x["p_media"] - 0.349) < 0.02 for x in c["sin_cada_partido"])


def test_las_alternativas_del_bloque_independiente_salen_del_mercado(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _, mm = _predecir(con, p["id"], _mercado(0.525, 0.25, 0.70), _mercado(0.349, 0.27, 0.45))
    i, j = np.indices(mm.p.shape)
    sug = _analizar(con, cfg, [_leg(p, "OU:4.5:over", 9.0)], 9.0)["independiente"]["sugerencias"]
    espera = {f"OU:{ln}:over": float(mm.p[(i + j) > ln].sum()) for ln in (0.5, 1.5, 3.5)} | {"OU:2.5:over": 0.45}      # la 2.5 se cotiza sola: la suya
    assert {s["a"]: s["p_pierna_despues"] for s in sug if s["tipo"] == "bajar"} == pytest.approx(espera)


# ------------------------------------------------------------------ la misma p que el Diario, en clubes y en selecciones nacionales
CATALOGO = [s for s in CONDICIONES if s not in PUSH]
NACIONAL = _mercado(0.46, 0.27, 0.50)
LAM_PROPIO = (2.1, 0.7)                          # λ del modelo propio de selecciones
CELDAS = {"1X2:1": lambda i, j: i > j, "BTTS:si": lambda i, j: (i > 0) & (j > 0), "BTTS:no": lambda i, j: (i == 0) | (j == 0), "OU:2.5:over": lambda i, j: i + j > 2,
          "OU:0.5:over": lambda i, j: i + j > 0, "OU:4.5:under": lambda i, j: i + j < 5}


def test_una_alternativa_sin_p_de_decision_se_salta_en_el_bloque_independiente():
    sel, (sin_p, *otras) = next((k, v) for k, v in bo.ESCALERA_IND.items() if len(v) > 1)
    fila = {"partido": "A vs B", "p_mostrar": 0.5, "selecciones": [sel]}
    bloque, _ = bo._bloque_independiente([(fila, lambda s: None if s == (sin_p,) else 0.6)], None, None, perfil=MX)
    assert [x["a"] for x in bloque["sugerencias"] if x["tipo"] == "bajar"] == otras[:bo.MAX_SUGERENCIAS - 1]


def _celdas(m, *sels):
    i, j = np.indices(m.p.shape)
    return float(m.p[np.logical_and.reduce([CELDAS[s](i, j) for s in sels])].sum())


def _despues(con):
    """Un momento posterior a toda predicción guardada: la que se haga entonces es la última, sin empates."""
    return con.execute("SELECT max(creada_en) AS t FROM predicciones").fetchone()["t"] + timedelta(seconds=1)


def _nacional(con, cfg, monkeypatch, *, alpha=0.35, activo=True, mercado=NACIONAL):  # noqa: F811
    """Partido de selecciones nacionales calculado por `construir_mercado`, como en producción. A mano van solo las cuotas sin margen y las λ del
    modelo propio. Devuelve (partido, configuración, momento, matriz del modelo propio, matriz del mercado)."""
    c = {**cfg, "selecciones_modelo": {**cfg["selecciones_modelo"], "activo": activo, "alpha": alpha}}
    pid, t = _clonar_a_mercado(con, _partidos(con, _dia(con))[1], 7), _despues(con)
    p = con.execute("""SELECT p.*, el.nombre AS local, ev.nombre AS visitante, 'MK:soccer_uefa_nations_league' AS liga FROM partidos p
                       JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id WHERE p.id = %s""", (pid,)).fetchone()
    propio = types.SimpleNamespace(rho=RHO, tiene=lambda e: True, lambdas=lambda *a, **k: LAM_PROPIO,
                                   peso_efectivo={sm.nombre_canonico(p[x]): 1e6 for x in ("local", "visitante")})
    monkeypatch.setattr(nac, "modelo_del_dia", lambda *a, **k: propio)
    monkeypatch.setitem(nac._CACHE, "clima", object())                                    # sin red: estos equipos no tienen sede
    monkeypatch.setattr(pr, "probs_mercado", lambda *a: (dict(mercado), set(), {}))
    version = con.execute("SELECT version_id FROM predicciones WHERE partido_id = %s", (pid,)).fetchone()["version_id"]
    hecha = pr.construir_mercado(con, c, types.SimpleNamespace(rho=RHO), version, p, t)
    pred = cd._prediccion(con, pid, t)
    assert pred["id"] == hecha
    return p, c, t, matriz_marcadores(*LAM_PROPIO, RHO), matriz_marcadores(pred["lambda_mercado_local"], pred["lambda_mercado_visitante"], RHO)


def _diario(con, cfg, p, t):  # noqa: F811
    """{selección: probabilidad con la que el Diario saca su cuota justa}."""
    partido = next(x for x in vistas.dia(con, cfg, _dia(con), t) if x["partido_id"] == p["id"])
    return {m["seleccion"]: 1 / m["cuota_justa"] for m in partido["mercados"]}


@pytest.mark.parametrize("alpha", [0.0, 0.35])
@pytest.mark.parametrize("de", ["clubes", "selecciones"])
def test_cada_pierna_del_catalogo_lleva_la_p_del_diario(con, cfg, monkeypatch, de, alpha):  # noqa: F811
    if de == "clubes":
        p, c, t = _partidos(con, _dia(con))[0], cfg, _despues(con)
        _predecir(con, p["id"], MODELO, MERCADO, alpha=alpha, creada=t)
    else:
        p, c, t, *_ = _nacional(con, cfg, monkeypatch, alpha=alpha)
    diario = _diario(con, c, p, t)
    assert set(CATALOGO) <= set(diario)
    for s in CATALOGO:
        r = bo.analizar(con, c, _cfg(), t, [_leg(p, s, 2.10)], cuota_total=2.10)
        assert r["piernas"][0]["p_mostrar"] == pytest.approx(diario[s], rel=1e-9), s
        boleto = r["conjunta"]["p_independencia"] if de == "clubes" else r["completo"]["p_media"]
        assert boleto == pytest.approx(diario[s], rel=1e-9), s                            # la del boleto es la misma que la de su única pierna


def test_en_selecciones_nacionales_la_mezcla_es_de_probabilidades(con, cfg, monkeypatch):  # noqa: F811
    p, c, t, mod, mk = _nacional(con, cfg, monkeypatch)
    diario = _diario(con, c, p, t)

    def boleto(*sels):
        r = bo.analizar(con, c, _cfg(), t, [_leg(p, s, 2.10) for s in sels], cuota_total=2.10)
        assert r["completo"]["p_media"] == pytest.approx(r["piernas"][0]["p_mostrar"])
        return r["piernas"][0]["p_mostrar"]
    assert boleto("1X2:1") == pytest.approx(0.35 * _celdas(mod, "1X2:1") + 0.65 * 0.46)
    for sels in (("BTTS:si",), ("OU:0.5:over",), ("OU:4.5:under",), ("1X2:1", "BTTS:no"), ("1X2:1", "OU:2.5:over"), ("1X2:1", "OU:4.5:under")):
        assert boleto(*sels) == pytest.approx(0.35 * _celdas(mod, *sels) + 0.65 * _celdas(mk, *sels)), sels
    assert boleto("1X2:1", "BTTS:si") + boleto("1X2:1", "BTTS:no") == pytest.approx(diario["1X2:1"], abs=0.015)      # las dos partes suman la de una sola


@pytest.mark.parametrize("activo", [False, True])
def test_en_solo_mercado_la_cuota_directa_manda_sobre_la_matriz(con, cfg, monkeypatch, activo):  # noqa: F811
    p, c, t, mod, mk = _nacional(con, cfg, monkeypatch, activo=activo, mercado={**NACIONAL, "BTTS:si": 0.62, "BTTS:no": 0.38})
    a = 0.35 if activo else 0.0
    f = bo.analizar(con, c, _cfg(), t, [_leg(p, "BTTS:si", 2.10)])["piernas"][0]
    assert f["p_mostrar"] == pytest.approx(a * _celdas(mod, "BTTS:si") + (1 - a) * 0.62)
    assert abs(_celdas(mk, "BTTS:si") - 0.62) > 0.05                                      # con la matriz saldría otra


@pytest.mark.parametrize("alpha, activo", [(0.35, True), (0.2, True), (0.0, True), (0.35, False)])
@pytest.mark.parametrize("sel", ["1X2:1", "OU:4.5:under"])
def test_la_nota_dice_de_donde_sale_la_probabilidad_igual_que_el_diario(con, cfg, monkeypatch, alpha, activo, sel):  # noqa: F811
    p, c, t, mod, mk = _nacional(con, cfg, monkeypatch, alpha=alpha, activo=activo)
    rotulo = next(x for x in sg.panel(con, c, _dia(con), t)["partidos"] if x["partido_id"] == p["id"])["fuente"]
    f = bo.analizar(con, c, _cfg(), t, [_leg(p, sel, 2.10)], cuota_total=2.10)["piernas"][0]
    de_las_casas = 0.46 if sel == "1X2:1" else _celdas(mk, sel)
    if activo and alpha:
        assert rotulo == f"modelo propio {alpha:.0%} + mercado {1 - alpha:.0%}"
        assert rotulo in f["nota"] and f["fuente"] == rotulo and "probabilidad de las casas" not in f["nota"] and "sin modelo" not in f["nota"]
        assert f["p_mostrar"] == pytest.approx(alpha * _celdas(mod, sel) + (1 - alpha) * de_las_casas) and abs(f["p_mostrar"] - de_las_casas) > 0.002
    else:
        assert f["nota"].startswith("Solo mercado: probabilidad de las casas (sin margen), sin modelo propio.") and f["fuente"] is None
        assert f["p_mostrar"] == pytest.approx(de_las_casas)


@pytest.mark.parametrize("alpha, sels, origen, texto", [
    (0.0, ("1X2:1",), "mercado", "mercado"), (0.2, ("1X2:1",), "mercado", "mercado 80% · modelo 20%"),
    (0.0, ("1X2:1", "OU:2.5:over"), "derivada", "derivada del mercado"), (0.2, ("1X2:1", "OU:2.5:over"), "derivada", "derivada: mercado 80% · modelo 20%"),
    (0.0, ("OU:4.5:over",), "derivada", "derivada del mercado")])
def test_cada_pierna_dice_el_origen_de_su_probabilidad(con, cfg, alpha, sels, origen, texto):  # noqa: F811
    p, t = _partidos(con, _dia(con))[0], _despues(con)
    _predecir(con, p["id"], MODELO, MERCADO, alpha=alpha, creada=t)
    r = bo.analizar(con, cfg, _cfg(), t, [_leg(p, x, 2.10) for x in sels], cuota_total=3.0)
    f = r["piernas"][0]
    assert (f["origen"], f["origen_texto"]) == (origen, texto)
    cambios = [x for b in (r["conjunta"], r["independiente"]) if b for x in b["sugerencias"] if x["tipo"] == "bajar"]
    assert (cambios or len(sels) > 1) and all(x["origen"] in ("mercado", "derivada") and x["origen_texto"] for x in cambios)


def test_una_pierna_de_selecciones_dice_cuanto_pesa_el_modelo(con, cfg, monkeypatch):  # noqa: F811
    p, c, t, *_ = _nacional(con, cfg, monkeypatch, alpha=0.35)
    de = {s: bo.analizar(con, c, _cfg(), t, [_leg(p, s, 2.10)])["piernas"][0]["origen_texto"] for s in ("1X2:1", "OU:4.5:under")}
    assert de == {"1X2:1": "mercado 65% · modelo 35%", "OU:4.5:under": "derivada: mercado 65% · modelo 35%"}


@pytest.mark.parametrize("de_consenso", ["1X2:1", "OU:2.5:over"])
def test_una_pierna_sin_la_casa_de_referencia_lo_dice(de_consenso):
    """La de una selección con precio, por su precio; la derivada, por los precios de los que sale."""
    filas = {s: {"p_adj": 0.5, "alpha": 0.0, "p_mercado_consenso": s == de_consenso} for s in ("1X2:1", "OU:2.5:over")}
    de = {s: bo._origen(s, sels=filas, cfg={"mercado": {"alpha_por_defecto": 0.0}}, alpha_extra=0.0)["origen_texto"]
          for s in (("1X2:1",), ("OU:2.5:over",), ("1X2:1", "OU:2.5:over"), ("OU:4.5:under",), ("BTTS:si",))}
    assert de == {("1X2:1",): "mercado" + ", sin Pinnacle" * (de_consenso == "1X2:1"), ("OU:2.5:over",): "mercado" + ", sin Pinnacle" * (de_consenso == "OU:2.5:over"),
                  **{s: "derivada del mercado, sin Pinnacle" for s in (("1X2:1", "OU:2.5:over"), ("OU:4.5:under",), ("BTTS:si",))}}


def test_una_linea_fuera_del_catalogo_no_dice_que_es_solo_de_las_casas_si_pesa_el_modelo(con, cfg):  # noqa: F811
    p, t = _partidos(con, _dia(con))[0], _despues(con)
    _predecir(con, p["id"], MODELO, MERCADO, creada=t)
    def pierna(alpha):
        c = {**cfg, "mercado": {**cfg["mercado"], "alpha_por_defecto": alpha}}
        return bo.analizar(con, c, _cfg(), t, [_leg(p, "OU:4.5:under", 1.20)])["piernas"][0]
    solo, mezcla = pierna(0.0), pierna(0.2)
    assert "sacada de las cuotas de las casas (sin margen)" in solo["nota"] and solo["fuente"] is None
    assert "mercado 80% · modelo 20%" in mezcla["nota"] and "sacada de las cuotas" not in mezcla["nota"] and "modelo 20%" in mezcla["fuente"]


# ------------------------------------------------------------------ sin matriz de mercado y sin mercado
def test_matriz_no_usable_reescala_la_conjunta(con, cfg):  # noqa: F811
    ps = _partidos(con, _dia(con))[:2]
    ms = [_predecir(con, p["id"], MODELO, MERCADO, con_matriz=False)[0] for p in ps]
    c = _analizar(con, cfg, [_leg(p, cuota=9.0) for p in ps], 81.0)["conjunta"]
    ref = _motor(con, [(p, m.lambda_local, m.lambda_visitante, ("1X2:1",)) for p, m in zip(ps, ms)])
    k = math.prod(0.349 / probabilidad(m, "1X2:1") for m in ms)
    assert k < 0.5
    for campo in ("p_media", "p_conservadora", "p_independencia"):
        assert c[campo] == pytest.approx(getattr(ref, campo) * k), campo
    assert c["ic"] == pytest.approx([x * k for x in ref.ic]) and c["lift"] == pytest.approx(ref.lift)
    assert c["ev_conservador"] > UMBRAL                                                   # con esa cuota habría stake si se conociera la matriz
    _sin_stake(c, "no alcanzan para la matriz de mercado")


def test_sin_cada_partido_tambien_va_al_nivel_de_p_adj(con, cfg):  # noqa: F811
    ps, locales = _partidos(con, _dia(con))[:2], (0.349, 0.45)
    ms = [_predecir(con, p["id"], MODELO, _mercado(x, 0.27), con_matriz=False)[0] for p, x in zip(ps, locales)]
    c = _analizar(con, cfg, [_leg(p, cuota=9.0) for p in ps], 81.0)["conjunta"]
    for x, queda in zip(c["sin_cada_partido"], (1, 0)):                                   # al quitar uno queda el otro
        m = ms[queda]
        ref, k = _motor(con, [(ps[queda], m.lambda_local, m.lambda_visitante, ("1X2:1",))]), locales[queda] / probabilidad(m, "1X2:1")
        assert k < 0.9 and x["p_media"] == pytest.approx(ref.p_media * k) and x["p_conservadora"] == pytest.approx(ref.p_conservadora * k)
        assert x["ev_conservador"] == pytest.approx(x["p_conservadora"] * 9.0 * 0.93 - 1) and x["sube_x"] == pytest.approx(x["p_conservadora"] / c["p_conservadora"])


def test_reescalar_nunca_da_una_probabilidad_mayor_que_uno(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], _mercado(0.45, 0.28), _mercado(0.97, 0.02, 0.8), con_matriz=False)
    c = _analizar(con, cfg, [_leg(p, cuota=1.5)], 1.5)["conjunta"]
    assert 0 < c["p_conservadora"] <= c["p_media"] <= 1 and c["ic"][1] <= 1


@pytest.mark.parametrize("sels, con_casas", [(("OU:1.5:over",), False), (("1X2:1",), False), (("OU:4.5:under",), False), (("OU:1.5:over",), True),
                                             (("1X2:1", "OU:2.5:over"), True), (("OU:4.5:under",), True)])
def test_sin_p_de_decision_no_hay_ev_ni_stake(con, cfg, sels, con_casas):  # noqa: F811
    """Sin casas que lo coticen, o sin matriz para una selección que no se cotiza sola, el modelo no la sustituye."""
    a, b = _partidos(con, _dia(con))[:2]
    _predecir(con, a["id"], MODELO, MERCADO if con_casas else None, con_matriz=False)
    solo = _analizar(con, cfg, [_leg(a, s, 9.0) for s in sels], 9.0)
    f = solo["piernas"][0]
    assert f["estado"] == "sin_mercado" and "Actualizar solo cuotas" in f["motivo"] and f["p_mostrar"] is None
    assert solo["conjunta"] is None and solo["independiente"] is None and solo["completo"] is None
    _predecir(con, b["id"], MODELO, MERCADO)
    c = _analizar(con, cfg, [*[_leg(a, s, 9.0) for s in sels], _leg(b, cuota=9.0)], 50.0)["conjunta"]
    assert c["n_partidos"] == 1 and c["cuota_total"] == 9.0 and c["ev_conservador"] > UMBRAL
    _sin_stake(c, "solo se calculó una parte de tu boleto")


# ------------------------------------------------------------------ dinero después de impuestos
def _minima_hacia_arriba(x, exacta):
    """Los tres campos de toda cuota mínima: la exacta, que sigue también en su campo de siempre, y las dos que se pintan."""
    assert (x["cuota_min"], x["cuota_min_mostrar"], x["momio_min"]) == (exacta, *momio_minimo(exacta))
    assert exacta <= x["cuota_min_mostrar"] < exacta + 0.01


@pytest.mark.parametrize("p, exacta, mostrar, momio", [(0.5109, 2.1047, 2.11, 111), (0.37, 2.9061, 2.91, 191), (0.8, 1.3441, 1.35, -290)])
def test_la_minima_del_boleto_completo_se_muestra_hacia_arriba(p, exacta, mostrar, momio):
    fila = {"partido": "A vs B", "p_mostrar": p, "selecciones": ["1X2:1", "OU:1.5:over"]}
    _, cm = bo._bloque_independiente([(fila, None)], None, None, perfil=MX)
    assert cm["cuota_justa"] == pytest.approx(exacta, abs=1e-4) and (cm["cuota_min_mostrar"], cm["momio_min"]) == (mostrar, momio)
    assert p * 0.93 * cm["cuota_min_mostrar"] >= 1                                        # a la cuota que se lee, no se pierde


def test_el_impuesto_va_una_vez_sobre_el_pago_del_boleto(con, cfg, monkeypatch, tmp_path):  # noqa: F811
    ps = _partidos(con, _dia(con))[:3]
    for p in ps:
        _predecir(con, p["id"], MODELO, MERCADO)
    legs = [_leg(p, cuota=2.5) for p in ps]
    r = _analizar(con, cfg, legs, 15.0)
    c = r["conjunta"]
    assert c["ev_media"] == pytest.approx(c["p_media"] * 15.0 * 0.93 - 1) and c["ev_conservador"] == pytest.approx(c["p_conservadora"] * 15.0 * 0.93 - 1)
    assert c["cuota_justa_conservadora"] == pytest.approx(1 / c["p_conservadora"] / 0.93)
    _minima_hacia_arriba(c, c["cuota_justa_conservadora"])
    assert all(x["cuota"] == pytest.approx(6.0) and x["ev_conservador"] == pytest.approx(x["p_conservadora"] * 6.0 * 0.93 - 1) for x in c["sin_cada_partido"])
    cm = r["completo"]
    assert cm is None                                                                     # todo va por el motor V3: no hay resumen aproximado
    assert all(f["cuota_justa"] == pytest.approx(1 / 0.349) for f in r["piernas"])         # la de una selección no lleva impuesto: va sobre el boleto
    dichos = [a for a in r["avisos"] if "impuestos" in a]
    assert len(dichos) == 1 and "ya descuentan los impuestos" in dichos[0] and "una sola vez" in dichos[0]
    assert dichos[0].split("antes de impuestos")[0].endswith("La cuota justa de cada selección va ") and dichos[0].count("antes de impuestos") == 1
    despliegue_sin_impuestos(monkeypatch, tmp_path)
    c = _analizar(con, cfg, legs, 15.0)["conjunta"]
    assert c["ev_media"] == pytest.approx(c["p_media"] * 15.0 - 1) and c["cuota_justa_conservadora"] == pytest.approx(1 / c["p_conservadora"])


def test_el_resumen_aproximado_tambien_va_despues_de_impuestos(con, cfg):  # noqa: F811
    ps = _partidos(con, _dia(con))
    _predecir(con, ps[0]["id"], MODELO, MERCADO)
    mk = _clonar_a_mercado(con, ps[1], 1)
    r = _analizar(con, cfg, [_leg(ps[0], cuota=9.0), {"partido_id": mk, "seleccion": "OU:1.5:over", "cuota": 1.3}], 11.7)
    c, cm = r["conjunta"], r["completo"]
    assert cm["ev_media"] == pytest.approx(cm["p_media"] * 11.7 * 0.93 - 1) and cm["ev_conservador"] == pytest.approx(cm["p_conservadora"] * 11.7 * 0.93 - 1)
    assert cm["cuota_justa"] == pytest.approx(1 / cm["p_media"] / 0.93) and c["ev_conservador"] > UMBRAL
    _minima_hacia_arriba(cm, cm["cuota_justa"])
    _minima_hacia_arriba(c, c["cuota_justa_conservadora"])
    _sin_stake(c, "solo se calculó una parte de tu boleto")                                # el bloque V3 no es el boleto que se apuesta


# ------------------------------------------------------------------ el stake de referencia
def _cuota_para_ev(c, ev):
    return (1 + ev) / c["p_conservadora"] / 0.93


def test_sin_ventaja_lo_dice(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], MODELO, MERCADO)
    c = _analizar(con, cfg, [_leg(p, cuota=2.72)], 2.72)["conjunta"]
    assert c["ev_conservador"] < 0
    _sin_stake(c, SIN_VENTAJA)
    for ev in (0.001, UMBRAL - 0.001):                                                    # positivo, pero sin llegar al umbral
        q = _cuota_para_ev(c, ev)
        x = _analizar(con, cfg, [_leg(p, cuota=q)], q)["conjunta"]
        assert x["ev_conservador"] == pytest.approx(ev)
        _sin_stake(x, SIN_VENTAJA)


def test_si_la_casa_paga_mas_que_el_mercado_el_stake_sale_de_lo_neto(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], MODELO, MERCADO)
    base = _analizar(con, cfg, [_leg(p, cuota=2.72)], 2.72)["conjunta"]
    q = _cuota_para_ev(base, UMBRAL + 0.001)
    c = _analizar(con, cfg, [_leg(p, cuota=q)], q)["conjunta"]
    neta, pc = q * 0.93, c["p_conservadora"]
    kelly = (pc * (neta - 1) - (1 - pc)) / (neta - 1)
    b = _cfg()["bankroll"]
    assert 0 < c["stake_referencia_u"] == pytest.approx(min(b["kelly_fraccion_parlay"] * kelly / b["unidad_pct_banca"], b["stake_max_parlay_u"]), abs=1e-3)
    assert c["stake_motivo"] is None


def test_sin_cuota_no_hay_ev_ni_stake(con, cfg):  # noqa: F811
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], MODELO, MERCADO)
    c = _analizar(con, cfg, [_leg(p)])["conjunta"]
    assert not {"ev_media", "ev_conservador", "stake_referencia_u", "stake_motivo", "cuota_total"} & set(c)


# ------------------------------------------------------------------ lo que se dice en pantalla
@pytest.mark.parametrize("sigma_g, sigma_liga, medida", [(0.0, 0.0, False), (0.0, {"EPL": 0.0}, False), (0.05, 0.0, True), (0.0, {"EPL": 0.05}, True), (0.0, 0.05, True)])
def test_dice_si_la_dependencia_esta_medida(con, cfg, monkeypatch, sigma_g, sigma_liga, medida):  # noqa: F811
    real = bm.resolver_version
    monkeypatch.setattr(bm, "resolver_version", lambda *a, **k: dataclasses.replace(real(*a, **k), sigma_g=sigma_g, sigma_liga=sigma_liga))
    p = _partidos(con, _dia(con))[0]
    _predecir(con, p["id"], MODELO, MERCADO)
    assert _analizar(con, cfg, [_leg(p)])["conjunta"]["dependencia_medida"] is medida


def _con_ancho(con, cfg, monkeypatch, legs, cuota=None, *, activo=True, **version):  # noqa: F811
    """La conjunta del boleto con otra versión de calibración y con el ancho nuevo activo o en sombra."""
    v = dataclasses.replace(bm.version_provisional(_cfg(), _momento()), **version)
    monkeypatch.setattr(bm, "resolver_version", lambda *a, **k: v)
    return bo.analizar(con, cfg, dv2.en_activo(_cfg()) if activo else _cfg(), _momento(), legs, cuota_total=cuota)["conjunta"]


def test_en_activo_y_sin_factores_compartidos_la_conjunta_es_la_de_partidos_independientes(con, cfg, monkeypatch):  # noqa: F811
    """Cinco «Más de 2.5»: la incertidumbre de cada partido ensancha el rango, pero no sube la probabilidad ni sale como dependencia."""
    ps = _partidos(con, _dia(con))[:5]
    for p in ps:
        _predecir(con, p["id"], MODELO, MERCADO)
    c = _con_ancho(con, cfg, monkeypatch, [_leg(p, "OU:2.5:over", 1.85) for p in ps], 1.85 ** 5)
    assert c["n_partidos"] == 5 and c["p_media"] == c["p_independencia"] == pytest.approx(0.52 ** 5, rel=1e-3)
    assert c["lift"] == 1.0 and not c["dependencia_medida"] and c["ic"][0] < c["p_conservadora"] < c["p_media"] < c["ic"][1]
    assert c["ev_media"] < 0                                                              # a cuotas con margen, sin ventaja


def test_en_activo_la_cota_del_boleto_baja_con_la_incertidumbre(con, cfg, monkeypatch):  # noqa: F811
    ps = _partidos(con, _dia(con))[:4]
    for p in ps:
        _predecir(con, p["id"], MODELO, _mercado(0.80, 0.13, over=0.70))
    for sels in (("1X2:1",) * 4, ("DC:1X", "OU:2.5:over", "1X2:1", "DC:12"), ("DC:1X",)):
        cs = [_con_ancho(con, cfg, monkeypatch, [_leg(p, s) for p, s in zip(ps, sels)], c_global=c) for c in (0.01, 0.5, 2.0, 5.0)]
        assert len({c["p_media"] for c in cs}) == 1 and all(b["p_conservadora"] < a["p_conservadora"] <= a["p_media"] for a, b in zip(cs, cs[1:]))


def test_el_boleto_muestra_solo_lo_que_viene_de_los_factores_compartidos(con, cfg, monkeypatch):  # noqa: F811
    """Con σ > 0 el lift trae dos partes. La pantalla lo rotula «dependencia», así que sale solo esa; la otra es la curvatura de la p de cada pierna."""
    ps = _partidos(con, _dia(con))[:3]
    lams = [(p, _predecir(con, p["id"], MODELO, MERCADO)[1]) for p in ps]
    legs = [_leg(p, "OU:2.5:over") for p in ps]
    c = _con_ancho(con, cfg, monkeypatch, legs, sigma_g=0.3)
    ver = bm.resolver_version()
    r = dv2.probabilidad_conjunta([dep.Pierna(p["id"], p["liga"], m.lambda_local, m.lambda_visitante, RHO, ("OU:2.5:over",)) for p, m in lams],
                                  inc.FactorSamplerJerarquico(sigma_g=0.3, sigma_liga=ver.sigma_liga), _cfg(), int(_momento().strftime("%Y%m%d")))
    assert c["dependencia_medida"] and c["lift"] == pytest.approx(r.lift_dependencia) and abs(r.lift - r.lift_dependencia) > 0.005
    hoy = _con_ancho(con, cfg, monkeypatch, legs, activo=False, sigma_g=0.3)
    assert hoy["lift"] == pytest.approx(hoy["p_media"] / hoy["p_independencia"])          # en sombra, el lift de siempre


def test_el_perfil_de_la_prueba_es_el_del_repo():
    assert MX.factor == 0.93 and MX.base == "pago_bruto" and _cfg()["umbrales_provisionales"]["umbral_ev_cons_ticket"] == UMBRAL
