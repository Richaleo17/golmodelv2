"""Acceso a datos: todas las escrituras y lecturas del pipeline pasan por aquí."""
from __future__ import annotations

import atexit
import contextlib
import logging
import math
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, NamedTuple

import psycopg

from golmodel import db
from golmodel.config import config
from golmodel.ingesta.tipos import PartidoExterno, nombre_femenil

if TYPE_CHECKING:                   # pandas se carga en las funciones que dan una tabla: el proceso de cierre no usa ninguna
    import pandas as pd

log = logging.getLogger(__name__)
TOLERANCIA_EMPAREJAR = timedelta(hours=36)
TOLERANCIA_XG = 0.05


# ------------------------------------------------------------------ catálogos

def ligas(conn: psycopg.Connection) -> dict[str, dict]:
    return {r["codigo"]: r for r in conn.execute("SELECT * FROM ligas WHERE activa")}


def casa_id(conn: psycopg.Connection, clave: str) -> int:
    r = conn.execute("SELECT id FROM casas_apuestas WHERE clave = %s", (clave,)).fetchone()
    if r:
        return r["id"]
    return conn.execute("""INSERT INTO casas_apuestas (nombre, clave, rol) VALUES (%s, %s, 'agregado')
                           ON CONFLICT (clave) DO UPDATE SET clave = EXCLUDED.clave RETURNING id""",
                        (clave, clave)).fetchone()["id"]


def temporada_de(liga: dict, inicio: datetime) -> str:
    """Convención interna única para todas las fuentes (no se usa la de cada fuente)."""
    y, m = inicio.year, inicio.month
    if liga["temporadas_por_anio"] == 2:                      # Liga MX
        return f"{y}-Apertura" if m >= 7 else f"{y}-Clausura"
    if liga["codigo"] in ("MLS", "BR1"):                      # año calendario
        return str(y)
    return f"{y}-{y + 1}" if m >= 7 else f"{y - 1}-{y}"       # Europa: agosto-mayo


def equipo_canonico(conn: psycopg.Connection, nombre: str, pais: str, liga_id: int, temporada: str,
                    fuente: str = "football_data_csv") -> int:
    """Alta de equipo desde la fuente canónica (el histórico de football-data)."""
    r = conn.execute("SELECT equipo_id FROM equipo_alias WHERE fuente = %s AND nombre_externo = %s",
                     (fuente, nombre)).fetchone()
    if r:
        eid = r["equipo_id"]
    else:
        eid = conn.execute("""INSERT INTO equipos (nombre, pais) VALUES (%s, %s)
                              ON CONFLICT (nombre, pais) DO UPDATE SET nombre = EXCLUDED.nombre RETURNING id""",
                           (nombre, pais)).fetchone()["id"]
        conn.execute("""INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, %s, %s)
                        ON CONFLICT DO NOTHING""", (eid, fuente, nombre))
    conn.execute("""INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING""", (eid, liga_id, temporada))
    return eid


def marcar_ascendidos(conn: psycopg.Connection, liga_id: int) -> None:
    """Un equipo es ascendido en una temporada si no estaba en la anterior de la misma liga."""
    conn.execute("""
        WITH t AS (SELECT DISTINCT temporada FROM equipo_temporada WHERE liga_id = %(l)s),
             o AS (SELECT temporada, lag(temporada) OVER (ORDER BY temporada) AS previa FROM t)
        UPDATE equipo_temporada et SET ascendido = (o.previa IS NOT NULL AND NOT EXISTS (
                 SELECT 1 FROM equipo_temporada p WHERE p.liga_id = et.liga_id
                 AND p.equipo_id = et.equipo_id AND p.temporada = o.previa))
        FROM o WHERE et.liga_id = %(l)s AND et.temporada = o.temporada
    """, {"l": liga_id})


# ------------------------------------------------------------------ partidos

def _conflicto(conn, partido_id: int, campo: str, actual: str, nuevo: str, fuente: str) -> None:
    conn.execute("""INSERT INTO conflictos_datos (partido_id, campo, valor_actual, valor_nuevo, fuente_nueva)
                    VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                 (partido_id, campo, actual, nuevo, fuente))


def buscar_partido(conn, liga_id: int, local_id: int, visitante_id: int, inicio: datetime) -> dict | None:
    return conn.execute("""
        SELECT * FROM partidos WHERE liga_id = %s AND local_id = %s AND visitante_id = %s
          AND inicio BETWEEN %s AND %s
        ORDER BY abs(extract(epoch FROM inicio - %s)) LIMIT 1
    """, (liga_id, local_id, visitante_id, inicio - TOLERANCIA_EMPAREJAR, inicio + TOLERANCIA_EMPAREJAR,
          inicio)).fetchone()


def inicio_y_estado(conn, partido_id: int) -> dict | None:
    return conn.execute("SELECT inicio, estado FROM partidos WHERE id = %s", (partido_id,)).fetchone()


def programados(conn, ids: Iterable[int], ahora: datetime) -> set[int]:
    """Los de `ids` que existen, siguen en estado `programado` y no han empezado en `ahora` (ver `ya_empezo`)."""
    return {r["id"] for r in conn.execute("SELECT id, inicio FROM partidos WHERE id = ANY(%s) AND estado = 'programado'", (list(ids),))
            if not ya_empezo(r["inicio"], ahora)}


def ya_empezo(inicio: datetime, cuando: datetime, estado: str = "programado") -> bool:
    """R31: ¿el partido ya no es previa en `cuando`? Decide la hora que hoy tiene; el `estado` solo puede adelantarlo, porque la fuente tarda en
    cambiarlo. Uno que se retrasó vuelve a ser previa en cuanto se guarda su nueva hora."""
    return estado in ("en_juego", "finalizado") or inicio <= cuando


def fijar_fase(conn, partido_id: int, fase: str) -> None:
    conn.execute("UPDATE partidos SET fase = %s WHERE id = %s", (fase, partido_id))


_COL_ID = {"api_football": "api_football_id", "odds_api": "odds_api_id", "understat": "understat_id"}      # se fija una vez
_COL_ID_CORREGIBLE = {"espn": "espn_id", "fotmob": "fotmob_id"}                                            # vale el último


def fijar_id_externo(conn, partido_id: int, fuente: str, valor: str) -> None:
    """Identificador que un proveedor le da al partido. Los de `_COL_ID` no se cambian ni se repiten en otro partido."""
    if fuente in _COL_ID_CORREGIBLE:
        conn.execute(f"UPDATE partidos SET {_COL_ID_CORREGIBLE[fuente]} = %s WHERE id = %s", (valor, partido_id))
        return
    col = _COL_ID[fuente]
    val = int(valor) if col == "api_football_id" else valor
    conn.execute(f"""UPDATE partidos SET {col} = %s WHERE id = %s AND {col} IS NULL
                     AND NOT EXISTS (SELECT 1 FROM partidos WHERE {col} = %s)""", (val, partido_id, val))


def fijar_ids_externos(conn, fuente: str, ids: dict[int, str], espera_s: float) -> int:
    """`fijar_id_externo` de varios partidos (partido -> identificador). El primero que siga ocupado tras `espera_s`, o que la base niegue porque
    las dos sesiones se esperan entre sí, termina el intento: devuelve cuántos quedaron sin fijar, y se fijan la próxima vez."""
    for hechos, (partido_id, valor) in enumerate(ids.items()):
        try:
            with db.espera_corta(conn, espera_s):
                fijar_id_externo(conn, partido_id, fuente, valor)
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected):
            return len(ids) - hechos
    return 0


def marcar_bajas_revisadas(conn, partido_id: int, cuando: datetime) -> None:
    conn.execute("UPDATE partidos SET fotmob_bajas_en = %s WHERE id = %s", (cuando, partido_id))


# ------------------------------------------------------------------ resultado y estado de un partido (R10b: solo aquí se deciden)

class Politica(NamedTuple):
    """Qué puede hacer con el marcador quien lo trae."""
    confirma_sola: bool                    # queda confirmado sin esperar a que otra fuente coincida
    sustituye: bool = False                # puede cambiar un marcador ya guardado


POLITICA_CONFIRMACION = {
    "equivalente": Politica(confirma_sola=True),
    "no_equivalente": Politica(confirma_sola=False),              # p. ej. TheSportsDB
    "espn": Politica(confirma_sola=True),
    "persona": Politica(confirma_sola=True, sustituye=True),      # quien resuelve un conflicto
}


def _escribir_si(conn, sql: str, params: tuple) -> bool:
    """Un UPDATE con condición. False = al llegar el turno ya no se cumplía: no se escribió y el partido no queda retenido por haberlo esperado."""
    with conn.transaction():
        if conn.execute(sql, params).rowcount:
            return True
        raise psycopg.Rollback
    return False


def aplicar_resultado(conn, partido: dict, goles: tuple[int, int], fuente: str, politica: str, *, inicio: datetime | None = None) -> str:
    """Decide el marcador de un partido y si queda confirmado. Devuelve 'resultado' (lo guardó), 'confirmado', 'conflicto' o 'sin_cambios'.

    Nunca pisa un marcador distinto: registra el conflicto. Solo lo cambia una persona (política «persona»).
    `partido` puede haberse leído hace rato: se decide con la fila de ahora y solo se escribe si sigue como se leyó; si no, se vuelve a decidir.
    Registrar un conflicto no retiene el partido: la corrida sigue consultando la red sin confirmar.
    inicio: la hora que la fuente da junto con el marcador; None = la hora no se toca."""
    pol, pid = POLITICA_CONFIRMACION[politica], partido["id"]
    if pol.sustituye:
        conn.execute("""UPDATE partidos SET goles_local = %s, goles_visitante = %s, resultado_fuente = %s, resultado_confirmado = %s
                        WHERE id = %s""", (*goles, fuente, pol.confirma_sola, pid))
        return "resultado"
    if partido["resultado_confirmado"] and (partido["goles_local"], partido["goles_visitante"]) == goles:
        return "sin_cambios"                                      # lo de casi siempre
    while True:
        p = conn.execute("SELECT goles_local, goles_visitante, resultado_fuente, resultado_confirmado FROM partidos WHERE id = %s", (pid,)).fetchone()
        if p["goles_local"] is None:
            if _escribir_si(conn, """UPDATE partidos SET estado = 'finalizado', inicio = COALESCE(%s::timestamptz, inicio), goles_local = %s,
                                     goles_visitante = %s, resultado_fuente = %s, resultado_confirmado = %s WHERE id = %s AND goles_local IS NULL""",
                            (inicio, *goles, fuente, pol.confirma_sola, pid)):
                return "resultado"
        elif (p["goles_local"], p["goles_visitante"]) != goles:
            _conflicto(conn, pid, "resultado", f"{p['goles_local']}-{p['goles_visitante']}", f"{goles[0]}-{goles[1]}", fuente)
            return "conflicto"
        elif p["resultado_confirmado"] or not (pol.confirma_sola or fuente != p["resultado_fuente"]):
            return "sin_cambios"
        elif _escribir_si(conn, """UPDATE partidos SET resultado_confirmado = true WHERE id = %s AND NOT resultado_confirmado
                                   AND goles_local = %s AND goles_visitante = %s AND resultado_fuente IS NOT DISTINCT FROM %s""",
                          (pid, *goles, p["resultado_fuente"])):
            return "confirmado"


def jugados_sin_resultado(conn, antes_de: datetime, *, solo_mercado: bool = False) -> list[dict]:
    """Partidos de ligas activas que empezaron antes de `antes_de` y siguen sin marcador, del más viejo al más nuevo.
    solo_mercado: solo los de esas competiciones."""
    return conn.execute("""SELECT p.id, p.inicio, l.codigo, l.odds_api_sport_key AS clave FROM partidos p JOIN ligas l ON l.id = p.liga_id
                           WHERE l.activa AND (l.solo_mercado OR NOT %s) AND p.estado IN ('programado', 'en_juego') AND p.goles_local IS NULL
                             AND p.inicio < %s ORDER BY p.inicio, p.id""", (solo_mercado, antes_de)).fetchall()


def marcar_estado(conn, partido_id: int, estado: str, inicio: datetime | None = None) -> bool:
    """Estado, y hora si se da, que dice una fuente. Un partido terminado conserva los suyos: False = no se tocó."""
    return conn.execute("""UPDATE partidos SET estado = %s, inicio = COALESCE(%s::timestamptz, inicio) WHERE id = %s AND estado <> 'finalizado'""",
                        (estado, inicio, partido_id)).rowcount > 0


def cancelar_duplicado(conn, partido_id: int) -> bool:
    """Cancela un partido repetido que sigue sin resultado y sin evento propio en ESPN. False = ya no es el caso y no se tocó."""
    return conn.execute("""UPDATE partidos SET estado = 'cancelado' WHERE id = %s AND estado NOT IN ('finalizado', 'cancelado', 'abandonado')
                           AND goles_local IS NULL AND COALESCE(espn_id, '') = ''""", (partido_id,)).rowcount > 0


def resolver_conflicto(conn, conflicto_id: int, correcto: str) -> dict | None:
    """Una persona elige entre lo guardado ('actual') y lo que trajo la otra fuente ('nuevo'). None = no existe o ya estaba resuelto.
    Devuelve el campo, cómo estaba el partido y lo que cambió."""
    c = conn.execute("""SELECT c.*, p.goles_local, p.goles_visitante, p.resultado_fuente, p.resultado_confirmado, p.xg_local, p.xg_visitante
                        FROM conflictos_datos c JOIN partidos p ON p.id = c.partido_id WHERE c.id = %s AND NOT c.resuelto FOR NO KEY UPDATE""",
                     (conflicto_id,)).fetchone()
    if c is None:
        return None
    antes = {k: c[k] for k in ("partido_id", "goles_local", "goles_visitante", "resultado_fuente", "resultado_confirmado", "xg_local", "xg_visitante")}
    cambia: dict = {}
    if correcto == "nuevo":
        a, b = (float(x) for x in c["valor_nuevo"].split("-"))
        if c["campo"] == "resultado":
            cambia = {"goles_local": int(a), "goles_visitante": int(b), "resultado_fuente": c["fuente_nueva"], "resultado_confirmado": True}
        else:
            conn.execute("UPDATE partidos SET xg_local = %s, xg_visitante = %s WHERE id = %s", (a, b, c["partido_id"]))
            cambia = {"xg_local": a, "xg_visitante": b}
    elif c["campo"] == "resultado":
        cambia = {"resultado_confirmado": True}
    if c["campo"] == "resultado":
        queda = {**antes, **cambia}
        aplicar_resultado(conn, {"id": c["partido_id"]}, (queda["goles_local"], queda["goles_visitante"]), queda["resultado_fuente"], "persona")
    conn.execute("UPDATE conflictos_datos SET resuelto = true WHERE id = %s", (conflicto_id,))
    return {"campo": c["campo"], "antes": antes, "cambia": cambia}


def _fase(conn, liga: dict, ext: PartidoExterno, local_id: int, visitante_id: int, jornadas: int | None) -> str | None:
    """La fase que dice la fuente. Si no la dice, en los torneos cortos (Apertura y Clausura: un partido contra cada rival) es de Liguilla
    el partido entre dos equipos que ya jugaron sus `jornadas`. None = no se sabe: el partido se queda como está."""
    if ext.fase or not jornadas or liga["temporadas_por_anio"] != 2:
        return ext.fase
    completos = conn.execute("""
        SELECT count(*) AS n FROM unnest(%s::int[]) AS eq(id) WHERE %s <= (
            SELECT count(DISTINCT CASE WHEN p.local_id = eq.id THEN p.visitante_id ELSE p.local_id END) FROM partidos p
            WHERE p.liga_id = %s AND p.temporada = %s AND eq.id IN (p.local_id, p.visitante_id) AND p.fase = 'regular'
              AND p.goles_local IS NOT NULL AND p.inicio < %s)
    """, ([local_id, visitante_id], jornadas, liga["id"], temporada_de(liga, ext.inicio), ext.inicio)).fetchone()["n"]
    return "liguilla" if completos == 2 else None


def upsert_partido(conn, liga: dict, ext: PartidoExterno, local_id: int, visitante_id: int, *,
                   equivalente: bool = True, jornadas: int | None = None) -> tuple[int, str]:
    """Inserta o actualiza. El resultado lo decide `aplicar_resultado`.

    equivalente=False (p. ej. TheSportsDB): el resultado queda sin confirmar hasta que otra
    fuente coincida.

    La fase se decide mientras el partido no tiene resultado; uno terminado conserva la suya.
    jornadas: partidos por equipo en la fase regular de la liga (`crs.jornadas`).
    """
    fin = ext.estado == "finalizado" and ext.goles_local is not None
    politica = "equivalente" if equivalente else "no_equivalente"
    p = buscar_partido(conn, liga["id"], local_id, visitante_id, ext.inicio)
    fase = _fase(conn, liga, ext, local_id, visitante_id, jornadas) if p is None or p["goles_local"] is None else None
    if p is None:
        pid = conn.execute("""
            INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado,
                                  goles_local, goles_visitante, resultado_fuente, resultado_confirmado, fase)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (liga["id"], temporada_de(liga, ext.inicio), ext.inicio, local_id, visitante_id,
              ext.estado if (fin or ext.estado != "finalizado") else "programado",
              ext.goles_local if fin else None, ext.goles_visitante if fin else None,
              ext.fuente if fin else None, fin and POLITICA_CONFIRMACION[politica].confirma_sola, fase or "regular")).fetchone()["id"]
        accion = "nuevo"
    else:
        pid, accion = p["id"], "sin_cambios"
        if fase and fase != p["fase"]:
            fijar_fase(conn, pid, fase)
        if fin:
            accion = aplicar_resultado(conn, p, (ext.goles_local, ext.goles_visitante), ext.fuente, politica)
        elif p["estado"] != "finalizado" and equivalente:
            if ext.estado != p["estado"] or abs((ext.inicio - p["inicio"]).total_seconds()) > 60:
                if marcar_estado(conn, pid, ext.estado, ext.inicio):
                    accion = "reprogramado"
    if ext.fuente in _COL_ID and ext.id_externo:
        fijar_id_externo(conn, pid, ext.fuente, ext.id_externo)
    return pid, accion


def set_xg(conn, partido_id: int, xg_l: float, xg_v: float, fuente: str) -> str:
    p = conn.execute("SELECT xg_local, xg_visitante, fuente_xg FROM partidos WHERE id = %s", (partido_id,)).fetchone()
    if p["xg_local"] is None:
        conn.execute("""UPDATE partidos SET xg_local=%s, xg_visitante=%s, fuente_xg=%s, xg_capturado_en=now()
                        WHERE id=%s""", (round(xg_l, 2), round(xg_v, 2), fuente, partido_id))
        return "nuevo"
    if p["fuente_xg"] != fuente:
        return "otra_familia"            # nunca se mezcla xG de familias distintas
    if abs(float(p["xg_local"]) - xg_l) > TOLERANCIA_XG or abs(float(p["xg_visitante"]) - xg_v) > TOLERANCIA_XG:
        # Understat revisa xG a veces: se toma el valor nuevo de la MISMA familia y se deja registro.
        _conflicto(conn, partido_id, "xg", f"{p['xg_local']}-{p['xg_visitante']}", f"{xg_l:.2f}-{xg_v:.2f}", fuente)
        conn.execute("UPDATE partidos SET xg_local=%s, xg_visitante=%s, xg_capturado_en=now() WHERE id=%s",
                     (round(xg_l, 2), round(xg_v, 2), partido_id))
        return "revisado"
    return "sin_cambios"


def tiene_tabla(conn, nombre: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (nombre,)).fetchone()["ok"]


def historial(conn, hasta: datetime | None = None) -> pd.DataFrame:
    """Partidos de liga en el formato del modelo (equipos = id como texto)."""
    # xG: el de Understat si existe; si no, «xG por tiros» (a·tiros a puerta + b·tiros fuera) con las estadísticas de
    # football-data (Understat bloquea a Render desde 2026-11-15). Walk-forward 2024/25, 8 ligas: con w_xg 0.3, log loss 1X2
    # 0.9817 → 0.9800 y O/U 2.5 0.6761 → 0.6747. La calibración semanal decide el peso (0 si no ayuda).
    import pandas as pd

    from golmodel.config import cargar
    xt = (cargar().get("modelo") or {}).get("xg_tiros") or {}
    a, b = (float(xt.get("coef_arco", 0.33)), float(xt.get("coef_fuera", 0.0))) if xt.get("activo", True) else (None, None)
    if not tiene_tabla(conn, "estadisticas_partido"):           # base sin la migración 006 (p. ej. pruebas): xG solo de Understat
        a = b = None
    sin_est = a is None
    filas = conn.execute(("""
        SELECT p.id AS partido_id, p.inicio, l.codigo AS liga, p.temporada, p.local_id::text AS local,
               p.visitante_id::text AS visitante, p.goles_local, p.goles_visitante,
               p.xg_local::float8 AS xg_local, p.xg_visitante::float8 AS xg_visitante, p.estado, p.fase
        FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE l.activa AND NOT l.solo_mercado AND p.estado NOT IN ('cancelado','abandonado') AND (%(h)s::timestamptz IS NULL OR p.inicio < %(h)s)
        ORDER BY p.inicio""" if sin_est else """
        SELECT p.id AS partido_id, p.inicio, l.codigo AS liga, p.temporada, p.local_id::text AS local,
               p.visitante_id::text AS visitante, p.goles_local, p.goles_visitante,
               COALESCE(p.xg_local::float8, %(a)s * e.tiros_arco_local + %(b)s * greatest(e.tiros_local - e.tiros_arco_local, 0))::float8 AS xg_local,
               COALESCE(p.xg_visitante::float8, %(a)s * e.tiros_arco_visitante
                        + %(b)s * greatest(e.tiros_visitante - e.tiros_arco_visitante, 0))::float8 AS xg_visitante, p.estado, p.fase
        FROM partidos p JOIN ligas l ON l.id = p.liga_id
        LEFT JOIN estadisticas_partido e ON e.partido_id = p.id
        WHERE l.activa AND NOT l.solo_mercado AND p.estado NOT IN ('cancelado','abandonado') AND (%(h)s::timestamptz IS NULL OR p.inicio < %(h)s)
        ORDER BY p.inicio
    """), {"a": a, "b": b, "h": hasta}).fetchall()
    df = pd.DataFrame(filas)
    if df.empty:
        return pd.DataFrame(columns=["partido_id", "inicio", "liga", "temporada", "local", "visitante",
                                     "goles_local", "goles_visitante", "xg_local", "xg_visitante", "estado", "fase"])
    df["inicio"] = pd.to_datetime(df["inicio"], utc=True)
    for c in ("goles_local", "goles_visitante"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("xg_local", "xg_visitante"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


def sincronizar_ligas(conn, cfg: dict) -> list[str]:
    """Aplica `ligas_excluidas` (códigos) y `ligas_excluidas_patrones` (texto en la clave de The Odds API, solo competiciones solo-mercado)
    a la columna `ligas.activa`. Las excluidas dejan de aparecer en el panel, las sugerencias,
    los parlays, el Dashboard y la calibración, y dejan de gastar créditos. NO se borran filas (cuotas, predicciones y picks son
    inmutables por diseño: son la auditoría). Quitar una liga de la lista la reactiva. Devuelve los códigos que quedaron inactivos."""
    excluidas = [str(x) for x in cfg["ligas_excluidas"]]
    patrones = [str(x).lower() for x in cfg["ligas_excluidas_patrones"]]
    conn.execute("""UPDATE ligas SET activa = (codigo <> ALL(%(c)s) AND NOT (solo_mercado AND EXISTS (
                        SELECT 1 FROM unnest(%(p)s::text[]) pt WHERE position(pt in lower(coalesce(odds_api_sport_key, ''))) > 0)))""",
                 {"c": excluidas, "p": patrones})
    return [r["codigo"] for r in conn.execute("SELECT codigo FROM ligas WHERE NOT activa ORDER BY codigo")]


def viejos_sin_marcador(conn, cfg: dict, ahora: datetime) -> list[dict]:
    """Los partidos de las `modelo.ligas_aparte` que debieron jugarse hace más de `hueco.dias` días y siguen sin marcador, del más viejo al más nuevo."""
    return conn.execute("""
        SELECT l.codigo, p.id, p.inicio, p.local_id, p.visitante_id, a.nombre AS local, b.nombre AS visitante
        FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos a ON a.id = p.local_id JOIN equipos b ON b.id = p.visitante_id
        WHERE l.activa AND l.codigo = ANY(%s) AND p.inicio < %s AND p.goles_local IS NULL AND p.estado IN ('programado', 'en_juego')
        ORDER BY l.codigo, p.inicio, p.id""", (cfg["modelo"]["ligas_aparte"], ahora - timedelta(days=cfg["modelo"]["hueco"]["dias"]))).fetchall()


def huecos(conn, cfg: dict, ahora: datetime) -> dict[str, int]:
    """{liga: partidos sin marcador} de las `modelo.ligas_aparte` a las que les faltan resultados: más de `hueco.partidos` de los
    `viejos_sin_marcador`. Uno o dos pueden ser aplazados que la fuente no marcó; una jornada entera, no. No importa qué tan viejos sean: los que no
    se jugaron en su fecha dejan de contar cuando `Pipeline._llenar_huecos` lo comprueba."""
    n: dict[str, int] = {}
    for p in viejos_sin_marcador(conn, cfg, ahora):
        n[p["codigo"]] = n.get(p["codigo"], 0) + 1
    return {codigo: k for codigo, k in n.items() if k > cfg["modelo"]["hueco"]["partidos"]}


def asegurar_liga_mercado(conn, clave_deporte: str, titulo: str) -> dict:
    """Crea (una vez) la competición «solo mercado» asociada a una clave de The Odds API."""
    codigo = f"MK:{clave_deporte}"
    conn.execute("""INSERT INTO ligas (codigo, nombre, pais, odds_api_sport_key, solo_mercado)
                    VALUES (%s, %s, '', %s, true) ON CONFLICT (codigo) DO NOTHING""", (codigo, titulo, clave_deporte))
    return conn.execute("SELECT * FROM ligas WHERE codigo = %s", (codigo,)).fetchone()


def _claves_equipos_de_liga(conn, competicion: dict | None = None) -> dict[int, set[str]]:
    """competicion: solo los que pueden jugarla, y con ellos cuentan también los nombres que valen en una sola liga."""
    from golmodel.ingesta.competiciones import puede_jugar
    from golmodel.ingesta.normalizacion import clave
    d: dict[int, set[str]] = {}
    for f in conn.execute("""SELECT e.id, e.nombre, e.pais, a.nombre_externo, a.fuente FROM equipos e LEFT JOIN equipo_alias a ON a.equipo_id = e.id
                             WHERE e.pais <> ''""").fetchall():
        if competicion and not puede_jugar(f, competicion):
            continue
        d.setdefault(f["id"], set()).add(clave(f["nombre"]))
        if f["nombre_externo"] and f["fuente"] != "odds_api" and (f["fuente"] or competicion):
            d[f["id"]].add(clave(f["nombre_externo"]))
    return d


def equipo_de_liga(conn, nombre: str, claves: dict | None = None) -> int | None:
    """Equipo de una LIGA (pais no vacío) al que corresponde un nombre de The Odds API: misma clave normalizada o, si no, la tabla
    explícita config/alias_equipos.yaml. Solo si es único (nunca se adivina)."""
    from golmodel.ingesta.normalizacion import clave, semillas
    claves = claves if claves is not None else _claves_equipos_de_liga(conn)
    k = clave(nombre)
    ids = [eid for eid, ks in claves.items() if k in ks]
    if len(ids) == 1:
        return ids[0]
    canon = {c for sem in semillas().values() for kk, c in sem.items() if kk == k}
    ids = sorted({eid for eid, ks in claves.items() if ks & canon}) if canon else []
    return ids[0] if len(ids) == 1 else None


def reparar_duplicados_mercado(conn) -> list[tuple[str, int, int]]:
    """Funde los equipos duplicados que crearon las competiciones solo-mercado (pais vacío) con su equipo de liga, si consta que son el mismo club
    (`es_el_mismo_club`). Idempotente. Devuelve [(nombre_odds, id_duplicado, id_liga)]."""
    from golmodel.ingesta.normalizacion import es_el_mismo_club, fusionar_equipo
    claves = _claves_equipos_de_liga(conn)
    hechos = []
    for d in conn.execute("""SELECT DISTINCT e.id, a.nombre_externo FROM equipos e JOIN equipo_alias a ON a.equipo_id = e.id
                             WHERE e.pais = '' AND (a.fuente = 'odds_api' OR a.liga_id IS NOT NULL) ORDER BY e.id""").fetchall():
        eid = equipo_de_liga(conn, d["nombre_externo"], claves)
        if eid is not None and eid != d["id"] and es_el_mismo_club(conn, d["id"], eid) and fusionar_equipo(conn, d["id"], eid):
            hechos.append((d["nombre_externo"], d["id"], eid))
    return hechos


def equipo_mercado(conn, liga_id: int, nombre: str, cache: dict) -> int:
    """Equipo de una competición solo-mercado: se crea al verlo por primera vez (sin histórico, sin modelo).
    The Odds API llama igual al club femenil y al varonil, y a homónimos de otro país. Por eso en una competición femenil el nombre lleva su sufijo
    antes de buscarlo, y solo es un club de liga si es de la rama y de un país que la juegan (`puede_jugar`). Si no, es otro equipo con ese nombre,
    y el alias que se guarda vale solo en esta competición."""
    from golmodel.ingesta.competiciones import es_femenil, puede_jugar
    k = (liga_id, nombre)
    if k in cache:
        return cache[k]
    liga = conn.execute("SELECT codigo, pais FROM ligas WHERE id = %s", (liga_id,)).fetchone()
    if es_femenil(liga["codigo"]):
        nombre = nombre_femenil(nombre)
    r = conn.execute("""SELECT e.id, e.nombre, e.pais, a.liga_id FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id
                        WHERE a.nombre_externo = %s AND (a.liga_id = %s OR a.fuente = 'odds_api') ORDER BY a.liga_id NULLS LAST LIMIT 1""",
                     (nombre, liga_id)).fetchone()
    de_otra = r is not None and r["liga_id"] is None and r["pais"] != "" and not puede_jugar(r, liga)
    if r is not None and not de_otra:
        eid = r["id"]
    else:
        eid = equipo_de_liga(conn, nombre, _claves_equipos_de_liga(conn, liga))       # ¿ya existe como equipo de una liga con modelo? No se duplica
        if eid is None:
            eid = conn.execute("""INSERT INTO equipos (nombre, pais) VALUES (%s, '')
                                  ON CONFLICT (nombre, pais) DO UPDATE SET nombre = EXCLUDED.nombre RETURNING id""", (nombre,)).fetchone()["id"]
        # un alias que ya existe no cambia de equipo
        if de_otra:
            conn.execute("INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo, automatico) VALUES (%s, %s, %s, true) "
                         "ON CONFLICT (liga_id, nombre_externo) DO NOTHING", (eid, liga_id, nombre))
        else:
            conn.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico) VALUES (%s, 'odds_api', %s, true) "
                         "ON CONFLICT (fuente, nombre_externo) DO NOTHING", (eid, nombre))
    conn.execute("INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, 'mercado') "
                 "ON CONFLICT DO NOTHING", (eid, liga_id))
    cache[k] = eid
    return eid


def partidos_de_dias(conn, dias: list[date]) -> list[dict]:
    return conn.execute("""
        SELECT p.*, l.codigo AS liga, l.solo_mercado, el.nombre AS local, ev.nombre AS visitante
        FROM partidos p JOIN ligas l ON l.id = p.liga_id
        JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
        WHERE l.activa AND dia_mx(p.inicio) = ANY(%s) AND p.estado = 'programado'
        ORDER BY p.inicio
    """, (dias,)).fetchall()


def hay_por_jugar(conn, dias: list[date], ahora: datetime) -> bool:
    """¿Queda en esos días algún partido que no ha empezado en `ahora` (ver `ya_empezo`)?"""
    return conn.execute("""SELECT 1 FROM partidos p JOIN ligas l ON l.id = p.liga_id
                           WHERE l.activa AND dia_mx(p.inicio) = ANY(%s) AND p.estado = 'programado' AND p.inicio > %s LIMIT 1""", (dias, ahora)).fetchone() is not None


def nombres_equipos(conn) -> dict[str, str]:
    return {str(r["id"]): r["nombre"] for r in conn.execute("SELECT id, nombre FROM equipos")}


# ------------------------------------------------------------------ cuotas

def insertar_cuotas(conn, partido_id: int, casa: int, filas: list[tuple[str, float]], tipo: str, fuente: str,
                    capturada_en: datetime) -> uuid.UUID | None:
    # Una cuota decimal válida es > 1.0 ya con los 3 decimales que guarda la tabla. Algunas casas publican 1.00 (mercado
    # cerrado/suspendido): se descartan solo esas filas; antes una sola tumbaba toda la etapa de cuotas.
    filas = [(s, round(float(c), 3)) for s, c in filas if c is not None and round(float(c), 3) > 1.0]
    if not filas:
        return None
    lote = uuid.uuid4()
    with conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
        """, [(partido_id, casa, s, c, tipo, fuente, capturada_en, lote) for s, c in filas])
    return lote


def cuotas_vigentes(conn, partido_id: int, hasta: datetime | None = None) -> pd.DataFrame:
    """Última cuota de antes del inicio por casa y selección (tipos apertura/actual), con la clave de la casa. `v_cuota_vigente` no sirve
    aquí: no mira la hora del partido, y hay cuotas guardadas con el partido empezado.

    hasta: solo las capturadas hasta esa hora. Lo pide quien va a guardar una decisión: una captura puede llegar mientras corre."""
    import pandas as pd
    filas = conn.execute("""
        SELECT DISTINCT ON (q.casa_id, q.seleccion) q.id, q.partido_id, q.casa_id, q.seleccion, q.cuota, q.tipo, q.fuente, q.capturada_en,
               q.lote, c.clave AS casa
        FROM cuotas q JOIN partidos p ON p.id = q.partido_id JOIN casas_apuestas c ON c.id = q.casa_id
        WHERE q.partido_id = %s AND q.tipo IN ('apertura','actual') AND q.capturada_en < p.inicio
          AND (%s::timestamptz IS NULL OR q.capturada_en <= %s)
        ORDER BY q.casa_id, q.seleccion, q.capturada_en DESC
    """, (partido_id, hasta, hasta)).fetchall()
    df = pd.DataFrame(filas)
    if not df.empty:
        df["cuota"] = df["cuota"].astype(float)
    return df


def cuotas_cierre(conn, partido_id: int) -> pd.DataFrame:
    import pandas as pd
    filas = conn.execute("""
        SELECT DISTINCT ON (q.casa_id, q.seleccion) q.*, c.clave AS casa
        FROM cuotas q JOIN casas_apuestas c ON c.id = q.casa_id
        WHERE q.partido_id = %s AND q.tipo = 'cierre'
        ORDER BY q.casa_id, q.seleccion,
                 CASE q.fuente WHEN 'odds_api' THEN 0 WHEN 'api_football' THEN 1 ELSE 2 END, q.capturada_en DESC
    """, (partido_id,)).fetchall()
    df = pd.DataFrame(filas)
    if not df.empty:
        df["cuota"] = df["cuota"].astype(float)
    return df


def insertar_cuota_sgp(conn, partido_id: int, casa: int, seleccion_a: str, seleccion_b: str, cuota: float, fuente: str, capturada_en: datetime) -> None:
    """Cuota de dos selecciones del mismo partido. Van en orden alfabético: así las busca `cuotas_sgp_vigentes`."""
    conn.execute("""INSERT INTO cuotas_sgp (partido_id, casa_id, seleccion_a, seleccion_b, cuota, fuente, capturada_en)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)""", (partido_id, casa, seleccion_a, seleccion_b, cuota, fuente, capturada_en))


def cuotas_sgp_vigentes(conn, partido_id: int, casa: int) -> dict[tuple[str, str], tuple[float, int, datetime]]:
    """La última de antes del inicio de cada par de selecciones, como en `cuotas_vigentes`."""
    filas = conn.execute("""
        SELECT DISTINCT ON (q.seleccion_a, q.seleccion_b) q.id, q.seleccion_a, q.seleccion_b, q.cuota, q.capturada_en
        FROM cuotas_sgp q JOIN partidos p ON p.id = q.partido_id
        WHERE q.partido_id = %s AND q.casa_id = %s AND q.capturada_en < p.inicio
        ORDER BY q.seleccion_a, q.seleccion_b, q.capturada_en DESC
    """, (partido_id, casa)).fetchall()
    return {(r["seleccion_a"], r["seleccion_b"]): (float(r["cuota"]), r["id"], r["capturada_en"]) for r in filas}


# ------------------------------------------------------------------ señal de vida

CIERRE, AUTO = PROCESOS = ("cierre", "auto")                # el proceso de cuotas de cierre y el hilo automático de la API
LATIDO_S = 1                # lo más que un latido espera por su fila
_LATE_COMO: ContextVar[str | None] = ContextVar("late_como", default=None)                 # el proceso de ESTE hilo; None si nadie lo vigila


def latido(conn, proceso: str, detalle: dict | None = None) -> None:
    """Ese proceso sigue vivo. Con `detalle`, además, va a la mitad de algo que puede tardar. Fuera de una transacción queda confirmado al volver.
    Va en la conexión con la que ya trabaja quien late, sin abrir otra, y si no se puede escribir solo queda en el registro: nunca detiene su trabajo."""
    try:
        with conn.transaction(), db.espera_corta(conn, LATIDO_S):
            conn.execute("""INSERT INTO latidos (proceso, ultimo, detalle) VALUES (%s, clock_timestamp(), %s)
                            ON CONFLICT (proceso) DO UPDATE SET ultimo = EXCLUDED.ultimo, detalle = EXCLUDED.detalle""",
                         (proceso, None if detalle is None else psycopg.types.json.Jsonb(detalle)))
    except psycopg.Error as e:
        log.warning("No se pudo guardar el latido de «%s»: %s", proceso, type(e).__name__)


@contextlib.contextmanager
def late_como(proceso: str) -> Iterator[None]:
    """Ahí dentro, cada etapa que empieza o termina en este hilo es también una señal de vida de ese proceso. Sirve como decorador."""
    antes = _LATE_COMO.set(proceso)
    try:
        yield
    finally:
        _LATE_COMO.reset(antes)


def _late_en_etapa(conn, detalle: dict | None = None) -> None:
    if proceso := _LATE_COMO.get():
        latido(conn, proceso, detalle)


def latidos(conn) -> dict[str, dict]:
    """proceso -> su última señal."""
    return {f["proceso"]: f for f in conn.execute("SELECT proceso, ultimo, detalle FROM latidos")}


# ------------------------------------------------------------------ ejecuciones y consumo

EJECUCION_ACTUAL: ContextVar[int | None] = ContextVar("ejecucion_actual", default=None)    # la corrida de ESTE hilo: a ella se anotan sus llamadas
# La única etapa de un trabajo que no es del fútbol: guarda con qué resumen o error terminó. La base solo admite los nombres de `ejecucion_etapas`,
# y este no lo usa ninguna corrida de fútbol, así que no cuenta como cuotas ni resultados frescos.
ETAPA_TRABAJO = "cierre"
INTERRUMPIDA = "interrumpida"               # así empieza el error de lo que no terminó porque murió su proceso o se cortó la base: no es una falla


def nueva_ejecucion(conn, tipo: str, etapas: list[str], costo: dict, disparada_por: str = "usuario") -> int:
    eid = conn.execute("""INSERT INTO ejecuciones (tipo, costo_estimado, disparada_por) VALUES (%s, %s, %s)
                          RETURNING id""", (tipo, psycopg.types.json.Jsonb(costo), disparada_por)).fetchone()["id"]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa) VALUES (%s, %s, %s)",
                        [(eid, k, e) for k, e in enumerate(etapas)])
    return eid


def etapa(conn, ejecucion_id: int, nombre: str, estado: str, *, progreso: float | None = None,
          error: str | None = None, resumen: dict | None = None) -> None:
    campos = ["estado = %(estado)s", "error = %(error)s"]        # sin error se borra el que hubiera: otro contenedor pudo darla por interrumpida
    if estado == "en_curso":
        campos.append("iniciada_en = now()")
    if estado in ("ok", "error", "omitida"):
        campos += ["terminada_en = now()", "progreso = 1"]
    if progreso is not None:
        campos.append("progreso = %(progreso)s")
    if resumen is not None:
        campos.append("resumen = %(resumen)s")
    conn.execute(f"UPDATE ejecucion_etapas SET {', '.join(campos)} WHERE ejecucion_id = %(e)s AND etapa = %(n)s",
                 {"estado": estado, "progreso": progreso, "error": error, "e": ejecucion_id, "n": nombre,
                  "resumen": psycopg.types.json.Jsonb(resumen, dumps=_dumps) if resumen is not None else None})
    _late_en_etapa(conn, {"ejecucion": ejecucion_id} if estado == "en_curso" else None)


def _dumps(o):
    import json
    return json.dumps(o, default=str, ensure_ascii=False)


def _estado_final(estados: list[str]) -> str:
    return "ok" if all(e in ("ok", "omitida") for e in estados) else "error" if all(e == "error" for e in estados) else "parcial"


def cerrar_ejecucion(conn, ejecucion_id: int) -> str:
    final = _estado_final([r["estado"] for r in conn.execute("SELECT estado FROM ejecucion_etapas WHERE ejecucion_id = %s", (ejecucion_id,))])
    conn.execute("UPDATE ejecuciones SET estado = %s, terminada_en = now() WHERE id = %s", (final, ejecucion_id))
    return final


def cerrar_trabajo(conn, ejecucion_id: int, *, resumen: dict | None = None, error: str | None = None) -> None:
    """Fija cómo terminó un trabajo que no es del fútbol, aunque mientras corría alguien lo haya dado por interrumpido."""
    estado = "ok" if error is None else "error"
    with conn.transaction():
        conn.execute("UPDATE ejecuciones SET estado = %s, terminada_en = now() WHERE id = %s", (estado, ejecucion_id))
        conn.execute("""UPDATE ejecucion_etapas SET estado = %s, terminada_en = now(), progreso = 1, error = %s, resumen = %s
                        WHERE ejecucion_id = %s""",
                     (estado, error, None if resumen is None else psycopg.types.json.Jsonb(resumen, dumps=_dumps), ejecucion_id))
    _late_en_etapa(conn)


def marcar_error(conn, ejecucion_id: int) -> None:
    conn.execute("UPDATE ejecuciones SET estado = 'error', terminada_en = now() WHERE id = %s", (ejecucion_id,))


def _interrumpir_etapas(conn, ids: list[int], motivo: str) -> None:
    conn.execute("""UPDATE ejecucion_etapas SET estado = 'error', terminada_en = now(), error = %s
                    WHERE ejecucion_id = ANY(%s) AND estado IN ('pendiente','en_curso')""", (f"{INTERRUMPIDA}: {motivo}", ids))


def marcar_interrumpida(conn, ejecucion_id: int) -> None:
    """A la que se le cortó la base a la mitad."""
    marcar_error(conn, ejecucion_id)
    _interrumpir_etapas(conn, [ejecucion_id], "se cortó la conexión con la base durante la actualización")


def cerrar_interrumpidas(conn, tipos: Iterable[str], gracia_min: int = 0) -> int:
    """Cierra como error las corridas en curso de esos tipos. Quien llama ya comprobó que nadie tiene su candado."""
    ids = [r["id"] for r in conn.execute("""
        UPDATE ejecuciones SET estado = 'error', terminada_en = now()
        WHERE estado = 'en_curso' AND tipo = ANY(%s) AND iniciada_en <= now() - make_interval(mins => %s)
        RETURNING id""", (list(tipos), gracia_min))]
    if ids:
        _interrumpir_etapas(conn, ids, "la API se reinició durante la actualización")
    return len(ids)


GRACIA_MIN = 2              # el contenedor anterior crea su fila un instante antes de tomar el candado


def _sin_candado(conn) -> list[str]:
    """Los tipos cuyo candado nadie tiene. Una corrida viva siempre tiene el de su tipo (`db.CANDADOS`)."""
    tomados = db.candados_tomados(conn)
    return [tipo for tipo, clave in db.CANDADOS.items() if clave not in tomados]


def huerfanas(conn) -> list[int]:
    """Las corridas «en curso» que ya nadie está corriendo: su proceso murió. Solo las mira."""
    return [r["id"] for r in conn.execute("""
        SELECT id FROM ejecuciones WHERE estado = 'en_curso' AND tipo = ANY(%s) AND iniciada_en <= now() - make_interval(mins => %s)""",
                                          (_sin_candado(conn), GRACIA_MIN))]


def cerrar_huerfanas(conn) -> int:
    """Las cierra como interrumpidas. Si nadie lo hace se quedan «en curso» para siempre, y mientras tanto no empieza otra."""
    return cerrar_interrumpidas(conn, _sin_candado(conn), GRACIA_MIN)


def estado_de(conn, ejecucion_id: int) -> str:
    return conn.execute("SELECT estado FROM ejecuciones WHERE id = %s", (ejecucion_id,)).fetchone()["estado"]


def corridas(conn, tipos: Iterable[str], desde: datetime | None = None, limite: int = 50) -> list[dict]:
    """Las últimas que ya terminaron, de la más vieja a la más nueva. `etapas` dice cómo quedó cada una: hecha (o se omitió), fallida, interrumpida o
    sin_empezar. `murio`: la corrida no terminó por su cuenta (`INTERRUMPIDA`). `general`: una previa que pidió las cuotas de todas las ligas."""
    return conn.execute("""
        SELECT e.tipo, e.estado, e.iniciada_en, coalesce(e.terminada_en, e.iniciada_en) AS terminada_en,
               coalesce(bool_or(starts_with(t.error, %s)), false) AS murio,
               coalesce(bool_or((t.resumen ->> 'completa')::boolean) FILTER (WHERE t.etapa = 'cuotas'), false) AS general,
               coalesce(jsonb_object_agg(t.etapa, CASE WHEN t.estado IN ('ok','omitida') THEN 'hecha' WHEN t.iniciada_en IS NULL THEN 'sin_empezar'
                                                       WHEN starts_with(t.error, %s) THEN 'interrumpida' ELSE 'fallida' END)
                        FILTER (WHERE t.id IS NOT NULL), '{}') AS etapas
        FROM (SELECT * FROM ejecuciones WHERE tipo = ANY(%s) AND estado <> 'en_curso' AND (%s::timestamptz IS NULL OR iniciada_en >= %s)
              ORDER BY iniciada_en DESC, id DESC LIMIT %s) e LEFT JOIN ejecucion_etapas t ON t.ejecucion_id = e.id
        GROUP BY e.id, e.tipo, e.estado, e.iniciada_en, e.terminada_en ORDER BY e.iniciada_en, e.id
    """, (INTERRUMPIDA, INTERRUMPIDA, list(tipos), desde, desde, limite)).fetchall()


def etapas_de_la_completa(conn, hasta: int) -> list[dict]:
    """Cada etapa de la completa como quedó la última vez que le tocó, sin pasar de esa corrida, y en cuál fue (`ejecucion_id`). La calibración
    semanal y los reintentos son una «actualizar_todo» con una parte de las etapas: por sí solas no dicen cómo quedó la completa."""
    return conn.execute("""
        SELECT ejecucion_id, etapa, estado, error, resumen FROM (
            SELECT DISTINCT ON (t.etapa) t.*, max(t.orden) OVER (PARTITION BY t.etapa) AS lugar
            FROM ejecucion_etapas t JOIN (SELECT id FROM ejecuciones WHERE tipo = 'actualizar_todo' AND id <= %s ORDER BY id DESC LIMIT 20) e
                 ON e.id = t.ejecucion_id
            ORDER BY t.etapa, t.ejecucion_id DESC) x
        ORDER BY lugar""", (hasta,)).fetchall()


def ultima_de_futbol(conn) -> dict | None:
    """La última corrida del fútbol que ya terminó, con sus etapas. Si fue una parte de la completa, con las de `etapas_de_la_completa`, y su estado es
    el del conjunto."""
    e = conn.execute("SELECT * FROM ejecuciones WHERE estado <> 'en_curso' AND tipo = ANY(%s) ORDER BY id DESC LIMIT 1",
                     (list(db.TIPOS_FUTBOL),)).fetchone()
    if e and e["tipo"] == "actualizar_todo":
        e["etapas"] = etapas_de_la_completa(conn, e["id"])
        if any(t["ejecucion_id"] != e["id"] for t in e["etapas"]):
            e["estado"] = _estado_final([t["estado"] for t in e["etapas"]])
    elif e:
        e["etapas"] = conn.execute("""SELECT ejecucion_id, etapa, estado, error, resumen FROM ejecucion_etapas
                                      WHERE ejecucion_id = %s ORDER BY orden""", (e["id"],)).fetchall()
    return e


def omitidos_ultimo(conn) -> list[dict]:
    """Los partidos que el último recálculo dejó sin predicción nueva. Uno que se omitió, o que se cayó antes de empezar, no dice nada de ellos."""
    r = conn.execute("""SELECT resumen -> 'omitidos' AS omitidos FROM ejecucion_etapas WHERE etapa = 'recalculo_modulos' AND estado IN ('ok','error')
                          AND jsonb_typeof(resumen -> 'omitidos') = 'array' ORDER BY ejecucion_id DESC LIMIT 1""").fetchone()
    return r["omitidos"] if r else []


def con_prediccion_vieja(conn, ahora: datetime) -> set[int]:
    """La única regla de «predicción vieja»: partidos por jugar en `ahora` con los que no pudo el último recálculo. Si tienen una predicción es la anterior: se
    muestra con su edad y no se arma ni se recomienda ninguna jugada con ella. La usa todo el que lee la última predicción de un partido por jugar."""
    ids = [o["partido_id"] for o in omitidos_ultimo(conn)]
    return programados(conn, ids, ahora) if ids else set()


def ultima_ejecucion(conn, tipo: str) -> dict | None:
    """La última corrida de un trabajo que no es del fútbol: cómo va, con qué resumen o error terminó y cuándo empezó."""
    return conn.execute("""SELECT e.estado, t.resumen, t.error, e.iniciada_en AS inicio
                           FROM ejecuciones e LEFT JOIN ejecucion_etapas t ON t.ejecucion_id = e.id
                           WHERE e.tipo = %s ORDER BY e.id DESC LIMIT 1""", (tipo,)).fetchone()


# ------------------------------------------------------------------ llamadas a proveedores

TOPE_COLA = 500             # llamadas que esperan en memoria
ESPERA_S = 15.0             # entre un intento fallido y el siguiente; mientras tanto las llamadas solo se forman
PLAZO_S = 3                 # lo más que se espera a la base en cada paso (conectar, escribir, vaciar la cola)
SUELTA_S = 2                # quien está apartando y deja de hablar pierde su turno; menos que `PLAZO_S`, para que lo alcance el que sigue
_REGISTRADORES: dict[str, RegistradorApi] = {}              # base -> su registrador, con la cola de llamadas sin anotar


@dataclass
class _Llamada:
    proveedor: str
    endpoint: str
    costo: int
    status: int | None
    restante: int | None
    ejecucion: int | None
    hora: datetime
    id: int | None = None   # se fija antes de escribir: repetir con el mismo id no agrega otra fila, ni tras un corte ni si ya se había apartado
    en_registro: bool = False                               # ya se dijo en el registro del servidor que no está en la base


class _IdAjeno(Exception):
    """El id apartado ya lo tiene otra llamada: esta no se guardó."""


class RegistradorApi:
    """Callback para ClienteHTTP: cada llamada queda en `llamadas_api`, en la corrida del hilo que la hace.

    Toda llamada pasa por la cola y la escribe en ese momento quien la hizo. La conexión (propia, en autocommit) es de un hilo a la vez; quien la
    encuentra ocupada deja su fila formada y sigue. Si se corta, se abre otra; si no se puede, la cola espera a la siguiente llamada o a `vaciar`,
    que los procesos llaman cada minuto. Nada de esto le falla a quien hizo la llamada: ya la pagó y necesita la respuesta."""

    def __init__(self, dsn: str):
        self._dsn = db.direccion(dsn, connect_timeout=PLAZO_S, tcp_user_timeout=PLAZO_S * 1000, keepalives_idle=PLAZO_S, keepalives_interval=PLAZO_S,
                                 keepalives_count=1)
        self._cola: deque[_Llamada] = deque()
        self._datos = threading.Lock()                       # para cambiar la cola; dura un instante
        self._turno = threading.Lock()                       # para usar la conexión y quitar la primera de la cola; solo lo espera `contesta`
        self._no_antes_de = 0.0
        self._sin_base = False
        self.rechazadas = 0
        self._conn = self._conectar()

    def __call__(self, proveedor: str, endpoint: str, costo: int, status: int | None, restante: int | None, apartada: _Llamada | None = None) -> None:
        """`apartada`: la fila donde `apartar` guardó lo previsto; se corrige con lo que costó de verdad."""
        hecha = _Llamada(proveedor, endpoint, costo, status, restante, EJECUCION_ACTUAL.get(), ahora())
        if apartada:
            hecha.id, hecha.hora = apartada.id, apartada.hora
        with self._datos:
            self._cola.append(hecha)
            if len(self._cola) > TOPE_COLA:
                self._resumir()
        self.vaciar()
        if self._sin_base:
            self._al_registro()

    def apartar(self, proveedor: str, endpoint: str, costo: int, revisar: Callable[[dict], int | None]) -> _Llamada:
        """Guarda lo que va a costar una llamada antes de hacerla. `revisar` recibe lo gastado, lanza si ya no cabe y puede decir que se aparte otra
        cantidad; mientras mira y se guarda no entra nadie más, de este proceso ni de otro. Si el proceso muere antes de anotar cómo terminó, queda contada
        con lo previsto. Usa otra conexión, porque la del registrador puede estar ocupada. A diferencia de lo demás, aquí un error de la base sí sale: todavía
        no se ha pagado nada.

        Si este proceso pierde la red a la mitad, la base no se entera: a los `SUELTA_S` sin oír de él termina su sesión y entra el que sigue."""
        with contextlib.closing(self._conectar()) as conn, conn.transaction():
            conn.execute("SELECT set_config('idle_in_transaction_session_timeout', %s, true)", (f"{SUELTA_S}s",))
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (db.CLAVE_GASTO,))
            otra = revisar(consumo_actual(conn, self, (proveedor,))[proveedor])
            costo = costo if otra is None else otra
            fila = _Llamada(proveedor, endpoint, costo, None, None, None, ahora())
            fila.id = conn.execute("INSERT INTO llamadas_api (proveedor, endpoint, costo, realizada_en) VALUES (%s, %s, %s, %s) RETURNING id",
                                   (proveedor, endpoint, costo, fila.hora)).fetchone()["id"]
        return fila

    def contesta(self) -> bool:
        """¿Sigue ahí la base? Se le pregunta por la conexión que ya está abierta: abrir otra puede ser justo lo que falla."""
        with self._turno, contextlib.suppress(psycopg.Error):
            return self._conn.execute("SELECT true AS si").fetchone()["si"]
        return False

    def vaciar(self) -> None:
        """Escribe lo que esté en la cola, hasta donde alcance el plazo. No espera a otro hilo ni lanza errores."""
        limite = time.monotonic() + PLAZO_S
        while self._cola and self._no_antes_de <= time.monotonic() < limite and self._turno.acquire(blocking=False):
            try:
                if self._cola:
                    self._escribir_primera(self._cola[0])
            finally:
                self._turno.release()                        # y se vuelve a mirar la cola: alguien pudo formarse mientras tanto

    def pendientes(self) -> list[_Llamada]:
        with self._datos:
            return [replace(f) for f in self._cola]

    def atrasadas(self) -> int:
        """Las que esperan porque falló la base; 0 si solo están por escribirse."""
        return len(self._cola) if self._sin_base else 0

    def _al_registro(self) -> None:
        """Las que tuvieron costo y siguen en la cola, una vez cada una: si el proceso muere antes de escribirlas, quedan en el registro del servidor."""
        with self._datos:
            faltan = [f for f in self._cola if f.costo and not f.en_registro]
            for f in faltan:
                f.en_registro = True
        for f in faltan:
            log.warning("Llamada sin anotar en la base: %s %s, costo %s, estado %s, restante %s", f.proveedor, f.endpoint, f.costo, f.status, f.restante)

    def _conectar(self) -> psycopg.Connection:
        return db.conectar(self._dsn, autocommit=True, sentencia_s=PLAZO_S)

    def _escribir_primera(self, fila: _Llamada) -> None:
        try:
            try:
                self._insertar(fila)
            except (psycopg.IntegrityError, psycopg.DataError, psycopg.errors.QueryCanceled):
                raise                                        # la conexión está bien
            except psycopg.Error:
                self._conn.close()
                self._conn = self._conectar()
                self._insertar(fila)
        except psycopg.errors.ForeignKeyViolation:
            fila.ejecucion = None                            # su corrida ya no existe: en la vuelta siguiente se anota sin ella
            return
        except _IdAjeno:
            fila.id = None                                   # en la vuelta siguiente se aparta otro
            return
        except psycopg.Error as e:
            if not isinstance(e, (psycopg.IntegrityError, psycopg.DataError)):
                self._no_antes_de, self._sin_base = time.monotonic() + ESPERA_S, True
                log.warning("No se pudo anotar en la base: %s. Llamadas en espera: %d", type(e).__name__, len(self._cola))
                self._al_registro()
                return
            self._rechazar(fila)
        except Exception:                                    # noqa: BLE001 — una fila que ni siquiera se puede enviar
            self._rechazar(fila)
        else:
            self._sin_base = False
        with self._datos:
            self._cola.popleft()

    def _insertar(self, fila: _Llamada) -> None:
        if fila.id is None:
            fila.id = self._conn.execute("SELECT nextval('llamadas_api_id_seq') AS id").fetchone()["id"]
        entro = self._conn.execute("""
            INSERT INTO llamadas_api AS l (id, proveedor, endpoint, costo, http_status, ejecucion_id, restante_reportado, realizada_en)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET costo = EXCLUDED.costo, http_status = EXCLUDED.http_status, ejecucion_id = EXCLUDED.ejecucion_id,
                                           restante_reportado = EXCLUDED.restante_reportado
            WHERE (l.proveedor, l.realizada_en) = (EXCLUDED.proveedor, EXCLUDED.realizada_en)""",
                                   (fila.id, fila.proveedor, fila.endpoint, fila.costo, fila.status, fila.ejecucion, fila.restante, fila.hora)).rowcount
        if not entro:
            raise _IdAjeno

    def _rechazar(self, fila: _Llamada) -> None:
        self.rechazadas += 1
        log.exception("La base no aceptó una llamada y queda fuera: %s", fila)

    def _resumir(self) -> None:
        """La cola se llenó: se junta en una fila por proveedor y día (UTC), que es como se cuenta el gasto. Se pierde el detalle, no el costo.
        La primera no se toca: puede estar escribiéndose."""
        primera, *resto = self._cola
        apartadas, resto = [f for f in resto if f.id], [f for f in resto if not f.id]          # su fila ya está en la base: junta con otras se contaría dos veces
        juntas: dict[tuple, _Llamada] = {}
        for f in resto:
            clave = f.proveedor, f.hora.date()
            if (j := juntas.get(clave)) is None:
                juntas[clave] = replace(f)
                continue
            juntas[clave] = replace(f, endpoint="(varias llamadas)", costo=j.costo + f.costo, status=None,
                                    restante=j.restante if f.restante is None else f.restante, en_registro=j.en_registro and f.en_registro,
                                    ejecucion=f.ejecucion if f.ejecucion == j.ejecucion else None)
        self._cola = deque([primera, *apartadas, *juntas.values()])
        log.warning("La cola de llamadas sin anotar se llenó: %d quedan resumidas en %d", len(resto), len(juntas))


def registrador_api(dsn: str | None = None) -> RegistradorApi:
    """El registrador de esa base: uno por proceso. Al crearlo se conecta, y ahí sí falla si no hay base, sin repetir la conexión (R28)."""
    from golmodel.db import url
    base = dsn or url()
    if base not in _REGISTRADORES:
        fallo = None
        try:
            _REGISTRADORES[base] = RegistradorApi(base)
        except psycopg.Error as e:
            fallo = type(e)
        if fallo:
            raise fallo(f"No se pudo abrir la base donde se anotan las llamadas ({fallo.__name__}): revisa DATABASE_URL")
        atexit.register(_REGISTRADORES[base].vaciar)
    return _REGISTRADORES[base]


CON_CUPO = ("api_football", "odds_api", "anthropic")        # los que tienen presupuesto (`registro.construir_presupuestos`)
SIN_SERVICIO = (401, 403, 429)                              # con estos, 5xx o nada, el que falla es el proveedor o el plan, no lo que se le pidió


def contesto(status: int | None) -> bool:
    """¿El proveedor está contestando? También si dijo que no existe lo que se le pidió."""
    return status is not None and status // 100 in (2, 4) and status not in SIN_SERVICIO


def consumo_actual(conn, registrador: RegistradorApi | None = None, proveedores: Iterable[str] = CON_CUPO) -> dict[str, dict]:
    """El gasto de esos proveedores. Con `registrador`, lo que tiene en la cola manda sobre su fila de la base; `en_cola`: cuánto suma eso.

    `reportado_hoy` y `reportado_mes`: lo que le queda a la llave, si el proveedor lo dijo en ese periodo. De lo que dijo en los últimos 5 minutos vale lo
    menor, porque dos respuestas simultáneas no llegan en orden, y se le quita lo apartado que sigue sin respuesta.

    Una petición que salió y no contestó (`http_status` 0) cuenta lo previsto (`mudas_hoy` y `mudas_mes`: cuánto suma eso) hasta que el proveedor, en una
    posterior, contesta (`contesto`) o dice cuánto queda. Si la cobró, viene descontada en lo que diga su contador. Por eso `hoy_utc` y `mes_utc` pueden
    ser menores que la suma de `v_consumo_api`.

    `hoy_local`: todo lo de hoy en la zona de la app, también lo que no contestó.

    La tabla no se purga: se lee solo lo de este mes de cada proveedor, y el último saldo que dijo, con el índice `ix_llamadas_api`."""
    cola = registrador.pendientes() if registrador else []      # antes que la base: una fila que se escribe entre las dos lecturas no se escapa
    return {r["proveedor"]: r for r in conn.execute("""
        WITH cola AS (SELECT * FROM unnest(%s::bigint[], %s::text[], %s::int[], %s::int[], %s::int[], %s::timestamptz[])
                                    AS c (id, proveedor, costo, http_status, restante, hora)),
        inicio AS (SELECT dia_local, dia, mes, greatest(dia, now() - interval '5 minutes') AS rato
                   FROM (SELECT date_trunc('day', now(), %s) AS dia_local, date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS dia,
                                date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS mes) d)
        SELECT p.proveedor, h.hoy_local, c.hoy_utc, c.mes_utc, c.mudas_hoy, c.mudas_mes, c.en_cola, u.restante AS restante_reportado,
               CASE WHEN u.hora >= dia THEN (least(u.restante, c.menor) - c.sin_respuesta)::int END AS reportado_hoy,
               CASE WHEN u.hora >= mes THEN (least(u.restante, c.menor) - c.sin_respuesta)::int END AS reportado_mes
        FROM unnest(%s::text[]) AS p (proveedor) CROSS JOIN inicio
        LEFT JOIN LATERAL (                                                                                     -- lo último que dijo, sea de cuando sea
            SELECT * FROM (
                (SELECT restante_reportado AS restante, realizada_en AS hora FROM llamadas_api l
                 WHERE l.proveedor = p.proveedor AND restante_reportado IS NOT NULL
                   AND NOT EXISTS (SELECT 1 FROM cola c WHERE (c.id, c.proveedor, c.hora) = (l.id, l.proveedor, l.realizada_en))
                 ORDER BY realizada_en DESC, restante_reportado DESC LIMIT 1)
                UNION ALL SELECT restante, hora FROM cola WHERE proveedor = p.proveedor AND restante IS NOT NULL) x
            ORDER BY hora DESC, restante DESC LIMIT 1) u ON true
        CROSS JOIN LATERAL (                                                                                    -- aparte: puede empezar antes que el mes UTC
            SELECT sum(costo) AS hoy_local FROM (
                SELECT costo FROM llamadas_api l WHERE l.proveedor = p.proveedor AND realizada_en >= dia_local
                   AND NOT EXISTS (SELECT 1 FROM cola c WHERE (c.id, c.proveedor, c.hora) = (l.id, l.proveedor, l.realizada_en))
                UNION ALL SELECT costo FROM cola WHERE proveedor = p.proveedor AND hora >= dia_local) x) h
        CROSS JOIN LATERAL (
            SELECT sum(costo) FILTER (WHERE hora >= dia AND NOT aclarada) AS hoy_utc, sum(costo) FILTER (WHERE NOT aclarada) AS mes_utc,
                   sum(costo) FILTER (WHERE hora >= dia AND http_status = 0 AND NOT aclarada) AS mudas_hoy,
                   sum(costo) FILTER (WHERE http_status = 0 AND NOT aclarada) AS mudas_mes,
                   sum(costo) FILTER (WHERE en_cola) AS en_cola, min(restante) FILTER (WHERE hora >= rato) AS menor,
                   coalesce(sum(costo) FILTER (WHERE http_status = 0 AND NOT aclarada OR http_status IS NULL AND hora >= rato), 0) AS sin_respuesta
            FROM (SELECT *, (http_status = 0 AND hora < greatest(u.hora, max(hora) FILTER (WHERE http_status / 100 IN (2, 4)
                                                                                           AND http_status <> ALL(%s)) OVER ())) IS TRUE AS aclarada FROM (
                SELECT costo, http_status, restante_reportado AS restante, realizada_en AS hora, false AS en_cola FROM llamadas_api l
                WHERE l.proveedor = p.proveedor AND realizada_en >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
                  AND NOT EXISTS (SELECT 1 FROM cola c WHERE (c.id, c.proveedor, c.hora) = (l.id, l.proveedor, l.realizada_en))
                UNION ALL SELECT costo, http_status, restante, hora, true FROM cola WHERE proveedor = p.proveedor AND hora >= mes) t) t) c
        """, ([f.id for f in cola], [f.proveedor for f in cola], [f.costo for f in cola], [f.status for f in cola], [f.restante for f in cola],
              [f.hora for f in cola], config()["zona_horaria"], list(proveedores), list(SIN_SERVICIO)))}


def a_float(x) -> float | None:
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else float(x)


def ahora() -> datetime:
    return datetime.now(timezone.utc)
