"""Recálculo del Módulo 1 y el Módulo 2: predicción inmutable -> picks -> parlays -> exposición.

Política de paper trading (para que ROI y CLV no se inflen):
* Un pick por partido y selección; como máximo `max_simples_con_stake_por_partido` con stake por partido.
* Un parlay registrado por día (el primero que se genera con cuotas vigentes). Los recálculos
  posteriores muestran alternativas en vivo, pero no se registran como apuestas nuevas.
* Un pick ya registrado nunca se borra: si pierde valor recibe el evento 'valor_perdido'.
* Un pick ocupa su parte del tope diario desde que se crea, aunque pierda valor o se liquide. Solo la suelta si se anula o si la
  persona lo descarta antes del partido.
* EV, Kelly y stake salen de la cuota neta de impuestos (ADR 0016). Un pick registrado antes de descontarlos se sigue revaluando en bruto,
  contra el umbral con el que nació: pierde valor si baja el precio o la probabilidad, no porque cambió la cuenta.
* El Ticket V3 aprobado ocupa el mismo tope. Otra decisión lo reemplaza o lo retira mientras no empiece su primer partido; desde ahí está
  en juego y cuenta todo el día. Cada decisión guarda qué tickets estaban en juego al llegar (`en_juego`): vale lo que se sabía entonces,
  y un cambio de hora posterior no quita un ticket de la cuenta ni regresa uno retirado.
* Orden cuando no cabe todo: lo ya comprometido (picks, parlay guardado, ticket en juego), el ticket del día y las simples nuevas.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from psycopg import IntegrityError
from psycopg.errors import RaiseException, UndefinedTable
from psycopg.types.json import Jsonb

from golmodel.casas import FILA_MANUAL, PerfilImpuestos, hash_reglas, perfil_activo
from golmodel.config import cargar_v3
from golmodel.ingesta.competiciones import compiten, copas_sin_seguir, es_copa_de
from golmodel.integracion import beta as modo_beta
from golmodel.integracion import mercados_extendidos
from golmodel.modelos import crs as crs_mod
from golmodel.modelos import devig
from golmodel.modelos.combinacion import matriz_mercado, p_ajustada, p_ajustada_push
from golmodel.modelos.contexto import ajuste_equipo
from golmodel.modelos.dixon_coles import ModeloDC
from golmodel.modelos.matriz import Matriz, matriz_marcadores
from golmodel.modelos.mercados import CONDICIONES, GRUPO_DE, GRUPOS, PUSH, probabilidad, probabilidad_push
from golmodel.motor.bankroll import (
    Apuesta,
    asignar_exposicion,
    kelly_neto,
    log_crecimiento_neto,
    stake_u,
)
from golmodel.motor.valor import Umbral, clasificar, ev_neto, p_suficiente, umbral_efectivo, umbral_sin_mercado
from golmodel.servicios import pronostico_selecciones
from golmodel.servicios.modelo import alpha_para
from golmodel import repositorio as repo

log = logging.getLogger(__name__)

MOTIVO_ERROR = "error: "                # así empieza el motivo de un partido omitido por una excepción (lo lee vistas.estado)
AGREGADOS = {"promedio", "maximo"}      # no son casas reales: no entran al consenso
EVENTOS_CIERRAN = ("valor_perdido", "anulado", "descartado_usuario")     # el pick ya no se revalúa
EVENTOS_LIBERAN = ("anulado", "descartado_usuario")                      # el pick deja de contar en el tope diario
DECISIONES = ("apostado_real", *EVENTOS_LIBERAN)
# Última decisión sobre el pick `p`. Los eventos de valor y de vigencia no lo son: que el precio se mueva no cambia lo comprometido.
SQL_DECISION = f"""(SELECT e.tipo FROM pick_eventos e WHERE e.pick_id = p.id AND e.tipo IN {DECISIONES}
                     ORDER BY e.creado_en DESC, e.id DESC LIMIT 1)"""


def _j(o):
    return Jsonb(o, dumps=lambda x: json.dumps(x, default=str, ensure_ascii=False))


def vigente(capturada: datetime, inicio: datetime, ahora: datetime, cfg: dict) -> bool:
    if repo.ya_empezo(inicio, ahora):
        return False
    f = cfg["frescura"]
    limite = f["cuotas_max_min_cerca"] if (inicio - ahora) < timedelta(hours=f["horas_cerca_inicio"]) \
        else f["cuotas_max_min"]
    return (ahora - capturada) <= timedelta(minutes=limite)


def grupo_alpha(s: str) -> str:
    g = GRUPO_DE[s]
    return "1X2" if g in ("1X2", "DC") else g


def probs_mercado(cuotas: pd.DataFrame, cfg: dict) -> tuple[dict[str, float], set[str], dict[str, float]]:
    """(p sin margen por selección, selecciones con referencia sustituta, q condicional de AH ±1.0)."""
    mk = cfg["mercado"]
    ref, metodo = mk["casa_referencia"].lower(), mk["metodo_devig"]
    p: dict[str, float] = {}
    sust: set[str] = set()
    if cuotas.empty:
        return p, sust, {}
    for grupo, sels in GRUPOS.items():
        sub = cuotas[cuotas["seleccion"].isin(sels)]
        r = sub[sub["casa"] == ref].set_index("seleccion")["cuota"]
        if set(sels) <= set(r.index):
            p.update(dict(zip(sels, devig.quitar_margen([r[s] for s in sels], metodo))))
            continue
        por_casa = {}
        for casa, d in sub[~sub["casa"].isin(AGREGADOS | {FILA_MANUAL})].groupby("casa"):
            dd = d.set_index("seleccion")["cuota"]
            if set(sels) <= set(dd.index):
                por_casa[casa] = [dd[s] for s in sels]
        c = devig.consenso(por_casa, metodo=metodo, min_casas=mk["min_casas_consenso"])
        if c is not None:
            p.update(dict(zip(sels, c)))
            sust |= set(sels)
    if all(k in p for k in ("1X2:1", "1X2:X", "1X2:2")):
        p["DC:1X"], p["DC:X2"], p["DC:12"] = p["1X2:1"] + p["1X2:X"], p["1X2:X"] + p["1X2:2"], p["1X2:1"] + p["1X2:2"]
        if "1X2:1" in sust:
            sust |= {"DC:1X", "DC:X2", "DC:12"}
    q_push = {s: p.pop(s) for s in list(p) if s in PUSH}     # en ±1.0 es P(gana | no push)
    return p, sust, q_push


def _lote_referencia(cuotas: pd.DataFrame, selecciones: set[str], sustitutas: set[str], cfg: dict) -> uuid.UUID | None:
    """La captura más reciente de las que dieron la p de mercado de `selecciones` (ver `probs_mercado`). Se guarda con la predicción, y la
    base comprueba con ella que ninguna cuota usada es posterior."""
    if cuotas.empty:
        return None
    casa, sel = cuotas["casa"], cuotas["seleccion"]
    del_consenso = sel.isin(sustitutas) & ~casa.isin(AGREGADOS | {FILA_MANUAL})
    de_referencia = ~sel.isin(sustitutas) & (casa == cfg["mercado"]["casa_referencia"].lower())
    usadas = cuotas[sel.isin(selecciones) & (del_consenso | de_referencia)]
    return None if usadas.empty else usadas.sort_values("capturada_en")["lote"].iloc[-1]


@dataclass
class Contexto:
    partido: dict
    prediccion_id: int
    matriz: Matriz
    matriz_decision: Matriz
    crs: crs_mod.ResultadoCRS
    sel: dict[str, dict]
    cuotas_ejec: dict[str, dict]
    p_mercado: dict[str, float]
    sustitutas: set[str]
    mm: Matriz | None
    avisos: list[str] = field(default_factory=list)
    sugerencia_ah: dict | None = None


def _copas_a_la_vista(conn, cfg: dict, liga: str, desde: datetime, hasta: datetime, ahora: datetime) -> bool:
    """¿Todo partido de las copas de `liga` entre `desde` y `hasta` lo tuvo a la vista una revisión de The Odds API anterior a él y a `ahora`? Cada
    una (`Pipeline._competiciones_mercado`) trae los partidos de los próximos `recalculo.dias` y dice en `sin_revisar` qué competiciones le faltaron:
    solo estorban las copas de esa liga. Las guardadas antes de que existiera ese dato no valen si tuvieron cualquier aviso o falla. Que falle una liga
    con modelo no cambia lo que revisó, aunque deje la etapa en `error`."""
    zona, dias = ZoneInfo(cfg["zona_horaria"]), max(cfg["recalculo"]["dias"]) + 1
    for r in conn.execute("""SELECT iniciada_en, resumen -> 'mercado' -> 'sin_revisar' AS faltaron FROM ejecucion_etapas
                             WHERE etapa = 'cuotas' AND estado IN ('ok', 'error') AND iniciada_en BETWEEN %s AND %s AND resumen -> 'mercado' ? 'resultados'
                               AND (resumen -> 'mercado' ? 'sin_revisar' OR resumen -> 'mercado' -> 'avisos' = '[]'
                                    AND coalesce(resumen -> 'mercado' -> 'con_error', '{}') = '{}') ORDER BY iniciada_en""",
                          (desde - timedelta(days=dias), ahora)).fetchall():
        if any(es_copa_de(c, liga, cfg["crs"]["copas"]["ligas"]) for c in r["faltaron"] or ()):
            continue
        if r["iniciada_en"] > desde:
            return False                                                    # hueco: hasta `desde` alcanzaba la anterior
        alcance = datetime.combine(r["iniciada_en"].astimezone(zona).date() + timedelta(days=dias), datetime.min.time(), timezone.utc)
        desde = max(desde, alcance)
    return desde >= hasta


def _calendario_crs(conn, cfg: dict, partido: dict, ahora: datetime) -> tuple[pd.DataFrame, dict[str, str]]:
    """Calendario de los dos equipos antes del partido, en sus competiciones (ver `crs.calendario_medible`).

    Sale de `partidos` (la liga propia y las competiciones solo mercado que juegan sus clubes) más lo que otra fuente haya dejado en
    `calendario_equipos`. No entran el propio partido, su fecha tentativa repetida ni los aplazados o cancelados.

    Se conoce todo lo que jugó un equipo si se descargó el calendario completo de esos días (`calendario_cobertura`) de una fuente que trae a
    ese equipo, o si el sistema sigue todas las copas de su liga y las revisó a tiempo."""
    umbral, liga = cfg["crs"]["umbrales"]["fatiga"], partido["liga"]
    ids, inicio = [partido["local_id"], partido["visitante_id"]], partido["inicio"].astimezone(timezone.utc)
    q = {"ids": ids, "pid": partido["id"], "ini": inicio, "dias": umbral["dias_calendario"], "liga": partido["liga_id"], "loc": ids[0], "vis": ids[1]}
    propios = [f for f in conn.execute("""
        SELECT eq.id::text AS equipo, p.inicio, l.nombre AS competicion, p.local_id = eq.id AS es_local, NOT l.solo_mercado AS es_liga,
               p.estado IN ('finalizado', 'en_juego') AS jugado, p.estado, l.odds_api_sport_key AS clave
        FROM unnest(%(ids)s::int[]) AS eq(id) JOIN partidos p ON eq.id IN (p.local_id, p.visitante_id) JOIN ligas l ON l.id = p.liga_id
        WHERE p.id <> %(pid)s AND p.inicio < %(ini)s AND p.inicio >= %(ini)s - make_interval(days => %(dias)s) AND (l.solo_mercado OR l.id = %(liga)s)
          AND NOT (p.estado = 'programado' AND (p.liga_id, p.local_id, p.visitante_id) = (%(liga)s, %(loc)s, %(vis)s))
        ORDER BY p.inicio, l.nombre""", q).fetchall() if f["es_liga"] or compiten(f["clave"] or "", liga, cfg["crs"]["copas"]["ligas"])]
    # Un partido anotado antes de jugarse está por confirmar: consta que se jugó cuando la fuente lo siguió trayendo ya pasada su hora.
    ajenos = conn.execute("""SELECT equipo_id::text AS equipo, inicio, competicion, es_local, es_liga, fuente, capturado_en > inicio + interval '2 hours' AS jugado
                             FROM calendario_equipos WHERE equipo_id = ANY(%(ids)s) AND inicio < %(ini)s - interval '24 hours'
                               AND inicio >= %(ini)s - make_interval(days => %(dias)s) ORDER BY inicio, competicion""", q).fetchall()

    desde, hasta = inicio - timedelta(hours=umbral["horas_descanso"]), inicio - timedelta(hours=24)
    dias = [desde.date() + timedelta(days=k) for k in range((hasta.date() - desde.date()).days + 1)]
    cubiertos = {r["dia"]: r["fuente"] for r in conn.execute("SELECT dia, fuente FROM calendario_cobertura WHERE dia = ANY(%s)", (dias,))}
    incompleto = {}
    for eq in map(str, ids):
        if len(cubiertos) < len(dias) or not set(cubiertos.values()) <= {f["fuente"] for f in ajenos if f["equipo"] == eq}:
            incompleto[eq] = "no consta que se revisaran todas las copas en esos días"
    if incompleto:
        apagadas = {r["clave"] for r in conn.execute("SELECT odds_api_sport_key AS clave FROM ligas WHERE solo_mercado AND NOT activa")}
        if faltan := copas_sin_seguir(liga, cfg, dias, apagadas):
            incompleto = dict.fromkeys(incompleto, f"calendario incompleto: {', '.join(faltan)}")
        elif _copas_a_la_vista(conn, cfg, liga, desde, hasta, ahora):
            incompleto = {}

    # El mismo partido en las dos fuentes: manda `partidos`, que sabe si se jugó.
    ajenos = [f for f in ajenos if not any(p["equipo"] == f["equipo"] and abs(p["inicio"] - f["inicio"]) <= timedelta(hours=6) for p in propios)]
    filas = [f for f in propios if f["estado"] not in ("pospuesto", "cancelado", "abandonado")] + ajenos
    df = pd.DataFrame(filas, columns=["equipo", "inicio", "competicion", "es_local", "es_liga", "jugado"])
    df["inicio"] = pd.to_datetime(df["inicio"], utc=True)
    return crs_mod.calendario_medible(df, [str(x) for x in ids], inicio, ahora, umbral, incompleto)


def _ajuste_bajas(conn, partido: dict, equipo_id: int, cfg: dict) -> tuple[float, dict]:
    filas = conn.execute("""
        SELECT DISTINCT ON (jugador_nombre) jugador_nombre, tipo, participacion
        FROM contexto_lesiones WHERE partido_id = %s AND equipo_id = %s AND vigente
        ORDER BY jugador_nombre, capturado_en DESC
    """, (partido["id"], equipo_id)).fetchall()
    if not filas:
        return 0.0, {}
    if partido["liga"] not in cfg["contexto"]["ligas_con_ajuste"]:
        return 0.0, {"aviso": "bajas informadas; sin ajuste de λ en esta liga (sin xG+xA por jugador)",
                     "bajas": [f["jugador_nombre"] for f in filas]}
    prod = pd.DataFrame(conn.execute("""
        SELECT j.nombre AS jugador, jp.minutos, jp.xg::float8 AS xg, jp.xa::float8 AS xa
        FROM jugador_produccion jp JOIN jugadores j ON j.id = jp.jugador_id
        WHERE jp.equipo_id = %s AND jp.temporada = %s AND jp.fuente = 'understat'
    """, (equipo_id, partido["temporada"])).fetchall(), columns=["jugador", "minutos", "xg", "xa"])
    a = ajuste_equipo([{"jugador": f["jugador_nombre"], "tipo": f["tipo"]} for f in filas], prod, cfg)
    return a.fraccion, {"fraccion": a.fraccion, "detalle": list(a.detalle), "no_resueltos": list(a.no_resueltos),
                        "topado": a.topado}


def construir_mercado(conn, cfg: dict, modelo: ModeloDC, version_id: int, partido: dict, ahora: datetime) -> int | None:
    """Predicción de una competición SIN modelo propio (Champions, selecciones…): todo sale del mercado.

    p_mercado = cuotas sin margen (Pinnacle, o consenso de ≥3 casas); los mercados derivados (BTTS, O/U, hándicap)
    salen de la matriz implícita del mercado (λ ajustadas a 1X2 + O/U 2.5). α = 0: la decisión ES el mercado.
    No se generan picks ni CRS: sin modelo no hay una ventaja propia que medir."""
    gmax = cfg["modelo"]["goles_max"]
    cuotas = repo.cuotas_vigentes(conn, partido["id"], ahora)
    p_mk, sust, q_push = probs_mercado(cuotas, cfg)
    mmk = matriz_mercado(p_mk, modelo.rho, gmax=gmax) if p_mk else None
    if mmk is None or not mmk.usable:
        return None
    m = mmk.matriz
    # Selecciones nacionales: modelo PROPIO (histórico con amistosos) + factores de partido (altitud, clima, motivación, ambiente).
    # Se mezcla con el mercado con α = selecciones_modelo.alpha. Si no aplica (clubes, sin historial), queda solo mercado como antes.
    sel_info = None
    try:
        from golmodel.servicios import pronostico_selecciones as ps
        sel_info = ps.para_partido(cfg, partido, (m.lambda_local, m.lambda_visitante), conn=conn)
    except Exception:                                             # noqa: BLE001 — opcional: nunca tumba la predicción de mercado
        sel_info = None
    m_mod, alpha = None, 0.0
    if sel_info is not None and sel_info.lambda_modelo is not None:
        alpha = sel_info.alpha
        m_mod = matriz_marcadores(*sel_info.lambda_modelo, m.rho, gmax)
        m_fin = matriz_marcadores(*sel_info.lambda_final, m.rho, gmax)
    sel = {}
    for s in CONDICIONES:
        pw, pp = probabilidad(m, s), probabilidad_push(m, s)
        if s in PUSH and s in q_push:
            pm, pad = q_push[s] * (1 - pp), q_push[s] * (1 - pp)
        elif s in p_mk:
            pm = pad = p_mk[s]
        else:
            pm, pad = None, None         # derivado de la matriz implícita: el panel lo calcula de lambda_mercado
        if m_mod is not None:
            pw, pp = probabilidad(m_mod, s), probabilidad_push(m_mod, s)
            pad = alpha * pw + (1 - alpha) * pm if pm is not None else None
        sel[s] = (pw, pp, pm, pad)
    lam_l, lam_v, mat_guardar = m.lambda_local, m.lambda_visitante, m
    crs_json = {"_solo_mercado": True}
    if m_mod is not None:
        lam_l, lam_v, mat_guardar = m_fin.lambda_local, m_fin.lambda_visitante, m_fin
        crs_json = {"_solo_mercado": False, "_selecciones": {
            "fuente": sel_info.fuente, "alpha": alpha, "lambda_modelo": list(sel_info.lambda_modelo),
            "razones": sel_info.factores.razones + sel_info.avisos, "factores": sel_info.factores.detalle}}
    pid = conn.execute("""
        INSERT INTO predicciones (partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante,
            rho, ajuste_local, ajuste_visitante, matriz, masa_truncada, lambda_mercado_local, lambda_mercado_visitante, lote_cuotas,
            cr_scores, crs_completo, crs_alerta, crs_version, crs_modo_ajuste)
        VALUES (%s,%s,'produccion',%s,%s,%s,%s,%s,0,0,%s,%s,%s,%s,%s,%s,false,'INSUFICIENTE',%s,%s)
        RETURNING id
    """, (partido["id"], version_id, ahora, ahora, lam_l, lam_v, m.rho, mat_guardar.aplanada(),
          mat_guardar.masa_truncada, m.lambda_local, m.lambda_visitante, _lote_referencia(cuotas, {*p_mk, *q_push}, sust, cfg), _j(crs_json),
          cfg["crs"]["version"], cfg["crs"]["ajuste_favorito"]["modo"])).fetchone()["id"]
    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_push,
                p_mercado, metodo_devig, p_mercado_consenso, alpha, alpha_calibrado, p_adj)
            VALUES (%s, %s, 'produccion', %s, %s, %s, %s, %s, %s, %s, false, %s)
        """, [(pid, s, pw, pw, pp, pm, cfg["mercado"]["metodo_devig"] if pm is not None else None, s in sust, alpha, pad)
              for s, (pw, pp, pm, pad) in sel.items()])
    return pid


def cuotas_ejecucion(cuotas: pd.DataFrame, partido: dict, ahora: datetime, cfg: dict) -> dict[str, dict]:
    """Cuota de ejecución por selección: casa fija; la captura manual VIGENTE la reemplaza.
    Fuente única: la usan `construir` (V2) y `integracion/candidatas.py` (V3) para no divergir."""
    ejec: dict[str, dict] = {}
    if not cuotas.empty:
        for casa in (cfg["mercado"]["casa_ejecucion"], FILA_MANUAL):
            for r in cuotas[cuotas["casa"] == casa].itertuples():
                vig = vigente(r.capturada_en, partido["inicio"], ahora, cfg)
                if casa == FILA_MANUAL and not vig:
                    continue
                ejec[r.seleccion] = {"cuota": float(r.cuota), "cuota_id": int(r.id), "casa_id": int(r.casa_id),
                                     "capturada_en": r.capturada_en, "vigente": vig, "casa": casa}
    return ejec


def _factores_club(cfg: dict, partido: dict):
    """Factores de partido para CLUBES (Liga MX con altitud, etc.). Solo aplica si factores_partido.aplicar_clubes y si
    algún equipo está en config/sedes.yaml o el partido tiene motivación cargada. Nunca tumba la predicción."""
    cf = cfg.get("factores_partido") or {}
    if not (cf.get("activo") and cf.get("aplicar_clubes")):
        return None
    try:
        from golmodel.modelos import factores_partido as fp
        from golmodel.servicios import pronostico_selecciones as ps
        if ps._CACHE["sedes"] is None:
            ps._CACHE["sedes"] = fp.cargar_sedes()
        sedes = ps._CACHE["sedes"]
        loc, vis = partido["local"], partido["visitante"]
        mot, baj = ps.a_mano(cfg, loc, vis, partido.get("inicio"))
        if loc not in sedes and vis not in sedes and not mot and not baj:
            return None
        t_sede = t_vis = None
        if loc in sedes and vis in sedes and partido.get("inicio") is not None:
            if ps._CACHE["clima"] is None:
                from golmodel.ingesta.proveedores.clima import Clima
                ps._CACHE["clima"] = Clima()
            t_sede = ps._CACHE["clima"].temperatura(sedes[loc]["lat"], sedes[loc]["lon"], partido["inicio"])
            t_vis = ps._CACHE["clima"].media_dia(sedes[vis]["lat"], sedes[vis]["lon"], partido["inicio"])
        f = fp.calcular(loc, vis, sedes, cf, temp_sede=t_sede, temp_casa_visitante=t_vis, motivacion=mot, bajas=baj,
                        escala=float(cf.get("escala_clubes", 0.5)))          # el Dixon-Coles del club ya absorbe parte (juega ahí cada 15 días)
        return f if f.razones else None
    except Exception:                                             # noqa: BLE001
        return None


def construir(conn, cfg: dict, modelo: ModeloDC, version_id: int, hp: dict, partido: dict,
              hist: pd.DataFrame, ahora: datetime) -> Contexto | None:
    kl, kv = str(partido["local_id"]), str(partido["visitante_id"])
    if kl not in modelo.peso_efectivo or kv not in modelo.peso_efectivo:
        return None
    gmax = cfg["modelo"]["goles_max"]
    aj_l, det_l = _ajuste_bajas(conn, partido, partido["local_id"], cfg)
    aj_v, det_v = _ajuste_bajas(conn, partido, partido["visitante_id"], cfg)
    fac = _factores_club(cfg, partido)                     # altitud, clima, motivación y ambiente (si el club está en config/sedes.yaml)
    # ajuste_* (bajas) se guarda tal cual (la base exige <= 0); los factores (pueden subir λ) solo entran a la matriz.
    fl, fv = (fac.mult_local, fac.mult_visitante) if fac is not None else (1.0, 1.0)
    if fac is not None:
        det_l = {**det_l, "factores": fac.razones}
    base = modelo.matriz(kl, kv, gmax=gmax)
    m = modelo.matriz(kl, kv, gmax=gmax, ajuste_local=(1 + aj_l) * fl - 1, ajuste_visitante=(1 + aj_v) * fv - 1)

    cuotas = repo.cuotas_vigentes(conn, partido["id"], ahora)
    p_mk, sust, q_push = probs_mercado(cuotas, cfg)
    mmk = matriz_mercado(p_mk, modelo.rho, gmax=gmax) if p_mk else None
    mm = mmk.matriz if (mmk and mmk.usable) else None

    # --- CRS antes de las cuotas justas finales
    cal, sin_cal = _calendario_crs(conn, cfg, partido, ahora)
    h_liga = hist[hist["liga"] == partido["liga"]]
    tab, sin_tabla = crs_mod.tabla_motivacion(h_liga, partido["liga"], partido["temporada"], partido["inicio"],
                                              cfg["crs"]["jornadas"].get(partido["liga"]), kl, kv, partido["fase"])
    entrada = crs_mod.EntradaCRS(
        inicio=partido["inicio"], local=kl, visitante=kv,
        p_modelo_local=probabilidad(m, "1X2:1"), p_modelo_visitante=probabilidad(m, "1X2:2"),
        p_mercado_local=p_mk.get("1X2:1"), p_mercado_visitante=p_mk.get("1X2:2"),
        historial=h_liga, calendario=cal, calendario_completo=True, sin_calendario=sin_cal,
        tabla=tab, motivo_sin_tabla=sin_tabla, fronteras=cfg["crs"]["objetivos"].get(partido["liga"], []))
    res = crs_mod.calcular(entrada, cfg)
    m_crs = crs_mod.matriz_ajustada(m, res, cfg, gmax) if res.veto else None
    modo = cfg["crs"]["ajuste_favorito"]["modo"]
    m_dec = m_crs if (m_crs is not None and modo == "activo") else m

    # --- segundo modelo: Elo de clubes en ensamble con el Dixon-Coles para el 1X2 (solo ligas activadas en la calibración)
    from golmodel.modelos import elo_clubes
    p_ens = None
    pe = elo_clubes.p_partido(hist, cfg, hp.get("elo") or {}, partido["liga"], kl, kv)
    if pe is not None:
        p_ens = elo_clubes.mezclar({x: probabilidad(m_dec, x) for x in elo_clubes.SEL_1X2}, pe, float(hp["elo"]["w"]))
        det_l = {**det_l, "elo_ensamble": {"w_dc": hp["elo"]["w"], **{k: round(v, 4) for k, v in pe.items()}}}

    # --- probabilidades por selección
    sel: dict[str, dict] = {}
    for s in CONDICIONES:
        alpha, cal_a = alpha_para(hp, cfg, partido["liga"], grupo_alpha(s), consenso=s in sust)
        pw, pp = probabilidad(m_dec, s), probabilidad_push(m_dec, s)
        if p_ens is not None and s in p_ens:
            pw = p_ens[s]
        fila = {"p_modelo": pw, "p_sin_ajuste": probabilidad(base, s), "p_push": pp,
                "p_crs": probabilidad(m_crs, s) if m_crs is not None else None,
                "alpha": alpha, "alpha_calibrado": cal_a, "p_mercado": None, "p_adj": None, "p_adj_pierde": None}
        if s in PUSH and s in q_push:
            w, _, l = p_ajustada_push(pw, pp, 1 - pw - pp, q_push[s], alpha)
            fila.update(p_mercado=q_push[s] * (1 - pp), p_adj=w, p_adj_pierde=l)
        elif s in p_mk:
            fila.update(p_mercado=p_mk[s], p_adj=p_ajustada(pw, p_mk[s], alpha))
        sel[s] = fila

    fav = res.favorito
    sfav = None if fav is None else ("1X2:1" if fav == "local" else "1X2:2")
    pid = conn.execute("""
        INSERT INTO predicciones (partido_id, version_id, origen, creada_en, info_hasta, lambda_local,
            lambda_visitante, rho, ajuste_local, ajuste_visitante, matriz, masa_truncada,
            lambda_mercado_local, lambda_mercado_visitante, lote_cuotas,
            cr_scores, crs_total, crs_puntos_brutos, crs_maximo_disponible, crs_completo, crs_alerta, crs_favorito,
            crs_p_fav_modelo, crs_p_fav_mercado, crs_veto, crs_veto_simples, crs_selecciones_vetadas,
            crs_version, crs_modo_ajuste, matriz_crs)
        VALUES (%s,%s,'produccion',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
    """, (partido["id"], version_id, ahora, ahora, m.lambda_local, m.lambda_visitante, m.rho, aj_l, aj_v,
          m.aplanada(), m.masa_truncada,
          mm.lambda_local if mm else None, mm.lambda_visitante if mm else None, _lote_referencia(cuotas, {*p_mk, *q_push}, sust, cfg),
          _j({k: v for k, v in res.a_json()["componentes"].items()} | {"_bajas": {"local": det_l, "visitante": det_v}}),
          res.total, res.puntos_brutos, res.maximo_disponible, res.completo, res.alerta, fav,
          probabilidad(m, sfav) if sfav else None, p_mk.get(sfav) if sfav else None,
          res.veto, res.veto and cfg["crs"]["veto"]["aplica_simples"], list(res.selecciones_vetadas),
          res.version, modo, m_crs.aplanada() if m_crs is not None else None)).fetchone()["id"]
    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste,
                p_push, p_modelo_crs, p_mercado, metodo_devig, p_mercado_consenso, alpha, alpha_calibrado, p_adj)
            VALUES (%s, %s, 'produccion', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, [(pid, s, f["p_modelo"], f["p_sin_ajuste"], f["p_push"], f["p_crs"], f["p_mercado"],
               cfg["mercado"]["metodo_devig"] if f["p_mercado"] is not None else None, s in sust, f["alpha"],
               f["alpha_calibrado"], f["p_adj"]) for s, f in sel.items()])

    # --- cuotas de ejecución: casa fija; la captura manual vigente la reemplaza
    ejec = cuotas_ejecucion(cuotas, partido, ahora, cfg)
    ctx = Contexto(partido, pid, m, m_dec, res, sel, ejec, p_mk, sust, mm)
    if res.veto:
        ctx.sugerencia_ah = {"base": crs_mod.sugerencia_handicap(m, fav),
                             "con_ajuste_crs": crs_mod.sugerencia_handicap(m_crs, fav)}
    if not ejec:
        ctx.avisos.append("sin cuotas de ejecución")
    return ctx


INSUMOS_MERCADO = ("1X2:1", "OU:2.5:over")     # de estos grupos salen las λ de mercado y, con ellas, toda p derivada


@dataclass(frozen=True)
class PDecision:
    """Con qué probabilidad se decide una selección ya guardada y qué umbral le toca."""
    p: float
    p_pierde: float             # 1 − p, salvo en las líneas con devolución
    origen: str                 # 'propia': tiene p_adj, la condición del motor para apostarla · 'derivada': de las λ de mercado · 'modelo'
    alpha_calibrado: bool       # sin contar el recargo de la doble oportunidad, que suma dos selecciones
    umbral: Umbral


def procedencia(origen: str, alpha: float = 0.0, consenso: bool = False) -> dict:
    """De dónde sale una probabilidad. `origen`: «mercado» (tiene precio propio en las casas), «derivada» (se calcula con las λ de esos precios)
    o «modelo» (solo el modelo propio). `alpha`: cuánto pesa el modelo en las dos primeras. `consenso`: sin la casa de referencia."""
    if origen == "modelo":
        return {"origen": origen, "origen_texto": "modelo propio"}
    pesos = f"mercado {1 - alpha:.0%} · modelo {alpha:.0%}" if alpha > 0 else ""
    if origen == "derivada":
        texto = f"derivada: {pesos}" if pesos else "derivada del mercado"
    else:
        texto = pesos or "mercado"
    return {"origen": origen, "origen_texto": texto + (", sin Pinnacle" if consenso else "")}


def p_decision(s: str, sels: dict[str, dict], m, m_mercado, cfg: dict) -> PDecision:
    """Decisión de `s` con las filas de `predicciones_seleccion` de su predicción (`sels`), la matriz guardada `m` y la implícita del
    mercado (None si no hay). La usan el panel y el detalle, para que den los mismos números. Sin p propia, sale de la matriz de
    mercado; sin mercado, es la del modelo, con todos los recargos, y sirve solo para mostrarla."""
    r = sels.get(s)
    p_mod = r["p_modelo"] if r else probabilidad(m, s)
    push = 0.0 if s not in PUSH else r["p_push"] if r else probabilidad_push(m, s)
    if r and r["p_adj"] is not None:
        cal = bool(r["alpha_calibrado"])
        u = umbral_efectivo(cfg, alpha_calibrado=cal and not s.startswith("DC:"), referencia_sustituta=bool(r["p_mercado_consenso"]))
        return PDecision(r["p_adj"], 1 - r["p_adj"] - push, "propia", cal, u)
    if m_mercado is None:
        return PDecision(p_mod, 1 - p_mod - push, "modelo", False, umbral_sin_mercado(cfg))
    alpha = r["alpha"] if r else cfg["mercado"]["alpha_por_defecto"]
    p = alpha * p_mod + (1 - alpha) * probabilidad(m_mercado, s)
    push = alpha * push + (1 - alpha) * probabilidad_push(m_mercado, s)
    consenso = any((sels.get(x) or {}).get("p_mercado_consenso") for x in INSUMOS_MERCADO)
    return PDecision(p, 1 - p - push, "derivada", False, umbral_efectivo(cfg, alpha_calibrado=False, referencia_sustituta=consenso))


def _p_pierde(f: dict, s: str) -> float | None:
    return f["p_adj_pierde"] if s in PUSH else None


def _ev_y_kelly(f: dict, s: str, cuota: float, perfil: PerfilImpuestos) -> tuple[float, float]:
    """(EV, f*) de una selección, netos de impuestos, con la cuota que publica la casa. ValueError si su cuota o su probabilidad no son
    válidas."""
    p, pierde = f["p_adj"], _p_pierde(f, s)
    return ev_neto(p, cuota, perfil, p_pierde=pierde), kelly_neto(p, cuota, perfil, p_pierde=pierde)


EN_BRUTO = PerfilImpuestos("en_bruto", (("ninguna", 0.0),), "pago_bruto", "verificada")      # la cuenta de los picks anteriores al ADR 0016


def _cuenta_del_pick(pk: dict, perfil: PerfilImpuestos) -> PerfilImpuestos:
    """Con qué cuenta se registró el pick: la neta de `perfil` o la bruta. La tabla no lo dice, pero su EV salió de su propia cuota y su
    propia p con una de las dos: es la que lo reproduce. Con 7 % sobre el pago, un pick con valor da más de 7 puntos entre una y otra."""
    pierde = 1.0 - pk["p_adj"] - pk["p_push"] if pk["seleccion"] in PUSH else None
    return min((perfil, EN_BRUTO), key=lambda x: abs(pk["ev"] - ev_neto(pk["p_adj"], float(pk["cuota_sugerida"]), x, p_pierde=pierde)))


def _anotar_no_valida(avisos: list[str], partido_id: int, s: str, error: ValueError) -> None:
    aviso = f"Partido {partido_id} · {s}: cuota o probabilidad no válida; no se evaluó."
    if aviso not in avisos:
        log.warning("%s (%s)", aviso, error)
        avisos.append(aviso)


def simples(ctx: Contexto, cfg: dict, avisos: list[str] | None = None, *, perfil: PerfilImpuestos) -> list[dict]:
    """Selecciones del Módulo 1 con valor (EV neto >= umbral efectivo y p mínima) y cuota vigente. La `cuota` que devuelve es la que
    publica la casa; lo demás es neto. Una con datos no válidos se deja fuera, con su aviso en `avisos`, sin afectar a las demás."""
    b = cfg["bankroll"]
    vetadas = set(ctx.crs.selecciones_vetadas) if (ctx.crs.veto and cfg["crs"]["veto"]["aplica_simples"]) else set()
    out = []
    for s, q in ctx.cuotas_ejec.items():
        f = ctx.sel.get(s)
        if not q["vigente"] or f is None or f["p_adj"] is None or s in vetadas:
            continue
        derivado = s.startswith("DC:")
        u = umbral_efectivo(cfg, alpha_calibrado=f["alpha_calibrado"] and not derivado,
                            referencia_sustituta=s in ctx.sustitutas)
        try:
            v, k = _ev_y_kelly(f, s, q["cuota"], perfil)
        except ValueError as e:
            _anotar_no_valida([] if avisos is None else avisos, ctx.partido["id"], s, e)
            continue
        if clasificar(v, u, p_ok=p_suficiente(cfg, f["p_adj"])) != "valor":
            continue
        st = stake_u(k, fraccion=b["kelly_fraccion_simple"], max_u=b["stake_max_simple_u"],
                     unidad_pct=b["unidad_pct_banca"])
        g = log_crecimiento_neto(f["p_adj"], q["cuota"], st * b["unidad_pct_banca"], perfil, p_pierde=_p_pierde(f, s))
        out.append({"seleccion": s, "ev": v, "umbral": u.valor, "kelly": k, "stake_u": st, "log_crec": g, **q})
    return out


# ------------------------------------------------------------------ orquestación

def _picks_abiertos(conn, dia: date) -> list[dict]:
    return conn.execute("""
        SELECT p.*, pa.inicio, dia_mx(pa.inicio) AS dia, s.p_push,
               (SELECT tipo FROM pick_eventos e WHERE e.pick_id = p.id ORDER BY creado_en DESC LIMIT 1) AS ultimo
        FROM picks p JOIN partidos pa ON pa.id = p.partido_id
        JOIN predicciones_seleccion s ON s.prediccion_id = p.prediccion_id AND s.seleccion = p.seleccion
        WHERE p.origen IN ('paper','real') AND dia_mx(pa.inicio) = %s
          AND NOT EXISTS (SELECT 1 FROM pick_liquidaciones l WHERE l.pick_id = p.id)
    """, (dia,)).fetchall()


def _picks_del_dia(conn, dia: date) -> list[dict]:
    """Todos los picks de los partidos del día, liquidados o no, con `en_tope`: si ocupan su parte del tope diario.
    (`_picks_abiertos` responde otra cosa: cuáles se revalúan.)"""
    filas = conn.execute(f"""
        SELECT p.id, p.partido_id, p.seleccion, p.stake_u, {SQL_DECISION} AS decision
        FROM picks p JOIN partidos pa ON pa.id = p.partido_id
        WHERE p.origen IN ('paper','real') AND dia_mx(pa.inicio) = %s
    """, (dia,)).fetchall()
    return [{**f, "en_tope": f["decision"] not in EVENTOS_LIBERAN} for f in filas]


def motivo_sin_stake(estado: str | None, sello: str | None, promovible: bool, exposicion: dict | None = None) -> str | None:
    """Por qué un Ticket V3 no lleva stake; None si lo lleva. Es la regla de la cuenta del tope y de las pantallas: lo que se muestra es
    lo que ocupa. Lo lleva solo el promovible, con el modo Beta efectivo (`sello`), que aprobó el auditor de riesgo del ticket y que cabe
    en el tope (`exposicion`, guardada con la decisión)."""
    if not (sello and promovible):
        return "NO promovido a paper/real mientras la calibración sea provisional"
    if estado != "APROBADO":
        return f"el auditor de riesgo del ticket lo dejó en {estado}"
    return exposicion["nota"] if exposicion and not exposicion["stake_u"] else None


def _piernas(ticket: dict) -> frozenset:
    """Qué ticket es: dos con las mismas selecciones son el mismo, aunque cambien sus cuotas."""
    return frozenset((pt["partido_id"], tuple(pt["selecciones"])) for pt in ticket["piernas"])


def _tickets_del_dia(conn, dia: date) -> list[dict]:
    """Los Ticket V3 del día que llevaron stake, con `en_tope`: si siguen ocupando el tope diario, y `en_juego`: si otra decisión ya los
    encontró empezados. Cada decisión deja en el tope solo a los que guardó en `en_juego`. Una que no lo guardó (es de una versión anterior)
    deja a los que otra ya encontró en juego y a los que, con la hora que hoy tienen sus partidos, ya habían empezado; la siguiente que sí lo
    guarda lo fija."""
    try:
        with conn.transaction():
            filas = conn.execute("""
                SELECT t.id, t.info_asof, t.payload -> 'en_juego' AS en_juego, t.payload -> 'beta' AS beta, t.payload -> 'exposicion' AS exposicion,
                       CASE WHEN t.estado = 'PROPUESTO' AND NOT t.modo_experimental THEN t.payload -> 'ticket' END AS ticket,
                       (SELECT v.estado FROM auditoria_decisiones v WHERE v.componente = 'cerebro2' AND v.ticket_id = t.ticket_id AND v.id > t.id
                        ORDER BY v.id LIMIT 1) AS estado,
                       primero.inicio, primero.en_vivo
                FROM auditoria_decisiones t
                CROSS JOIN LATERAL (SELECT min(pa.inicio) FILTER (WHERE pa.estado NOT IN ('pospuesto','cancelado')) AS inicio,
                                           bool_or(pa.estado IN ('en_juego','finalizado')) AS en_vivo FROM partidos pa
                                    WHERE pa.id IN (SELECT x::bigint FROM jsonb_array_elements_text(t.payload #> '{ticket,partidos}') x)) primero
                WHERE t.id >= (SELECT min(a.id) FROM auditoria_decisiones a WHERE a.componente = 'tickets' AND a.estado = 'PROPUESTO'
                               AND NOT a.modo_experimental AND a.origen IN ('produccion','paper') AND a.payload ->> 'dia' = %(dia)s)
                  AND t.componente = 'tickets' AND t.origen IN ('produccion','paper') AND t.payload ->> 'dia' = %(dia)s
                ORDER BY t.id""", {"dia": dia.isoformat()}).fetchall()
    except UndefinedTable:                       # sin la migración 004 no hay tickets
        return []
    tickets: list[dict] = []
    for f in filas:
        for t in tickets:
            en_juego = (t["en_juego"] or t["en_tope"] and _paso_su_hora(t, f["info_asof"])) if f["en_juego"] is None else t["id"] in f["en_juego"]
            t["en_tope"] = t["en_juego"] = en_juego
        if f["ticket"] and motivo_sin_stake(f["estado"], modo_beta.sello(f["beta"]), f["ticket"]["promovible"], f["exposicion"]) is None:
            tickets.append({"id": f["id"], "piernas": _piernas(f["ticket"]), "stake_u": Decimal(str((f["exposicion"] or f["ticket"])["stake_u"])),
                            "inicio": f["inicio"], "en_vivo": f["en_vivo"], "en_tope": True, "en_juego": False})
    return tickets


def _paso_su_hora(ticket: dict, a_las: datetime) -> bool:
    return ticket["inicio"] is not None and ticket["inicio"] <= a_las


def _en_juego(tickets: list[dict], ahora: datetime) -> list[dict]:
    """Los que siguen en el tope si ahora llega otra decisión: los que ya estaban en juego y aquel cuyo primer partido ya empezó."""
    return [t for t in tickets if t["en_tope"] and (t["en_juego"] or t["en_vivo"] or _paso_su_hora(t, ahora))]


def stake_comprometido(conn, dia: date, tickets: list[dict] | None = None) -> float:
    """Unidades del tope diario ya ocupadas en el día por los picks, el parlay guardado y el Ticket V3: es la cuenta del motor y la que
    muestran las pantallas. `tickets`: los que se cuentan, si no son los que hoy ocupan el tope. El mismo ticket cuenta una vez, con el
    stake mayor que se le dio (solo una versión anterior le da otro cuando ya está en juego)."""
    if tickets is None:
        tickets = [t for t in _tickets_del_dia(conn, dia) if t["en_tope"]]
    parlay_dia = conn.execute("""SELECT stake_u FROM parlays_sugeridos WHERE dia = %s AND origen = 'paper'
                                 AND ranking = 1 ORDER BY creado_en LIMIT 1""", (dia,)).fetchone()
    return float(sum(pk["stake_u"] for pk in _picks_del_dia(conn, dia) if pk["en_tope"]) + (parlay_dia["stake_u"] if parlay_dia else 0)
                 + sum({t["piernas"]: t["stake_u"] for t in sorted(tickets, key=lambda t: t["stake_u"])}.values()))


class ErrorPick(Exception):
    """Cambio que el pick no admite, con un texto para la persona. `codigo` = estado HTTP sugerido."""

    def __init__(self, mensaje: str, codigo: int = 409):
        super().__init__(mensaje)
        self.codigo = codigo


def registrar_decision(conn, pick_id: int, tipo: str, cuota_real: float | None, ahora: datetime) -> None:
    """La persona marca el pick como `apostado_real` o `descartado_usuario`. Repetir la misma decisión no agrega otra fila.

    Un pick apostado es dinero comprometido y uno descartado ya soltó su parte del tope, que otro pick pudo ocupar: por eso
    ninguno pasa al otro estado. Con el partido empezado ya no se descarta; una vez liquidado, no cambia.
    """
    # El candado de la fila ordena dos decisiones a la vez sobre el mismo pick. NO KEY: no espera a un recálculo en curso.
    pk = conn.execute("""SELECT p.id, pa.inicio FROM picks p JOIN partidos pa ON pa.id = p.partido_id
                         WHERE p.id = %s FOR NO KEY UPDATE OF p""", (pick_id,)).fetchone()
    if pk is None:
        raise ErrorPick("pick no encontrado", 404)
    previa = conn.execute(f"""SELECT tipo, detalle ->> 'cuota_real' AS cuota_real FROM pick_eventos
                              WHERE pick_id = %s AND tipo IN {DECISIONES} ORDER BY creado_en DESC, id DESC LIMIT 1""", (pick_id,)).fetchone()
    if previa and previa["tipo"] == tipo:
        igual = cuota_real is None or (previa["cuota_real"] is not None and float(previa["cuota_real"]) == cuota_real)
        if tipo == "descartado_usuario" or igual:
            return
    elif previa:
        raise ErrorPick({"apostado_real": "El pick ya está marcado como apostado: no se puede descartar.",
                         "descartado_usuario": "El pick está descartado: no se puede marcar como apostado.",
                         "anulado": "El pick está anulado."}[previa["tipo"]])
    if conn.execute("SELECT 1 FROM pick_liquidaciones WHERE pick_id = %s", (pick_id,)).fetchone():
        raise ErrorPick("El pick ya está liquidado.")
    if tipo == "descartado_usuario" and pk["inicio"] <= ahora:
        raise ErrorPick("El partido ya empezó: el pick no se puede descartar.")
    conn.execute("INSERT INTO pick_eventos (pick_id, tipo, detalle) VALUES (%s, %s, %s)", (pick_id, tipo, _j({"cuota_real": cuota_real})))


def recalcular(conn, cfg: dict, modelo: ModeloDC, version_id: int, hp: dict, dias: list[date],
               ahora: datetime, cfg_v3: dict | None = None) -> dict:
    if cfg_v3 is None:                           # por defecto se usa la política V3 del repo; si no existe, sin ticket (con aviso)
        try:
            cfg_v3 = cargar_v3()
        except FileNotFoundError:
            cfg_v3 = None
    hist = repo.historial(conn, hasta=ahora)
    resumen = {"predicciones": 0, "omitidos": [], "picks_nuevos": 0, "valor_perdido": 0,
               "cuota_no_vigente": 0, "parlays_registrados": 0, "crs_alta": 0, "mercados_extra": 0, "avisos": []}
    resumen["avisos"] += pronostico_selecciones.avisos_a_mano(cfg)
    sin_extra = 0
    perfil = perfil_activo()
    ch = hash_reglas(cfg, perfil)
    b = cfg["bankroll"]
    for dia in dias:
        ctxs: list[Contexto] = []
        partidos = repo.partidos_de_dias(conn, [dia])
        inicios = {p["id"]: p["inicio"] for p in partidos}
        for p in partidos:
            if repo.ya_empezo(p["inicio"], ahora, p["estado"]):
                continue
            solo_mercado = p.get("solo_mercado")         # competición sin modelo propio: solo probabilidades del mercado
            try:
                with conn.transaction():                 # SAVEPOINT por partido: si uno falla, los demás se guardan
                    ctx = (construir_mercado(conn, cfg, modelo, version_id, p, ahora) if solo_mercado
                           else construir(conn, cfg, modelo, version_id, hp, p, hist, ahora))
            except Exception as e:                       # noqa: BLE001 — queda en `omitidos` y en las alertas de /estado
                log.exception("Recálculo: el partido %s falló", p["id"])
                resumen["omitidos"].append({"partido_id": p["id"], "motivo": f"{MOTIVO_ERROR}{type(e).__name__}: {str(e)[:200]}"})
                continue
            if solo_mercado:
                if ctx is not None:
                    resumen["predicciones_mercado"] = resumen.get("predicciones_mercado", 0) + 1
                elif conn.execute("SELECT 1 FROM predicciones WHERE partido_id = %s AND origen = 'produccion' LIMIT 1", (p["id"],)).fetchone():
                    resumen["omitidos"].append({"partido_id": p["id"], "motivo": "el mercado de ahora no da una predicción usable; queda la anterior"})
                continue
            if ctx is None:
                resumen["omitidos"].append({"partido_id": p["id"], "motivo": "equipo sin historial en el modelo"})
                continue
            ctxs.append(ctx)
            resumen["predicciones"] += 1
            resumen["crs_alta"] += ctx.crs.alerta == "ALTA"
            try:
                with conn.transaction():
                    resumen["mercados_extra"] += mercados_extendidos.registrar(conn, cfg, p, ahora)
            except Exception:                            # noqa: BLE001 — son un complemento: la predicción ya está guardada
                log.exception("Recálculo: no se registraron los córners y tarjetas del partido %s", p["id"])
                sin_extra += 1
        por_partido = {c.partido["id"]: c for c in ctxs}

        # 1) Picks existentes: ¿siguen valiendo?
        abiertos = [pk for pk in _picks_abiertos(conn, dia) if pk["ultimo"] not in EVENTOS_CIERRAN]
        for pk in abiertos:
            c = por_partido.get(pk["partido_id"])
            if c is None:
                continue
            q, f = c.cuotas_ejec.get(pk["seleccion"]), c.sel[pk["seleccion"]]
            if q is None or not q["vigente"]:
                if pk["ultimo"] != "cuota_no_vigente":
                    conn.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, 'cuota_no_vigente')", (pk["id"],))
                    resumen["cuota_no_vigente"] += 1
                continue
            vetado = c.crs.veto and pk["seleccion"] in c.crs.selecciones_vetadas
            try:
                v = None if f["p_adj"] is None else _ev_y_kelly(f, pk["seleccion"], q["cuota"], _cuenta_del_pick(pk, perfil))[0]
            except ValueError as e:                      # sin un dato válido no se sabe si perdió valor: el pick queda como estaba
                _anotar_no_valida(resumen["avisos"], pk["partido_id"], pk["seleccion"], e)
                continue
            if vetado or v is None or v < float(pk["umbral_edge"]):
                conn.execute("INSERT INTO pick_eventos (pick_id, tipo, detalle) VALUES (%s, 'valor_perdido', %s)",
                             (pk["id"], _j({"ev_nuevo": v, "cuota_actual": q["cuota"], "p_adj_nueva": f["p_adj"],
                                            "prediccion_id": c.prediccion_id, "crs_veto": vetado})))
                resumen["valor_perdido"] += 1
            elif pk["ultimo"] == "cuota_no_vigente":
                conn.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, 'cuota_vigente')", (pk["id"],))

        # 2) Lo ya comprometido en el día. Un partido con un pick que cuenta en el tope no recibe otro, y lo que la persona descartó no
        #    se le vuelve a proponer
        del_dia = _picks_del_dia(conn, dia)
        con_simple = {pk["partido_id"] for pk in del_dia if pk["en_tope"]}
        ya = {(pk["partido_id"], pk["seleccion"]) for pk in del_dia if pk["decision"] != "anulado"}

        # 3) Candidatos: simples (Módulo 1)
        apuestas, cand = [], {}
        for c in ctxs:
            for s in simples(c, cfg, resumen["avisos"], perfil=perfil):
                pid = c.partido["id"]
                if pid in con_simple or (pid, s["seleccion"]) in ya:
                    continue
                key = f"s:{pid}:{s['seleccion']}"
                cand[key] = (c, s)
                apuestas.append(Apuesta(key, "simple", frozenset({pid}), s["stake_u"], s["log_crec"]))

        # 4) El ticket del día lo propone V3 (probabilidad conjunta real) y se guarda con su parte del tope; las simples nuevas se reparten
        #    lo que quede
        cierres = set()
        _ticket_v3(conn, dia, ahora, cfg, resumen, cfg_v3, cierres)
        asign = asignar_exposicion(apuestas, max_diaria_u=max(b["exposicion_diaria_max_u"] - stake_comprometido(conn, dia), 0.0),
                                   max_simples_por_partido=b["max_simples_con_stake_por_partido"])
        for a in asign.apuestas:
            if a.tipo == "simple":
                c, s = cand[a.id]
                f = c.sel[s["seleccion"]]
                try:
                    with conn.transaction():             # SAVEPOINT por pick: si la base rechaza uno, lo demás se guarda
                        conn.execute("""
                            INSERT INTO picks (prediccion_id, seleccion, partido_id, origen, cuota_id, casa_id, cuota_sugerida,
                                p_modelo, p_mercado, p_adj, ev, umbral_edge, kelly_completo, stake_u, config_hash,
                                crs_total, crs_alerta)
                            VALUES (%s,%s,%s,'paper',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """, (c.prediccion_id, s["seleccion"], c.partido["id"], s["cuota_id"], s["casa_id"], s["cuota"],
                              f["p_modelo"], f["p_mercado"], f["p_adj"], s["ev"], s["umbral"], s["kelly"], a.stake_final_u,
                              ch, c.crs.total, c.crs.alerta))
                except (IntegrityError, RaiseException):
                    log.exception("Recálculo: la base rechazó el pick %s del partido %s", s["seleccion"], c.partido["id"])
                    resumen["avisos"].append(f"Partido {c.partido['id']} · {s['seleccion']}: la base rechazó el pick; no se guardó.")
                    continue
                resumen["picks_nuevos"] += 1
                cierres.add(c.partido["id"])
        if not cfg["cierre"]["solo_partidos_con_picks"]:
            cierres |= set(por_partido)                   # plan de pago: cuota de cierre de todos (CLV y α por liga)
        for pid in cierres:
            conn.execute("""INSERT INTO cierres_programados (partido_id, programado_para) VALUES (%s, %s)
                            ON CONFLICT (partido_id) DO UPDATE SET programado_para = EXCLUDED.programado_para
                            WHERE cierres_programados.estado = 'pendiente'""",
                         (pid, inicios[pid] - timedelta(minutes=cfg["cierre"]["minutos_antes"])))
        resumen["avisos"] += [f"{e.id}: {e.nota}" for e in asign.excluidas if e.nota]
    if sin_extra:
        resumen["avisos"].append(f"{sin_extra} partido{'s' if sin_extra > 1 else ''} sin registro de córners y tarjetas por un error.")
    return resumen


def _lugar_en_el_tope(conn, dia: date, ticket, cfg: dict, tickets: list[dict], en_juego: list[dict]) -> dict:
    """Parte del tope diario que le toca al ticket que se acaba de aprobar: su stake completo o nada, con la nota de por qué. El mismo ticket
    conserva el stake que tenía si ya está en juego (`en_juego`, de `tickets`, los del día), o si el de ahora no cabe: el que tenía es menor."""
    piernas = _piernas(asdict(ticket))
    for t in en_juego:
        if t["piernas"] == piernas:
            return {"stake_u": float(t["stake_u"]), "nota": None}
    libre = round(max(cfg["bankroll"]["exposicion_diaria_max_u"] - stake_comprometido(conn, dia, en_juego), 0.0), 3)
    anterior = next((float(t["stake_u"]) for t in tickets if t["en_tope"] and t["piernas"] == piernas), None)
    stake = anterior if anterior is not None and ticket.stake_u > libre else ticket.stake_u
    a = Apuesta(f"v3:{dia}", "parlay", frozenset(ticket.partidos), stake, ticket.log_crecimiento_con_tope, entera=True)
    asignar_exposicion([a], max_diaria_u=libre)
    return {"stake_u": a.stake_final_u, "nota": a.nota or None}


def _ticket_v3(conn, dia: date, ahora: datetime, cfg: dict, resumen: dict, cfg_v3: dict | None, cierres: set) -> None:
    """Ejecuta V3 (candidatas -> tickets.py + dependencia.py -> cerebro2) y guarda la decisión en `auditoria_decisiones`.
    Corre en un SAVEPOINT: si algo falla (p. ej. la migración 004 sin aplicar) se registra un aviso y NO se cae a
    independencia ni se pierden los picks simples. Sin `cfg_v3` (config V3 ausente) no se genera ticket, con aviso."""
    from golmodel.integracion import benchmark
    if cfg_v3 is None:
        resumen["avisos"].append("V3: config/v3_umbrales.yaml no cargada; sin ticket V3 (no se usa independencia).")
        return
    try:
        with conn.transaction():
            # `omitidos` todavía no está guardado: es el de esta corrida, no el que la base daría por último
            d = benchmark.generar_decision_v3(conn, dia, ahora, cfg, cfg_v3, viejas={o["partido_id"] for o in resumen.get("omitidos", [])})
            if d.error is not None:
                resumen["avisos"].append(f"V3: ABSTENCIÓN por error en tickets/dependencia ({d.error}); sin ticket.")
            tickets, lugar = _tickets_del_dia(conn, dia), None
            en_juego = _en_juego(tickets, ahora)
            if d.ticket is not None and motivo_sin_stake(d.estado, modo_beta.sello(d.beta), d.ticket.promovible) is None:
                lugar = _lugar_en_el_tope(conn, dia, d.ticket, cfg, tickets, en_juego)
            ids = benchmark.persistir(conn, d, lugar, [t["id"] for t in en_juego] if tickets else None)
    except Exception as e:                       # noqa: BLE001 — fail-closed: sin ticket, nunca independencia
        resumen["avisos"].append(f"V3: no se pudo generar/guardar la decisión ({type(e).__name__}: {e}); sin ticket.")
        resumen["tickets_v3"] = resumen.get("tickets_v3", []) + [{"dia": str(dia), "estado": "ABSTENCION", "error": type(e).__name__}]
        return
    resumen["tickets_v3"] = resumen.get("tickets_v3", []) + [
        {"dia": str(dia), "estado": d.estado, "ticket": d.ticket is not None, "n_candidatas": len(d.candidatas.candidatas),
         "motivo": None if d.salida is None else d.salida.auditoria.motivo_abstencion, "ids": ids}]
    if lugar and lugar["nota"]:
        resumen["avisos"].append(f"v3:{dia}: {lugar['nota']}")
    if d.ticket is not None:
        cierres |= {pt.partido_id for pt in d.ticket.piernas}
