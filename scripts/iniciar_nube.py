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
ESPERA_BASE_S = 60          # seguidos sin que la base conteste: puede tardar en aceptar conexiones, o reiniciarse a media espera
ESPERA_TURNO_S = 300        # en total: otro proceso está migrando, o el contenedor anterior ocupa una tabla
PAUSA_S = 2
# Lo que trae db/seed.sql. Una parte también la agregan las migraciones y la ingesta: los datos iniciales entraron solo si está todo.
SEMILLA = {
    ("ligas", "codigo"): ("EPL", "SA", "MX1", "MLS", "BR1", "LL", "BUN", "L1", "ERE", "BEL", "POR", "MXF"),
    ("casas_apuestas", "clave"): ("pinnacle", "bet365", "promedio", "maximo", "manual"),
}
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
    """Qué archivos faltan de los que arman una base nueva."""
    with migraciones.paso(conn, "revisar la base"):
        if conn.execute("SELECT to_regclass('golmodel.ligas') IS NULL AS falta").fetchone()["falta"]:
            return ["db/schema.sql", "db/seed.sql"]
        for (tabla, columna), claves in SEMILLA.items():
            if conn.execute(f"SELECT count(*) AS n FROM golmodel.{tabla} WHERE {columna} = ANY(%s)", (list(claves),)).fetchone()["n"] < len(claves):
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


def _intentar(destino: str) -> tuple[str, float, bool] | None:
    """None si la base quedó lista; si no, el motivo, durante cuántos segundos vale la pena seguir intentando y si la base contestó."""
    try:
        conn = db.conectar(destino)
    except (psycopg.Error, OSError, ValueError) as e:
        motivo = next((m for texto, m in MOTIVOS if texto in str(e)), f"{type(e).__name__}; revisa DATABASE_URL")
        return f"no se pudo conectar a la base: {motivo}", ESPERA_BASE_S if isinstance(e, psycopg.OperationalError) else 0, False
    with contextlib.closing(conn):
        try:
            preparar(conn)
        except migraciones.Fallo as e:
            return str(e), ESPERA_TURNO_S if e.pasajero else 0, True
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
    contesto = inicio                         # la última vez que la base contestó: un reinicio corto no se suma a lo que ya se esperó
    while pendiente := _intentar(destino):
        motivo, limite, contesta = pendiente
        if contesta:
            contesto = time.monotonic()
        if time.monotonic() - (inicio if contesta else contesto) >= limite:
            print(f"ARRANQUE DETENIDO: {motivo}.", file=sys.stderr, flush=True)
            return 1
        if motivo != dicho:
            print(f"Todavía no: {motivo}. Se vuelve a intentar.", file=sys.stderr, flush=True)
            dicho = motivo
        time.sleep(PAUSA_S)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
