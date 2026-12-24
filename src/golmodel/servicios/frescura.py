"""De cuándo es lo que la app muestra (`/estado`). Cada fuente se renueva con lo que una corrida guardó, no con que haya terminado: una consulta que no trajo
nada no la renueva, y una liga caída no le quita lo que sí trajeron las demás. No escribe nada."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ETIQUETA_FUENTE = {"resultados_xg": "Resultados", "reajuste_modelo": "Modelo", "lesiones": "Lesiones", "cuotas": "Cuotas"}

# Cuándo terminó la etapa, y si fue una consulta de cuotas de todas las ligas. La previa solo pide las de los partidos que ya empiezan, salvo que le
# tocara hacer la general (`completa`).
_CUANDO = "coalesce(t.terminada_en, e.terminada_en, e.iniciada_en)"
_GENERAL = "(e.tipo IN ('solo_cuotas', 'actualizar_todo') OR t.resumen ->> 'completa' = 'true')"


def hace(edad: timedelta) -> str:
    """«hace 12 min», «hace 5 h», «hace 3 días»."""
    minutos = max(0, int(edad.total_seconds() // 60))
    return f"hace {minutos} min" if minutos < 90 else f"hace {minutos // 60} h" if minutos < 48 * 60 else f"hace {minutos // 1440} días"


def _ultimas(conn) -> dict[str, datetime]:
    """Por etapa, la última corrida que guardó algo. A medias (`con_error` en el resumen) también cuenta, si algo quedó."""
    return {r["etapa"]: r["cuando"] for r in conn.execute(f"""
        SELECT f.etapa, u.cuando FROM unnest(%s::text[]) AS f(etapa) CROSS JOIN LATERAL (
            SELECT {_CUANDO} AS cuando FROM ejecucion_etapas t JOIN ejecuciones e ON e.id = t.ejecucion_id
            WHERE t.etapa = f.etapa AND (t.estado = 'ok' OR t.estado = 'error' AND t.resumen ? 'con_error') AND CASE f.etapa
                WHEN 'cuotas' THEN {_GENERAL} AND (jsonb_path_exists(t.resumen, '$.cuotas ? (@ > 0)')
                                                   OR jsonb_path_exists(t.resumen, '$.mercado.cuotas ? (@ > 0)'))
                WHEN 'resultados_xg' THEN t.estado = 'ok' OR jsonb_path_exists(t.resumen, '$.partidos.* ? (@ > 0)')
                WHEN 'lesiones' THEN t.estado = 'ok' OR jsonb_path_exists(t.resumen, '$.partidos ? (@ > 0)')
                ELSE t.estado = 'ok' END
            ORDER BY t.ejecucion_id DESC LIMIT 1) u""", (list(ETIQUETA_FUENTE),))}


def _sin_cuotas_de(conn, resumen: dict) -> list[str]:
    """Las ligas y competiciones cuyas cuotas no llegaron en esa consulta."""
    claves = [c for c in resumen.get("con_error") or {} if not c.startswith("marcadores de ") and c != "cuotas"]
    ligas = conn.execute("""SELECT codigo, odds_api_sport_key AS clave, nombre FROM ligas
                            WHERE codigo = ANY(%s) OR odds_api_sport_key = ANY(%s)""", (claves, claves)).fetchall()
    nombres = {k: r["nombre"] for r in ligas for k in (r["codigo"], r["clave"])}
    return [nombres.get(c, c) for c in claves] + ((resumen.get("mercado") or {}).get("sin_respuesta") or [])


def fuentes(conn, cfg: dict, ahora: datetime) -> tuple[dict[str, dict | None], list[str]]:
    """La frescura de cada fuente (None si nunca) y las alertas de lo que ya venció."""
    zona, f = ZoneInfo(cfg["zona_horaria"]), cfg["frescura"]
    limites = {"resultados_xg": timedelta(minutes=f["umbral_min"]["resultados_xg"]), "lesiones": timedelta(minutes=f["umbral_min"]["lesiones"]),
               "cuotas": timedelta(minutes=f["umbral_min"]["cuotas"]), "reajuste_modelo": timedelta(days=f["modelo_max_dias"])}
    ultimas = _ultimas(conn)
    vencidas = {etapa for etapa, limite in limites.items() if etapa not in ultimas or ahora - ultimas[etapa] > limite}
    general = conn.execute(f"""SELECT {_CUANDO} AS cuando, t.resumen FROM ejecucion_etapas t JOIN ejecuciones e ON e.id = t.ejecucion_id
                               WHERE t.etapa = 'cuotas' AND t.estado IN ('ok', 'error') AND {_GENERAL} ORDER BY t.ejecucion_id DESC LIMIT 1""").fetchone()
    resumen = general["resumen"] if general and isinstance(general["resumen"], dict) else {}
    if resumen.get("sin_partidos") and ahora - general["cuando"] <= limites["cuotas"]:
        vencidas.discard("cuotas")                                        # no había de qué pedirlas

    alertas = []
    if "cuotas" in vencidas:
        alertas.append(f"Cuotas vencidas: las últimas son de {hace(ahora - ultimas['cuotas'])}." if "cuotas" in ultimas else
                       "Cuotas vencidas: ninguna consulta ha traído cuotas.")
    if faltan := _sin_cuotas_de(conn, resumen):
        alertas.append(f"La última consulta de cuotas falló en: {', '.join(faltan)}.")
    if atrasados := [f"{ETIQUETA_FUENTE[e]} ({hace(ahora - ultimas[e])})" for e in ("resultados_xg", "lesiones") if e in vencidas and e in ultimas]:
        alertas.append(f"Datos atrasados: {', '.join(atrasados)}.")
    if "reajuste_modelo" in vencidas:
        alertas.append(f"Modelo con más de {f['modelo_max_dias']} días sin reajuste.")
    return {etiqueta: None if (t := ultimas.get(etapa)) is None else {
        "utc": t.isoformat(), "local": t.astimezone(zona).strftime("%d/%m %H:%M"), "minutos": max(0, int((ahora - t).total_seconds() // 60)),
        "hace": hace(ahora - t), "vencida": etapa in vencidas} for etapa, etiqueta in ETIQUETA_FUENTE.items()}, alertas
