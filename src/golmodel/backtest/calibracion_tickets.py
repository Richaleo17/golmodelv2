"""Calibración de τ/σ sobre cestas (el ANCHO, ajuste). Diseño: v3_incertidumbre_diseno.md
y pre-registro §2.5/§2.7.

`ajustar_ancho` elige `c` (escala de τ) por COBERTURA contra una probabilidad de referencia de cada
pierna, el cierre sin margen: en una fracción 1−q de las piernas debe quedar por encima del cuantil q.
Es lo que mide el ancho, y no depende de quién ganó. Siempre usa `motor/dependencia_v2.py`: su `c`
es para esa versión, que está en sombra.

`ajustar` es el método anterior: minimiza el log-loss del indicador "ganan todas" sobre **cestas
ex-post walk-forward** (contrato: el llamador provee ventanas ya separadas en el tiempo). Queda para
cuando no hay cierre. El log-loss solo ve `p_media`; en la versión 2 no depende de τ sin factores
compartidos, así que ahí no puede elegir `c`. El **gate de cobertura BILATERAL** de `incertidumbre`
se aplica a nivel de TICKET. Los dos usan la conjunta que diga `dependencia.modo_ancho`.

Ajusta un `c` GLOBAL (escalar). `ajustar` marca además por segmento calibrado/fallback (≥ n_min
cestas); con `ajustar_ancho` ningún segmento se declara calibrado. Ajustar un `c` DISTINTO por segmento y el ajuste de
σ_ℓ quedan como extensión documentada. σ_g=0 por defecto (protocolo).

OFFLINE (backtest): tolera lentitud, pero ver el presupuesto de §2.7 y la deuda técnica de
rendimiento (vectorización requerida antes de `tickets.py`).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

import numpy as np
from scipy.optimize import minimize_scalar

from golmodel.modelos import incertidumbre as inc
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_v2 as dv2

EPS = 1e-12
C_MIN, C_MAX = 0.1, 5.0             # intervalo donde se busca c; en el borde, c NO está identificado
METODO_LOGLOSS = "global_walkforward_oos"
METODO_ANCHO = "global_cobertura_cierre"


@dataclass(frozen=True)
class PiernaHistorica:
    liga: str
    segmento: tuple                 # (liga, mercado, rango)
    lambda_local: float
    lambda_visitante: float
    rho: float
    selecciones: tuple
    peso_efectivo_local: float
    peso_efectivo_visitante: float
    # Clave del flujo de ruido idiosincrático (`dependencia.ruido_idiosincratico`). Con el MISMO id que usa `tickets.py` la
    # calibración reproduce bit a bit la distribución de predicción. Si es None se asigna uno posicional distinto por cesta
    # (siempre se exige id distinto por pierna: dos piernas con el mismo id compartirían ruido).
    partido_id: int | None = None


@dataclass(frozen=True)
class CestaHistorica:
    piernas: list[PiernaHistorica]
    gano: bool                      # resultado real: ¿ganaron TODAS las piernas?


# --------------------------------------------------------------------- construcción

def _a_pierna(ph: PiernaHistorica, c: float, idx: int, cfg: dict) -> dep.Pierna:
    """PiernaHistorica → dep.Pierna, con el mismo τ que usa producción."""
    motor = dv2.segun(cfg)
    return dep.Pierna(
        partido_id=idx + 1 if ph.partido_id is None else ph.partido_id, liga=ph.liga,
        lambda_local=ph.lambda_local, lambda_visitante=ph.lambda_visitante, rho=ph.rho,
        selecciones=ph.selecciones,
        tau_local=motor.tau(c, ph.peso_efectivo_local, cfg), tau_visit=motor.tau(c, ph.peso_efectivo_visitante, cfg),
    )


def _cfg_dep(cfg: dict) -> dict:
    c = cfg.get("calibracion_tickets", {})
    return {"dependencia": {"n_draws": int(c.get("n_draws", 20000)),
                            "percentil_conservador": float(c.get("q", 0.25)),
                            "ic": [0.025, 0.975]}}


def _sampler(cfg: dict) -> inc.FactorSamplerJerarquico:
    c = cfg.get("calibracion_tickets", {})
    return inc.FactorSamplerJerarquico(sigma_g=float(c.get("sigma_g", 0.0)),
                                       sigma_liga=c.get("sigma_liga", 0.0))


def _resultados(cestas: list[CestaHistorica], c: float, cfg: dict, semilla: int):
    sampler, conjunta = _sampler(cfg), dv2.segun(cfg).probabilidad_conjunta
    cfgd = _cfg_dep(cfg)
    out = []
    for i, cesta in enumerate(cestas):
        piernas = [_a_pierna(ph, c, k, cfg) for k, ph in enumerate(cesta.piernas)]
        out.append(conjunta(piernas, sampler, cfgd, semilla + i))
    return out


# --------------------------------------------------------------------- coste y ajuste

def coste(cestas: list[CestaHistorica], c: float, cfg: dict, semilla: int) -> float:
    """Log-loss medio del indicador 'ganan todas' bajo p_media (regla de puntuación propia)."""
    res = _resultados(cestas, c, cfg, semilla)
    y = np.array([1.0 if k.gano else 0.0 for k in cestas])
    p = np.clip(np.array([r.p_media for r in res]), EPS, 1 - EPS)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def segmentos_cestas(cestas: list[CestaHistorica]) -> dict[tuple, int]:
    cuenta: dict[tuple, int] = {}
    for cesta in cestas:
        for ph in cesta.piernas:
            cuenta[tuple(ph.segmento)] = cuenta.get(tuple(ph.segmento), 0) + 1
    return cuenta


@dataclass
class ResultadoAjuste:
    c_global: float
    coste: float
    segmentos_calibrados: list      # ≥ n_min cestas
    segmentos_fallback: list        # fallback global con nulo


def ajustar(cestas: list[CestaHistorica], cfg: dict, semilla: int) -> ResultadoAjuste:
    """Ajusta c GLOBAL minimizando el log-loss de ticket. Marca segmentos calibrados vs fallback.
    Ventanas ya separadas en el tiempo por el llamador walk-forward (contrato anti-leakage).
    Con la versión 2 y sin factores compartidos el log-loss es el mismo para todo c: se devuelve el borde `C_MAX` («sin identificar»)."""
    def coste_log(logc: float) -> float:
        return coste(cestas, float(np.exp(logc)), cfg, semilla)

    ligas = sorted({ph.liga for k in cestas for ph in k.piernas})
    if not dv2.activa(cfg) or dep.factores_compartidos(_sampler(cfg), ligas, 1, 0).actua_en(ligas):
        r = minimize_scalar(coste_log, bounds=(np.log(0.1), np.log(5.0)), method="bounded")
        c_global, minimo = float(np.exp(r.x)), float(r.fun)
    else:
        c_global, minimo = C_MAX, coste(cestas, C_MAX, cfg, semilla)
    n_min = int(cfg.get("calibracion_tickets", {}).get("n_min_cestas_segmento", 200))
    cuenta = segmentos_cestas(cestas)
    calibrados = sorted([list(s) for s, n in cuenta.items() if n >= n_min])
    fallback = sorted([list(s) for s, n in cuenta.items() if n < n_min])
    return ResultadoAjuste(c_global, minimo, calibrados, fallback)


# --------------------------------------------------------------------- ancho por cobertura contra una referencia

@dataclass(frozen=True)
class CoberturaAncho:
    c: float
    n: int
    cobertura_q: float              # fracción de piernas con p_ref ≥ cuantil q (objetivo: 1 − q)
    cobertura_central: float        # … dentro del intervalo central [q, 1 − q]
    cobertura_ic95: float           # … dentro del intervalo de 95 %


def medir_ancho(piernas: list[PiernaHistorica], p_ref, c: float, cfg: dict, semilla: int = 0) -> CoberturaAncho:
    """Cobertura de los intervalos de cada pierna con ese `c`, calculados con la función que usarán los tickets (`dependencia_v2`)."""
    cfg = dv2.en_activo(cfg)
    p_ref = np.asarray(p_ref, float)
    if not len(piernas) or len(piernas) != p_ref.shape[0]:
        raise ValueError(f"se necesita una probabilidad de referencia por pierna: {len(piernas)} piernas y {p_ref.shape[0]} referencias")
    d = _cfg_dep(cfg)["dependencia"]
    q = d["percentil_conservador"]
    f = dep.factores_compartidos(_sampler(cfg), sorted({ph.liga for ph in piernas}), d["n_draws"], semilla)
    lo, hi, q_lo, q_hi = np.array([np.quantile(dv2.p_pierna_sorteos(_a_pierna(ph, c, i, cfg), f, semilla)[0][0], (q, 1 - q, *d["ic"]))
                                   for i, ph in enumerate(piernas)]).T
    return CoberturaAncho(float(c), len(piernas), float(np.mean(p_ref >= lo)), float(np.mean((p_ref >= lo) & (p_ref <= hi))),
                          float(np.mean((p_ref >= q_lo) & (p_ref <= q_hi))))


def ajustar_ancho(piernas_oos: list[PiernaHistorica], p_ref, cfg: dict, semilla: int = 0) -> CoberturaAncho:
    """El `c` con el que la referencia (el cierre sin margen) queda sobre el cuantil q en una fracción 1 − q de las piernas. La cobertura crece con
    c, así que se busca por bisección en log c; si ni `C_MIN` ni `C_MAX` la alcanzan se devuelve ese borde: c no está identificado.
    Las piernas deben ser fuera de muestra: λ de un modelo que no vio esos partidos."""
    objetivo = 1.0 - _cfg_dep(cfg)["dependencia"]["percentil_conservador"]
    bajo, alto = medir_ancho(piernas_oos, p_ref, C_MIN, cfg, semilla), medir_ancho(piernas_oos, p_ref, C_MAX, cfg, semilla)
    if bajo.cobertura_q >= objetivo or alto.cobertura_q <= objetivo:
        return bajo if bajo.cobertura_q >= objetivo else alto
    while alto.c / bajo.c > 1.005:
        medio = medir_ancho(piernas_oos, p_ref, float(np.sqrt(bajo.c * alto.c)), cfg, semilla)
        bajo, alto = (bajo, medio) if medio.cobertura_q >= objetivo else (medio, alto)
    return alto


# --------------------------------------------------------------------- gate (bilateral, nivel ticket)

def gate_cobertura_tickets(cestas: list[CestaHistorica], c: float, cfg: dict, semilla: int) -> inc.ResultadoGateIncert:
    """Reusa el gate BILATERAL de incertidumbre sobre la p_conservadora de cada cesta vs 'ganan todas'."""
    res = _resultados(cestas, c, cfg, semilla)
    p_cons = np.array([r.p_conservadora for r in res])
    y = np.array([1 if k.gano else 0 for k in cestas])
    ct = cfg.get("calibracion_tickets", {})
    subcfg = {"incertidumbre": {"q": float(ct.get("q", 0.25)),
                                "delta_cobertura": float(ct.get("delta_cobertura", 0.10)),
                                "gate_bins": int(ct.get("gate_bins", 20)),
                                "gate_n_min_bin": int(ct.get("gate_n_min_bin", 100))}}
    return inc.gate_cobertura_conservadora(p_cons, y, subcfg)


# --------------------------------------------------------------------- versionado

@dataclass(frozen=True)
class VersionCalibradorTickets:
    """Registro inmutable (reproducible as-of). calibrado_con='sinteticos' NO desactiva modo_experimental."""
    datos_hasta: datetime
    config_hash: str
    n_draws: int
    semilla: int
    metodo: str
    segmentos_calibrados: list
    segmentos_fallback: list
    c_global: float
    sigma_liga: dict | float = 0.0
    sigma_g: float = 0.0
    calibrado_con: str = "no_calibrado"   # 'sinteticos' | 'oos_real'

    def a_json(self) -> dict:
        d = asdict(self)
        d["datos_hasta"] = self.datos_hasta.isoformat()
        return d


# --------------------------------------------------------------------- contrato de consumo (tickets.py)

def verificar_para_tickets(version: "VersionCalibradorTickets | None", modo_experimental: bool) -> str:
    """Contrato de consumo de tickets.py (pre-registro §2.7). fail-closed si no hay versión;
    devuelve el techo de estado. tickets.py además registra `version` en auditoria_decisiones."""
    if version is None:
        raise ValueError("VersionCalibradorTickets ausente: fail-closed; tickets.py no opera sin calibrador.")
    return "CON_RESERVAS" if modo_experimental else "SIN_TOPE"
