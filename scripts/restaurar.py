#!/usr/bin/env python3
"""Restaura un archivo de `respaldar.py` y comprueba que salió igual: filas de cada tabla y triggers.

  RESTAURAR_URL=… python3 scripts/restaurar.py ARCHIVO.dump --simulacro          # prueba: restaura, comprueba y borra la copia
  RESTAURAR_URL=… python3 scripts/restaurar.py ARCHIVO.dump --base golmodel_nueva   # crea esa base y la deja lista
  RESTAURAR_URL=… python3 scripts/restaurar.py ARCHIVO.dump --en-base-vacia         # en la base de la URL, si no tiene tablas

* NUNCA escribe sobre una base con datos: `--base` exige que no exista y `--en-base-vacia` que no tenga tablas.
* Comprueba a qué base llegó en la misma transacción en que carga, y solo guarda si las filas y los triggers coinciden: todo o nada.
* No lee DATABASE_URL a propósito: el destino se dice siempre a mano (RESTAURAR_URL o `--pedir-url`).
* Si algo no cuadra o se interrumpe, sale con error y borra la base que él mismo creó; si no pudo, dice cuál quedó.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import uuid
from pathlib import Path

from respaldar import (
    Argumentos,
    Cliente,
    Error,
    Interrumpido,
    Rechazo,
    Sesion,
    con_base,
    contar,
    contar_triggers,
    elegir_cliente,
    errores_claros,
    huella,
    leer_archivo,
    leer_url,
    manifiesto_de,
    mayor_de,
    parametros,
    que_paso,
)

CANDADO = 9090                                       # para que dos `--en-base-vacia` sobre la misma base vayan una tras otra


def leer_manifiesto(archivo: Path) -> dict:
    ruta = manifiesto_de(archivo)
    if not archivo.is_file():
        raise Error(f"No existe {archivo}.")
    if not ruta.is_file():
        raise Error(f"Falta el manifiesto {ruta.name}: va junto al .dump y dice qué debe salir.")
    m = json.loads(ruta.read_text(encoding="utf-8"))
    if huella(archivo) != m["sha256"]:
        raise Error("La huella no coincide: el archivo está dañado o incompleto. Usa otra copia.")
    return m


def _un_solo_servidor(url: str) -> None:
    """Con varios, libpq elige uno en cada conexión, y no tiene por qué ser siempre el mismo."""
    p = parametros(url)
    if any("," in (p.get(k) or os.environ.get(v, "")) for k, v in (("host", "PGHOST"), ("hostaddr", "PGHOSTADDR"), ("port", "PGPORT"))):
        raise Error("La URL nombra más de un servidor. Para restaurar escribe un solo servidor, el que va a recibir la copia.")


def _sirve(s: Sesion, m: dict) -> None:
    servidor = mayor_de(s)
    if servidor < m["postgres_minimo"]:
        raise Error(f"Este respaldo necesita PostgreSQL {m['postgres_minimo']} o más nuevo y el destino es {servidor}.")


def _comprobar(s: Sesion, m: dict) -> dict:
    conteos, triggers = contar(s), contar_triggers(s)
    malas = [f"{t}: esperaba {m['conteos'].get(t, 'ninguna')}, hay {conteos.get(t, 'ninguna')}"
             for t in sorted(set(conteos) | set(m["conteos"])) if conteos.get(t) != m["conteos"].get(t)]
    if triggers != m["triggers"]:
        malas.append(f"triggers: esperaba {m['triggers']}, hay {triggers}")
    if malas:
        raise Error("Lo restaurado NO coincide con el respaldo; no se guardó:\n  " + "\n  ".join(malas))
    return {"tablas": len(conteos), "filas": sum(conteos.values()), "triggers": triggers}


def _cargar(s: Sesion, cliente: Cliente, archivo: Path, m: dict, oid: int | None) -> dict:
    """Carga y comprueba en una sola transacción, que se queda abierta: falta el COMMIT. Antes de escribir, en esa misma transacción,
    mira que la base sea la que se creó con ese `oid`, o que esté vacía si no se dio: el nombre no basta para saber a cuál se llegó."""
    if oid is None:
        with leer_archivo(cliente, archivo, "--list") as lista:
            if any(re.match(rb"\d+; \d+ \d+ BLOB", x) for x in lista):      # pg_restore los carga con su propio COMMIT
                raise Error("Este respaldo trae objetos grandes (lo_*) y así no se puede cargar todo o nada. Usa --base con un nombre nuevo.")
    s.filas("BEGIN;")
    if oid is None:
        s.filas(f"SELECT pg_advisory_xact_lock({CANDADO});")
        if contar(s):
            raise Error("Esa base no está vacía: no se toca. Usa --base con un nombre nuevo.")
    elif not s.filas(f"SELECT 1 FROM pg_database WHERE datname = current_database() AND oid = {oid};"):
        raise Error("La conexión llegó a otra base con ese nombre, que no es la que se acaba de crear: no se tocó.")
    try:
        with leer_archivo(cliente, archivo, "--no-owner", "--no-acl") as sql:
            s.pasar(sql)
        s.filas("")                                       # hasta que acabe la última orden
    except Error as e:
        raise Error(f"No se pudo cargar el respaldo, y no se guardó nada. {e}") from None
    r = _comprobar(s, m)
    s.filas("ANALYZE;")                                   # el archivo no trae estadísticas: sin esto las primeras consultas van lentas
    return r


def _borrar(s: Sesion, oid: int) -> bool:
    """Borra la base de ese número, si existe. DROP DATABASE solo acepta un nombre y no puede ir en una transacción: por eso primero, en
    una, se le pone un nombre que no usa nadie más y se confirma que sigue siendo ella."""
    if not s.filas(f"SELECT 1 FROM pg_database WHERE oid = {oid};"):
        return False
    aparte = f"golmodel_retirada_{oid}"
    s.filas(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datid = {oid} AND pg_has_role(usesysid, 'MEMBER');")
    s.filas(f"""DO $$ DECLARE actual name; BEGIN
        SELECT datname INTO STRICT actual FROM pg_database WHERE oid = {oid};
        IF actual <> '{aparte}' THEN EXECUTE format('ALTER DATABASE %I RENAME TO {aparte}', actual); END IF;
        PERFORM 1 FROM pg_database WHERE oid = {oid} AND datname = '{aparte}';
        IF NOT FOUND THEN RAISE EXCEPTION 'la base cambió'; END IF;
        END $$;""")
    s.filas(f"DROP DATABASE {aparte} WITH (FORCE);")
    return True


def _sin_confirmar(nombre: str, oid: int) -> str:
    return (f"No se pudo confirmar que se borrara la base {nombre} que creó esta corrida. Búscala por su número, porque puede haber otra "
            f"con ese nombre, y bórrala a mano si aparece: SELECT datname FROM pg_database WHERE oid = {oid};")


def _retirar(s: Sesion, cliente: Cliente, url: str, nombre: str, oid: int, creada: bool) -> str:
    """Borra la base que creó esta corrida, y ninguna otra aunque se llame igual. Devuelve "" si ya no queda nada, o el aviso si no se
    sabe. `creada`: tiene que aparecer, porque el servidor confirmó que la creó. Si no, `s` primero espera a que termine lo que se le
    había pedido (crearla o borrarla), y entonces que no aparezca es lo correcto."""
    try:
        try:
            if _borrar(s, oid) or not creada:
                return ""
        except Error:                                     # se perdió esa conexión, o alguien estaba usando la base
            with Sesion(cliente, url) as otra:
                if _borrar(otra, oid):
                    return ""
    except Exception:                                     # sin importar por qué: lo que hay que decir es lo mismo
        pass
    return _sin_confirmar(nombre, oid)


def _en_base_nueva(s: Sesion, cliente: Cliente, url: str, nombre: str, archivo: Path, m: dict, *, simulacro: bool) -> dict:
    if s.filas(f"SELECT 1 FROM pg_database WHERE datname = '{nombre}';"):
        raise Error(f"La base {nombre} ya existe: no se toca. Elige un nombre nuevo. Si la dejó una restauración que se cortó de golpe, "
                    "bórrala a mano.")
    if mayor_de(s) < 15:
        raise Error("Para crear la base hace falta PostgreSQL 15 o más nuevo. En uno más viejo, créala tú vacía y usa --en-base-vacia.")
    s.filas("SET statement_timeout = 0; SET idle_session_timeout = 0;")
    oid = secrets.randbelow(2**30) + 2**30                # se elige aquí para reconocerla desde que nace, sin depender de su nombre
    creada, pendiente = False, True
    try:
        try:
            s.filas(f"CREATE DATABASE {nombre} TEMPLATE template0 ENCODING 'UTF8' OID = {oid};")
        except Rechazo as e:
            pendiente = False                             # no se creó: no hay nada que retirar
            raise Error(f"El servidor no creó la base {nombre}; no se tocó nada. {e}") from None
        creada = True
        with Sesion(cliente, con_base(url, nombre)) as nueva:
            r = _cargar(nueva, cliente, archivo, m, oid)
            nueva.filas("COMMIT;")
        if simulacro:
            creada = False                                # desde aquí ya se pidió borrarla: si una señal lo corta, abajo se termina
            aviso = _retirar(s, cliente, url, nombre, oid, True)
            pendiente = False
            if aviso:
                raise Error(f"La copia coincide con el respaldo. {aviso}")
        return r
    except BaseException as e:
        if not pendiente:
            raise
        try:
            aviso = _retirar(s, cliente, url, nombre, oid, creada)
        except (Interrumpido, KeyboardInterrupt):         # otra señal: no se quiso esperar
            aviso = _sin_confirmar(nombre, oid)
        if aviso:
            raise Error(f"{que_paso(e)}\n  {aviso}") from None
        raise


def restaurar(archivo: Path, url: str, *, base: str | None = None, en_base_vacia: bool = False) -> dict:
    """Sin `base` (None) ni `en_base_vacia` es un simulacro: base temporal que se borra al terminar."""
    simulacro = base is None and not en_base_vacia
    nombre = f"golmodel_simulacro_{uuid.uuid4().hex[:8]}" if base is None else base
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", nombre):
        raise Error("El nombre de la base solo lleva minúsculas, números y guion bajo.")
    _un_solo_servidor(url)
    archivo = Path(archivo).expanduser()
    m = leer_manifiesto(archivo)
    cliente = elegir_cliente(url, exacto=True)
    inicio = time.monotonic()
    quedo = ""                                            # lo que ya no se deshace, aunque falle o se interrumpa lo que falta
    try:
        with Sesion(cliente, url) as s:
            _sirve(s, m)
            if en_base_vacia:
                r = _cargar(s, cliente, archivo, m, None)
                quedo = "La base puede haber quedado completa, nunca a medias: antes de repetir, revisa si ya tiene tablas."
                s.filas("COMMIT;")
            else:
                r = _en_base_nueva(s, cliente, url, nombre, archivo, m, simulacro=simulacro)
            if not simulacro:
                quedo = "La base ya había quedado completa y comprobada."
    except (Interrumpido, KeyboardInterrupt, Error) as e:
        if not quedo or isinstance(e, Rechazo):
            raise
        raise Error(f"{que_paso(e)} {quedo}") from None
    return {**r, "segundos": round(time.monotonic() - inicio), "creado_en": m["creado_en"], "bytes": m["bytes"], "sin_datos": m["sin_datos"]}


def main(argv: list[str] | None = None) -> int:
    ap = Argumentos(description="Restaura un respaldo de golmodel y comprueba que quedó igual.")
    ap.add_argument("archivo", type=Path, help="el .dump (con su .json al lado)")
    modo = ap.add_mutually_exclusive_group(required=True)
    modo.add_argument("--simulacro", action="store_true", help="base temporal que se borra al terminar")
    modo.add_argument("--base", help="nombre de la base nueva que se crea")
    modo.add_argument("--en-base-vacia", action="store_true", help="usar la base de la URL, si no tiene tablas")
    ap.add_argument("--pedir-url", action="store_true", help="escribir la URL aquí, oculta, en vez de usar RESTAURAR_URL")
    a = ap.parse_args(argv)
    with errores_claros():
        r = restaurar(a.archivo, leer_url("RESTAURAR_URL", a.pedir_url), base=a.base, en_base_vacia=a.en_base_vacia)
        print(f"✓ Coincide con el respaldo del {r['creado_en'][:16]} UTC: {r['tablas']} tablas, {r['filas']:,} filas, {r['triggers']} triggers.")
        print(f"  Archivo de {r['bytes'] / 1e6:.1f} MB, restaurado en {r['segundos']} s."
              + (" La copia de prueba ya se borró." if a.simulacro else ""))
        if r["sin_datos"]:
            print("  Era una copia compartible; estas tablas van vacías: " + ", ".join(r["sin_datos"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
