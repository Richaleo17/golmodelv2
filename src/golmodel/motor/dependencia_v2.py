"""Probabilidad conjunta de un ticket, versión 2: la incertidumbre de una pierna ENSANCHA su distribución y no mueve su nivel.

Tiene las mismas funciones que `dependencia.py` (la que se muestra) y la reemplaza cuando `dependencia.modo_ancho` diga `activo`; mientras diga `sombra`,
se calcula y se guarda al lado. `segun(cfg_v3)` da el módulo que toca. Diseño: v3_dependencia_diseno.md, decisión 7.

Cómo garantiza que a más incertidumbre la cota baje y nunca pase de la p:
* Los sorteos de una pierna son logit(p) + s·z, con z normal: la p queda en la MEDIANA, y su cuantil q ≤ 0.5 es logit(p) − |z_q|·s. Como s crece con τ, la cota
  solo puede bajar, sea cual sea el mercado. Centrar los sorteos en su media no lo permite: una distribución en [0, 1] con media fija arriba de 0.75
  termina con el cuantil 0.25 cerca de 1.
* En la conjunta, log Π p_i es una función cóncava de los z: ensanchar cualquiera de ellos baja (o deja igual) sus cuantiles hasta la mediana. La demostración está
  en el diseño. Con factores compartidos no hay demostración, y la cota además se limita a la media.
* La media no sale de esos sorteos. Es la p misma; con factores compartidos, la de los sorteos que solo llevan esos factores.
"""
from __future__ import annotations

import math
import sys
from statistics import NormalDist

import numpy as np

from golmodel.modelos import incertidumbre as inc
from golmodel.motor import dependencia as dep
from golmodel.motor.dependencia import Factores, Pierna, ResultadoConjunta

VERSION = "dependencia-v2"
VERSION_TAU = inc.VERSION_CON_TOPE
PASO = 0.01                          # en log λ, para las derivadas numéricas del logit


def activa(cfg_v3: dict) -> bool:
    """¿Se muestra esta versión? Solo la palabra exacta `activo` la saca del modo sombra."""
    return cfg_v3.get("dependencia", {}).get("modo_ancho") == "activo"


def segun(cfg_v3: dict):
    """El módulo con el que se calcula lo que se muestra."""
    return sys.modules[__name__] if activa(cfg_v3) else dep


def en_activo(cfg_v3: dict) -> dict:
    """La misma configuración, calculada con este módulo."""
    return {**cfg_v3, "dependencia": {**cfg_v3.get("dependencia", {}), "modo_ancho": "activo"}}


def tau(c: float, peso_efectivo: float, cfg_v3: dict) -> float:
    return inc.tau_idiosincratico(c, peso_efectivo, cfg_v3)


def desviacion_logit(p: Pierna) -> float:
    """Desviación típica de logit(p) cuando log λ de cada equipo lleva un ruido normal (τ_local, τ_visitante), a segundo orden: ½·Σ H_ij²·τ_i²·τ_j² + Σ g_i²·τ_i².
    Todos los términos son positivos y crecen con τ. El segundo orden cuenta donde la pendiente es casi 0, como en «exactamente 2 o 3 goles»."""
    if p.tau_local == p.tau_visit == 0.0:
        return 0.0
    pasos = np.exp(PASO * np.array([-1.0, 0.0, 1.0]))
    lam_loc, lam_vis = (x.ravel() for x in np.meshgrid(p.lambda_local * pasos, p.lambda_visitante * pasos, indexing="ij"))
    q = dep._p_pierna_vec(lam_loc, lam_vis, p.rho, dep._mascara_pierna(p.selecciones))
    if not (q.min() > 0.0 and q.max() < 1.0):
        return 0.0                                         # una selección imposible o segura no tiene incertidumbre
    z = (np.log(q) - np.log1p(-q)).reshape(3, 3)
    g_l, g_v = (z[2, 1] - z[0, 1]) / (2 * PASO), (z[1, 2] - z[1, 0]) / (2 * PASO)
    h_ll, h_vv = ((a - 2 * z[1, 1] + b) / PASO ** 2 for a, b in ((z[2, 1], z[0, 1]), (z[1, 2], z[1, 0])))
    h_lv = (z[2, 2] - z[2, 0] - z[0, 2] + z[0, 0]) / (4 * PASO ** 2)
    a, b = p.tau_local ** 2, p.tau_visit ** 2
    return math.sqrt(g_l ** 2 * a + g_v ** 2 * b + (h_ll ** 2 * a ** 2 + h_vv ** 2 * b ** 2) / 2 + h_lv ** 2 * a * b)


def _polinomio(c: np.ndarray, x: np.ndarray) -> np.ndarray:
    y = np.full_like(x, c[-1])
    for k in c[-2::-1]:
        y *= x
        y += k
    return y


def _p_con_factor(p: Pierna, x: np.ndarray, mascara: np.ndarray) -> np.ndarray:
    """La p de la pierna si las dos λ se multiplican por el factor compartido x: lo mismo que `dependencia._p_pierna_vec`, en la décima parte del tiempo. Las dos λ
    se mueven juntas, así que e^−(λ_l+λ_v) se cancela y queda un cociente de polinomios en x; la corrección de Dixon-Coles solo toca el término x²."""
    a, b = p.lambda_local, p.lambda_visitante
    lo, hi = float(x.min()), float(x.max())
    if min(a, b) * lo < dep.LAMBDA_MIN or max(a, b) * hi > dep.LAMBDA_MAX or not -1.0 / (max(a, b) * hi) <= p.rho <= min(1.0 / (a * b * hi * hi), 1.0):
        return dep._p_pierna_vec(*(np.clip(lam * x, dep.LAMBDA_MIN, dep.LAMBDA_MAX) for lam in (a, b)), p.rho, mascara)      # los topes de λ y ρ sí actúan
    pesos = np.outer(a ** dep._G / dep._FACT, b ** dep._G / dep._FACT)
    grado = np.add.outer(dep._G, dep._G).ravel()
    num, den = (np.bincount(grado, (pesos * m).ravel()) for m in (mascara, np.ones_like(mascara)))
    num[2] += p.rho * a * b * (mascara[0, 1] + mascara[1, 0] - mascara[0, 0] - mascara[1, 1])
    return _polinomio(num, x) / _polinomio(den, x)


def p_pierna_sorteos(p: Pierna, f: Factores, semilla: int) -> tuple[np.ndarray, float]:
    """(sorteos de UNA pierna, su p). La fila 0 lleva todo el ruido y de ella salen la cota y el intervalo. La fila 1 lleva solo los factores compartidos y de ella
    sale la media; si ninguno está activo no hace falta y no se arma. Determinista en (pierna, factores, semilla): se puede guardar entre cestas."""
    mascara = dep._mascara_pierna(p.selecciones)
    p_ind = float(dep._p_pierna_vec(np.array([p.lambda_local]), np.array([p.lambda_visitante]), p.rho, mascara)[0])
    nivel = np.full(f.n_draws, p_ind)
    if f.actua_en([p.liga]):
        nivel = _p_con_factor(p, f.g * f.u[p.liga], mascara)
    ancha, s = nivel, desviacion_logit(p)
    if s > 0.0:                                            # sumar s·z en logit es multiplicar el momio por exp(s·z)
        k = np.exp(np.clip(s * dep._rng(semilla, 2, p.partido_id).standard_normal(f.n_draws), -700.0, 700.0))
        ancha = nivel * k / (1.0 - nivel + nivel * k)
    return np.stack((ancha, nivel) if f.actua_en(f.u) else (ancha,)), p_ind


def cota(pierna: Pierna, arr: np.ndarray, p: float, q: float) -> float:
    """p conservadora de una pierna: logit(p) menos lo que bajan los factores compartidos y lo que baja el ruido propio (|z_q|·s), sumados en cuadratura. Cada uno
    solo puede bajarla, así que crece y se acorta con cada τ sin depender de los sorteos. Con τ = 0 es el cuantil q de los sorteos, sin pasar de p."""
    nivel = min(float(np.quantile(arr[1], q)), p) if len(arr) > 1 else p
    s = desviacion_logit(pierna)
    if s == 0.0 or nivel <= 0.0:
        return nivel
    baja = math.hypot(math.log(p / (1.0 - p)) - math.log(nivel / (1.0 - nivel)), NormalDist().inv_cdf(q) * s)
    x = p * math.exp(-baja)
    return x / (x + 1.0 - p)


def resumir_conjunta(arrays: list[np.ndarray], p_indeps: list[float], cfg_v3: dict, semilla: int) -> ResultadoConjunta:
    """Conjunta de una cesta a partir de los sorteos de sus piernas. Sin factores compartidos, o con una sola pierna, la media es exactamente Π p_i. Con ellos es la
    de los sorteos que solo llevan esos factores, dentro de lo que admite cualquier dependencia entre piernas con esas p: ni más que la menor ni menos que Σp − (n−1)."""
    d = cfg_v3["dependencia"]
    acum = arrays[0].copy()
    for a in arrays[1:]:
        acum *= a
    indep = float(np.prod(p_indeps))
    media, incertidumbre, dependencia = indep, 1.0, 1.0
    if compartidos := len(arrays) > 1 and len(acum) > 1 and any((a[1] != a[1, 0]).any() for a in arrays):
        media = min(max(float(acum[1].mean()), sum(p_indeps) - (len(p_indeps) - 1)), min(p_indeps))
        producto = math.prod(float(a[1].mean()) for a in arrays)
        incertidumbre, dependencia = (producto / indep, media / producto) if indep > 0 and producto > 0 else (1.0, 1.0)
    cons, bajo, alto = (float(x) for x in np.quantile(acum[0], [d["percentil_conservador"], *d["ic"]]))
    n = acum.shape[1]
    desviacion = float(acum[0].std(ddof=1)) if n > 1 else 0.0
    metodo = "independencia" if desviacion < 1e-9 else "montecarlo_jerarquico" if compartidos else "independencia_con_incertidumbre"
    return ResultadoConjunta(media, min(cons, media), indep, (bajo, alto), incertidumbre * dependencia, desviacion / math.sqrt(n),
                             metodo, int(semilla), n, lift_incertidumbre=incertidumbre, lift_dependencia=dependencia)


def probabilidad_conjunta(piernas: list[Pierna], sampler: inc.FactorSampler, cfg_v3: dict, semilla: int) -> ResultadoConjunta:
    """Conjunta de ganar todas las piernas, con las mismas primitivas que usan los tickets."""
    dep.exigir_partidos_distintos(piernas)
    f = dep.factores_compartidos(sampler, [p.liga for p in piernas], int(cfg_v3["dependencia"]["n_draws"]), semilla)
    pares = [p_pierna_sorteos(p, f, semilla) for p in piernas]
    return resumir_conjunta([a for a, _ in pares], [p for _, p in pares], cfg_v3, semilla)
