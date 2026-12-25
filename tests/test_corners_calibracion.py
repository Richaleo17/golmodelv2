"""Calibración de córners y tarjetas con datos SINTÉTICOS y la configuración de verdad: lo que el modelo aprende de una liga se mide en partidos que
no vio. El tamaño de las diferencias entre equipos y de la dispersión es el de una liga cualquiera; ningún dato es real."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from golmodel.config import cargar
from golmodel.modelos import corners as mc

CFG = cargar()
AHORA = datetime(2026, 11, 9, tzinfo=timezone.utc)
N_EQUIPOS, DIAS = 20, 1500


def _liga(semilla: int, *, base: float, sd: float, k: float, n: int = 1600, nivel=lambda dias: 0.0, comun: float = 0.0):
    """(historia, partidos por jugar) de una liga. `nivel(dias)`: cuánto se aparta log μ del de hoy, según la antigüedad. `comun`: varianza que
    comparten los dos lados de un partido."""
    rng = np.random.default_rng(semilla)
    ataque, concede = rng.normal(0, sd, (2, N_EQUIPOS))

    def juega(cuantos, dias):
        a, b = rng.integers(0, N_EQUIPOS, cuantos), rng.integers(1, N_EQUIPOS, cuantos)
        b = (a + b) % N_EQUIPOS
        juntos = rng.gamma(1 / comun, comun, cuantos) if comun else np.ones(cuantos)
        e = base + np.array([nivel(x) for x in dias])
        ml, mv = np.exp(e + 0.08 + ataque[a] + concede[b]), np.exp(e + ataque[b] + concede[a])
        y = [rng.poisson(m * juntos * (rng.gamma(k, 1 / k, cuantos) if k < 1e5 else 1.0)) for m in (ml, mv)]
        return pd.DataFrame({"local": a, "visitante": b, "corners_local": y[0], "corners_visitante": y[1], "mu": ml + mv,
                             "inicio": [AHORA - timedelta(days=float(x)) for x in dias]})
    return juega(n, np.sort(rng.uniform(1, DIAS, n))[::-1]), juega(600, np.zeros(600))


def _opciones(mercado: str) -> dict:
    c = CFG[mercado]
    return {"xi": c["decaimiento_xi"], "l2": c["l2"], "l2_arbitro": c["l2_arbitro"], "min_partidos_arbitro": c["min_partidos_arbitro"]}


def _pendiente(p: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    """Coeficiente de logit(p) en la regresión logística de `y`: 1 = bien calibrado; menos de 1 = exagera al alejarse de lo normal."""
    x = np.log(p / (1 - p))
    a, b = 0.0, 1.0
    for _ in range(15):
        q = 1 / (1 + np.exp(-(a + b * x)))
        v, g = w[:, None] * q * (1 - q), w[:, None] * (y - q)
        paso = np.linalg.solve([[v.sum(), (v * x).sum()], [(v * x).sum(), (v * x * x).sum()]], [g.sum(), (g * x).sum()])
        a, b = a + paso[0], b + paso[1]
    return float(b)


def test_pendiente_fuera_de_muestra():
    """Córners, con el encogimiento de la configuración. Las líneas de un partido no son independientes: el intervalo sale de un bootstrap por partido."""
    lineas, ps, ys = CFG["corners"]["lineas_total"], [], []
    for semilla in range(16):
        historia, nuevos = _liga(semilla, base=math.log(4.7), sd=0.15, k=14.0)
        m = mc.ajustar(historia, AHORA, **_opciones("corners"))
        for r in nuevos.itertuples():
            total = mc.distribucion(m, r.local, r.visitante)["total"]
            ps.append([mc.prob_mas_de(total, x) for x in lineas])
            ys.append([r.corners_local + r.corners_visitante > x for x in lineas])
    p, y = np.array(ps), np.array(ys, dtype=float)
    n, rng = len(p), np.random.default_rng(1)
    repetidas = [_pendiente(p, y, np.bincount(rng.integers(0, n, n), minlength=n).astype(float)) for _ in range(200)]
    bajo, alto = np.quantile(repetidas, [0.025, 0.975])
    assert 0.94 <= _pendiente(p, y, np.ones(n)) <= 1.05 and bajo <= 1.0 <= alto, (bajo, alto)


def _sesgo(tendencia: float | None) -> float:
    """Tarjetas que el modelo espera de más, en promedio, cuando la liga saca cada vez menos: 2% por año."""
    dif = []
    for semilla in range(24):
        historia, nuevos = _liga(100 + semilla, base=math.log(2.0), sd=0.12, k=1e6, nivel=lambda dias: 0.02 * dias / 365)
        m = mc.ajustar(historia, AHORA, **_opciones("tarjetas"), tendencia=tendencia)
        dif += [sum(m.mu(r.local, r.visitante)) - r.mu for r in nuevos.itertuples()]
    return float(np.mean(dif))


def test_tarjetas_sin_sesgo_de_media():
    sin, con = _sesgo(None), _sesgo(0.008)
    assert sin > 0.09 and abs(con) < 0.05, (sin, con)


def test_la_tendencia_solo_mueve_el_nivel():
    historia, _ = _liga(7, base=math.log(2.0), sd=0.12, k=1e6)
    a, b = (mc.ajustar(historia, AHORA, **_opciones("tarjetas"), tendencia=t) for t in (None, 0.008))
    assert (a.ataque, a.concede, a.ventaja, a.k) == (b.ataque, b.concede, b.ventaja, b.k)
    assert a.ajuste_nivel == 0.0 and b.c == pytest.approx(a.c + b.ajuste_nivel) and 0 < abs(b.ajuste_nivel) < 0.1        # liga estable: casi nada


def test_el_total_de_tarjetas_lleva_su_propia_dispersion():
    """Los dos lados van juntos (el mismo árbitro, el mismo partido): el total se abre más de lo que dicen dos lados independientes."""
    historia, nuevos = _liga(3, base=math.log(2.2), sd=0.05, k=1e6, n=6000, comun=0.06)
    varianza = {}
    for junto in (False, True):
        m = mc.ajustar(historia, AHORA, **_opciones("tarjetas"), dispersion_total=junto)
        total = mc.distribucion(m, 0, 1)["total"]
        x = np.arange(len(total))
        assert total.sum() == pytest.approx(1) and (total * x).sum() == pytest.approx(sum(m.mu(0, 1)), rel=1e-6)
        varianza[junto] = (total * x * x).sum() - (total * x).sum() ** 2
    mu = sum(m.mu(0, 1))
    assert varianza[True] == pytest.approx(mu + 0.06 * mu ** 2, rel=0.10) and varianza[False] < 0.92 * varianza[True]
