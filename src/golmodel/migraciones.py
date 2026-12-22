"""Migraciones de esquema para bases ya creadas.

schema.sql solo se ejecuta cuando nace la base. Los cambios posteriores van en db/migraciones/NNN_nombre.sql (idempotentes, sin BEGIN ni
COMMIT propios) y se aplican en orden, una sola vez cada uno, antes de arrancar los demás procesos (scripts/iniciar_nube.py). Si una
falla, nada arranca. De cada archivo se guarda su huella: si cambia después de aplicarse, se avisa y no se vuelve a aplicar.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
from collections.abc import Iterator
from pathlib import Path

import psycopg
from psycopg.rows import tuple_row

DIRECTORIO = Path(__file__).resolve().parents[2] / "db" / "migraciones"
CANDADO = 727_101           # advisory lock: un solo proceso migra a la vez
LOCK_TIMEOUT = "10s"        # por espera. Mientras un ALTER espera su tabla, los que quieren leerla esperan detrás de él
log = logging.getLogger(__name__)


class Fallo(Exception):
    """La base no quedó al día: nada debe arrancar con ella. El mensaje no lleva la URL de la base.

    `pasajero`: algo estaba ocupado o se cortó la conexión; intentarlo de nuevo puede bastar."""

    def __init__(self, mensaje: str, *, pasajero: bool = False):
        super().__init__(mensaje)
        self.pasajero = pasajero


class Resultado(list[str]):
    """Las migraciones que aplicó esta corrida. `editadas`: las que ya estaban aplicadas y cuyo archivo cambió después."""

    editadas: list[str]


@contextlib.contextmanager
def _explicar(que: str) -> Iterator[None]:
    """Un error de la base sale como `Fallo`: qué se estaba haciendo y por qué no se pudo."""
    try:
        yield
    except psycopg.Error as e:
        pasajero = isinstance(e, psycopg.OperationalError)
        if isinstance(e, psycopg.errors.LockNotAvailable):
            motivo = f"otra sesión ocupó más de {LOCK_TIMEOUT} lo que hace falta"
        else:                                             # solo el mensaje principal: el detalle del servidor puede traer una fila entera
            motivo = e.diag.message_primary or ("se perdió la conexión con la base" if pasajero else type(e).__name__)
        raise Fallo(f"{que}: {motivo}", pasajero=pasajero) from None


@contextlib.contextmanager
def paso(conn: psycopg.Connection, que: str) -> Iterator[None]:
    """Una transacción, todo o nada, con tope de espera. El tope se va con ella: no queda puesto en la conexión."""
    with _explicar(que), conn.transaction():
        conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        yield


@contextlib.contextmanager
def turno(conn: psycopg.Connection) -> Iterator[None]:
    """El candado para crear o cambiar el esquema. Es de la sesión, no de la transacción, para que no lo suelte el COMMIT propio de la 004
    y la 005. Al entrar confirma lo que `conn` tuviera pendiente."""
    conn.commit()
    with paso(conn, "esperar el turno para migrar"):
        conn.execute("SELECT pg_advisory_lock(%s)", (CANDADO,))
    try:
        yield
    finally:
        if not conn.closed:                               # si se cortó la conexión, el servidor ya lo soltó
            with _explicar("soltar el turno para migrar"):
                conn.rollback()
                conn.execute("SELECT pg_advisory_unlock(%s)", (CANDADO,))
                conn.commit()


def _registro(conn: psycopg.Connection) -> dict[str, str | None]:
    """{nombre: huella} de las aplicadas. Vacío si la tabla todavía no existe; la huella es None si aún no se ha guardado."""
    cur = conn.cursor(row_factory=tuple_row)
    if cur.execute("SELECT to_regclass('golmodel.migraciones') IS NULL").fetchone()[0]:
        return {}
    return dict(cur.execute("SELECT nombre, to_jsonb(m) ->> 'huella' FROM golmodel.migraciones m"))        # así sirve también antes de la 023


def _anotar_huellas(conn: psycopg.Connection, huellas: dict[str, str]) -> None:
    """Solo donde falta: la guardada es la de lo que se aplicó y no se cambia. Antes de la 023 no hay dónde ponerla."""
    if conn.execute("""SELECT 1 FROM pg_attribute WHERE attrelid = 'golmodel.migraciones'::regclass AND attname = 'huella'
                       AND NOT attisdropped""").fetchone():
        for nombre, huella in huellas.items():
            conn.execute("UPDATE golmodel.migraciones SET huella = %s WHERE nombre = %s AND huella IS NULL", (huella, nombre))


def aplicar(conn: psycopg.Connection, directorio: Path | None = None) -> Resultado:
    """Aplica en orden las migraciones pendientes y devuelve sus nombres. Con la base al día solo lee.

    Si algo no se puede, lanza `Fallo`: de esa migración no queda nada, las anteriores sí, y la próxima vez sigue desde ahí."""
    archivos = {f.name: f.read_text(encoding="utf-8") for f in sorted((directorio or DIRECTORIO).glob("*.sql"))}
    if not archivos:
        raise Fallo("no se encontraron los archivos de db/migraciones")
    huellas = {nombre: hashlib.sha256(sql.encode()).hexdigest() for nombre, sql in archivos.items()}
    hechas = Resultado()
    conn.commit()
    with _explicar("leer el registro de migraciones"), conn.transaction():
        registro = _registro(conn)
    if any(registro.get(nombre) is None for nombre in archivos):
        with turno(conn):
            with paso(conn, "crear el registro de migraciones"):
                conn.execute("""CREATE TABLE IF NOT EXISTS golmodel.migraciones
                                (nombre text PRIMARY KEY, aplicada_en timestamptz NOT NULL DEFAULT now())""")
                registro = _registro(conn)                # otra vez, ya con el turno: pudo aplicarlas otro proceso
            for nombre, sql in archivos.items():
                if nombre in registro:
                    continue
                with paso(conn, f"la migración {nombre}"):
                    conn.execute(sql)
                    conn.execute("INSERT INTO golmodel.migraciones (nombre) VALUES (%s)", (nombre,))
                    _anotar_huellas(conn, {nombre: huellas[nombre]})
                hechas.append(nombre)
                log.info("Migración aplicada: %s", nombre)
            with paso(conn, "guardar la huella de las migraciones"):
                _anotar_huellas(conn, huellas)            # las que se aplicaron antes de que existiera la columna
    hechas.editadas = [nombre for nombre, huella in huellas.items() if registro.get(nombre) not in (None, huella)]
    for nombre in hechas.editadas:
        log.warning("La migración %s cambió después de aplicarse. No se vuelve a aplicar: el cambio va en una migración nueva.", nombre)
    return hechas
