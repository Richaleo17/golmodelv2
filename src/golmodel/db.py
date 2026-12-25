"""Conexión a PostgreSQL, cuánto se le espera y candados de los trabajos de fondo."""
from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Generator, Iterator

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

CONEXION_S = 10             # lo más que se espera para conectar, si la dirección no pide otra cosa (connect_timeout)
MARGEN_S = 2                # después del límite de una sentencia: si la base no la cortó ella, se deja de esperar
# Por qué no se pudo conectar: cómo lo dice la librería y cómo se dice aquí. Su texto completo no se repite: trae partes de la dirección.
MOTIVOS = (
    ("password authentication failed", "la base rechazó el usuario o la clave"),
    ("does not exist", "no existe esa base o ese usuario"),
    ("failed to resolve host", "no se encontró el servidor"),
    ("refused", "nadie contesta en ese servidor y puerto"),
    ("timeout", "no contestó a tiempo"),
    ("starting up", "la base está arrancando"),
)

CLAVE_BLOQUEO = 727_100   # advisory lock del fútbol. Cada trabajo tiene el suyo: docs/arquitectura/04_procesos.md
TIPOS_FUTBOL = ("actualizar_todo", "solo_cuotas", "solo_alineaciones", "recalcular", "previa_partido", "snapshot_cierre", "backtest")
# Tipo de `ejecuciones` -> su candado
CANDADOS = {**dict.fromkeys(TIPOS_FUTBOL, CLAVE_BLOQUEO),
            "nfl": 727_110, "nba": 727_111, "tenis": 727_112, "tenis_calendario": 727_112, "parlays_registro": 727_113}
CLAVE_CIERRE = 727_120    # el proceso de cuotas de cierre, que no deja fila en `ejecuciones`
CLAVE_GASTO = 727_130     # apartar lo que va a costar una petición; dura lo que esa transacción
# Cada cuánto pregunta la base si sigue ahí quien tiene un candado. Si se perdió la red sin despedirse, lo suelta a los 3 minutos, no a las 2 horas.
SIGUE_AHI = {"tcp_keepalives_idle": 60, "tcp_keepalives_interval": 20, "tcp_keepalives_count": 6}


class Ocupado(Exception):
    """Ya hay una actualización en curso."""


class SinRespuesta(psycopg.OperationalError):
    """La base no contestó a tiempo ni cortó la sentencia. La conexión queda cerrada y no se sabe si lo último se guardó."""


# Con lo que termina una sentencia que pasó de su límite: la cortó la base (por tiempo, por esperar una fila o porque dos se esperaban entre sí) o se
# dejó de esperar.
LA_CORTO_LA_BASE = (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected)
CORTES = (*LA_CORTO_LA_BASE, SinRespuesta)


def _hasta(gen: Generator, limite: float) -> Generator:
    """La misma espera de psycopg, que se rinde en `limite`. Mientras no llega nada, psycopg vuelve a preguntar cada 0.1 s."""
    try:
        pide = next(gen)
        while True:
            llego = yield pide
            if not llego and time.monotonic() > limite:
                raise SinRespuesta("la base no contestó a tiempo")
            pide = gen.send(llego)
    except StopIteration as fin:
        return fin.value


class _Conexion(psycopg.Connection):
    """Con `espera_s`, nadie se queda esperando a una base congelada: la base corta lo que tarda, pero solo si está viva para cortarlo."""
    espera_s: float | None = None

    def wait(self, gen, *args, **kw):
        if self.espera_s is None:
            return super().wait(gen, *args, **kw)
        try:
            return super().wait(_hasta(gen, time.monotonic() + self.espera_s), *args, **kw)
        except SinRespuesta:
            self.close()
            raise


def url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://golmodel:golmodel_local@localhost:5432/golmodel")


def _neutro(e: Exception) -> psycopg.Error:
    """Un error al conectar, sin nada de la dirección: `ProgrammingError` si está mal escrita; si no, el mismo tipo con su motivo."""
    tipo, texto = type(e).__name__, str(e)
    if not isinstance(e, psycopg.OperationalError) or (texto.startswith("connection is bad") and ("invalid " in texto or "could not parse" in texto)):
        return psycopg.ProgrammingError(f"la dirección de la base está mal escrita ({tipo}): revisa DATABASE_URL")
    motivo = next((f"{dicho} ({clave})" for clave, dicho in MOTIVOS if clave in texto), "no responde")
    return type(e)(f"no se pudo conectar a la base ({tipo}): {motivo}; revisa DATABASE_URL")


def _sin_direccion(hacer):
    """Lo que devuelve `hacer`. Si falla, el error sale de aquí ya neutro y sin el original encadenado."""
    try:
        return hacer()
    except (psycopg.Error, ValueError, OSError) as e:
        fallo = _neutro(e)
    raise fallo


def direccion(dsn: str, **opciones) -> str:
    """La dirección con esas opciones de conexión."""
    return _sin_direccion(lambda: make_conninfo(dsn, **opciones))


def conectar(dsn: str | None = None, *, autocommit: bool = False, sentencia_s: float | None = None, candado_s: float | None = None) -> psycopg.Connection:
    """sentencia_s: lo más que dura una sentencia. candado_s: lo más que espera por una fila o tabla ocupada. Al pasarse lanzan uno de `CORTES`.
    Sin ellos no hay tope: los trabajos de fondo y las migraciones tardan lo suyo, y el reajuste calibra dentro de una transacción."""
    conn = _sin_direccion(lambda: _Conexion.connect(**{"connect_timeout": CONEXION_S, **conninfo_to_dict(dsn or url())}, row_factory=dict_row,
                                                    autocommit=autocommit))
    if sentencia_s is not None:
        conn.espera_s = sentencia_s + MARGEN_S
    with conn.cursor() as cur:
        cur.execute("SET search_path TO golmodel, public")
        cur.execute("SET TIME ZONE 'UTC'")
        for nombre, s in (("statement_timeout", sentencia_s), ("lock_timeout", candado_s)):
            if s is not None:
                cur.execute("SELECT set_config(%s, %s, false)", (nombre, f"{round(s * 1000)}ms"))
    if not autocommit:
        conn.commit()
    return conn


@contextlib.contextmanager
def espera_corta(conn: psycopg.Connection, segundos: float, limite: str = "lock_timeout") -> Iterator[None]:
    """Ahí dentro, una sentencia espera a lo más `segundos` por una fila ocupada y después lanza `LockNotAvailable`. Con `limite`
    «statement_timeout», dura a lo más eso, espere o no, y lanza `QueryCanceled`. Va en su propio punto de guardado: si falla, se deshace solo eso y
    la transacción de quien llama sigue."""
    antes = conn.execute("SELECT current_setting(%s) AS v", (limite,)).fetchone()["v"]
    with conn.transaction():
        conn.execute("SELECT set_config(%s, %s, true)", (limite, f"{round(segundos * 1000)}ms"))
        yield
        conn.execute("SELECT set_config(%s, %s, true)", (limite, antes))              # lo local dura toda la transacción, no solo este tramo


@contextlib.contextmanager
def bloqueo(dsn: str | None = None, clave: int = CLAVE_BLOQUEO) -> Iterator[psycopg.Connection]:
    """Conexión dedicada que mantiene el advisory lock `clave` durante toda la ejecución; `Ocupado` si ya lo tiene otra sesión, de este proceso
    o de otro. Es de la sesión: si el proceso muere, o se pierde la red (`SIGUE_AHI`), la base lo suelta."""
    conn = conectar(dsn, autocommit=True)
    try:
        for nombre, valor in SIGUE_AHI.items():
            conn.execute("SELECT set_config(%s, %s, false)", (nombre, str(valor)))
        ok = conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (clave,)).fetchone()["ok"]
        if not ok:
            raise Ocupado("Ya hay una actualización en curso")
        try:
            yield conn
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (clave,))
    finally:
        conn.close()


def candados_tomados(conn: psycopg.Connection) -> set[int]:
    """Los candados que alguien tiene en este momento. Los mira sin tomarlos: tomar uno le diría «ocupado» a quien vaya a empezar."""
    return {r["objid"] for r in conn.execute("""
        SELECT objid::bigint AS objid FROM pg_locks WHERE locktype = 'advisory' AND granted AND classid = 0 AND objsubid = 1
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())""")}
