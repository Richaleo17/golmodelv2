"""Lecturas para la API y la UI (no escriben nada)."""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import psycopg

from golmodel.casas import FILA_MANUAL, casa_del_despliegue, perfil_activo
from golmodel.integracion import beta as modo_beta
from golmodel.modelos import crs as crs_mod
from golmodel.modelos.matriz import Matriz, matriz_marcadores
from golmodel.modelos.mercados import PUSH
from golmodel.momios import cuota_min_mostrada
from golmodel.motor.valor import clasificar, cuota_justa, cuota_justa_con_push, cuota_minima, ev_neto, p_suficiente
from golmodel.servicios import frescura, pronostico_selecciones, salud
from golmodel.servicios.modelo import MIN_PARTIDOS_CALIBRAR, ultima_version
from golmodel.servicios.prediccion import (
    EVENTOS_CIERRAN, EVENTOS_LIBERAN, INSUMOS_MERCADO, MOTIVO_ERROR, SQL_DECISION, motivo_sin_stake, p_decision, procedencia, stake_comprometido, vigente,
)
from golmodel import db, repositorio as repo

FUERA_DEL_CONTEO = ("cancelado", "abandonado", "pospuesto")      # los mismos estados que deja fuera el panel (`sugerencias._cargar`)


def nombre_casa(clave: str | None, cfg: dict) -> str:
    if clave == FILA_MANUAL:
        return cfg["mercado"]["casa_manual_nombre"]
    return (clave or "").capitalize()


def _matriz(arr: list[float], lh: float, la: float, rho: float) -> Matriz:
    n = int(round(math.sqrt(len(arr))))
    return Matriz(np.array(arr).reshape(n, n), lh, la, rho, False, 0.0)


def _omitidos_por_error(conn) -> list[int]:
    """Partidos que el último recálculo terminado omitió por una excepción (no los que no tienen historial).
    Se busca la última corrida CON recálculo: una de solo alineaciones no borra el aviso."""
    return [o["partido_id"] for o in repo.omitidos_ultimo(conn) if o["motivo"].startswith(MOTIVO_ERROR)]


def avisos_recientes(conn, ahora: datetime, zona: ZoneInfo) -> list[dict]:
    """Los avisos distintos de las corridas del fútbol que empezaron en las últimas 24 horas, el más reciente primero: en qué etapa salieron, en cuántas
    corridas y a qué hora la última vez. `ultima_ejecucion` solo trae los de una, y hay decenas al día. No entran las notas de cada pick o ticket
    («s:…», «p:…», «v3:…»): van con su apuesta."""
    filas = conn.execute("""
        SELECT x.aviso #>> '{}' AS aviso, t.etapa, count(DISTINCT e.id) AS corridas, max(coalesce(t.terminada_en, e.iniciada_en)) AS ultima
        FROM ejecuciones e JOIN ejecucion_etapas t ON t.ejecucion_id = e.id CROSS JOIN LATERAL (
            SELECT jsonb_path_query(t.resumen, 'lax $.avisos[*] ? (@.type() == "string")')
            UNION ALL SELECT jsonb_path_query(t.resumen, 'lax $.mercado.avisos[*] ? (@.type() == "string")')) x(aviso)
        WHERE e.tipo = ANY(%s) AND e.iniciada_en >= %s AND x.aviso #>> '{}' !~ '^(s|p|v3):'
        GROUP BY 1, 2 ORDER BY ultima DESC, etapa, aviso""", (list(db.TIPOS_FUTBOL), ahora - timedelta(hours=24))).fetchall()
    return [{**f, "ultima": f["ultima"].astimezone(zona).strftime("%d/%m %H:%M")} for f in filas]


def cobertura_ligas(conn, cfg: dict, ahora: datetime) -> list[dict]:
    """Por liga activa: histórico, partidos próximos y por qué podría faltar alguno."""
    filas = conn.execute("""
        SELECT l.codigo,
               count(*) FILTER (WHERE p.estado = 'finalizado') AS finalizados,
               count(*) FILTER (WHERE p.estado = 'programado' AND p.inicio >= %(a)s
                                AND p.inicio < %(a)s + interval '3 days') AS proximos,
               (SELECT count(*) FROM alias_pendientes x WHERE x.liga_id = l.id AND NOT x.resuelto) AS pendientes
        FROM ligas l LEFT JOIN partidos p ON p.liga_id = l.id
        WHERE l.codigo = ANY(%(l)s) GROUP BY l.id, l.codigo ORDER BY l.codigo
    """, {"a": ahora, "l": cfg["ligas_activas"]}).fetchall()
    # Las que dejó fuera el último ajuste, que es el modelo que se está usando
    modelo = ultima_version(conn)
    sin_base, con_hueco = ((modelo["hiperparametros"].get(k) if modelo else None) or {} for k in ("sin_base", "con_hueco"))
    # Y por qué siguen faltando esos resultados, según la última vez que se pidieron
    r = conn.execute("""SELECT resumen -> 'huecos_pendientes' AS motivos FROM ejecucion_etapas WHERE etapa = 'resultados_xg' AND resumen ? 'partidos'
                        ORDER BY id DESC LIMIT 1""").fetchone() if con_hueco else None
    motivos = (r and r["motivos"]) or {}
    for f in filas:
        if f["finalizados"] == 0:
            f["problema"] = "Sin histórico: sin él el modelo no puede predecir esta liga. Cárgalo (ver instrucciones abajo)."
        elif f["codigo"] in con_hueco:
            f["problema"] = (f"Faltan {con_hueco[f['codigo']]} resultados de partidos ya jugados: el modelo no la predice hasta tenerlos. "
                             + motivos.get(f["codigo"], "Se piden solos en la actualización completa."))
        elif f["codigo"] in sin_base:
            f["problema"] = (f"Sin base suficiente: {sin_base[f['codigo']]} partidos por equipo en los últimos 12 meses (mínimo "
                             f"{cfg['modelo']['densidad_min']}). El modelo no la predice; regresa sola cuando junte partidos.")
        elif f["proximos"] == 0 and f["pendientes"]:
            f["problema"] = (f"Hay partidos sin guardar porque {f['pendientes']} nombres de equipo esperan "
                             "revisión (pestaña Datos).")
        elif f["proximos"] == 0:
            f["problema"] = "Sin partidos en los próximos 3 días (¿receso de la liga?, o la fuente de calendario no los trajo)."
        else:
            f["problema"] = None
    return filas


def calibracion(conn) -> dict | None:
    """Calidad medida del modelo en el último año (walk-forward) frente a la cuota sin margen."""
    v = conn.execute("""SELECT id, creado_en, hiperparametros FROM versiones_modelo
                        WHERE origen = 'produccion' AND tipo_ajuste = 'semanal' ORDER BY creado_en DESC LIMIT 1""").fetchone()
    if v is None:
        return None
    hp = v["hiperparametros"]
    filas = []
    for liga, grupos in (hp.get("alpha") or {}).items():
        for grupo, a in grupos.items():
            ll_mod, ll_mer, ll_adj = a["log_loss_modelo"], a["log_loss_mercado"], a["log_loss_adj"]
            if a["valor"] <= 0.15:
                lectura = "El mercado ya contiene casi toda la información: el modelo aporta poco."
            elif ll_mod < ll_mer:
                lectura = "El modelo por sí solo supera al mercado."
            else:
                lectura = "La mezcla mejora al mercado: el modelo aporta información propia."
            filas.append({"liga": "Todas (agrupado)" if liga == "_global" else liga, "mercado": grupo,
                          "alpha": a["valor"], "partidos": a["n"],
                          "log_loss_modelo": ll_mod, "log_loss_mercado": ll_mer, "log_loss_mezcla": ll_adj,
                          "mejora_vs_mercado": ll_mer - ll_adj, "lectura": lectura})
    return {"version_id": v["id"], "creado": v["creado_en"], "calibrado": bool(hp.get("calibrado")),
            "xi": hp.get("xi"), "vida_media_dias": hp.get("vida_media_dias"), "w_xg": hp.get("w_xg"),
            "n_eval": hp.get("n_eval"), "motivo": hp.get("motivo"), "filas": filas}


def estado(conn, cfg: dict, ahora: datetime, interruptores: dict | None = None,
           registrador: repo.RegistradorApi | None = None, procesos: Iterable[str] = repo.PROCESOS) -> dict:
    """`procesos`: de cuáles se espera señal de vida."""
    zona = ZoneInfo(cfg["zona_horaria"])
    interrumpidas = repo.huerfanas(conn)                                  # aquí solo se cuentan: las cierra el automático o quien actualice
    fresco, alertas = frescura.fuentes(conn, cfg, ahora)
    # El motivo vive en la versión semanal (una diaria sin calibrar no lo hereda). Sin α de 1X2 no queda ningún respaldo
    # calibrado para los mercados sin muestra; con él se usa una fracción de ese α (ver modelo.alpha_para) y no se avisa.
    semanal = ultima_version(conn, "semanal")
    motivos = (semanal["hiperparametros"].get("alpha_motivo") if semanal else None) or {}
    if "1X2" in motivos:
        detalle = "; ".join(f"{g}: {x['n']} de {MIN_PARTIDOS_CALIBRAR} partidos" for g, x in motivos.items())
        alertas.append(f"α sin muestra: se usa el mercado ({detalle}).")
    omitidos = _omitidos_por_error(conn)
    if omitidos:
        alertas.append(f"Recálculo incompleto: {len(omitidos)} partido{'s' if len(omitidos) > 1 else ''} sin predicción nueva por "
                       f"un error (id {', '.join(map(str, omitidos[:5]))}{'…' if len(omitidos) > 5 else ''}).")
    alertas += pronostico_selecciones.avisos_a_mano(cfg)
    # Con un día de margen: el marcador de los de hoy todavía puede llegar en la siguiente actualización.
    if n := len(repo.jugados_sin_resultado(conn, ahora - timedelta(days=1))):
        alertas.append(f"{n} partido{'s jugados' if n > 1 else ' jugado'} sin resultado.")
    if n := registrador.atrasadas() if registrador else 0:
        alertas.append(f"{n} llamada{'s' if n > 1 else ''} a proveedores sin anotar en la base: ya cuenta{'n' if n > 1 else ''} en el gasto y se "
                       "reintenta cada minuto.")
    if n := registrador.rechazadas if registrador else 0:
        alertas.append(f"La base rechazó {n} registro{'s' if n > 1 else ''} de llamadas a proveedores; el detalle está en el registro del servidor.")
    vida, memoria = salud.trabajos(conn, cfg, ahora, procesos), salud.memoria(cfg)
    alertas += salud.avisos(cfg, vida, memoria)
    f = cfg["fuentes"]
    consumo = repo.consumo_actual(conn, registrador)
    limites = {"api_football": ("dia", f["api_football"]["limite_diario"]),
               "odds_api": ("mes", f["odds_api"]["creditos_mensuales"])}
    cons = {p: {"periodo": per, "limite": lim,
                "usado": int((consumo.get(p) or {}).get("hoy_utc" if per == "dia" else "mes_utc") or 0),
                "restante_reportado": (consumo.get(p) or {}).get("restante_reportado")}
            for p, (per, lim) in limites.items()}
    en_curso = conn.execute("SELECT id, tipo, iniciada_en FROM ejecuciones WHERE estado = 'en_curso' AND tipo = ANY(%s) AND id <> ALL(%s) "
                            "ORDER BY id DESC LIMIT 1", (list(db.TIPOS_FUTBOL), interrumpidas)).fetchone()       # es la que apaga los botones del fútbol
    v = conn.execute("SELECT id, creado_en, tipo_ajuste, hiperparametros FROM versiones_modelo "
                     "WHERE origen = 'produccion' ORDER BY creado_en DESC LIMIT 1").fetchone()
    return {
        "ahora_local": ahora.astimezone(zona).strftime("%d/%m/%Y %H:%M"), "frescura": fresco, "alertas": alertas,
        "consumo_api": cons, "interruptores": interruptores or {}, "ejecucion_en_curso": en_curso,
        "alias_pendientes": conn.execute("SELECT count(*) AS n FROM alias_pendientes WHERE NOT resuelto").fetchone()["n"],
        "conflictos_abiertos": conn.execute("SELECT count(*) AS n FROM conflictos_datos WHERE NOT resuelto").fetchone()["n"],
        "modelo": None if v is None else {
            "version_id": v["id"], "tipo": v["tipo_ajuste"], "creado": v["creado_en"].astimezone(zona).strftime("%d/%m %H:%M"),
            "xi": v["hiperparametros"].get("xi"), "w_xg": v["hiperparametros"].get("w_xg"),
            "calibrado": v["hiperparametros"].get("calibrado", False)},
        "crs_modo_ajuste": cfg["crs"]["ajuste_favorito"]["modo"],
        "casa_manual": cfg["mercado"]["casa_manual_nombre"],     # solo el nombre que se ve; la casa elegida es la siguiente
        **casa_del_despliegue().resumen(),
        "impuestos": perfil_activo().resumen(),                  # el perfil con el que salen el EV, el stake y la cuota mínima
        "ejecuciones_interrumpidas": len(interrumpidas),
        "trabajos_atrasados": [t for t in vida["trabajos"] if t["atrasado"]], "cierres_atrasados": vida["cierres_atrasados"],
        "memoria": memoria, "bd_mb": salud.bd_mb(conn),
        "ultima_ejecucion": repo.ultima_de_futbol(conn),        # la de cada deporte sale en su pestaña
        "avisos_24h": avisos_recientes(conn, ahora, zona),
        "cobertura_ligas": cobertura_ligas(conn, cfg, ahora),
        "calibracion": calibracion(conn),
        # Ligas activas sin partidos jugados cargados: sus nombres no se pueden resolver todavía
        "ligas_sin_historico": [r["codigo"] for r in conn.execute("""
            SELECT l.codigo FROM ligas l WHERE l.activa AND l.codigo = ANY(%s) AND NOT EXISTS (
                SELECT 1 FROM partidos p WHERE p.liga_id = l.id AND p.estado = 'finalizado')
            ORDER BY l.codigo""", (cfg["ligas_activas"],))],
        # Cobertura de xG en ligas que lo usan: si cae, el modelo usa solo goles en esos partidos.
        "cobertura_xg": conn.execute("""
            SELECT l.codigo AS liga, count(*) AS partidos, count(p.xg_local) AS con_xg,
                   max(p.inicio) FILTER (WHERE p.xg_local IS NOT NULL) AS ultimo_con_xg
            FROM partidos p JOIN ligas l ON l.id = p.liga_id
            WHERE l.activa AND l.usa_xg AND p.estado = 'finalizado'
            GROUP BY l.codigo ORDER BY l.codigo""").fetchall(),
    }


def ejecucion(conn, eid: int) -> dict | None:
    e = conn.execute("SELECT * FROM ejecuciones WHERE id = %s", (eid,)).fetchone()
    if e is None:
        return None
    e["etapas"] = conn.execute("""SELECT orden, etapa, estado, progreso, iniciada_en, terminada_en, error, resumen
                                  FROM ejecucion_etapas WHERE ejecucion_id = %s ORDER BY orden""", (eid,)).fetchall()
    return e


def conflictos(conn) -> list[dict]:
    """Desacuerdos entre fuentes que siguen sin resolver, con los nombres del partido."""
    return conn.execute("""SELECT c.*, el.nombre AS local, ev.nombre AS visitante FROM conflictos_datos c
                           JOIN partidos p ON p.id = c.partido_id JOIN equipos el ON el.id = p.local_id
                           JOIN equipos ev ON ev.id = p.visitante_id WHERE NOT c.resuelto""").fetchall()


def dia(conn, cfg: dict, d: date, ahora: datetime) -> list[dict]:
    """Módulo 1: última predicción de cada partido del día con su tabla de valor. El EV y la cuota mínima son netos de impuestos; la
    cuota mínima es la que tiene que publicar la casa.

    Los partidos del día son los del panel. Uno que quedó fuera de ese conteo solo aparece si tiene picks, con el motivo en
    `fuera_del_conteo` y sin predicción ni mercados: el motor sigue contando su stake. Cada pick dice, con las reglas de
    `prediccion.recalcular`, si se sigue revaluando (`abierto`) y si ocupa su parte del tope diario (`en_tope`), y cuál fue la última
    decisión sobre él (`decision`: apostado, descartado o anulado). `exposicion_dia_u` es el total del día según el motor, con el
    Ticket V3, y es igual en todos los partidos. Con la predicción anterior (`prediccion_vieja`) no hay EV ni `mejor`."""
    zona = ZoneInfo(cfg["zona_horaria"])
    perfil = perfil_activo()
    exposicion = stake_comprometido(conn, d)
    viejas = repo.con_prediccion_vieja(conn, ahora)
    salida = []
    for p in conn.execute("""
        SELECT p.*, l.codigo AS liga, l.activa AS liga_activa, el.nombre AS local, ev.nombre AS visitante
        FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id
        JOIN equipos ev ON ev.id = p.visitante_id WHERE dia_mx(p.inicio) = %s
          AND ((l.activa AND p.estado <> ALL(%s))
               OR EXISTS (SELECT 1 FROM picks k WHERE k.partido_id = p.id AND k.origen IN ('paper','real')))
        ORDER BY p.inicio, l.codigo, el.nombre, p.id
    """, (d, list(FUERA_DEL_CONTEO))).fetchall():
        fuera = p["estado"] if p["estado"] in FUERA_DEL_CONTEO else (None if p["liga_activa"] else "liga desactivada")
        pr = None if fuera else conn.execute("SELECT * FROM predicciones WHERE partido_id = %s AND origen = 'produccion' "
                                             "ORDER BY creada_en DESC LIMIT 1", (p["id"],)).fetchone()
        vieja = pr is not None and p["id"] in viejas
        item = {"partido_id": p["id"], "liga": p["liga"], "local": p["local"], "visitante": p["visitante"],
                "inicio_local": p["inicio"].astimezone(zona).strftime("%H:%M"), "estado": p["estado"],
                "fuera_del_conteo": fuera, "marcador": None if p["goles_local"] is None else f"{p['goles_local']}-{p['goles_visitante']}",
                "prediccion": None, "mercados": [], "picks": [], "exposicion_dia_u": exposicion, "prediccion_vieja": vieja,
                "prediccion_texto": f"predicción de {frescura.hace(ahora - pr['creada_en'])}" if vieja else None}
        if pr:
            item["prediccion"] = {
                "id": pr["id"], "creada": pr["creada_en"].astimezone(zona).strftime("%d/%m %H:%M"),
                "lambda_local": round(pr["lambda_local"], 3), "lambda_visitante": round(pr["lambda_visitante"], 3),
                "ajuste_local": pr["ajuste_local"], "ajuste_visitante": pr["ajuste_visitante"],
                "bajas": (pr["cr_scores"] or {}).get("_bajas"),
                "crs": {"total": pr["crs_total"], "alerta": pr["crs_alerta"], "completo": pr["crs_completo"],
                        "favorito": pr["crs_favorito"], "veto": pr["crs_veto"],
                        "vetadas": pr["crs_selecciones_vetadas"], "modo_ajuste": pr["crs_modo_ajuste"],
                        "componentes": {k: v for k, v in (pr["cr_scores"] or {}).items() if not k.startswith("_")}},
            }
            if pr["crs_veto"] and pr["matriz_crs"]:
                m = _matriz(pr["matriz"], pr["lambda_local"], pr["lambda_visitante"], pr["rho"])
                item["prediccion"]["sugerencia_handicap"] = crs_mod.sugerencia_handicap(m, pr["crs_favorito"])
            cuotas = repo.cuotas_vigentes(conn, p["id"])
            ejec = {}
            if not cuotas.empty:
                for casa in (cfg["mercado"]["casa_ejecucion"], FILA_MANUAL):
                    for r in cuotas[cuotas["casa"] == casa].itertuples():
                        if r.cuota > 1.0:                        # una cuota no válida (NaN) no se muestra
                            ejec[r.seleccion] = (float(r.cuota), r.capturada_en, casa)
            filas = conn.execute("SELECT * FROM predicciones_seleccion WHERE prediccion_id = %s ORDER BY seleccion", (pr["id"],)).fetchall()
            sels = {s["seleccion"]: s for s in filas}
            m_modelo = _matriz(pr["matriz"], pr["lambda_local"], pr["lambda_visitante"], pr["rho"])
            m_mercado = (matriz_marcadores(pr["lambda_mercado_local"], pr["lambda_mercado_visitante"], pr["rho"])
                         if pr["lambda_mercado_local"] else None)
            for s in filas:
                q = ejec.get(s["seleccion"])
                fila = {"seleccion": s["seleccion"], "p_modelo": s["p_modelo"], "p_mercado": s["p_mercado"],
                        "p_adj": s["p_adj"], "p_push": s["p_push"], "p_modelo_crs": s["p_modelo_crs"],
                        "alpha": s["alpha"], "alpha_calibrado": s["alpha_calibrado"],
                        "filtrado_crs": pr["crs_veto"] and s["seleccion"] in pr["crs_selecciones_vetadas"]}
                d_ = p_decision(s["seleccion"], sels, m_modelo, m_mercado, cfg)      # la misma del panel: `p_origen` dice de dónde sale
                con_push, u = s["seleccion"] in PUSH, d_.umbral
                p_pierde = d_.p_pierde if con_push else None
                fila["p_origen"] = d_.origen
                fila["cuota_justa"] = cuota_justa_con_push(d_.p, d_.p_pierde) if con_push else cuota_justa(d_.p)
                fila.update(cuota_min_mostrada(cuota_minima(d_.p, u.valor, perfil=perfil, p_pierde=p_pierde)),
                            cuota_min_estimada=d_.origen != "propia")
                if q:
                    vig = vigente(q[1], p["inicio"], ahora, cfg)
                    fila.update(cuota_casa=q[0], casa=q[2], casa_nombre=nombre_casa(q[2], cfg), cuota_vigente=vig,
                                cuota_hace_min=int((ahora - q[1]).total_seconds() // 60))
                    if s["p_adj"] is not None and not vieja:
                        # Mismo umbral y misma p mínima que usa el motor para crear picks (vista y decisión coinciden)
                        e = ev_neto(d_.p, q[0], perfil, p_pierde=p_pierde)
                        fila.update(ev=e, umbral=u.valor, clasificacion=clasificar(e, u, p_ok=p_suficiente(cfg, s["p_adj"])) if vig
                                    else "cuota_no_vigente")
                item["mercados"].append(fila)
            # Datos para las gráficas: 1X2 modelo vs mercado, mejor oportunidad y marcadores
            por_sel = {m["seleccion"]: m for m in item["mercados"]}
            item["p1x2"] = {"modelo": [por_sel.get(k, {}).get("p_modelo") for k in ("1X2:1", "1X2:X", "1X2:2")],
                            "mercado": [por_sel.get(k, {}).get("p_mercado") for k in ("1X2:1", "1X2:X", "1X2:2")],
                            "ajustada": [por_sel.get(k, {}).get("p_adj") for k in ("1X2:1", "1X2:X", "1X2:2")]}
            con_ev = [m for m in item["mercados"] if m.get("ev") is not None and m.get("cuota_vigente")
                      and not m["filtrado_crs"] and p_suficiente(cfg, m["p_adj"])]
            item["mejor"] = max(con_ev, key=lambda m: m["ev"]) if con_ev else None
            mat = np.array(pr["matriz"]).reshape(11, 11)
            item["marcadores"] = [[float(mat[i, j]) for j in range(6)] for i in range(6)]
        item["picks"] = conn.execute(f"""
            SELECT p.id, p.seleccion, p.cuota_sugerida, p.ev, p.stake_u, p.creado_en, p.crs_total, p.crs_alerta,
                   (SELECT clave FROM casas_apuestas c WHERE c.id = p.casa_id) AS casa,
                   (SELECT tipo FROM pick_eventos e WHERE e.pick_id = p.id ORDER BY creado_en DESC LIMIT 1) AS estado,
                   {SQL_DECISION} AS decision, l.resultado, l.ganancia_u, l.clv_ev, l.sin_clv
            FROM picks p LEFT JOIN pick_liquidaciones l ON l.pick_id = p.id
            WHERE p.partido_id = %s AND p.origen IN ('paper','real') ORDER BY p.creado_en
        """, (p["id"],)).fetchall()
        for k_ in item["picks"]:
            k_["casa_nombre"] = nombre_casa(k_["casa"], cfg)
            k_["abierto"] = k_["resultado"] is None and k_["estado"] not in EVENTOS_CIERRAN
            k_["en_tope"] = k_["decision"] not in EVENTOS_LIBERAN
        salida.append(item)
    return salida


ADVERTENCIA_V3 = ("Ticket V3 con calibración PROVISIONAL (modo_experimental): probabilidad conjunta con dependencia, "
                  "cota conservadora sin validar con datos reales; no promovible a paper ni a dinero real.")


def decision_v3(conn, d: date) -> dict | None:
    """Última decisión V3 del día (tickets.py + Cerebro 2) tal como quedó en `auditoria_decisiones`, o None si no hay.
    Sin la migración 004 devuelve None (la tabla no existe): no se inventa nada."""
    try:
        with conn.transaction():
            fila = conn.execute("""SELECT * FROM auditoria_decisiones WHERE componente = 'tickets'
                                   AND origen IN ('produccion','paper') AND payload ->> 'dia' = %s
                                   ORDER BY id DESC LIMIT 1""", (d.isoformat(),)).fetchone()
    except psycopg.errors.UndefinedTable:
        return None
    if fila is None:
        return None
    ver = None
    if fila["estado"] == "PROPUESTO":
        v = conn.execute("""SELECT estado, categoria, motivo FROM auditoria_decisiones WHERE componente = 'cerebro2'
                            AND ticket_id = %s ORDER BY id DESC LIMIT 1""", (fila["ticket_id"],)).fetchone()
        ver = None if v is None else {"estado": v["estado"], "categoria": v["categoria"], "motivo": v["motivo"]}
    aud, ticket, exposicion = (fila["payload"].get(k) for k in ("auditoria", "ticket", "exposicion"))
    beta = fila["payload"].get("beta")                       # sello BETA + banner guardados al decidir (integracion/beta.py); None si no se solicitó
    sello, estado = modo_beta.sello(beta), ver["estado"] if ver else "ABSTENCION"
    if ticket:                                               # el stake que se muestra es el que ocupa el tope diario; el payload guarda además el que dio Kelly
        lleva = motivo_sin_stake(estado, sello, ticket["promovible"], exposicion) is None
        ticket = {**ticket, "stake_u": (exposicion or ticket)["stake_u"] if lleva else 0.0}
    return {"dia": d.isoformat(), "estado": estado, "estado_tickets": fila["estado"],
            "motivo": fila["motivo"], "categoria": fila["categoria"], "veredicto": ver,
            "modo_experimental": fila["modo_experimental"], "techo_estado": fila["techo_estado"],
            "calibrado_con": fila["calibrado_con"], "info_asof": fila["info_asof"], "ticket_id": fila["ticket_id"],
            "n_candidatas": aud["n_candidatas"], "ticket": ticket, "exposicion": exposicion,
            "advertencia": beta["banner"] if sello else ADVERTENCIA_V3, "beta": beta, "sello": sello}


SIN_ORIGEN = {"origen": None, "origen_texto": "no quedó guardado"}


def _origen_v3(pred: dict | None) -> dict:
    """De dónde sale la p de una pierna: de la matriz de la predicción con la que se armó el ticket (`integracion/candidatas.py`). Es la del modelo propio,
    salvo en una competición solo mercado, que hoy ya no entra a los tickets. Sin esa predicción, o si no trae cómo distinguirlas, no se sabe."""
    if pred is None or pred["solo_mercado"] is None:
        return SIN_ORIGEN
    return procedencia("derivada", pred["alpha"], pred["consenso"]) if pred["solo_mercado"] else procedencia("modelo")


def _origen_del_ticket(bloques: list[dict]) -> dict:
    """El de sus piernas si es el mismo en todas; si no, los nombra."""
    textos = list(dict.fromkeys(b["origen_texto"] for b in bloques if b["origen"]))
    sin = sum(b["origen"] is None for b in bloques)
    if not textos:
        return SIN_ORIGEN
    if sin:
        textos.append(f"en {sin} de {len(bloques)} partidos no quedó guardado")
    return {"origen": bloques[0]["origen"] if len(textos) == 1 else None, "origen_texto": "; ".join(textos)}


def _ticket_v3_como_parlay(conn, dec: dict) -> dict:
    """Misma forma que una fila de `parlays_sugeridos` (la UI y la API ya la consumen) + campos V3. Presentación, no modelo."""
    t = dec["ticket"]
    sin_stake = motivo_sin_stake(dec["estado"], dec.get("sello"), t.get("promovible"), dec.get("exposicion"))
    bloques = []
    for k, pt in enumerate(t["piernas"], start=1):
        sels = pt["selecciones"]
        nombres = conn.execute("""SELECT el.nombre AS local, ev.nombre AS visitante FROM partidos p
                                  JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
                                  WHERE p.id = %s""", (pt["partido_id"],)).fetchone() or {"local": "?", "visitante": "?"}
        pred = conn.execute("""SELECT crs_alerta, cr_scores ? '_solo_mercado' AS solo_mercado,
                                      coalesce((cr_scores #>> '{_selecciones,alpha}')::float8, 0) AS alpha,
                                      EXISTS (SELECT 1 FROM predicciones_seleccion s WHERE s.prediccion_id = p.id AND s.seleccion = ANY(%s)
                                              AND s.p_mercado_consenso) AS consenso
                               FROM predicciones p WHERE partido_id = %s AND origen = 'produccion'
                                 AND creada_en <= %s ORDER BY creada_en DESC, id DESC LIMIT 1""",
                            (list(INSUMOS_MERCADO), pt["partido_id"], dec["info_asof"])).fetchone()
        bloques.append({"orden": k, "partido_id": pt["partido_id"], **nombres, "tipo": "sgp" if len(sels) == 2 else "simple",
                        "seleccion_a": sels[0], "seleccion_b": sels[1] if len(sels) > 1 else None,
                        "p_adj": pt["p_calibrada"], "p_calibrada": pt["p_calibrada"], "p_conservadora": pt["p_conservadora"],
                        "cuota": pt["cuota"], "crs_total": pt["crs_total"],
                        "crs_alerta": pred["crs_alerta"] if pred else "INSUFICIENTE", **_origen_v3(pred)})
    return {"id": None, "fuente": "v3", "ranking": 1, "n_bloques": t["n"], "dia": dec["dia"],
            "p_parlay": t["p_conservadora"], "p_media": t["p_media"], "p_independencia": t["p_independencia"], "lift": t["lift"],
            "cuota_combinada": t["cuota_combinada"], "cuota_justa": 1.0 / t["p_conservadora"], "ev": t["ev_cons"],
            "stake_u": 0.0 if sin_stake else t["stake_u"], "stake_motivo": sin_stake,
            "es_apuesta_del_dia": sin_stake is None,
            "sello": dec.get("sello"), "beta": dec.get("beta"),
            "estado": dec["estado"], "techo_estado": dec["techo_estado"], "modo_experimental": dec["modo_experimental"],
            "calibrado_con": dec["calibrado_con"], "advertencia": dec["advertencia"], "bloques": bloques,
            **_origen_del_ticket(bloques),
            "resultado": None, "ganancia_u": None, "ganancia_simples_u": None}


def parlays(conn, d: date) -> list[dict]:
    """El ticket V3 del día (si lo hay) y, DESPUÉS, los parlays legados de V2 (generados bajo independencia)."""
    dec = decision_v3(conn, d)
    v3 = [_ticket_v3_como_parlay(conn, dec)] if dec and dec["ticket"] else []
    return v3 + _parlays_legados(conn, d)


def _parlays_legados(conn, d: date) -> list[dict]:
    filas = conn.execute("""SELECT ps.*, l.resultado, l.ganancia_u, l.ganancia_simples_u
                            FROM parlays_sugeridos ps LEFT JOIN parlay_liquidaciones l ON l.parlay_id = ps.id
                            WHERE ps.dia = %s AND ps.origen IN ('paper','real') ORDER BY ps.creado_en DESC, ps.ranking""",
                         (d,)).fetchall()
    for f in filas:
        f["bloques"] = conn.execute("""
            SELECT b.*, el.nombre AS local, ev.nombre AS visitante FROM parlay_bloques b
            JOIN partidos p ON p.id = b.partido_id JOIN equipos el ON el.id = p.local_id
            JOIN equipos ev ON ev.id = p.visitante_id WHERE b.parlay_id = %s ORDER BY b.orden""", (f["id"],)).fetchall()
        f["es_apuesta_del_dia"] = f["ranking"] == 1
        f["fuente"] = "v2"
    return filas


def clv(conn, cfg: dict) -> dict:
    """Dashboard de CLV + criterio para apostar dinero real."""
    resumen = conn.execute("SELECT r.*, l.codigo AS liga FROM v_clv_resumen r JOIN ligas l ON l.id = r.liga_id").fetchall()
    serie = conn.execute("""
        SELECT p.partido_id, min(pa.inicio) AS inicio, avg(l.clv_ev) AS clv_ev, sum(l.ganancia_u) AS ganancia_u
        FROM picks p JOIN pick_liquidaciones l ON l.pick_id = p.id AND NOT l.sin_clv AND l.clv_ev IS NOT NULL
        JOIN partidos pa ON pa.id = p.partido_id WHERE p.origen IN ('paper','real')
        GROUP BY p.partido_id ORDER BY 2, p.partido_id""").fetchall()
    x = np.array([float(r["clv_ev"]) for r in serie])
    n = len(x)
    minimo = cfg["operacion"]["picks_min_paper"]
    media = float(x.mean()) if n else None
    cota = float(media - 1.645 * x.std(ddof=1) / math.sqrt(n)) if n > 1 else None
    listo = bool(n >= minimo and cota is not None and cota > 0)
    return {"resumen": resumen, "serie": serie,
            "criterio": {"partidos_independientes": n, "minimo": minimo, "clv_ev_medio": media,
                         "cota_inferior_95": cota, "listo_para_dinero_real": listo,
                         "explicacion": "Se cuenta un partido una sola vez (sus picks no son independientes). "
                                        "Dinero real solo si n >= mínimo y la cota inferior al 95% del CLV medio > 0."},
            "crs_efectividad": conn.execute("SELECT * FROM v_crs_efectividad ORDER BY crs_alerta").fetchall()}


def resumen_texto(conn, cfg: dict, d: date, ahora: datetime) -> str:
    """Resumen en texto plano del día: pensado para copiarlo y consultarlo con alguien más (o con Claude)."""
    zona = ZoneInfo(cfg["zona_horaria"])
    L: list[str] = [f"# golmodelv2 · resumen del {d.strftime('%d/%m/%Y')} (generado {ahora.astimezone(zona):%d/%m %H:%M} CDMX)",
                    "Paper trading: apuestas de práctica, sin dinero real.", ""]
    cal = calibracion(conn)
    if cal is None:
        L.append("## Modelo\nTodavía no hay un modelo calibrado.")
    else:
        L += ["## Modelo", f"- Calibrado con datos reales: {'sí' if cal['calibrado'] else 'NO (' + str(cal['motivo']) + ')'}",
              f"- Memoria ≈ {cal['vida_media_dias'] and round(cal['vida_media_dias'])} días · peso de xG {cal['w_xg']} · "
              f"partidos evaluados {cal['n_eval']}"]
        for f in cal["filas"]:
            L.append(f"- {f['liga']} {f['mercado']}: α={f['alpha']:.2f} (n={f['partidos']}) · log-loss modelo "
                     f"{f['log_loss_modelo']:.4f} · mercado {f['log_loss_mercado']:.4f} · mezcla {f['log_loss_mezcla']:.4f} "
                     f"→ {f['lectura']}")
    L += ["", "## Cobertura por liga"]
    for c in cobertura_ligas(conn, cfg, ahora):
        L.append(f"- {c['codigo']}: histórico {c['finalizados']} partidos · próximos 3 días {c['proximos']}"
                 + (f" · ⚠ {c['problema']}" if c["problema"] else ""))
    L += ["", "## Partidos"]

    def picks(p: dict) -> list[str]:
        return [f"  PICK {k['seleccion']} @ {float(k['cuota_sugerida']):.2f} ({k['casa_nombre']}) · stake {k['stake_u']} u · estado "
                + (" · ".join(x for x in (k["decision"] or k["estado"], k["resultado"] and f"liquidado {k['resultado']}") if x) or "activo")
                for k in p["picks"]]

    del_dia = dia(conn, cfg, d, ahora)
    if any(p["picks"] for p in del_dia):
        L.append("(PICK: los registrados antes de descontar impuestos llevan su stake sin descontarlos)")
    for p in del_dia:
        pr = p["prediccion"]
        if p["fuera_del_conteo"]:
            L.append(f"- {p['inicio_local']} {p['liga']} {p['local']} vs {p['visitante']}: {p['fuera_del_conteo'].upper()} "
                     "(fuera del conteo del día)")
            L += picks(p)
            continue
        if not pr:
            L.append(f"- {p['inicio_local']} {p['liga']} {p['local']} vs {p['visitante']}: sin predicción")
            continue
        p1 = p["p1x2"]
        fmt = lambda v: "—" if any(x is None for x in v) else " / ".join(f"{100 * x:.0f}" for x in v)
        crs = pr["crs"]
        L.append(f"- {p['inicio_local']} {p['liga']} {p['local']} vs {p['visitante']}")
        L.append(f"  1/X/2 % → modelo {fmt(p1['modelo'])} · mercado {fmt(p1['mercado'])} · decisión {fmt(p1['ajustada'])}"
                 f" · λ {pr['lambda_local']}–{pr['lambda_visitante']}")
        L.append(f"  CRS {crs['total']} ({crs['alerta']}{', parcial' if not crs['completo'] else ''})"
                 + (f" · vetadas {', '.join(crs['vetadas'])}" if crs["veto"] else ""))
        if p["prediccion_vieja"]:
            L.append(f"  Ojo: {p['prediccion_texto']}; el último recálculo no pudo con este partido y no se recomienda nada")
        mj = p.get("mejor")
        if mj:
            L.append(f"  Mejor: {mj['seleccion']} cuota {mj.get('cuota_casa')} ({mj.get('casa_nombre')}) · p {mj['p_adj']:.3f} · "
                     f"EV neto {100 * mj['ev']:+.1f}% (umbral {100 * mj['umbral']:.0f}%) → {mj['clasificacion']}")
        L += picks(p)
    L += ["", "## Parlays"]
    pls = parlays(conn, d)                                       # su EV y su stake siguen sin descontar impuestos: así se decide el Ticket V3
    L += [f"- #{x['ranking']} {x['n_bloques']} bloques · P {100 * x['p_parlay']:.1f}% · cuota {float(x['cuota_combinada']):.2f} "
          f"· antes de impuestos: EV {100 * x['ev']:+.1f}% · " + (f"sin stake ({x['stake_motivo']})" if x.get("stake_motivo") else f"stake {x['stake_u']} u")
          for x in pls] or ["- (ninguno)"]
    k = clv(conn, cfg)["criterio"]
    L += ["", "## CLV (¿le gana al mercado?)",
          f"- Partidos con CLV: {k['partidos_independientes']}/{k['minimo']} · CLV medio {k['clv_ev_medio']} · "
          f"cota inferior 95% {k['cota_inferior_95']} · dinero real: {'sí' if k['listo_para_dinero_real'] else 'todavía no'}"]
    return "\n".join(L)
