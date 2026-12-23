"""Resolución de nombres de equipo entre fuentes.

Regla de precisión: un alias equivocado mezcla los datos de dos equipos y
contamina el modelo sin que se note. Por eso:
1. en una competición femenil el nombre lleva primero su sufijo «Femenil»: nunca se busca al club varonil;
2. tabla explícita (config/alias_equipos.yaml) -> alias automático;
3. alias exacto ya registrado -> se usa;
4. clave normalizada idéntica a la de UN equipo de ESA liga -> alias automático;
5. cualquier otro caso, por parecido que sea -> alias_pendientes, y lo resuelve una persona. Nunca se adivina.
Todos los alias automáticos quedan marcados (equipo_alias.automatico) para auditarlos.
Un equipo creado por una competición solo-mercado se funde con el de la liga solo por 2 o 4, y solo si todo lo que jugó es de la rama y del
país de ese club. La fusión no se puede deshacer.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import psycopg
import yaml

from golmodel.ingesta.competiciones import es_femenil, puede_jugar
from golmodel.ingesta.tipos import es_nombre_femenil, nombre_femenil

PALABRAS_VACIAS = {"fc", "cf", "sc", "ac", "afc", "acf", "ss", "bc", "club", "cd", "ca", "ec", "se", "ssc", "as",
                   "the", "de", "del", "da", "do", "futebol", "clube", "calcio", "us", "sv", "cfc", "fbc", "sad",
                   "deportivo"}
# Abreviaturas que usan algunas fuentes. 'united' y 'city' NO se quitan nunca: distinguen equipos.
ABREVIATURAS = {"man": "manchester", "utd": "united", "nottm": "nottingham"}


def clave(nombre: str) -> str:
    s = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    tokens = [ABREVIATURAS.get(t, t) for t in re.split(r"[^a-z0-9]+", s) if t]
    # Fuera palabras vacías y años de fundación ("Parma Calcio 1913" -> "parma")
    tokens = [t for t in tokens if t not in PALABRAS_VACIAS and not (t.isdigit() and len(t) == 4)]
    return " ".join(tokens) or s.strip()


@lru_cache(maxsize=1)
def semillas() -> dict[str, dict[str, str]]:
    """{liga: {clave(variante): clave(nombre en mi base)}} desde config/alias_equipos.yaml (tabla explícita)."""
    ruta = Path(__file__).resolve().parents[3] / "config" / "alias_equipos.yaml"
    if not ruta.exists():
        ruta = Path("config/alias_equipos.yaml")
    if not ruta.exists():
        return {}
    crudo = yaml.safe_load(ruta.read_text(encoding="utf-8")) or {}
    return {liga: {clave(v): clave(canon) for canon, vs in eqs.items() for v in [canon, *vs]}
            for liga, eqs in crudo.items()}


# Tablas que apuntan a `equipos` (db/schema.sql). `equipo_alias` se mueve aparte y `equipo_temporada` tiene llave compuesta.
# `parametros_equipo` no va aquí: son los parámetros de un modelo ya usado y no se cambian (R9).
TABLAS_EQUIPO = (("partidos", "local_id"), ("partidos", "visitante_id"), ("alias_pendientes", "sugerencia_id"),
                 ("jugadores", "equipo_id"), ("jugador_produccion", "equipo_id"), ("contexto_lesiones", "equipo_id"),
                 ("alineaciones", "equipo_id"), ("calendario_equipos", "equipo_id"))


def crear_equipo(conn: psycopg.Connection, nombre: str, pais: str) -> int | None:
    """Equipo nuevo. None si en ese país ya hay uno con ese nombre: no se toca."""
    r = conn.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, %s) ON CONFLICT (nombre, pais) DO NOTHING RETURNING id", (nombre, pais)).fetchone()
    return None if r is None else r["id"]


def cerrar_pendiente(conn: psycopg.Connection, pendiente_id: int) -> None:
    conn.execute("UPDATE alias_pendientes SET resuelto = true WHERE id = %s", (pendiente_id,))


def registrar_temporada(conn: psycopg.Connection, equipo_id: int, liga_id: int, temporada: str) -> None:
    conn.execute("""INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, %s)
                    ON CONFLICT DO NOTHING""", (equipo_id, liga_id, temporada))


class RamaDistinta(ValueError):
    """Se quiso unir un nombre femenil con un club varonil, o al revés."""


def crear_alias(conn: psycopg.Connection, equipo_id: int, fuente: str, nombre: str) -> None:
    """Alias puesto por una persona. Falla si esa fuente ya tiene ese nombre."""
    conn.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico) VALUES (%s, %s, %s, false)", (equipo_id, fuente, nombre))


def corregir_alias(conn: psycopg.Connection, equipo_id: int, fuente: str, nombre: str) -> dict:
    """Una persona dice a qué equipo corresponde el nombre, exista ya o no. Devuelve {"equipo_id": el que tenía antes, o None}.
    `RamaDistinta` si uno de los dos es femenil y el otro no."""
    eq = conn.execute("SELECT nombre FROM equipos WHERE id = %s", (equipo_id,)).fetchone()
    if eq is not None and es_nombre_femenil(eq["nombre"]) != es_nombre_femenil(nombre):
        raise RamaDistinta(f"«{nombre}» y «{eq['nombre']}» no son de la misma rama: el club varonil y el femenil son dos equipos.")
    return conn.execute("""INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, %s, %s)
                           ON CONFLICT (fuente, nombre_externo) DO UPDATE SET equipo_id = EXCLUDED.equipo_id, automatico = false
                           RETURNING (SELECT e.equipo_id FROM equipo_alias e WHERE e.fuente = %s AND e.nombre_externo = %s) AS equipo_id""",
                        (equipo_id, fuente, nombre, fuente, nombre)).fetchone()


def competiciones_de(conn: psycopg.Connection, equipo_id: int) -> list[dict]:
    """Ligas y competiciones (`codigo`, `pais`) en las que el equipo está dado de alta o tiene partidos."""
    return conn.execute("""SELECT codigo, pais FROM ligas WHERE id IN (
                               SELECT liga_id FROM equipo_temporada WHERE equipo_id = %(e)s
                               UNION SELECT liga_id FROM partidos WHERE local_id = %(e)s UNION SELECT liga_id FROM partidos WHERE visitante_id = %(e)s)
                        """, {"e": equipo_id}).fetchall()


def es_el_mismo_club(conn: psycopg.Connection, duplicado: int, equipo: int) -> bool:
    """¿Se puede fundir el equipo de una competición solo-mercado con el de liga que se llama igual? No si jugó algo de la otra rama, de otro país o
    de lo que no se sabe quién lo juega."""
    eq = conn.execute("SELECT nombre, pais FROM equipos WHERE id = %s", (equipo,)).fetchone()
    return all(puede_jugar(eq, c) for c in competiciones_de(conn, duplicado))


def fusionar_equipo(conn: psycopg.Connection, viejo: int, nuevo: int) -> dict:
    """Funde el equipo duplicado `viejo` en `nuevo`: todo lo que lo apuntaba pasa a `nuevo` y `viejo` se borra si queda libre.
    Cada tabla va en su propio punto de guardado: si una no se puede mover (llave repetida) se deja y se informa; en ese caso `viejo` no
    se borra (nunca se pierde una fila). Tampoco se borra si ya tiene parámetros en alguna versión del modelo."""
    if viejo == nuevo:
        return {}
    out: dict = {}
    for tabla, col in TABLAS_EQUIPO:
        try:
            with conn.transaction():
                out[f"{tabla}.{col}"] = conn.execute(f"UPDATE {tabla} SET {col} = %s WHERE {col} = %s", (nuevo, viejo)).rowcount
        except Exception:                                                       # noqa: BLE001
            out[f"{tabla}.{col}"] = "omitida"
    with conn.transaction():
        conn.execute("""INSERT INTO equipo_temporada (equipo_id, liga_id, temporada)
                        SELECT %s, liga_id, temporada FROM equipo_temporada WHERE equipo_id = %s ON CONFLICT DO NOTHING""", (nuevo, viejo))
        conn.execute("DELETE FROM equipo_temporada WHERE equipo_id = %s", (viejo,))
        out["alias"] = conn.execute("UPDATE equipo_alias SET equipo_id = %s WHERE equipo_id = %s", (nuevo, viejo)).rowcount
    try:
        with conn.transaction():
            conn.execute("DELETE FROM equipos WHERE id = %s", (viejo,))
        out["borrado"] = True
    except Exception:                                                           # noqa: BLE001
        out["borrado"] = False
    return out


class ResolverEquipos:
    """Un resolvedor por corrida: carga los alias una vez y cuenta cada nombre sin resolver una sola vez."""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn
        self._alias: dict[tuple[str, str], int] = {}
        self._por_liga: dict[int, dict[int, set[str]]] = {}
        self.pendientes: list[tuple[str, str, int]] = []
        for r in conn.execute("SELECT fuente, nombre_externo, equipo_id FROM equipo_alias"):
            self._alias[(r["fuente"], r["nombre_externo"])] = r["equipo_id"]
        # Pendientes que ya no lo son (se unieron después, o el nombre es idéntico al de un equipo de la liga). Para una liga, tener alias hacia el
        # equipo de una competición solo-mercado (pais vacío) no es estar resuelto.
        conn.execute("""UPDATE alias_pendientes p SET resuelto = true WHERE NOT resuelto AND (
                          EXISTS (SELECT 1 FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id JOIN ligas l ON l.id = p.liga_id
                                  WHERE a.fuente = p.fuente AND a.nombre_externo = p.nombre_externo AND (e.pais <> '' OR l.solo_mercado))
                          OR EXISTS (SELECT 1 FROM equipos e WHERE e.nombre = p.nombre_externo
                                     AND e.id IN (SELECT equipo_id FROM equipo_temporada WHERE liga_id = p.liga_id)))""")

    def _codigo_liga(self, liga_id: int) -> str:
        if not hasattr(self, "_codigos"):
            self._codigos = {r["id"]: r["codigo"] for r in self.conn.execute("SELECT id, codigo FROM ligas")}
        return self._codigos.get(liga_id, "")

    def _equipos_liga(self, liga_id: int) -> dict[int, set[str]]:
        if liga_id not in self._por_liga:
            filas = self.conn.execute("""
                SELECT e.id, e.nombre, a.nombre_externo
                FROM equipos e
                LEFT JOIN equipo_alias a ON a.equipo_id = e.id
                WHERE e.id IN (SELECT equipo_id FROM equipo_temporada WHERE liga_id = %(l)s
                               UNION SELECT local_id FROM partidos WHERE liga_id = %(l)s
                               UNION SELECT visitante_id FROM partidos WHERE liga_id = %(l)s)
            """, {"l": liga_id}).fetchall()
            d: dict[int, set[str]] = {}
            for f in filas:
                d.setdefault(f["id"], set()).add(clave(f["nombre"]))
                if f["nombre_externo"]:
                    d[f["id"]].add(clave(f["nombre_externo"]))
            self._por_liga[liga_id] = d
        return self._por_liga[liga_id]

    def _mercado_ids(self) -> set[int]:
        if not hasattr(self, "_mk"):
            self._mk = {r["id"] for r in self.conn.execute("SELECT id FROM ligas WHERE solo_mercado")}
        return self._mk

    def _de_la_competicion(self, nombre: str, liga_id: int, previo: int) -> int:
        """Equipo de una competición solo-mercado que ya tiene alias. El alias es uno para todas: si es de un club que no puede jugarla y en ella hay
        otro equipo con ese nombre, es ese. No cambia el alias."""
        fila = self.conn.execute("SELECT nombre, pais FROM equipos WHERE id = %s", (previo,)).fetchone()
        if fila["pais"] == "" or puede_jugar(fila, {"codigo": self._codigo_liga(liga_id), "pais": ""}):
            return previo
        otros = [eid for eid, claves in self._equipos_liga(liga_id).items() if eid != previo and clave(nombre) in claves]
        return otros[0] if len(otros) == 1 else previo

    def _asignar(self, fuente: str, nombre: str, eid: int, previo: int | None) -> int:
        """Alias nuevo, o corrección de uno que apuntaba a otro equipo. Si el anterior era un DUPLICADO creado por una competición
        solo-mercado (pais vacío: Champions, Copa, Segunda…), se funde con el equipo de la liga: sin esto las cuotas de la liga
        nunca encontraban su partido (Real Madrid–Celta, Barcelona–Villarreal… se quedaban sin una sola cuota). Si no consta que sea el mismo
        club (`es_el_mismo_club`), el nombre pasa a la liga y el otro equipo se queda como está."""
        if previo is None:
            self._registrar_alias(fuente, nombre, eid)
        elif previo != eid:
            self.conn.execute("UPDATE equipo_alias SET equipo_id = %s, automatico = true WHERE fuente = %s AND nombre_externo = %s",
                              (eid, fuente, nombre))
            self._alias[(fuente, nombre)] = eid
            fila = self.conn.execute("SELECT pais FROM equipos WHERE id = %s", (previo,)).fetchone()
            if fila is not None and fila["pais"] == "" and es_el_mismo_club(self.conn, previo, eid):
                fusionar_equipo(self.conn, previo, eid)
                self._alias = {k: eid if v == previo else v for k, v in self._alias.items()}          # sus otros nombres también pasan al de la liga
                self._por_liga.clear()
        return eid

    def _registrar_alias(self, fuente: str, nombre: str, equipo_id: int) -> None:
        self.conn.execute("""
            INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico)
            VALUES (%s, %s, %s, true) ON CONFLICT (fuente, nombre_externo) DO NOTHING
        """, (equipo_id, fuente, nombre))
        self._alias[(fuente, nombre)] = equipo_id
        # Si estaba pendiente de revisión manual y ahora se resolvió con seguridad, sale de la lista
        self.conn.execute("UPDATE alias_pendientes SET resuelto = true WHERE fuente = %s AND nombre_externo = %s",
                          (fuente, nombre))

    def _pendiente(self, fuente: str, nombre: str, liga_id: int, sug: int | None, sim: float | None) -> None:
        """Lo deja en la lista de una persona (de vuelta, si ya se había dado por resuelto). `veces` sube una por corrida, no por partido."""
        nuevo = (fuente, nombre, liga_id) not in self.pendientes
        self.conn.execute("""
            INSERT INTO alias_pendientes (fuente, nombre_externo, liga_id, sugerencia_id, similitud)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (fuente, nombre_externo, liga_id)
            DO UPDATE SET veces = alias_pendientes.veces + %s, visto_en = now(), resuelto = false,
                          sugerencia_id = EXCLUDED.sugerencia_id, similitud = EXCLUDED.similitud
        """, (fuente, nombre, liga_id, sug, sim, int(nuevo)))
        if nuevo:
            self.pendientes.append((fuente, nombre, liga_id))

    def resolver(self, fuente: str, nombre: str, liga_id: int) -> int | None:
        nombre = nombre.strip()
        if es_femenil(self._codigo_liga(liga_id)):                           # antes de buscar: algunas fuentes le dan el nombre del varonil
            nombre = nombre_femenil(nombre)
        previo = self._alias.get((fuente, nombre))
        if previo is not None and liga_id in self._mercado_ids():
            return self._de_la_competicion(nombre, liga_id, previo)
        equipos = self._equipos_liga(liga_id)
        k = clave(nombre)
        canon = semillas().get(self._codigo_liga(liga_id), {}).get(k)       # tabla explícita de equivalencias (manda sobre alias previos)
        if canon is not None:
            por_semilla = [eid for eid, claves in equipos.items() if canon in claves]
            if len(por_semilla) == 1:
                return self._asignar(fuente, nombre, por_semilla[0], previo)
        if previo is not None:
            fila = self.conn.execute("SELECT pais FROM equipos WHERE id = %s", (previo,)).fetchone()
            if fila is None or fila["pais"] != "":
                return previo                                                # alias a un equipo de liga: se respeta
            # alias hacia un duplicado de competición solo-mercado: se ignora y se vuelve a resolver contra los equipos de ESTA liga
        exactos = [eid for eid, claves in equipos.items() if k in claves]
        if len(exactos) == 1:
            return self._asignar(fuente, nombre, exactos[0], previo)
        # Ni compartir palabras («Botafogo-SP» y Botafogo) ni parecerse («Athletic» y Atlético) dicen que sea el mismo club: solo sirven de sugerencia.
        # Si las palabras apuntan a un equipo y el parecido a otro, no se sugiere ninguno.
        puntajes = [(max(difflib.SequenceMatcher(None, k, c).ratio() for c in claves), eid) for eid, claves in equipos.items()]
        contenidos = {eid for eid, claves in equipos.items() if any(c and set(c.split()) <= set(k.split()) for c in claves)}
        similitud, sugerido = max(puntajes, default=(0.0, None))
        if sugerido is None or contenidos and sugerido not in contenidos:
            self._pendiente(fuente, nombre, liga_id, None, None)
        else:
            self._pendiente(fuente, nombre, liga_id, sugerido, round(similitud, 3))
        return None
