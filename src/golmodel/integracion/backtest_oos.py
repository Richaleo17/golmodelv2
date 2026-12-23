"""Orquestador del backtest OOS de `calibracion_tickets` (integración: encadena módulos existentes; NO contiene lógica de modelo).

Encadena: cestas ex-post (`cestas_historicas`) -> walk-forward estricto por folds -> ajuste de `c` en el tramo de ENTRENAMIENTO
(`calibracion_tickets.ajustar_ancho` contra el cierre sin margen; si el período no tiene cierre, `ajustar`) -> en el tramo de TEST: prueba A (calibración de `p_media`, cestas de todos los folds agregadas) y, sobre las piernas
del período, prueba B (sobredispersión día × liga) — ENMIENDA v0.14, ver `pruebas_tickets.py` y pre-registro §2.12 — -> protocolo de σ_g pre-registrado
(decisión 13) -> versión final + almacén (`versiones_calibrador_tickets`) -> reporte. El veredicto sale SOLO de A y B, y de C (cobertura del ancho contra el
cierre) si la versión se ajustó contra él; esa versión es para `motor/dependencia_v2.py` y queda en sombra. El gate de cobertura por buckets
(`gate_cobertura_tickets`) se sigue calculando pero es INFORMATIVO (declarado inválido para la cota de un ticket de 5-8 piernas).

Alcance REAL (v1 de `calibracion_tickets`, sin cambiarlo): se ajusta UN `c` global y se marca cada segmento como calibrado o fallback; σ_ℓ NO se
ajusta (se conserva el valor de la config, documentado como extensión pendiente); σ_g se mantiene en 0 salvo que el protocolo de la decisión 13
se cumpla. El orquestador no inventa ajustes que el módulo no hace.

Walk-forward estricto: el eje es `t_dia` (instante de decisión de cada cesta). Los días se parten en `n_folds + 1` bloques; el primero solo
entrena; el fold k prueba el bloque k y entrena SOLO con cestas cuyo `t_dia <= inicio_del_test - embargo` (ya resueltas). El resultado de las
cestas de test nunca interviene en el ajuste de su fold (se verifica con un test que lo altera).

`calibrado_con`: 'oos_real' solo si los gates pasan Y el llamador declara que los datos son reales (`datos_reales=True`); con gates OK y sin esa
declaración queda 'sinteticos'; si fallan, 'no_calibrado'. NADA aquí apaga `modo_experimental`: eso es una decisión humana sobre el reporte.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np

from golmodel.backtest import calibracion_tickets as ct
from golmodel.config import hash_config
from golmodel.integracion import almacen_calibradores as almacen
from golmodel.integracion.cestas_historicas import ResultadoCestas, construir_cestas_historicas
from golmodel.integracion.pruebas_tickets import (control_negativo, decidir_veredicto, evaluar_calibracion_media, evaluar_sobredispersion,
                                                  filtrar_por_p_minima)
from golmodel.motor import dependencia_v2 as dv2

EPS = 1e-12
# Intervalo de búsqueda de `c` en calibracion_tickets. Si el óptimo cae en el borde, el ajuste NO está identificado.
C_MIN, C_MAX = ct.C_MIN, ct.C_MAX
TOL_BORDE = 1e-3


def c_en_borde(c: float | None) -> bool:
    return c is not None and (c <= C_MIN * (1 + TOL_BORDE) or c >= C_MAX * (1 - TOL_BORDE))


@dataclass
class ResultadoFold:
    k: int
    test_desde: str | None
    test_hasta: str | None
    n_train: int
    n_test: int
    c_train: float | None = None
    gate_modo: str | None = None          # ok | estrecho | ancho | no_evaluable (| insuficiente) | None (fold omitido)
    bins_poblados: int | None = None      # buckets con >= gate_n_min_bin cestas (el gate exige min_buckets_poblados)
    c_borde: bool | None = None           # c en el borde del intervalo de búsqueda: ajuste no identificado
    gate_aprobado: bool | None = None
    gate_cobertura: float | None = None
    gate_detalle: str | None = None
    logloss_test: float | None = None
    omitido: str | None = None
    confiabilidad: list | None = None     # tabla de diagnóstico por bucket de p_conservadora (NO decide nada; ver `tabla_confiabilidad`)
    ancho_test: dict | None = None        # cobertura de los intervalos contra el cierre en el test (None sin cierre): lo que mide la prueba C


@dataclass
class ResultadoBacktest:
    version: ct.VersionCalibradorTickets
    gates_ok: bool
    veredicto: str                        # 'superados' | 'no_superados' | 'no_evaluable'
    calibrado_con: str
    motivo: str
    folds: list[ResultadoFold]
    sigma_g: float
    protocolo_sigma_g: dict
    dataset: dict
    ajuste_final: dict
    prueba_a: dict = field(default_factory=dict)     # calibración de p_media (decide)
    prueba_b: dict = field(default_factory=dict)     # sobredispersión día × liga (decide)
    cota: dict = field(default_factory=dict)         # advertencia: p_conservadora / p_media
    resultado_json: dict = field(default_factory=dict)


# ----------------------------------------------------------------------------- decisiones puras (probadas por separado)

def aplicar_minimos_del_gate(modo: str, aprobado: bool, bins: int, min_buckets: int, c_borde: bool) -> tuple[str, bool, str | None]:
    """(INFORMATIVO desde v0.14) El gate de `incertidumbre` devuelve ancho/estrecho aunque haya UN solo bucket poblado (cobertura 0 ó 1 por construcción). La decisión 12 exige >= 8 buckets
    poblados: por debajo, el veredicto es 'no_evaluable' (no es un fallo del calibrador). Un `c` en el borde del intervalo de búsqueda tampoco se evalúa."""
    if c_borde:
        return "no_evaluable", False, f"c en el borde del intervalo de búsqueda [{C_MIN}, {C_MAX}]: el ajuste no está identificado"
    if bins < min_buckets:
        return "no_evaluable", False, f"solo {bins} bucket(s) poblado(s) (mínimo {min_buckets}, >= gate_n_min_bin cestas cada uno): el gate no puede juzgar"
    return modo, aprobado, None


def tabla_confiabilidad(p_media, p_cons, y, bins: int, n_min: int) -> list[dict]:
    """DIAGNÓSTICO (no decide nada; no es parte de ningún gate). Agrupa las cestas del test en los MISMOS buckets de `p_conservadora` que el gate
    (`gate_bins` de igual ancho) y, por bucket, da: n, tasa observada de 'ganan todas', P media (p_media) y p_conservadora media. Sirve para separar
    «el modelo está mal calibrado» (obs ≠ P media) de «el gate es estructuralmente estricto» (obs ≈ P media pero > p_conservadora media):
    el gate compara obs con la media de p_conservadora del bucket. `cuenta_en_gate` = el bucket tiene >= `gate_n_min_bin` cestas (solo esos cuentan)."""
    p_media, p_cons, y = (np.asarray(a, float) for a in (p_media, p_cons, y))
    idx = np.clip(np.digitize(p_cons, np.linspace(0, 1, bins + 1)) - 1, 0, bins - 1)
    filas = []
    for b in range(bins):
        m = idx == b
        n = int(m.sum())
        if n == 0:
            continue
        obs, pm, pc = float(y[m].mean()), float(p_media[m].mean()), float(p_cons[m].mean())
        filas.append({"bucket": [b / bins, (b + 1) / bins], "n": n, "cuenta_en_gate": n >= n_min, "tasa_observada": obs,
                      "p_media": pm, "p_conservadora": pc, "supera_la_cota": obs >= pc})
    return filas


def decidir_calibrado_con(gates_ok: bool, datos_reales: bool) -> str:
    if not gates_ok:
        return "no_calibrado"
    return "oos_real" if datos_reales else "sinteticos"


def evaluar_cobertura_cierre(anchos: list[dict], cfg: dict) -> dict:
    """Prueba C, solo del ancho ajustado contra el cierre: en el test de todos los folds juntos, el cierre queda sobre el cuantil q y dentro del intervalo de 95 %
    en las proporciones fijadas de antemano (`backtest_oos.cobertura_cierre`)."""
    n = sum(a["n"] for a in anchos)
    if not n:
        return {"modo": "no_evaluable", "motivo": "ningún fold tiene cierre en su test", "n": 0}
    q, ic95 = (sum(a["n"] * a[k] for a in anchos) / n for k in ("cobertura_q", "cobertura_ic95"))
    q_min, q_max, ic_min, ic_max = cfg["q_min"], cfg["q_max"], cfg["ic95_min"], cfg["ic95_max"]
    ok = q_min <= q <= q_max and ic_min <= ic95 <= ic_max
    return {"modo": "ok" if ok else "fuera_de_rango", "n": n, "cobertura_q": q, "cobertura_ic95": ic95,
            "motivo": f"cierre sobre el cuantil q en {q:.3f} [{q_min}, {q_max}] y dentro del 95 % en {ic95:.3f} [{ic_min}, {ic_max}] de {n} piernas"}


def _logloss_por_cesta(res: list, cestas: list[ct.CestaHistorica]) -> np.ndarray:
    y = np.array([1.0 if c.gano else 0.0 for c in cestas])
    p = np.clip(np.array([r.p_media for r in res]), EPS, 1 - EPS)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def evaluar_sigma_g(perdidas_base: list[np.ndarray], perdidas_cand: list[np.ndarray], proto: dict, n_candidatos: int,
                    semilla: int = 0) -> dict:
    """Protocolo de σ_g (decisión 13) sobre pérdidas por cesta de test, por fold (misma cesta en base y candidato; `base` = σ_g=0).
    Pasa SOLO si: (i) reducción relativa del log-loss medio >= `reduccion_logloss_min`; (ii) IC de bootstrap PAREADO de la diferencia media
    excluye 0 por el lado de la mejora, al nivel `ic_nivel` corregido por Bonferroni sobre los `n_candidatos` niveles (nunca más laxo); (iii) mejora
    (diferencia media > 0) en >= `folds_estables_min` folds."""
    d_folds = [b - c for b, c in zip(perdidas_base, perdidas_cand) if len(b)]
    if not d_folds:
        return {"pasa": False, "motivo": "sin cestas de test"}
    d = np.concatenate(d_folds)
    base = float(np.concatenate([b for b in perdidas_base if len(b)]).mean())
    red = float(d.mean() / base) if base > 0 else 0.0
    alfa = (1.0 - float(proto["ic_nivel"])) / max(1, int(n_candidatos))                       # unilateral (mejora), Bonferroni
    rng = np.random.default_rng(int(semilla))
    n = len(d)
    medias = np.array([d[rng.integers(0, n, n)].mean() for _ in range(int(proto["bootstrap_n"]))])
    lo = float(np.quantile(medias, alfa))
    estables = int(sum(1 for x in d_folds if x.mean() > 0))
    cond = {"reduccion": red >= float(proto["reduccion_logloss_min"]), "ic_excluye_0": lo > 0.0,
            "folds_estables": estables >= int(proto["folds_estables_min"])}
    return {"pasa": all(cond.values()), "reduccion_relativa": red, "ic_inferior_dif": lo, "alfa_unilateral": alfa,
            "folds_con_mejora": estables, "n_cestas": int(n), "condiciones": cond}


# ----------------------------------------------------------------------------- construcción de folds

def partir_en_folds(t_dia: list[datetime], n_folds: int, embargo_dias: int) -> list[dict]:
    """[{k, test_desde, test_hasta, idx_train, idx_test}] — bloques de días consecutivos; el bloque 0 solo entrena (expanding window)."""
    dias = sorted({t for t in t_dia})
    if n_folds < 1 or len(dias) < n_folds + 1:
        return []
    cortes = np.array_split(np.arange(len(dias)), n_folds + 1)
    folds = []
    for k in range(1, n_folds + 1):
        d_test = [dias[i] for i in cortes[k]]
        desde, hasta = d_test[0], d_test[-1]
        limite = desde - timedelta(days=embargo_dias)
        folds.append({"k": k, "test_desde": desde, "test_hasta": hasta,
                      "idx_train": [i for i, t in enumerate(t_dia) if t <= limite],
                      "idx_test": [i for i, t in enumerate(t_dia) if desde <= t <= hasta]})
    return folds


def _cfg_con_sigma(cfg_v3: dict, sigma_g: float, n_draws: int | None) -> dict:
    c = copy.deepcopy(cfg_v3)
    c["calibracion_tickets"]["sigma_g"] = float(sigma_g)
    if n_draws is not None:
        c["calibracion_tickets"]["n_draws"] = int(n_draws)
    return c


def _entre_ligas(c: ct.CestaHistorica) -> bool:
    return len({p.liga for p in c.piernas}) >= 2


# ----------------------------------------------------------------------------- orquestación

def ejecutar_con_cestas(res: ResultadoCestas, cfg_v3: dict, *, desde: datetime, hasta: datetime, semilla: int = 0,
                        datos_reales: bool = False, n_draws: int | None = None, progreso=lambda s: None) -> ResultadoBacktest:
    bo = cfg_v3["backtest_oos"]
    proto = bo["protocolo_sigma_g"]
    if res.referencias:                                   # con cierre se calibra la versión 2 de la conjunta, que está en sombra; sin él, la que se muestra
        cfg_v3 = dv2.en_activo(cfg_v3)
    cestas = list(res.cestas)
    if not cestas:
        raise ValueError("sin cestas resueltas en el rango: no hay nada que calibrar (¿histórico cargado? ¿cuotas de la casa elegida? "
                         f"omisiones: {dict(res.omisiones)})")
    t_dia = [m.t_dia for m in res.meta]
    cfg0 = _cfg_con_sigma(cfg_v3, cfg_v3["calibracion_tickets"].get("sigma_g", 0.0), n_draws)
    folds_idx = partir_en_folds(t_dia, int(bo["n_folds"]), int(bo["embargo_dias"]))
    refs = list(res.referencias)

    def _refs_train(f: dict) -> list:
        """Las referencias que ya se conocían al ajustar ese fold: el mismo corte con embargo que las cestas."""
        return [r for r in refs if r.t_dia <= f["test_desde"] - timedelta(days=int(bo["embargo_dias"]))]

    def _elegir_c(cestas_tr: list, refs_tr: list, cfg: dict) -> float:
        if not refs:
            return float(ct.ajustar(cestas_tr, cfg, semilla).c_global)
        return ct.ajustar_ancho([r.pierna for r in refs_tr], [r.p_ref for r in refs_tr], cfg, semilla).c

    def _alcanza(cestas_tr: list, refs_tr: list) -> bool:
        minimo = int(bo["min_cestas_entrenamiento"])
        return len(cestas_tr) >= minimo and (not refs or len(refs_tr) >= minimo)
    entre = [i for i, c in enumerate(cestas) if _entre_ligas(c)]
    dias_cob = (max(t_dia) - min(t_dia)).days if t_dia else 0
    dataset = {"cestas_resueltas": len(cestas), "cestas_excluidas": len(res.excluidas),
               "fraccion_excluida": (len(res.excluidas) / (len(cestas) + len(res.excluidas))) if (cestas or res.excluidas) else None,
               "omisiones": dict(res.omisiones), "cestas_entre_ligas": len(entre), "dias_cobertura": dias_cob,
               "ligas": sorted({p.liga for c in cestas for p in c.piernas}),
               "tasa_gano": float(np.mean([c.gano for c in cestas])) if cestas else None,
               "cestas_por_tamano": {str(n): sum(1 for m in res.meta if m.n == n) for n in sorted({m.n for m in res.meta})},
               "cestas_por_estrato": {str(e): sum(1 for m in res.meta if m.estrato == e) for e in sorted({m.estrato for m in res.meta})},
               "excluidas_por_tipo": {k: sum(1 for m in res.excluidas if m.resultado == k) for k in ("anulada", "pendiente")}}

    # 1) σ_g: protocolo pre-registrado (solo si hay evidencia suficiente; si no, σ_g = 0 y se dice por qué)
    sigma_g, proto_res = 0.0, {"ejecutado": False}
    grid = [float(g) for g in proto["grid"]]
    if len(entre) < int(proto["min_cestas_entre_ligas"]):
        proto_res["motivo"] = f"solo {len(entre)} cestas entre-ligas (< {proto['min_cestas_entre_ligas']}): σ_g = 0"
    elif dias_cob < int(proto["min_dias_cobertura"]):
        proto_res["motivo"] = f"cobertura de {dias_cob} días (< {proto['min_dias_cobertura']}): σ_g = 0"
    elif not folds_idx:
        proto_res["motivo"] = "sin folds: σ_g = 0"
    else:
        proto_res = {"ejecutado": True, "candidatos": {}}
        base_losses, ent = [], set(entre)
        fits = {}                                     # (σ, k) -> c_train, reutilizable
        for g in [0.0] + grid:
            perd = []
            for f in folds_idx:
                tr = [cestas[i] for i in f["idx_train"]]
                te = [cestas[i] for i in f["idx_test"] if i in ent]
                if not _alcanza(tr, _refs_train(f)) or not te:
                    perd.append(np.array([]))
                    continue
                cfg_g = _cfg_con_sigma(cfg_v3, g, n_draws)
                progreso(f"σ_g={g} fold {f['k']}: ajustando c con {len(tr)} cestas")
                c_k = _elegir_c(tr, _refs_train(f), cfg_g)
                perd.append(_logloss_por_cesta(ct._resultados(te, c_k, cfg_g, semilla), te))
            if g == 0.0:
                base_losses = perd
            else:
                proto_res["candidatos"][str(g)] = evaluar_sigma_g(base_losses, perd, proto, len(grid), semilla)
        buenos = [(float(g), r) for g, r in proto_res["candidatos"].items() if r["pasa"]]
        if buenos:
            sigma_g = max(buenos, key=lambda x: x[1]["reduccion_relativa"])[0]
        proto_res["sigma_g_elegido"] = sigma_g

    # 2) folds OOS con el σ_g elegido: ajuste en train, gate en test
    cfg_s = _cfg_con_sigma(cfg_v3, sigma_g, n_draws)
    folds: list[ResultadoFold] = []
    agg = {"p_media": [], "p_cons": [], "y": [], "dia": []}      # cestas de test de TODOS los folds evaluados (para la prueba A)
    for f in folds_idx:
        tr = [cestas[i] for i in f["idx_train"]]
        te = [cestas[i] for i in f["idx_test"]]
        rf = ResultadoFold(f["k"], f["test_desde"].isoformat(), f["test_hasta"].isoformat(), len(tr), len(te))
        if len(tr) < int(bo["min_cestas_entrenamiento"]):
            rf.omitido = f"entrenamiento insuficiente ({len(tr)} < {bo['min_cestas_entrenamiento']})"
        elif not _alcanza(tr, _refs_train(f)):
            rf.omitido = f"cierre insuficiente en el entrenamiento ({len(_refs_train(f))} referencias < {bo['min_cestas_entrenamiento']})"
        elif not te:
            rf.omitido = "sin cestas de test"
        else:
            progreso(f"fold {f['k']}: ajustando c con {len(tr)} cestas, probando en {len(te)}")
            rf.c_train = _elegir_c(tr, _refs_train(f), cfg_s)
            if refs_te := [r for r in refs if f["test_desde"] <= r.t_dia <= f["test_hasta"]]:
                rf.ancho_test = asdict(ct.medir_ancho([r.pierna for r in refs_te], [r.p_ref for r in refs_te], rf.c_train, cfg_s, semilla))
            g = ct.gate_cobertura_tickets(te, rf.c_train, cfg_s, semilla)
            rf.bins_poblados, rf.c_borde = int(g.bins), c_en_borde(rf.c_train)
            rf.gate_modo, rf.gate_aprobado, motivo_min = aplicar_minimos_del_gate(g.modo, bool(g.aprobado), int(g.bins), int(bo["min_buckets_poblados"]), rf.c_borde)
            rf.gate_cobertura, rf.gate_detalle = float(g.cobertura), motivo_min or g.detalle
            res_te = ct._resultados(te, rf.c_train, cfg_s, semilla)
            rf.logloss_test = float(_logloss_por_cesta(res_te, te).mean())
            cc = cfg_s["calibracion_tickets"]
            rf.confiabilidad = tabla_confiabilidad([r.p_media for r in res_te], [r.p_conservadora for r in res_te], [1.0 if k.gano else 0.0 for k in te],
                                                   int(cc["gate_bins"]), int(cc["gate_n_min_bin"]))
            agg["p_media"] += [r.p_media for r in res_te]
            agg["p_cons"] += [r.p_conservadora for r in res_te]
            agg["y"] += [1.0 if k.gano else 0.0 for k in te]
            agg["dia"] += [res.meta[i].dia for i in f["idx_test"]]
        folds.append(rf)
    evaluados = [f for f in folds if f.omitido is None]

    # veredicto: SOLO las pruebas A y B (enmienda v0.14). A se evalúa sobre las cestas RELEVANTES (p_media >= p_media_minima, v0.15).
    filtro = None
    if not evaluados:
        prueba_a = {"modo": "no_evaluable", "motivo": ("ningún fold evaluable: " + "; ".join(f"fold {f.k}: {f.omitido}" for f in folds)) if folds else "sin folds (muy pocos días)",
                    "grupos": [], "global": None, "n": 0}
    elif any(f.c_borde for f in evaluados):
        prueba_a = {"modo": "no_evaluable", "motivo": f"c en el borde del intervalo de búsqueda [{C_MIN}, {C_MAX}] en fold(s) {[f.k for f in evaluados if f.c_borde]}: ajuste no identificado",
                    "grupos": [], "global": None, "n": 0}
    else:
        cfg_a = bo["prueba_calibracion_media"]
        filtro = filtrar_por_p_minima(agg["p_media"], agg["p_cons"], agg["y"], agg["dia"], cfg_a["p_media_minima"])
        prueba_a = evaluar_calibracion_media(filtro["p_media"], filtro["y"], filtro["dia"], cfg_a)
        prueba_a["filtro"] = filtro["resumen"]
        prueba_a["control_negativo"] = control_negativo(filtro["p_media"], filtro["y"], filtro["dia"], cfg_a)
    cc_s = cfg_s["calibracion_tickets"]
    pd_ = res.piernas_dia
    prueba_b = evaluar_sobredispersion([x.dia for x in pd_], [x.liga for x in pd_], [x.p_modelo for x in pd_], [1.0 if x.gano else 0.0 for x in pd_],
                                       bo["prueba_sobredispersion"], sigma_liga=cc_s.get("sigma_liga", 0.0), sigma_g=sigma_g, semilla=semilla)
    veredicto = decidir_veredicto(prueba_a["modo"], prueba_b["modo"])
    gates_ok = veredicto == "superados"
    motivo = f"A (calibración de p_media): {prueba_a['modo']} — {prueba_a['motivo']} | B (sobredispersión día×liga): {prueba_b['modo']} — {prueba_b['motivo']}"
    prueba_c = evaluar_cobertura_cierre([f.ancho_test for f in evaluados if f.ancho_test], bo["cobertura_cierre"]) if refs else None
    if prueba_c:
        motivo += f" | C (ancho contra el cierre): {prueba_c['modo']} — {prueba_c['motivo']}"
        if prueba_c["modo"] != "ok":
            gates_ok, veredicto = False, "no_superados" if prueba_c["modo"] == "fuera_de_rango" or veredicto == "no_superados" else "no_evaluable"
    base_pm, base_pc = (list(filtro["p_media"]), list(filtro["p_cons"])) if filtro else (agg["p_media"], agg["p_cons"])     # la advertencia se refiere a las cestas relevantes
    pm_tot = float(np.mean(base_pm)) if len(base_pm) else None
    cota = {"n_cestas": len(base_pm), "n_cestas_totales": len(agg["p_media"]), "p_media_media": pm_tot,
            "p_conservadora_media": float(np.mean(base_pc)) if len(base_pc) else None,
            "razon": (float(np.mean(base_pc)) / pm_tot) if pm_tot else None,
            "validada": False}                              # la cota NO está validada por A ni por B (B solo descarta incertidumbre COMPARTIDA no modelada)

    # 3) versión final: c sobre TODAS las cestas o todo el cierre (la que se desplegaría) — su validez OOS es la de los folds de arriba
    if refs:                                                                 # un solo c para todo: ningún segmento queda «calibrado»
        ancho = ct.ajustar_ancho([r.pierna for r in refs], [r.p_ref for r in refs], cfg_s, semilla)
        final = ct.ResultadoAjuste(ancho.c, ct.coste(cestas, ancho.c, cfg_s, semilla), [], sorted(list(s) for s in ct.segmentos_cestas(cestas)))
    else:
        ancho, final = None, ct.ajustar(cestas, cfg_s, semilla)
    if c_en_borde(final.c_global):                                           # un c sin identificar no se despliega aunque los folds pasen
        gates_ok, veredicto = False, ("no_evaluable" if veredicto != "no_superados" else veredicto)
        motivo += f" | c final = {final.c_global:.4f} en el borde del intervalo de búsqueda [{C_MIN}, {C_MAX}]: ajuste no identificado"
    cal = decidir_calibrado_con(gates_ok, datos_reales)
    cfg_ct = cfg_s["calibracion_tickets"]
    version = ct.VersionCalibradorTickets(
        datos_hasta=hasta, config_hash=hash_config({"calibracion_tickets": cfg_ct, "backtest_oos": bo, "rangos_cuota": cfg_v3["calibracion_mercado"]["rangos_cuota"],
                                                    **({"tau": {k: cfg_v3["dependencia"][k] for k in ("tau_max", "s_base", "peso_min")}} if refs else {})}),
        n_draws=int(cfg_ct["n_draws"]), semilla=int(semilla), metodo=ct.METODO_ANCHO if refs else ct.METODO_LOGLOSS,
        segmentos_calibrados=final.segmentos_calibrados, segmentos_fallback=final.segmentos_fallback, c_global=float(final.c_global), sigma_liga=cfg_ct.get("sigma_liga", 0.0), sigma_g=float(sigma_g),
        calibrado_con=cal)
    out = ResultadoBacktest(version, gates_ok, veredicto, cal, motivo, folds, float(sigma_g), proto_res, dataset,
                            {"c_global": version.c_global, "coste": final.coste, "ancho": asdict(ancho) if ancho else None,
                             "n_segmentos_calibrados": len(version.segmentos_calibrados),
                             "n_segmentos_fallback": len(version.segmentos_fallback),
                             "sigma_liga": "NO ajustado (extensión de calibracion_tickets pendiente): valor de la config"},
                            prueba_a, prueba_b, cota)
    out.resultado_json = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "datos_reales_declarado": bool(datos_reales),
                          "motivo": motivo, "veredicto": veredicto, "prueba_a": prueba_a, "prueba_b": prueba_b, "prueba_c": prueba_c, "cota": cota,
                          "folds": [asdict(f) for f in folds], "protocolo_sigma_g": proto_res,
                          "dataset": dataset, "ajuste_final": out.ajuste_final, "backtest_oos": bo}
    return out


def ejecutar(conn, cfg_v2: dict, cfg_v3: dict, *, desde: datetime, hasta: datetime, casa: str | None = None, semilla: int = 0,
             datos_reales: bool = False, n_draws: int | None = None, guardar: bool = True, progreso=lambda s: None) -> tuple[ResultadoBacktest, int | None]:
    """Lee la BD, ejecuta el backtest y (si `guardar`) escribe la versión en `versiones_calibrador_tickets`; la confirma quien llama. Devuelve (resultado, id)."""
    casa = casa or cfg_v3["backtest_oos"]["casa"]
    progreso(f"construyendo cestas ex-post {desde.date()} → {hasta.date()} (casa {casa})")
    cestas = construir_cestas_historicas(conn, desde, hasta, cfg_v2, cfg_v3, casa=casa, semilla=semilla)
    r = ejecutar_con_cestas(cestas, cfg_v3, desde=desde, hasta=hasta, semilla=semilla, datos_reales=datos_reales, n_draws=n_draws,
                            progreso=progreso)
    vid = almacen.guardar_version(conn, r.version, gates_ok=r.gates_ok, resultado=r.resultado_json) if guardar else None
    return r, vid


# ----------------------------------------------------------------------------- reporte

ETIQUETA_VEREDICTO = {"superados": "SUPERADOS", "no_superados": "NO SUPERADOS", "no_evaluable": "NO EVALUABLE"}


def _aviso_cota(cota: dict) -> list[str]:
    if not cota or cota.get("razon") is None:
        return []
    razon = cota["razon"]
    return [f"- ⚠️ **`p_conservadora` es una cota {'MUY ' if razon < 0.7 else ''}conservadora: en las {cota['n_cestas']} cestas de test relevantes vale ≈ {100 * razon:.0f} % de `p_media` "
            f"(media {cota['p_conservadora_media']:.3f} frente a {cota['p_media_media']:.3f}).** Los tickets que superen el EV exigido con la cota serán RAROS. "
            "La cota NO está validada (ni por A ni por B): es una honestidad estadística, no un defecto a «arreglar» bajando umbrales."]


def _seccion_pruebas(r: ResultadoBacktest) -> list[str]:
    a, b = r.prueba_a, r.prueba_b
    L = ["## Prueba A — calibración de `p_media` (decide; cestas de todos los folds OOS agregadas)", "",
         f"- Resultado: **{a.get('modo')}** — {a.get('motivo')}"]
    f = a.get("filtro")
    if f:
        L += [f"- **Filtro de relevancia (v0.15): se descartan las cestas con `p_media` < {f['p_media_minima']:g}** (la app no recomendaría un ticket con ~1 % de probabilidad; se filtra por la "
              f"predicción, no por el resultado). Conservadas {f['n_conservadas']} de {f['n_total']}; descartadas {f['n_descartadas']} "
              f"(eventos esperados {f['descartadas_eventos_esperados']:.1f}, observados {f['descartadas_eventos_observados']:.0f}: lo descartado queda a la vista). "
              f"Los {f['n_conservadas']} restantes se agrupan en {5} grupos de IGUAL número de eventos esperados."]
    if a.get("global"):
        g = a["global"]
        L += [f"- Intervalo bilateral {a['z_intervalo']:.2f}σ (grosero {a['z_grosero']:.2f}σ), varianza robusta por día (las cestas de un día comparten partidos). "
              f"Sesgo global: **{a['direccion']}**.", "",
              "| grupo (cuantil de p_media) | n | P media | obs | eventos esperados | eventos obs. | z | dentro 95 % |", "|---|---|---|---|---|---|---|---|"]
        for x in a["grupos"]:
            L.append(f"| {x['grupo']} | {x['n']} | {x['p_media']:.4f} | {x['obs']:.4f} | {x['esperados']:.1f} | {x['eventos']:.0f} | {x['z']:+.2f} | {'sí' if x['dentro'] else 'NO'} |")
        L.append(f"| **global** | {g['n']} | {g['p_media']:.4f} | {g['obs']:.4f} | {g['esperados']:.1f} | {g['eventos']:.0f} | {g['z']:+.2f} | {'sí' if g['dentro'] else 'NO'} |")
        if a.get("mde_relativo_80") is not None:
            L.append(f"- **Sesgo relativo mínimo detectable (80 % de potencia, con la varianza REAL de estos datos): ≈ {100 * a['mde_relativo_80']:.0f} %.** "
                     "Un `ok` solo descarta sesgos mayores que eso, no una calibración fina.")
    if a.get("control_negativo"):
        L += ["", "**Control negativo** (la misma prueba, mismos datos, con `p_media` perturbada: DEBE marcarla `descalibrado`):", "",
              "| `p_media` × | resultado | z global | ¿detectado? |", "|---|---|---|---|"]
        for c in a["control_negativo"]:
            L.append(f"| {c['factor']:g} | {c['modo']} | {'n/d' if c['z_global'] is None else format(c['z_global'], '+.2f')} | {'sí' if c['detectado'] else '**NO**'} |")
        if not all(c["detectado"] for c in a["control_negativo"]):
            L.append("- ⚠️ **La prueba NO detectó alguna perturbación en estos datos: un `ok` de A no es evidencia para errores de esa magnitud.**")
    L += ["", "## Prueba B — sobredispersión de piernas por grupos día × liga (decide)", "",
          f"- Resultado: **{b.get('modo')}** — {b.get('motivo')}"]
    if b.get("T_obs") is not None:
        L.append(f"- {b['n_piernas']} piernas (una por partido) en {b['n_grupos']} grupos día×liga · T observado {b['T_obs']:.2f} "
                 f"(umbral crítico {b['T_critico']:.2f}, sd bajo H0 {b['T_nulo_sd']:.2f}) · p-valor {b['p_valor']:.4f} · potencia para r = {b['r_latente_objetivo']}: {b['potencia']:.2f}")
    L.append("")
    return L


def reporte_md(r: ResultadoBacktest, *, version_id: int | None, generado: datetime | None = None) -> str:
    d, v = r.dataset, r.version
    L = ["# Backtest OOS · calibración de tickets", "",
         f"- Generado: {(generado or datetime.now(timezone.utc)).strftime('%Y-%m-%d %H:%M UTC')}",
         f"- Datos hasta: {v.datos_hasta.isoformat()} · semilla {v.semilla} · n_draws {v.n_draws} · config_hash `{v.config_hash}`",
         f"- Versión guardada: {'id ' + str(version_id) if version_id else '**NO guardada** (--sin-guardar)'}", "",
         "## Veredicto", "",
         f"- **Pruebas A (calibración de `p_media`) y B (sobredispersión día×liga): {ETIQUETA_VEREDICTO[r.veredicto]}** — {r.motivo}",
         *(["- ℹ️ «NO EVALUABLE» significa que NO hay evidencia suficiente para juzgar (muestra chica, eventos esperados bajos, pocos grupos, potencia insuficiente o `c` "
            "sin identificar); NO es un fallo del calibrador ni una aprobación."] if r.veredicto == "no_evaluable" else []),
         *(_aviso_cota(r.cota)),
         "- Pasar A y B es condición NECESARIA, no suficiente, para levantar el techo `CON_RESERVAS`: ninguna de las dos valida la incertidumbre idiosincrática (τ) de cada "
         "partido, que es la que más ensancha `p_conservadora`. Mientras no pasen, el techo se mantiene (fail-closed).",
         f"- `calibrado_con`: **{r.calibrado_con}**" + ("" if r.calibrado_con != "sinteticos" else
                                                   " (gates OK pero NO se declararon datos reales: no sirve para apagar `modo_experimental`)"),
         f"- `c_global` = **{v.c_global:.4f}** · σ_g = **{v.sigma_g}** · σ_ℓ = {v.sigma_liga} (NO ajustado)",
         "- `modo_experimental` NO se modifica aquí: apagarlo es una decisión humana, solo si los gates pasan con `oos_real`.", "",
         "## Datos", "",
         f"- Cestas resueltas: {d['cestas_resueltas']} · excluidas: {d['cestas_excluidas']} "
         f"(**{'n/d' if d['fraccion_excluida'] is None else f'{100 * d['fraccion_excluida']:.1f}%'} del total**; anuladas {d['excluidas_por_tipo']['anulada']}, "
         f"pendientes {d['excluidas_por_tipo']['pendiente']})",
         f"- Entre-ligas: {d['cestas_entre_ligas']} · cobertura {d['dias_cobertura']} días · ligas: {', '.join(d['ligas']) or '—'}",
         f"- Tasa de 'ganan todas' observada: {'n/d' if d['tasa_gano'] is None else f'{d['tasa_gano']:.3%}'}",
         f"- Partidos/días no usados: {d['omisiones'] or 'ninguno'}", "",
         f"- Cestas por tamaño: {d['cestas_por_tamano']} · por estrato de P nominal (0.05): {d['cestas_por_estrato']}", "",
         *_seccion_pruebas(r),
         "## Folds walk-forward (ajuste SOLO en train). El gate por buckets es INFORMATIVO desde v0.14 (no decide)", "",
         "| fold | test | n_train | n_test | c (train) | gate | buckets | cobertura | log-loss test | nota |", "|---|---|---|---|---|---|---|---|---|---|"]
    for f in r.folds:
        if f.omitido:
            L.append(f"| {f.k} | {f.test_desde[:10]} → {f.test_hasta[:10]} | {f.n_train} | {f.n_test} | — | — | — | — | — | omitido: {f.omitido} |")
        else:
            L.append(f"| {f.k} | {f.test_desde[:10]} → {f.test_hasta[:10]} | {f.n_train} | {f.n_test} | {f.c_train:.4f}{' ⚠borde' if f.c_borde else ''} | "
                     f"**{f.gate_modo}** | {f.bins_poblados} | {f.gate_cobertura:.2f} | {f.logloss_test:.4f} | {f.gate_detalle} |")
    if r.ajuste_final["ancho"]:
        L += ["", "## Ancho de los intervalos contra el cierre sin margen (prueba C: el test de cada fold)", "",
              "La versión queda **en sombra**: la app no la usa mientras `dependencia.modo_ancho` diga `sombra` (docs/operacion.md §19).", "",
              "| fold | c | piernas | cierre ≥ cuantil q | dentro del central | dentro del 95 % |", "|---|---|---|---|---|---|",
              *(f"| {f.k} | {x['c']:.4f} | {x['n']} | {x['cobertura_q']:.3f} | {x['cobertura_central']:.3f} | {x['cobertura_ic95']:.3f} |" for f in r.folds if (x := f.ancho_test))]
    L += ["", "## Tabla de confiabilidad por bucket (DIAGNÓSTICO: no decide ningún gate)", "",
          "Mismos buckets de `p_conservadora` que el gate. `obs − P media` ≈ 0 ⇒ la probabilidad central está calibrada; `P media − p_cons` es la holgura de la cota. "
          "El gate compara `obs` con `p_cons` media por bucket. `*` = bucket con menos de `gate_n_min_bin` cestas (no cuenta en el gate).", ""]
    for f in r.folds:
        if f.omitido or not f.confiabilidad:
            continue
        L += [f"**Fold {f.k}** (c = {f.c_train:.4f})", "", "| bucket p_cons | n | obs | P media | p_cons media | obs − P media | obs ≥ p_cons |", "|---|---|---|---|---|---|---|"]
        for t in f.confiabilidad:
            L.append(f"| {t['bucket'][0]:.2f}–{t['bucket'][1]:.2f}{'' if t['cuenta_en_gate'] else ' *'} | {t['n']} | {t['tasa_observada']:.3f} | {t['p_media']:.3f} | "
                     f"{t['p_conservadora']:.3f} | {t['tasa_observada'] - t['p_media']:+.3f} | {'sí' if t['supera_la_cota'] else 'no'} |")
        L.append("")
    p = r.protocolo_sigma_g
    L += ["", "## Protocolo de σ_g (decisión 13)", ""]
    if not p.get("ejecutado"):
        L.append(f"- No se ejecutó: {p.get('motivo')}. σ_g = 0 (valor por defecto del protocolo).")
    else:
        for g, x in p["candidatos"].items():
            L.append(f"- σ_g = {g}: " + ("**PASA**" if x["pasa"] else "no pasa") + f" — reducción relativa {100 * x.get('reduccion_relativa', 0):.2f}% "
                     f"(mín 1%), IC inferior de la mejora {x.get('ic_inferior_dif', float('nan')):.5f} (debe ser > 0), "
                     f"folds con mejora {x.get('folds_con_mejora')} · condiciones {x.get('condiciones')}")
        L.append(f"- σ_g elegido: **{p['sigma_g_elegido']}**")
    L += ["", "## Segmentos", "",
          f"- Calibrados (≥ n_min cestas): {r.ajuste_final['n_segmentos_calibrados']} · fallback global: {r.ajuste_final['n_segmentos_fallback']}",
          "", "## Qué NO cubre este reporte", "",
          "- `σ_ℓ` no se ajusta (extensión pendiente de `calibracion_tickets`); `c` es global con segmentos marcados calibrado/fallback.",
          "- La validez OOS es la de los folds de arriba; `c_global` final se ajusta con TODAS las cestas.",
          "- Las cestas anuladas/pendientes se excluyen del ajuste (revisión de la decisión 5): la fracción excluida está arriba; si es material, es sesgo potencial.",
          "- El histórico no reproduce CRS ni frescura (decisión 5: no se filtra por aprobación); cuotas históricas con marca temporal aproximada (inicio − 2 días).",
          "- Cerebro 2 no interviene en este backtest: validar la ruta `APROBADO` exige además un backtest de tickets+auditor (no existe aún).", ""]
    return "\n".join(L)
