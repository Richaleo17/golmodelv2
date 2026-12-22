"""Laboratorio por KPI: cada KPI (Gana, PA(1), Ambos anotan, +1.5, +2.5, −3.5) es su propia «subrama» de calibración.

Con lo que se guarda en el cierre diario (dashboard_registro: probabilidad que mostró la app y si se cumplió) se ajusta,
POR KPI, una recalibración logística (Platt):    p' = σ(a + b·logit(p))
  * b < 1 → la app es demasiado segura (sus 80% se cumplen menos); b > 1 → demasiado tímida.
  * a ≠ 0 → sesgo general (siempre de más o de menos).
Disciplina para no engañarse (sobreajuste):
  * Se ajusta con los días VIEJOS y se prueba con los RECIENTES (corte temporal, sin look-ahead).
  * Penalización hacia la identidad (a=0, b=1): con pocos datos casi no se mueve.
  * Solo pasa la prueba si hay al menos `min_n` partidos, mejora el Brier en la parte de prueba por al menos `mejora_min` y esa mejora es
    significativa: prueba unilateral por partido con z ≥ `z` (H0: el ajuste no mejora).
  * Cada corrida queda guardada como versión (calibracion_kpi), con sus parámetros y métricas: se puede auditar y revertir.

MODO SOMBRA (`calibracion_kpi.modo: sombra`, por defecto): se calcula y se guarda, pero no cambia ninguna probabilidad ni cuota mínima.
Solo `modo: activo` aplica las subramas que pasaron la prueba, y nunca en competiciones «solo mercado» (ahí la p es la del mercado).
Las piernas de parlay usan siempre la p de decisión, en los dos modos.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace

import numpy as np
from scipy.optimize import minimize

from golmodel.config import config

KPIS = ("Ganador", "PA(1) primer gol", "Ambos anotan", "Más de 1.5", "Más de 2.5", "Menos de 3.5")
_EPS = 1e-6


def modo(cfg: dict) -> str:
    """'activo' solo si la configuración lo dice exactamente así; cualquier otro valor es 'sombra'."""
    return "activo" if (cfg.get("calibracion_kpi") or {}).get("modo") == "activo" else "sombra"


def _logit(p):
    p = np.clip(np.asarray(p, float), _EPS, 1 - _EPS)
    return np.log(p / (1 - p))


def aplicar(p: float, a: float, b: float) -> float:
    z = a + b * float(_logit(p))
    return 1.0 / (1.0 + math.exp(-z))


@dataclass
class Resultado:
    kpi: str
    n: int
    n_ajuste: int
    n_prueba: int
    a: float
    b: float
    sesgo: float | None          # promedio(p) − promedio(acierto): >0 = la app promete de más
    brier_antes: float | None
    brier_despues: float | None
    estado: str                  # resultado de la prueba: insuficiente | sin_mejora | activa (en sombra se muestra «sombra»)
    lectura: str


def _ajustar(p: np.ndarray, y: np.ndarray, l2: float) -> tuple[float, float]:
    x = _logit(p)

    def f(th):
        a, b = th
        z = a + b * x
        q = 1 / (1 + np.exp(-z))
        q = np.clip(q, _EPS, 1 - _EPS)
        nll = -np.sum(y * np.log(q) + (1 - y) * np.log(1 - q))
        pen = l2 * (a ** 2 + (b - 1) ** 2)
        g = np.array([np.sum(q - y) + 2 * l2 * a, np.sum((q - y) * x) + 2 * l2 * (b - 1)])
        return nll + pen, g

    r = minimize(f, np.array([0.0, 1.0]), jac=True, method="L-BFGS-B", bounds=[(-2, 2), (0.3, 2.5)])
    return float(r.x[0]), float(r.x[1])


def _z_mejora(p: np.ndarray, q: np.ndarray, y: np.ndarray) -> float:
    """z de la mejora media del Brier por partido al pasar de p a q (> 0: q es mejor). Sin variación no hay evidencia: 0."""
    d = (p - y) ** 2 - (q - y) ** 2
    ee = float(d.std(ddof=1)) / math.sqrt(len(d))
    return float(d.mean()) / ee if ee > 1e-12 else 0.0


def ajustar_kpi(kpi: str, filas: list[tuple[str, float, bool]], cfg: dict) -> Resultado:
    """filas: (dia, p mostrada, acierto). Corte temporal: los días más viejos ajustan, los recientes prueban."""
    c = cfg.get("calibracion_kpi") or {}
    min_n, frac, l2, mejora_min = int(c.get("min_n", 80)), float(c.get("frac_prueba", 0.3)), float(c.get("l2", 5.0)), float(c.get("mejora_min", 0.002))
    z_min = float(c.get("z", 2.33))
    filas = sorted((d, float(p), bool(y)) for d, p, y in filas if p is not None and y is not None)
    n = len(filas)
    if n == 0:
        return Resultado(kpi, 0, 0, 0, 0.0, 1.0, None, None, None, "insuficiente", "Sin partidos terminados todavía.")
    p_all = np.array([x[1] for x in filas])
    y_all = np.array([x[2] for x in filas], float)
    sesgo = float(p_all.mean() - y_all.mean())
    dias = sorted({x[0] for x in filas})
    corte = dias[max(1, int(len(dias) * (1 - frac)))] if len(dias) > 1 else None
    aj = [x for x in filas if corte is None or x[0] < corte]
    pr = [x for x in filas if corte is not None and x[0] >= corte]
    lect_sesgo = (f"la app promete {abs(100 * sesgo):.1f} pts de más" if sesgo > 0.01 else
                  f"la app se queda corta {abs(100 * sesgo):.1f} pts" if sesgo < -0.01 else "la app está bien centrada")
    if n < min_n or len(pr) < 10 or len(aj) < 10:
        return Resultado(kpi, n, len(aj), len(pr), 0.0, 1.0, sesgo, None, None, "insuficiente",
                         f"{n}/{min_n} partidos para poder ajustar; por ahora {lect_sesgo}.")
    pa, ya = np.array([x[1] for x in aj]), np.array([x[2] for x in aj], float)
    pp, yp = np.array([x[1] for x in pr]), np.array([x[2] for x in pr], float)
    a, b = _ajustar(pa, ya, l2)
    pc = np.array([aplicar(v, a, b) for v in pp])
    antes = float(np.mean((pp - yp) ** 2))
    despues = float(np.mean((pc - yp) ** 2))
    if antes - despues >= mejora_min and _z_mejora(pp, pc, yp) >= z_min:
        estado, lect = "activa", f"Ajuste activo: Brier {antes:.3f} → {despues:.3f} en los días recientes; {lect_sesgo}."
    else:
        estado, lect = "sin_mejora", f"El ajuste no demuestra mejora en los días recientes (Brier {antes:.3f} → {despues:.3f}); no se aplica. {lect_sesgo.capitalize()}."
    return Resultado(kpi, n, len(aj), len(pr), a, b, sesgo, antes, despues, estado, lect)


def _en_sombra(res: Resultado) -> Resultado:
    """Lo que se guarda en modo sombra. La columna `estado` solo admite insuficiente | sin_mejora | activa, y `activa` significa «se aplica
    en el Diario»: la que pasa la prueba se guarda como `sin_mejora` y la lectura dice que la pasó."""
    if res.estado != "activa":
        return res
    return replace(res, estado="sin_mejora",
                   lectura="En sombra: pasó la prueba, pero no se aplica. " + res.lectura.removeprefix("Ajuste activo: "))


def correr(conn, cfg: dict) -> list[dict]:
    """Ajusta las 6 subramas con el histórico guardado (sin competiciones «solo mercado») y guarda una versión por KPI (solo si cambió
    algo). En modo sombra devuelve estado «sombra» y nunca guarda una versión `activa`."""
    sombra = modo(cfg) == "sombra"
    filas: dict[str, list] = {k: [] for k in KPIS}
    for r in conn.execute("""SELECT kpi, dia, p, acierto FROM dashboard_registro d JOIN partidos pp ON pp.id = d.partido_id JOIN ligas ll ON ll.id = pp.liga_id
                             WHERE ll.activa AND NOT ll.solo_mercado AND d.fuente = 'decision' AND d.acierto IS NOT NULL""").fetchall():
        if r["kpi"] in filas:
            filas[r["kpi"]].append((str(r["dia"]), r["p"], r["acierto"]))
    out = []
    for k in KPIS:
        res = ajustar_kpi(k, filas[k], cfg)
        if sombra:
            res = _en_sombra(res)
        ult = conn.execute("SELECT n, estado FROM calibracion_kpi WHERE kpi = %s ORDER BY version DESC LIMIT 1", (k,)).fetchone()
        if ult is None or ult["n"] != res.n or ult["estado"] != res.estado:
            conn.execute("""INSERT INTO calibracion_kpi (kpi, version, n, n_ajuste, n_prueba, a, b, sesgo, brier_antes, brier_despues, estado, lectura)
                            VALUES (%s, COALESCE((SELECT max(version) FROM calibracion_kpi WHERE kpi = %s), 0) + 1,
                                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                         (k, k, res.n, res.n_ajuste, res.n_prueba, res.a, res.b, res.sesgo, res.brier_antes, res.brier_despues,
                          res.estado, res.lectura))
        out.append(asdict(res) | ({"estado": "sombra"} if sombra else {}))
    return out


def vigentes(conn, cfg: dict | None = None) -> dict[str, dict]:
    """Última versión de cada subrama, para el Dashboard. En modo sombra su estado es «sombra». Sin `cfg` usa la del repositorio."""
    try:
        with conn.transaction():
            filas = conn.execute("""SELECT DISTINCT ON (kpi) kpi, version, n, n_ajuste, n_prueba, a, b, sesgo, brier_antes, brier_despues,
                                           estado, lectura, creada_en
                                    FROM calibracion_kpi ORDER BY kpi, version DESC""").fetchall()
    except Exception:                                            # noqa: BLE001 — tabla aún no migrada
        return {}
    sombra = modo(config() if cfg is None else cfg) == "sombra"
    return {f["kpi"]: dict(f) | ({"estado": "sombra"} if sombra else {}) for f in filas}


def aplicables(conn, cfg: dict) -> dict[str, dict]:
    """Subramas que el Diario debe aplicar: ninguna en modo sombra; en modo activo, las que pasaron la prueba."""
    if modo(cfg) != "activo":
        return {}
    return {k: v for k, v in vigentes(conn, cfg).items() if v.get("estado") == "activa"}
