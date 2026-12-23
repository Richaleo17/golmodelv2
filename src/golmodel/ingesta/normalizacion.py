"""Resolución de nombres de equipo entre fuentes.

Regla de precisión: un alias equivocado mezcla los datos de dos equipos y
contamina el modelo sin que se note. Por eso:
1. en una competición femenil el nombre lleva primero su sufijo «Femenil»: nunca se busca al club varonil;
2. tabla explícita (config/alias_equipos.yaml) -> alias automático;
3. alias exacto ya registrado -> se usa: primero el de esa liga (`liga_id`) y después el de la fuente (`fuente`), si su equipo puede ser de ella;
4. clave normalizada idéntica a la de UN equipo de ESA liga -> alias automático;
5. cualquier otro caso, por parecido que sea -> alias_pendientes, y lo resuelve una persona. Nunca se adivina.
Todos los alias automáticos quedan marcados (equipo_alias.automatico) para auditarlos.
El alias de la fuente es uno para todas las ligas. Si ya es de un club de otro país, el de esta se guarda aparte, solo para ella.
Un equipo creado por una competición solo-mercado se funde con el de la liga solo por 2 o 4, y solo si todo lo que jugó es de la rama y del
país de ese club. La fusión no se puede deshacer.
"""
from __future__ import annotations

import contextlib
import difflib
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import psycopg
import yaml

from golmodel import db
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


# Todo lo que apunta a `equipos`: lo que se lleva una fusión y lo que no, porque son los parámetros de un modelo ya usado (R9). Una prueba compara
# las dos listas con las llaves de la base.
TABLAS_EQUIPO = (("partidos", "local_id"), ("partidos", "visitante_id"), ("alias_pendientes", "sugerencia_id"),
                 ("jugadores", "equipo_id"), ("jugador_produccion", "equipo_id"), ("contexto_lesiones", "equipo_id"),
                 ("alineaciones", "equipo_id"), ("calendario_equipos", "equipo_id"), ("equipos_espn", "equipo_id"),
                 ("plantilla_jugadores", "equipo_id"), ("equipo_alias", "equipo_id"), ("equipo_temporada", "equipo_id"))
NO_SE_MUEVEN = (("parametros_equipo", "equipo_id"),)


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


def corregir_alias(conn: psycopg.Connection, equipo_id: int, fuente: str, nombre: str, liga: dict) -> dict:
    """Una persona dice a qué equipo corresponde el nombre en esa liga (`id`, `codigo`, `pais`, `solo_mercado`), exista ya o no.
    Si la fuente ya llama así a un club de otra liga, el alias vale solo en esta. Si era un duplicado de una competición solo-mercado, se funde con
    el equipo (`es_el_mismo_club`): si no, sus partidos se quedan con él y la corrida siguiente los crea otra vez.

    Devuelve `equipo_id` (el que tenía antes, o None), `solo_en_liga` (código, o None) y `equipo_fundido` (id, o None).
    `RamaDistinta` si uno de los dos es femenil y el otro no. `db.Ocupado` si hay que fundir y una corrida está usando los equipos."""
    eq = conn.execute("SELECT nombre, pais FROM equipos WHERE id = %s", (equipo_id,)).fetchone()
    if eq is not None and es_nombre_femenil(eq["nombre"]) != es_nombre_femenil(nombre):
        raise RamaDistinta(f"«{nombre}» y «{eq['nombre']}» no son de la misma rama: el club varonil y el femenil son dos equipos.")
    previo = conn.execute("""SELECT e.id, e.nombre, e.pais, a.liga_id FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id
                             WHERE a.nombre_externo = %s AND (a.liga_id = %s OR a.fuente = %s) ORDER BY a.liga_id NULLS LAST LIMIT 1""",
                          (nombre, liga["id"], fuente)).fetchone()
    funde = previo is not None and eq is not None and previo["pais"] == "" and eq["pais"] != "" and es_el_mismo_club(conn, previo["id"], equipo_id)
    if funde and db.CLAVE_BLOQUEO in db.candados_tomados(conn):
        raise db.Ocupado("Hay una actualización en curso")
    de_otra = previo is not None and previo["liga_id"] is None and previo["pais"] != "" and not es_de_la_liga(conn, previo, liga)
    solo_en_liga = de_otra or previo is not None and previo["liga_id"] is not None
    if solo_en_liga:
        conn.execute("""INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo) VALUES (%s, %s, %s)
                        ON CONFLICT (liga_id, nombre_externo) DO UPDATE SET equipo_id = EXCLUDED.equipo_id, automatico = false""",
                     (equipo_id, liga["id"], nombre))
    else:
        conn.execute("""INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, %s, %s)
                        ON CONFLICT (fuente, nombre_externo) DO UPDATE SET equipo_id = EXCLUDED.equipo_id, automatico = false""",
                     (equipo_id, fuente, nombre))
    if funde:
        fusionar_equipo(conn, previo["id"], equipo_id)
    return {"equipo_id": None if previo is None or de_otra else previo["id"], "solo_en_liga": liga["codigo"] if solo_en_liga else None,
            "equipo_fundido": previo["id"] if funde else None}


def competiciones_de(conn: psycopg.Connection, equipo_id: int) -> list[dict]:
    """Ligas y competiciones (`codigo`, `pais`) en las que el equipo está dado de alta o tiene partidos."""
    return conn.execute("""SELECT codigo, pais FROM ligas WHERE id IN (
                               SELECT liga_id FROM equipo_temporada WHERE equipo_id = %(e)s
                               UNION SELECT liga_id FROM partidos WHERE local_id = %(e)s UNION SELECT liga_id FROM partidos WHERE visitante_id = %(e)s)
                        """, {"e": equipo_id}).fetchall()


def es_de_la_liga(conn: psycopg.Connection, equipo: dict, liga: dict) -> bool:
    """¿El equipo (`id`, `nombre`, `pais`) al que una fuente llama así puede ser el de esta liga? No si es de otro país o de la otra rama. El que
    creó una competición solo-mercado (pais vacío) vale en ellas, no en una liga: ahí se vuelve a buscar."""
    if equipo["pais"] == "" or puede_jugar(equipo, liga):
        return equipo["pais"] != "" or liga["solo_mercado"]
    return not liga["solo_mercado"] and any(c["codigo"] == liga["codigo"] for c in competiciones_de(conn, equipo["id"]))


def es_el_mismo_club(conn: psycopg.Connection, duplicado: int, equipo: int) -> bool:
    """¿Se puede fundir el equipo de una competición solo-mercado con el de liga que se llama igual? No si jugó algo de la otra rama, de otro país o
    de lo que no se sabe quién lo juega."""
    eq = conn.execute("SELECT nombre, pais FROM equipos WHERE id = %s", (equipo,)).fetchone()
    return all(puede_jugar(eq, c) for c in competiciones_de(conn, duplicado))


def _mover(conn: psycopg.Connection, tabla: str, col: str, viejo: int, nuevo: int) -> int:
    """Pasa a `nuevo` las filas de `viejo`. Las que `nuevo` ya tiene (llave repetida) se quedan. Devuelve cuántas pasaron."""
    cambio = f"UPDATE {tabla} SET {col} = %s WHERE {col} = %s"
    with contextlib.suppress(psycopg.IntegrityError), conn.transaction():
        return conn.execute(cambio, (nuevo, viejo)).rowcount
    pasaron = 0
    for f in conn.execute(f"SELECT ctid FROM {tabla} WHERE {col} = %s FOR UPDATE", (viejo,)).fetchall():
        with contextlib.suppress(psycopg.IntegrityError), conn.transaction():
            pasaron += conn.execute(f"{cambio} AND ctid = %s::tid", (nuevo, viejo, f["ctid"])).rowcount
    return pasaron


def fusionar_equipo(conn: psycopg.Connection, viejo: int, nuevo: int) -> dict:
    """Funde el equipo duplicado `viejo` en `nuevo`: todo lo que lo apuntaba pasa a `nuevo` y `viejo` se borra si queda libre.
    Nunca se pierde una fila: las que `nuevo` ya tiene se quedan en `viejo`, que entonces no se borra, y salen en `quedan`. Tampoco se borra si ya
    tiene parámetros en alguna versión del modelo. Mientras tanto nadie más le agrega filas a `viejo`: esperan a que esto se confirme.
    Vacío si no hay nada que fundir (es el mismo, u otro ya lo fundió)."""
    if viejo == nuevo or conn.execute("SELECT 1 FROM equipos WHERE id = %s FOR UPDATE", (viejo,)).fetchone() is None:
        return {}
    conn.execute("""DELETE FROM equipo_temporada v USING equipo_temporada n WHERE v.equipo_id = %s AND n.equipo_id = %s
                    AND (n.liga_id, n.temporada) = (v.liga_id, v.temporada)""", (viejo, nuevo))       # el alta de los dos dice lo mismo
    out: dict = {f"{t}.{c}": _mover(conn, t, c, viejo, nuevo) for t, c in TABLAS_EQUIPO}
    out["quedan"] = {f"{t}.{c}": n for t, c in TABLAS_EQUIPO
                     if (n := conn.execute(f"SELECT count(*) AS n FROM {t} WHERE {c} = %s", (viejo,)).fetchone()["n"])}
    out["borrado"] = False
    if not out["quedan"]:
        with contextlib.suppress(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute("DELETE FROM equipos WHERE id = %s", (viejo,))
            out["borrado"] = True
    return out


class ResolverEquipos:
    """Un resolvedor por corrida: carga los alias una vez y cuenta cada nombre sin resolver una sola vez."""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn
        self._alias: dict[tuple[str, str], int] = {}                         # (fuente, nombre): el de todas las ligas
        self._de_liga: dict[tuple[int, str], int] = {}                       # (liga, nombre): el que solo vale en ella
        self._por_liga: dict[int, dict[int, set[str]]] = {}
        self.pendientes: list[tuple[str, str, int]] = []
        for r in conn.execute("SELECT fuente, liga_id, nombre_externo, equipo_id FROM equipo_alias"):
            if r["liga_id"] is None:
                self._alias[(r["fuente"], r["nombre_externo"])] = r["equipo_id"]
            else:
                self._de_liga[(r["liga_id"], r["nombre_externo"])] = r["equipo_id"]
        # Pendientes que ya no lo son: se unieron después, o el nombre es idéntico al de un equipo de la liga. Un alias que no vale en ella no cuenta.
        conn.execute("""UPDATE alias_pendientes p SET resuelto = true WHERE NOT resuelto AND (
                          EXISTS (SELECT 1 FROM equipo_alias a WHERE a.liga_id = p.liga_id AND a.nombre_externo = p.nombre_externo)
                          OR EXISTS (SELECT 1 FROM equipos e WHERE e.nombre = p.nombre_externo
                                     AND e.id IN (SELECT equipo_id FROM equipo_temporada WHERE liga_id = p.liga_id)))""")
        for p in conn.execute("""SELECT p.id AS pendiente, p.liga_id, l.codigo, l.pais AS liga_pais, l.solo_mercado, e.id, e.nombre, e.pais
                                 FROM alias_pendientes p JOIN ligas l ON l.id = p.liga_id JOIN equipo_alias a
                                      ON a.fuente = p.fuente AND a.nombre_externo = p.nombre_externo
                                 JOIN equipos e ON e.id = a.equipo_id WHERE NOT p.resuelto""").fetchall():
            if es_de_la_liga(conn, p, {"codigo": p["codigo"], "pais": p["liga_pais"], "solo_mercado": p["solo_mercado"]}):
                cerrar_pendiente(conn, p["pendiente"])

    def _liga(self, liga_id: int) -> dict:
        if not hasattr(self, "_ligas"):
            self._ligas = {r["id"]: r for r in self.conn.execute("SELECT id, codigo, pais, solo_mercado FROM ligas")}
        return self._ligas.get(liga_id, {"id": liga_id, "codigo": "", "pais": "", "solo_mercado": False})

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

    def _asignar(self, fuente: str, nombre: str, liga_id: int, eid: int, previo: dict | None, de_otra: bool) -> int:
        """Alias nuevo, o corrección de uno que apuntaba a otro equipo. Si el de la fuente es de un club de otra liga (`de_otra`), no se toca: se
        guarda uno que vale solo en esta. Si el anterior era un DUPLICADO creado por una competición solo-mercado (pais vacío: Champions, Copa,
        Segunda…), se funde con el equipo de la liga: sin esto las cuotas de la liga nunca encontraban su partido (Real Madrid–Celta,
        Barcelona–Villarreal… se quedaban sin una sola cuota). Si no consta que sea el mismo club (`es_el_mismo_club`), el nombre pasa a la liga
        y el otro equipo se queda como está."""
        aqui = self._de_liga.get((liga_id, nombre))
        if eid == (aqui if aqui is not None else previo and previo["id"]):
            return eid
        if aqui is not None or de_otra:
            if aqui is None:
                self.conn.execute("""INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo, automatico) VALUES (%s, %s, %s, true)
                                     ON CONFLICT (liga_id, nombre_externo) DO NOTHING""", (eid, liga_id, nombre))
            else:
                self.conn.execute("UPDATE equipo_alias SET equipo_id = %s, automatico = true WHERE liga_id = %s AND nombre_externo = %s",
                                  (eid, liga_id, nombre))
            self._de_liga[(liga_id, nombre)] = eid
        elif previo is None:
            self.conn.execute("""
                INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico)
                VALUES (%s, %s, %s, true) ON CONFLICT (fuente, nombre_externo) DO NOTHING
            """, (eid, fuente, nombre))
            self._alias[(fuente, nombre)] = eid
        else:
            self.conn.execute("UPDATE equipo_alias SET equipo_id = %s, automatico = true WHERE fuente = %s AND nombre_externo = %s",
                              (eid, fuente, nombre))
            self._alias[(fuente, nombre)] = eid
            if previo["pais"] == "" and es_el_mismo_club(self.conn, previo["id"], eid):
                fusionar_equipo(self.conn, previo["id"], eid)
                for d in (self._alias, self._de_liga):                       # sus otros nombres también pasan al de la liga
                    d.update({k: eid for k, v in d.items() if v == previo["id"]})
                self._por_liga.clear()
        # Si estaba pendiente de revisión manual en esta liga y ahora se resolvió con seguridad, sale de la lista
        self.conn.execute("UPDATE alias_pendientes SET resuelto = true WHERE fuente = %s AND nombre_externo = %s AND liga_id = %s",
                          (fuente, nombre, liga_id))
        return eid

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
        nombre, liga = nombre.strip(), self._liga(liga_id)
        if es_femenil(liga["codigo"]):                                       # antes de buscar: algunas fuentes le dan el nombre del varonil
            nombre = nombre_femenil(nombre)
        previo = vale = None
        if (compartido := self._alias.get((fuente, nombre))) is not None:    # None si otro proceso ya fundió ese equipo
            previo = self.conn.execute("SELECT id, nombre, pais FROM equipos WHERE id = %s", (compartido,)).fetchone()
            vale = previo is not None and es_de_la_liga(self.conn, previo, liga)
        de_otra = previo is not None and previo["pais"] != "" and not vale
        k = clave(nombre)
        canon = semillas().get(liga["codigo"], {}).get(k)                    # tabla explícita de equivalencias (manda sobre alias previos)
        if canon is not None:
            por_semilla = [eid for eid, claves in self._equipos_liga(liga_id).items() if canon in claves]
            if len(por_semilla) == 1:
                return self._asignar(fuente, nombre, liga_id, por_semilla[0], previo, de_otra)
        if (aqui := self._de_liga.get((liga_id, nombre))) is not None:
            return aqui
        if vale:
            return previo["id"]
        # El alias de la fuente es de un club de otra liga, o de un duplicado de competición solo-mercado: se ignora y se busca entre los de ESTA liga
        equipos = {eid: claves for eid, claves in self._equipos_liga(liga_id).items() if not (de_otra and eid == previo["id"])}
        exactos = [eid for eid, claves in equipos.items() if k in claves]
        if len(exactos) == 1:
            return self._asignar(fuente, nombre, liga_id, exactos[0], previo, de_otra)
        if de_otra and not exactos and previo["id"] in self._equipos_liga(liga_id):
            return previo["id"]                                              # ya hay partidos de esta competición guardados con él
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
