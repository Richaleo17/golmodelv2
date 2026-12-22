"""Deja la base lista antes de arrancar cualquier otro proceso: crea el esquema y los datos iniciales si faltan y aplica las migraciones.
Se puede repetir: con la base al día solo lee. Si algo no se puede sale con error, y quien lo llama (scripts/arranque_nube.sh, o el
servicio `migrar` de docker-compose.yml) no arranca lo demás.
Antes de eso, si falta una variable de acceso, dice en el log cuál es (nunca su valor)."""
from __future__ import annotations

import contextlib
import os
import sys
import time
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from golmodel import db, migraciones
from golmodel.api import seguridad

RAIZ = Path(__file__).resolve().parents[1]
ESPERA_CONEXION_S = 10      # cada intento de conexión
ESPERA_BASE_S = 60          # en total: la base puede tardar en aceptar conexiones
ESPERA_TURNO_S = 300        # en total: otro proceso está migrando, o el contenedor anterior ocupa una tabla
PAUSA_S = 2
# El texto del error de conexión trae el servidor y el usuario, y a veces un trozo de la clave: se dice el motivo, no el texto.
MOTIVOS = (
    ("password authentication failed", "la base rechazó el usuario o la clave"),
    ("does not exist", "no existe esa base o ese usuario"),
    ("failed to resolve host", "no se encontró el servidor"),
    ("refused", "nadie contesta en ese servidor y puerto"),
    ("timeout", "no contestó a tiempo"),
    ("starting up", "la base está arrancando"),
)


def _pendientes(conn: psycopg.Connection) -> list[str]:
    """Qué falta de lo que trae una base nueva. La casa `manual` solo la crea db/seed.sql: sin ella, los datos iniciales no entraron."""
    with migraciones.paso(conn, "revisar la base"):
        if conn.execute("SELECT to_regclass('golmodel.ligas') IS NULL AS falta").fetchone()["falta"]:
            return ["db/schema.sql", "db/seed.sql"]
        if conn.execute("SELECT NOT EXISTS (SELECT 1 FROM golmodel.casas_apuestas WHERE clave = 'manual') AS falta").fetchone()["falta"]:
            return ["db/seed.sql"]
    return []


def preparar(conn: psycopg.Connection) -> None:
    if _pendientes(conn):
        with migraciones.turno(conn):
            for archivo in _pendientes(conn):             # se revisa otra vez ya con el turno: pudo hacerlo otro proceso
                with migraciones.paso(conn, f"aplicar {archivo}"):
                    conn.execute((RAIZ / archivo).read_text(encoding="utf-8"))
                print(f"Aplicado: {archivo}.", flush=True)
    hechas = migraciones.aplicar(conn)
    print(f"Base al día. Migraciones aplicadas ahora: {', '.join(hechas) or 'ninguna'}.", flush=True)


def _intentar(destino: str) -> tuple[str, float] | None:
    """None si la base quedó lista; si no, el motivo y durante cuántos segundos vale la pena seguir intentando."""
    try:
        conn = db.conectar(destino)
    except (psycopg.Error, OSError, ValueError) as e:
        motivo = next((m for texto, m in MOTIVOS if texto in str(e)), f"{type(e).__name__}; revisa DATABASE_URL")
        return f"no se pudo conectar a la base: {motivo}", ESPERA_BASE_S if isinstance(e, psycopg.OperationalError) else 0
    with contextlib.closing(conn):
        try:
            preparar(conn)
        except migraciones.Fallo as e:
            return str(e), ESPERA_TURNO_S if e.pasajero else 0
    return None


def main() -> int:
    aviso = seguridad.MENSAJE_MODO.get(seguridad.modo(os.environ))
    if aviso:                                 # no detiene el arranque: la app responde 503 y el worker de cierre sigue
        print(f"ACCESO CERRADO: nadie puede entrar a la app. {aviso}", file=sys.stderr, flush=True)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("Falta DATABASE_URL.", file=sys.stderr)
        return 1
    try:
        destino = make_conninfo(**{"connect_timeout": ESPERA_CONEXION_S, **conninfo_to_dict(dsn)})
    except psycopg.ProgrammingError:
        print("ARRANQUE DETENIDO: DATABASE_URL no se entiende. Si la clave lleva signos, van codificados: @ es %40, / es %2F y % es %25.",
              file=sys.stderr)
        return 1
    inicio, dicho = time.monotonic(), None
    while pendiente := _intentar(destino):
        motivo, limite = pendiente
        if time.monotonic() - inicio >= limite:
            print(f"ARRANQUE DETENIDO: {motivo}.", file=sys.stderr, flush=True)
            return 1
        if motivo != dicho:
            print(f"Todavía no: {motivo}. Se vuelve a intentar.", file=sys.stderr, flush=True)
            dicho = motivo
        time.sleep(PAUSA_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
