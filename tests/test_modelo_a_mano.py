"""Las fórmulas del modelo contra cuentas hechas aparte: datos chicos armados a mano, casos límite y simetrías.

Ningún valor esperado sale de correr el módulo que se prueba; donde no hay fórmula cerrada, la verdad del mundo simulado
se conoce y se compara contra ella, sin ruido de resultados."""
import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from scipy.special import logit

from golmodel.backtest.sintetico import generar_liga
from golmodel.config import cargar
from golmodel.modelos import dixon_coles as dc
from golmodel.modelos import factores_partido as fp
from golmodel.modelos.combinacion import p_ajustada, p_ajustada_push
from golmodel.modelos.incertidumbre import FactorSamplerJerarquico
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import probabilidad
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_mercados as dm
from golmodel.servicios import prediccion

T0 = datetime(2025, 8, 1, tzinfo=timezone.utc)
CORTE = T0 + timedelta(days=100)


def _modelo(rho=-0.08) -> dc.ModeloDC:
    """Dos equipos con todos los parámetros distintos: cruzar cualquiera cambia las λ."""
    return dc.ModeloDC(equipos=["A", "B"], ligas=["L"], ataque=np.array([0.30, -0.10]), defensa=np.array([0.05, 0.20]),
                       mu=np.array([0.10]), ventaja_local=np.array([0.25]), mu_global=0.1, ventaja_global=0.25, rho=rho,
                       liga_de_equipo={"A": "L", "B": "L"}, xi=0.0, w_xg=0.0, datos_hasta=CORTE, n_partidos=2,
                       peso_efectivo={"A": 2.0, "B": 2.0})


LH = math.exp(0.10 + 0.25 + 0.30 - 0.20)          # μ + H + ataque(A) − defensa(B)
LA = math.exp(0.10 - 0.10 - 0.05)                 # μ + ataque(B) − defensa(A)


def _partidos(filas, **columnas) -> pd.DataFrame:
    """filas: (días antes del corte, liga, local, visitante, goles local, goles visitante)."""
    df = pd.DataFrame([{"inicio": pd.Timestamp(CORTE - timedelta(days=d)), "liga": lg, "local": a, "visitante": b,
                        "goles_local": gl, "goles_visitante": gv} for d, lg, a, b, gl, gv in filas])
    return df.assign(**columnas)


# ---------------- λ: fuerzas, sede, bajas y factores ----------------

def test_lambdas_a_mano_y_sede_neutral():
    m = _modelo()
    assert m.lambdas("A", "B") == pytest.approx((LH, LA), rel=1e-12)
    assert m.lambdas("B", "A") == pytest.approx((math.exp(0.10 + 0.25 - 0.10 - 0.05), math.exp(0.10 + 0.30 - 0.20)), rel=1e-12)
    assert m.lambdas("A", "B", sede_neutral=True) == pytest.approx((LH / math.exp(0.25), LA), rel=1e-12)


@pytest.mark.parametrize("aj_l,aj_v", [(-0.10, 0.0), (0.0, -0.05), (0.12, 0.0), (0.0, 0.08), (0.06, -0.18)])
def test_baja_y_factor_de_club_mueven_lambda(aj_l, aj_v):
    m = _modelo().matriz("A", "B", ajuste_local=aj_l, ajuste_visitante=aj_v)
    assert (m.lambda_local, m.lambda_visitante) == pytest.approx((LH * (1 + aj_l), LA * (1 + aj_v)), rel=1e-12)
    g = np.arange(11)                                                          # y la matriz sale de esas λ, no de las base
    assert (m.p.sum(1) @ g, m.p.sum(0) @ g) == pytest.approx((LH * (1 + aj_l), LA * (1 + aj_v)), abs=1e-3)


def test_altitud_baja_al_que_sube_y_sube_al_rival():
    cfg = {**cargar()["factores_partido"],
           "altitud": {"umbral_m": 500, "por_1000m_propio": 0.10, "por_1000m_rival": 0.04, "tope": 0.30}}
    sedes = {"A": {"alt": 2500}, "B": {"alt": 0}}                              # exceso: (2500 − 500) / 1000 = 2
    f = fp.calcular("A", "B", sedes, cfg)
    assert (f.mult_local, f.mult_visitante) == pytest.approx((1.08, 0.80), rel=1e-12)
    abajo = fp.calcular("B", "A", sedes, cfg)
    assert (abajo.mult_local, abajo.mult_visitante) == (1.0, 1.0)


def test_la_prediccion_pone_cada_baja_y_cada_factor_en_su_equipo(monkeypatch):
    """El camino vivo, hasta la matriz: la baja y el factor del mismo equipo se multiplican y no tocan al rival."""
    class Alto(Exception):
        pass

    def alto(*_a, **_k):
        raise Alto

    modelo, matrices = _modelo(), []
    modelo.equipos, modelo.liga_de_equipo = ["1", "2"], {"1": "L", "2": "L"}
    modelo.peso_efectivo = {"1": 2.0, "2": 2.0}
    original = modelo.matriz
    modelo.matriz = lambda *a, **k: matrices.append(original(*a, **k)) or matrices[-1]
    monkeypatch.setattr(prediccion, "_ajuste_bajas", lambda _c, _p, equipo, _cfg: ({1: -0.10, 2: -0.05}[equipo], {}))
    monkeypatch.setattr(prediccion, "_factores_club",
                        lambda _cfg, _p: fp.Factores(mult_local=1.08, mult_visitante=0.82, razones=["altitud"]))
    monkeypatch.setattr(prediccion.repo, "cuotas_vigentes", alto)              # lo que sigue ya necesita la base
    with pytest.raises(Alto):
        prediccion.construir(None, cargar(), modelo, 1, {}, {"id": 1, "local_id": 1, "visitante_id": 2}, pd.DataFrame(), CORTE)
    base, final = matrices
    assert (base.lambda_local, base.lambda_visitante) == pytest.approx((LH, LA), rel=1e-12)
    assert (final.lambda_local, final.lambda_visitante) == pytest.approx((LH * 0.90 * 1.08, LA * 0.95 * 0.82), rel=1e-12)


# ---------------- Insumos y verosimilitud del ajuste ----------------

def test_preparar_valores_a_mano():
    df = _partidos([(10, "L1", "A", "B", 2, 1), (4, "L2", "C", "A", 0, 3), (0.5, "L1", "B", "C", 1, 1)],
                   xg_local=[1.5, 0.7, np.nan], xg_visitante=[0.5, 2.0, 1.2])
    D = dc.preparar(df, CORTE, 0.1, 0.4, ["A", "B", "C"], ["L1", "L2"])
    assert (D.i.tolist(), D.j.tolist(), D.liga.tolist()) == ([0, 2, 1], [1, 0, 2], [0, 1, 0])
    assert D.yh == pytest.approx([0.6 * 2 + 0.4 * 1.5, 0.4 * 0.7, 1.0])         # el tercero no tiene los dos xG: solo goles
    assert D.ya == pytest.approx([0.6 * 1 + 0.4 * 0.5, 0.6 * 3 + 0.4 * 2.0, 1.0])
    assert D.wt == pytest.approx([0.6, 0.6, 1.0])
    assert D.phi == pytest.approx([math.exp(-1.0), math.exp(-0.4), math.exp(-0.05)])        # antigüedad en días


MARCADORES = [(0, 0), (0, 1), (1, 0), (1, 1), (3, 1), (0, 2)]


def test_verosimilitud_atada_a_la_matriz():
    """Lo que se maximiza al ajustar es la probabilidad que después da la matriz, marcador por marcador."""
    ceros, rho = np.zeros(2), -0.12
    x = np.array([0.30, -0.10, 0.05, 0.20, 0.10, 0.25, 0.10, 0.25, rho])        # los mismos parámetros que _modelo()
    m = matriz_marcadores(LH, LA, rho, gmax=30).p
    for gl, gv in MARCADORES:
        D = dc.preparar(_partidos([(1, "L", "A", "B", gl, gv)]), CORTE, 0.0, 0.0, ["A", "B"], ["L"])
        nll = dc.nll_y_gradiente(x, D, 0.0, 0.0, ceros, ceros)[0]
        assert nll == pytest.approx(-math.log(m[gl, gv] * math.factorial(gl) * math.factorial(gv)), rel=1e-9), (gl, gv)


def test_la_correccion_de_marcadores_bajos_pesa_lo_que_pesan_los_goles():
    """Con peso w en el xG, la parte de ρ pesa 1 − w: con w = 1 no queda nada de ella."""
    df = _partidos([(1, "L", "A", "B", gl, gv) for gl, gv in MARCADORES], xg_local=1.3, xg_visitante=0.9)
    ceros = np.zeros(2)

    def cambio(w):                                                             # cuánto mueve ρ a la verosimilitud
        D = dc.preparar(df, CORTE, 0.0, w, ["A", "B"], ["L"])
        x = np.array([0.30, -0.10, 0.05, 0.20, 0.10, 0.25, 0.10, 0.25, 0.0])
        otro = x.copy()
        otro[-1] = -0.12
        return dc.nll_y_gradiente(otro, D, 0.0, 0.0, ceros, ceros)[0] - dc.nll_y_gradiente(x, D, 0.0, 0.0, ceros, ceros)[0]

    a_mano = -sum(math.log(t) for t in (1 + LH * LA * 0.12, 1 - LH * 0.12, 1 - LA * 0.12, 1 + 0.12))
    assert cambio(0.0) == pytest.approx(a_mano, rel=1e-9)
    assert cambio(0.4) == pytest.approx(0.6 * a_mano, rel=1e-9)
    assert cambio(1.0) == pytest.approx(0.0, abs=1e-12)


# ---------------- Prior y límites de ρ, convergencia ----------------

def _todos_contra_todos(marcadores, equipos="ABCD") -> pd.DataFrame:
    pares = [(a, b) for a in equipos for b in equipos if a != b]
    return _partidos([(1 + k, "L", a, b, *marcadores[k % len(marcadores)]) for k, (a, b) in enumerate(pares)])


EMPATES_CORTOS = [(0, 0), (1, 1), (0, 0), (1, 1), (2, 0), (0, 2)]              # piden un ρ tan negativo como se deje


def test_prior_de_rho_limites_y_convergencia(monkeypatch):
    df = _todos_contra_todos(EMPATES_CORTOS)
    m = dc.ajustar(df, fecha_corte=CORTE, xi=0.0, rho_limites=(-0.02, 0.02))
    assert m.rho == pytest.approx(-0.02, abs=1e-12) and m.convergencia["rho_en_limite"]
    libre = dc.ajustar(df, fecha_corte=CORTE, xi=0.0, rho_limites=(-0.9, 0.9), rho_prior=(0.05, 0.10))
    # En el óptimo, la pendiente de los datos en ρ iguala la del prior normal: (ρ − ρ0) / σ²
    lh, la = np.array([libre.lambdas(a, b) for a, b in zip(df.local, df.visitante)]).T
    gl, gv = df.goles_local.to_numpy(), df.goles_visitante.to_numpy()
    p00 = lh * la
    pendiente = (np.where((gl == 0) & (gv == 0), -p00 / (1 - p00 * libre.rho), 0.0)
                 + np.where((gl == 1) & (gv == 1), -1 / (1 - libre.rho), 0.0)).sum()
    assert not libre.convergencia["rho_en_limite"] and libre.rho < 0
    assert (libre.rho - 0.05) / 0.10 ** 2 == pytest.approx(pendiente, abs=5e-3)
    firme = dc.ajustar(df, fecha_corte=CORTE, xi=0.0, rho_prior=(0.05, 1e-2))
    assert firme.rho == pytest.approx(0.05, abs=1e-3)                          # σ chica: manda el prior
    monkeypatch.setattr(dc, "TOL_GRADIENTE", -1.0)                             # ningún punto cumple: debe avisar
    with pytest.raises(RuntimeError, match="no convergió"):
        dc.ajustar(df, fecha_corte=CORTE, xi=0.0)


# ---------------- Ascendidos, peso efectivo y liga del equipo ----------------

def test_prior_de_ascendidos_peso_efectivo_y_liga():
    marcadores = [(2, 0), (1, 1), (0, 1), (3, 2), (1, 0)]
    df = _todos_contra_todos(marcadores)
    m = dc.ajustar(df, fecha_corte=CORTE, xi=0.0, priors={"C": (0.50, -0.30)}, l2_prior=1e3)
    c, a = m.equipos.index("C"), m.equipos.index("A")
    assert (m.ataque[c], m.defensa[c]) == pytest.approx((0.50, -0.30), abs=1e-3)
    assert abs(m.ataque[a]) > 1e-2                                             # el peso propio es solo del ascendido
    # A juega 3 partidos (2 de local), B 2 y C 1; el historial llega en desorden y B cambió de liga
    df = _partidos([(2, "L1", "A", "B", 1, 0), (20, "L2", "B", "A", 2, 2), (10, "L1", "A", "C", 0, 1)])
    m = dc.ajustar(df, fecha_corte=CORTE, xi=0.0)
    assert m.peso_efectivo == pytest.approx({"A": 3.0, "B": 2.0, "C": 1.0})
    assert m.liga_de_equipo == {"A": "L1", "B": "L1", "C": "L1"}
    m = dc.ajustar(df, fecha_corte=CORTE, xi=0.05)
    assert m.peso_efectivo == pytest.approx({"A": math.exp(-0.1) + math.exp(-1.0) + math.exp(-0.5),
                                             "B": math.exp(-0.1) + math.exp(-1.0), "C": math.exp(-0.5)})


# ---------------- α con push ----------------

@pytest.mark.parametrize("alpha,esperado", [(0.0, (0.48, 0.20, 0.32)), (0.25, (0.485, 0.20, 0.315)), (1.0, (0.50, 0.20, 0.30))])
def test_alpha_con_push_en_varios_alphas(alpha, esperado):
    # Mercado sin margen 0.6 si no hay push: 0.6 · 0.8 = 0.48 gana y 0.4 · 0.8 = 0.32 pierde. α es el peso del MODELO.
    assert p_ajustada_push(0.50, 0.20, 0.30, q_mercado=0.6, alpha=alpha) == pytest.approx(esperado, abs=1e-12)
    assert p_ajustada(0.7, 0.4, alpha) == pytest.approx(0.4 + 0.3 * alpha, abs=1e-12)


# ---------------- Calibración contra la p verdadera ----------------

def _pendiente(p_real, p_modelo) -> float:
    return float(np.polyfit(logit(p_modelo), logit(p_real), 1)[0])


def _p_real_y_modelo(semilla: int, w_xg: float) -> tuple[np.ndarray, np.ndarray]:
    """Una temporada simulada: la p verdadera y la del modelo de cada cruce posible, sin mirar ningún resultado nuevo."""
    df, v = generar_liga(temporadas=1, deriva_semanal=0.0, sd_fuerza=0.30, semilla=semilla)
    # La penalización que corresponde a fuerzas normales de desviación 0.30 es 1 / (2 · 0.30²)
    m = dc.ajustar(df, fecha_corte=(df.inicio.max() + timedelta(days=1)).to_pydatetime(), xi=0.0, w_xg=w_xg,
                   l2_equipos=1 / (2 * 0.30 ** 2))
    sels = ("1X2:1", "1X2:2", "OU:2.5:over")
    real, modelo = [], []
    for a in m.equipos:
        for b in m.equipos:
            if a != b:
                verdad = matriz_marcadores(math.exp(v.mu + v.ventaja_local + v.ataque[a] - v.defensa[b]),
                                           math.exp(v.mu + v.ataque[b] - v.defensa[a]), v.rho)
                real.append([probabilidad(verdad, s) for s in sels])
                modelo.append([probabilidad(m.matriz(a, b), s) for s in sels])
    return np.array(real), np.array(modelo)


def test_calibracion_con_p_verdadera_sin_ruido():
    """Con la penalización que toca, la p del modelo no exagera ni se queda corta: pendiente 1 contra la verdadera."""
    def mundos(w):
        pares = [_p_real_y_modelo(s, w) for s in range(8)]
        return np.concatenate([r for r, _ in pares]), np.concatenate([m for _, m in pares])

    real, modelo = mundos(0.0)
    for k in range(3):
        assert _pendiente(real[:, k], modelo[:, k]) == pytest.approx(1.0, abs=0.1)
    con_real, con_xg = mundos(0.5)                                             # aquí el xG es λ con menos ruido que los goles
    assert (np.abs(con_xg - con_real).mean(0) < 0.8 * np.abs(modelo - real).mean(0)).all()


# ---------------- Invariante 3 en el camino vivo: la conjunta del mismo partido sale de las celdas ----------------

SGP = [(("1X2:1", "OU:2.5:over"), lambda i, j: i > j and i + j >= 3),
       (("BTTS:si", "OU:2.5:under"), lambda i, j: i == j == 1),
       (("1X2:2", "ANOTA:local:no"), lambda i, j: i == 0 and j > 0)]
FIJO = FactorSamplerJerarquico(sigma_g=0.0, sigma_liga=0.0)                    # sin incertidumbre: un solo valor exacto


def _celdas(lh, la, rho, condicion) -> float:
    """Dixon-Coles escrito aparte, celda por celda."""
    tau = {(0, 0): 1 - lh * la * rho, (0, 1): 1 + lh * rho, (1, 0): 1 + la * rho, (1, 1): 1 - rho}
    p = {(i, j): math.exp(-lh - la) * lh ** i * la ** j / (math.factorial(i) * math.factorial(j)) * tau.get((i, j), 1.0)
         for i in range(11) for j in range(11)}
    return sum(v for c, v in p.items() if condicion(*c)) / sum(p.values())


@pytest.mark.parametrize("sels,condicion", SGP)
def test_conjunta_del_mismo_partido_suma_celdas_en_el_camino_vivo(sels, condicion):
    lh, la, rho = 1.6, 1.1, -0.08
    exacta = _celdas(lh, la, rho, condicion)
    producto = math.prod(probabilidad(matriz_marcadores(lh, la, rho), s) for s in sels)
    assert abs(exacta - producto) > 0.03                                       # multiplicar daría otra cosa
    assert probabilidad(matriz_marcadores(lh, la, rho), *sels) == pytest.approx(exacta, abs=1e-12)
    r = dep.probabilidad_conjunta([dep.Pierna(1, "L", lh, la, rho, sels)], FIJO, {"dependencia": {"n_draws": 4}}, 1)
    assert r.p_media == pytest.approx(exacta, abs=1e-12)
    cfg = {"mercados_extendidos": {"sorteos_parametros": 200, "sorteos_partido": 1000}}
    r, _ = dm.probabilidad_conjunta([dm.PartidoExt(1, "L", lh, la, rho)], [dm.PiernaExt(1, s) for s in sels], FIJO, cfg, 1)
    assert r.p_media == pytest.approx(exacta, abs=5 * math.sqrt(exacta * (1 - exacta) / 200_000))      # 5 errores estándar
