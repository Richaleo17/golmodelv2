#!/usr/bin/env python3
"""Respalda la base completa en un archivo (pg_dump -Fc) y anota al lado, en un .json, qué debe salir al restaurarlo.

  DATABASE_URL=… python3 scripts/respaldar.py                     # copia completa en ~/respaldos_golmodel
  python3 scripts/respaldar.py --pedir-url                        # pide la URL sin mostrarla
  python3 scripts/respaldar.py --compartible --destino ~/copias   # sin los datos de personas: esta sí se puede prestar

* Solo LEE la base. Los conteos del .json salen de la misma foto que el archivo, aunque la app siga escribiendo.
* La copia completa trae nombres, IP y dispositivos: guárdala en un disco privado. Por eso no acepta una carpeta del repo.
* Antes de decir ✓ comprueba que en el disco quedó, byte por byte, lo que entregó pg_dump; después relee el archivo completo y compara
  las filas de cada tabla con las que contó en la base.
* Conserva los últimos `--conservar` de cada base y tipo; solo borra los viejos cuando el nuevo ya quedó bien.
* La URL se lee como la lee la app. Ningún error la muestra, ni al usuario o la clave: el registro del cron se puede enseñar.
* Usa pg_dump si está instalado con la versión del servidor; si no, el de la imagen de Docker `postgres:<versión>`.

Solo usa la biblioteca estándar (3.9+): corre en cualquier máquina sin instalar la app. Pasos y frecuencia: docs/operacion.md, sección 18.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO
from urllib.parse import quote, unquote_to_bytes

RAIZ = Path(__file__).resolve().parents[1]
DESTINO = Path.home() / "respaldos_golmodel"
CONSERVAR = 8
MAYOR_DOCKER = 18                                    # solo para preguntar la versión cuando no hay psql instalado
# Tablas que la copia compartible lleva vacías. Además de estas, cualquier tabla que tenga una de las columnas de abajo:
# así una tabla nueva con datos de personas o con un secreto queda fuera sin que nadie tenga que acordarse.
TABLAS_PRIVADAS = ("usuarios_app", "accesos_app")
COLUMNAS_PRIVADAS = ("ip", "dispositivo", "codigo_hash", "secreto", "secreto_aleatorio", "token", "contrasena", "password",
                     "correo", "email", "telefono")
# Lo que libpq acepta después de `?`, menos lo que lleva un secreto (password, sslpassword, scram_*_key, oauth_*): la clave va antes de la @.
PARAMETROS = frozenset("""service user passfile channel_binding connect_timeout dbname host hostaddr port client_encoding options
    application_name fallback_application_name keepalives keepalives_idle keepalives_interval keepalives_count tcp_user_timeout sslmode
    sslnegotiation sslcompression sslcert sslkey sslcertmode sslrootcert sslcrl sslcrldir sslsni requirepeer require_auth
    ssl_min_protocol_version ssl_max_protocol_version min_protocol_version max_protocol_version gssencmode krbsrvname gsslib gssdelegation
    target_session_attrs load_balance_hosts""".split())
FIN = "__fin_de_la_consulta__"
DE_LA_APP = r"""n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_%' AND c.relkind = 'r'
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')"""


class Error(Exception):
    """Mensaje para la persona que corre el script."""


class Rechazo(Error):
    """El servidor contestó que no: lo que se le pidió no se hizo. Un `Error` a secas puede ser una conexión perdida, y ahí no se sabe."""


class SinCliente(Error):
    """No hay pg_dump/pg_restore/psql que sirva para ese servidor."""


class Interrumpido(BaseException):
    """Llegó una señal para terminar: se sale por el mismo camino que un error, para retirar lo que quedó a medias."""


# ---------------------------------------------------------------------------------------------------------------- la URL
def _ilegible() -> Error:
    return Error("No se entiende la URL de la base. Si el usuario o la clave llevan alguno de estos signos, escríbelo codificado:\n"
                 "  @ es %40 · / es %2F · % es %25 · el espacio es %20")


def _valor(crudo: str) -> str:
    """Quita la codificación (%40 → @) como libpq: los espacios de las orillas no cuentan y los de adentro son un error."""
    crudo = crudo.strip(" ")
    if re.search(r"[ \0]|%00|%(?![0-9A-Fa-f]{2})", crudo):
        raise _ilegible()
    return os.fsdecode(unquote_to_bytes(os.fsencode(crudo)))


def parametros(url: str) -> dict[str, str]:
    """Lee la URL con las reglas de libpq, que es con lo que se conecta la app, y no con las de una dirección web: ahí `#`, `?`, `[` y `]`
    pueden ser parte de la clave. Lo que no se entiende se rechaza sin repetirlo: puede ser un trozo de la clave."""
    url = url.strip()
    esquema = re.match(r"postgres(ql)?://", url)
    if not esquema:
        raise Error("La URL debe empezar con postgresql:// (en Render: golmodel-db → Connect → External Database URL).")
    resto, p = url[esquema.end():], {}
    quien = re.match(r"([^@/]*)@", resto)                 # el usuario y la clave terminan en la primera @, si no hay una / antes
    if quien:
        usuario, _, clave = quien.group(1).partition(":")
        p = {k: _valor(v) for k, v in (("user", usuario), ("password", clave)) if v}
        resto = resto[quien.end():]
    if "@" in resto:                                      # la clave traía @ o / sin codificar: lo que sigue sería un trozo de ella
        raise _ilegible()
    donde, _, consulta = resto.partition("?")
    servidores, _, base = donde.partition("/")
    partes = [re.fullmatch(r"(?:\[([^\]]+)\]|([^:\[][^:]*|))(?::(.+))?", s, re.S) for s in servidores.split(",")]
    if not all(partes):
        raise _ilegible()
    host, puerto = ",".join(m[1] or m[2] for m in partes), ",".join(m[3] or "" for m in partes)
    p.update({k: _valor(v) for k, v in (("host", host), ("port", puerto), ("dbname", base)) if v})
    for par in consulta.removesuffix("&").split("&") if consulta else ():
        nombre, igual, valor = par.partition("=")
        if not igual or "=" in valor:
            raise _ilegible()
        nombre, valor = _valor(nombre), _valor(valor)
        if (nombre, valor) == ("ssl", "true"):
            nombre, valor = "sslmode", "require"
        if nombre not in PARAMETROS:
            raise Error("La URL trae, después de ?, algo que este script no acepta. La clave va antes de la @: postgresql://usuario:clave@servidor/base")
        p[nombre] = valor
    if not all(n == "" or (re.fullmatch(r"[0-9]{1,5}", n) and 0 < int(n) < 65536) for n in p.get("port", "").split(",")):
        raise _ilegible()
    if not p.get("dbname"):                               # y si se cortó dentro de la clave, el resto se tomaría por el servidor
        raise Error("A la URL le falta el nombre de la base al final (…/golmodel): puede que se haya cortado al copiarla.")
    return p


def _url_de(p: dict[str, str]) -> str:
    """La URL con todo codificado, para que cualquier herramienta la lea igual."""
    def codificar(v: str, seguros: str = "") -> str:
        return quote(os.fsencode(v), safe=seguros)
    p = dict(p)
    quien, clave, base, donde = codificar(p.pop("user", "")), codificar(p.pop("password", "")), codificar(p.pop("dbname", "")), ""
    quien += (f":{clave}" if clave else "") + ("@" if quien or clave else "")
    if re.fullmatch(r"[A-Za-z0-9._-]+", p.get("host", "")) and "," not in p.get("port", ""):
        puerto = p.pop("port", "")
        donde = p.pop("host") + (f":{puerto}" if puerto else "")
    consulta = "&".join(f"{k}={codificar(v, '/')}" for k, v in p.items())
    return f"postgresql://{quien}{donde}/{base}" + (f"?{consulta}" if consulta else "")


def separar_clave(url: str) -> tuple[str, str | None]:
    """(url sin contraseña, contraseña). La contraseña nunca va en la orden: se vería en la lista de procesos."""
    p = parametros(url)
    clave = p.pop("password", None)
    return _url_de(p), clave or None


def con_base(url: str, base: str) -> str:
    """La misma conexión en otra base, también si la URL la nombraba con `?dbname=`."""
    return _url_de({**parametros(url), "dbname": base})


def sin_credenciales(texto: str, url: str) -> str:
    """Lo que contestan psql, pg_dump y pg_restore, sin la URL, el usuario ni la clave."""
    p, (limpia, clave) = parametros(url), separar_clave(url)
    for secreto in (limpia, clave, p.get("user"), quote(os.fsencode(p.get("user", "")))):
        if secreto:
            texto = re.sub(rf"(?<!\w){re.escape(secreto)}(?!\w)", "***", texto)
    return texto


# ---------------------------------------------------------------------------------------------------------------- cliente


@dataclass(frozen=True)
class Cliente:
    """psql, pg_dump y pg_restore de una versión: los instalados o los de la imagen oficial de Docker."""
    mayor: int
    docker: bool

    def orden(self, herramienta: str, url: str | None, *args: str) -> tuple[list[str], dict[str, str]]:
        """La orden y su entorno. Sin `url` no se conecta a ninguna base."""
        if url and self.docker and sys.platform != "linux" and parametros(url).get("host") in ("localhost", "127.0.0.1", "::1"):
            url = _url_de({**parametros(url), "host": "host.docker.internal"})      # en Mac el contenedor ve esta máquina con otro nombre
        limpia, clave = separar_clave(url) if url else ("", None)
        entorno = {**os.environ, **({"PGPASSWORD": clave} if clave else {})}
        previo: list[str] = []
        if self.docker:
            red = ["--network", "host"] if sys.platform == "linux" else []
            clave_env = ["-e", "PGPASSWORD"] if "PGPASSWORD" in entorno else []        # solo el nombre: el valor viaja por el entorno
            previo = ["docker", "run", "--rm", "-i", *red, *clave_env, f"postgres:{self.mayor}"]
        return [*previo, herramienta, *(("--no-password", "--dbname", limpia) if url else ()), *args], entorno


def _mayor_instalado() -> int | None:
    if not all(shutil.which(h) for h in ("psql", "pg_dump", "pg_restore")):
        return None
    m = re.search(r"(\d+)", subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout)
    return int(m.group(1)) if m else None


def _hay_docker() -> bool:
    return shutil.which("docker") is not None


def version_servidor(cliente: Cliente, url: str) -> int:
    with Sesion(cliente, url) as s:
        return mayor_de(s)


def elegir_cliente(url: str, *, exacto: bool = False) -> Cliente:
    """El de la misma versión mayor que el servidor. Para respaldar (`exacto=False`) también vale uno instalado más nuevo."""
    instalado, docker = _mayor_instalado(), _hay_docker()
    if instalado is None and not docker:
        raise SinCliente("Falta el cliente de PostgreSQL (psql, pg_dump y pg_restore) o Docker.")
    servidor = version_servidor(Cliente(instalado or MAYOR_DOCKER, docker=instalado is None), url)
    if instalado == servidor:
        return Cliente(servidor, docker=False)
    if docker:
        return Cliente(servidor, docker=True)
    if instalado > servidor and not exacto:
        return Cliente(instalado, docker=False)
    raise SinCliente(f"El servidor es PostgreSQL {servidor} y el cliente instalado es {instalado}: instala el {servidor} o Docker.")


# ---------------------------------------------------------------------------------------------------------------- consultas
class Sesion:
    """Una sesión de psql que se queda abierta: la foto (snapshot) vive mientras viva la sesión.
    Va en su propio grupo de procesos: un Ctrl-C de la terminal le llega al script, y él decide qué hacer con la sesión."""

    def __init__(self, cliente: Cliente, url: str):
        self._url, self._consultas = url, 0
        viva = _url_de({"keepalives_idle": "60", **parametros(url)})      # puede pasar minutos callada mientras se copia o se carga
        orden, entorno = cliente.orden("psql", viva, "-X", "-q", "-A", "-t", "-F", "\t", "-v", "ON_ERROR_STOP=1")
        self._avisos = tempfile.TemporaryFile()          # aparte: Docker escribe ahí su descarga y psql sus avisos
        self._p = subprocess.Popen(orden, env=entorno, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._avisos,
                                   text=True, encoding="utf-8", start_new_session=True)

    def __enter__(self) -> Sesion:
        return self

    def __exit__(self, tipo: type[BaseException] | None, *_: object) -> None:
        if tipo is not None:                             # no esperar a que acabe una consulta que ya nadie va a leer
            self._p.send_signal(signal.SIGINT)           # la cancela en el servidor; dentro de un contenedor, psql solo atiende esta
            self._p.terminate()
        with contextlib.suppress(OSError):
            self._p.stdin.close()
        self._p.stdout.close()
        self._p.wait()
        self._avisos.close()

    def filas(self, sql: str) -> list[list[str]]:
        self._consultas += 1
        fin = f"{FIN}{self._consultas}"
        with contextlib.suppress(BrokenPipeError):       # si psql ya terminó, abajo se lee por qué
            self._p.stdin.write(f"{sql}\nSELECT '{fin}';\n")
            self._p.stdin.flush()
        filas: list[list[str]] = []
        for linea in self._p.stdout:
            linea = linea.rstrip("\n")
            if linea == fin:
                return filas
            if linea.startswith(FIN):                    # acabó una consulta anterior, que se interrumpió sin leerla
                filas = []
            else:
                filas.append(linea.split("\t"))
        raise self._fallo()

    def pasar(self, sql: IO[bytes]) -> None:
        """Manda a esta sesión todo lo que salga de `sql`, sin leer lo que contesta."""
        try:
            self._p.stdin.write("\\o /dev/null\n")
            self._p.stdin.flush()
            shutil.copyfileobj(sql, self._p.stdin.buffer, 1 << 20)
            self._p.stdin.write("\n\\o\n")
            self._p.stdin.flush()
        except BrokenPipeError:
            raise self._fallo() from None

    def _fallo(self) -> Error:
        """Por qué terminó psql. Sale con 3 si el servidor rechazó una orden y con otro número si se perdió la conexión."""
        self._p.wait()
        self._avisos.seek(0)
        clase = Rechazo if self._p.returncode == 3 else Error
        return clase("No se pudo consultar la base:\n  " + sin_credenciales(self._avisos.read().decode("utf-8", "replace").strip(), self._url))


def mayor_de(s: Sesion) -> int:
    return int(s.filas("SHOW server_version_num;")[0][0]) // 10000


def contar(s: Sesion) -> dict[str, int]:
    """Filas de cada tabla de la app: {'golmodel.cuotas': 813000, …}. Las de una tabla heredada cuentan solo en ella."""
    filas = s.filas(f"""SELECT format('SELECT %L, %L, count(*) FROM ONLY %I.%I', 'conteo', n.nspname || '.' || c.relname, n.nspname, c.relname)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {DE_LA_APP} ORDER BY n.nspname, c.relname \\gexec""")
    return {f[1]: int(f[2]) for f in filas if f[0] == "conteo"}


def contar_triggers(s: Sesion) -> int:
    """Los triggers activos: son los que impiden modificar las tablas inmutables."""
    return int(s.filas(f"""SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT t.tgisinternal AND t.tgenabled <> 'D' AND {DE_LA_APP};""")[0][0])


def tablas_privadas(s: Sesion) -> dict[str, str]:
    """{tabla: cómo se le nombra a pg_dump}. También las que apuntan a una privada: sin esas filas, el archivo no se podría restaurar."""
    def lista(nombres: tuple[str, ...]) -> str:
        return ", ".join(f"'{n}'" for n in nombres)
    return {f[0]: f[1] for f in s.filas(f"""WITH RECURSIVE privadas AS (
          SELECT c.oid FROM pg_class c WHERE c.relname IN ({lista(TABLAS_PRIVADAS)}) OR EXISTS (SELECT 1 FROM pg_attribute a
              WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped AND a.attname IN ({lista(COLUMNAS_PRIVADAS)}))
          UNION SELECT k.conrelid FROM pg_constraint k JOIN privadas p ON p.oid = k.confrelid WHERE k.contype = 'f')
        SELECT n.nspname || '.' || c.relname, format('"%s"."%s"', replace(n.nspname, '"', '""'), replace(c.relname, '"', '""'))
        FROM privadas p JOIN pg_class c ON c.oid = p.oid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {DE_LA_APP} ORDER BY 1;""")}


# ---------------------------------------------------------------------------------------------------------------- respaldo
def manifiesto_de(archivo: Path) -> Path:
    return archivo.with_suffix(".json")


def huella(archivo: Path) -> str:
    h = hashlib.sha256()
    with archivo.open("rb") as f:
        for bloque in iter(lambda: f.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()


def _abrir_privado(ruta: Path) -> int:
    return os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)


def _apartar(carpeta: Path, tipo: str, ahora: datetime) -> Path:
    """Crea el `.parcial` con un nombre que nadie más usa. Si otro respaldo ya tomó ese segundo, se usa el siguiente libre."""
    for s in range(60):
        parcial = carpeta / f"golmodel_{tipo}_{ahora + timedelta(seconds=s):%Y%m%dT%H%M%SZ}.parcial"
        try:
            os.close(os.open(parcial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            continue
        if not parcial.with_suffix(".dump").exists():    # se mira después de apartarlo: el otro pudo terminar entre medio
            return parcial
        parcial.unlink()
    raise Error("Hay demasiados respaldos de este mismo minuto en la carpeta. Espera un poco y repite.")


@contextlib.contextmanager
def _lo_que_escribe(orden: tuple[list[str], dict[str, str]], entrada: int | IO[bytes], falla: str, url: str | None = None) -> Iterator[IO[bytes]]:
    """Lo que escribe una herramienta, conforme sale. Si no termina bien, es un error que empieza con `falla`."""
    with tempfile.TemporaryFile() as avisos:
        p = subprocess.Popen(orden[0], env=orden[1], stdin=entrada, stdout=subprocess.PIPE, stderr=avisos)
        try:
            yield p.stdout
        except BaseException:
            p.kill()
            raise
        finally:
            p.stdout.close()
            p.wait()
        if p.returncode != 0:
            avisos.seek(0)
            motivo = avisos.read().decode("utf-8", "replace").strip()
            raise Error(f"{falla}:\n  " + (sin_credenciales(motivo, url) if url else motivo))


@contextlib.contextmanager
def leer_archivo(cliente: Cliente, archivo: Path, *args: str) -> Iterator[IO[bytes]]:
    """Lo que trae un respaldo, en SQL, conforme pg_restore lo lee. Si pg_restore no llega al final, es un error."""
    orden = cliente.orden("pg_restore", None, "--file=-", *args)
    with archivo.open("rb") as f, _lo_que_escribe(orden, f, "pg_restore no pudo leer el archivo") as sql:
        yield sql


def filas_del_archivo(cliente: Cliente, archivo: Path) -> dict[str, int]:
    """Cuántas filas trae de cada tabla. Una tabla sin datos en el archivo no aparece."""
    nombre = rb'("(?:[^"]|"")+"|[^" .]+)'
    filas: dict[str, int] = {}
    tabla, n = "", 0
    with leer_archivo(cliente, archivo, "--data-only") as sql:
        for linea in sql:
            if tabla:
                if linea != b"\\.\n":
                    n += 1
                else:
                    filas[tabla], tabla, n = n, "", 0
            elif m := re.match(rb"COPY " + nombre + rb"\." + nombre + rb" .*FROM stdin;$", linea):
                tabla = ".".join((x[1:-1].replace(b'""', b'"') if x[:1] == b'"' else x).decode("utf-8", "replace") for x in m.groups())
    return filas


def _volcar(cliente: Cliente, url: str, destino: Path, foto: str, sin_datos: list[str], entregado: hashlib._Hash) -> None:
    """Guarda en `destino` lo que entrega pg_dump y lleva su huella en `entregado`. Llega por un tubo: así pg_dump escribe todo de corrido,
    igual en cualquier sistema, y el archivo acaba con los datos de la última tabla. Si escribiera él en el archivo, regresaría a completar
    el índice, y donde eso queda al final sobra una cola en la que pg_restore no nota un corte."""
    orden = cliente.orden("pg_dump", url, "--format=custom", "--no-owner", "--no-acl", f"--snapshot={foto}",
                          *(f"--exclude-table-data={t}" for t in sin_datos))
    with destino.open("r+b") as salida:                   # ya apartado: si no existe, algo anda mal y no se crea otro
        with _lo_que_escribe(orden, subprocess.DEVNULL, "pg_dump falló", url) as entrega:
            while bloque := entrega.read(1 << 20):
                entregado.update(bloque)
                salida.write(bloque)
        salida.flush()
        os.fsync(salida.fileno())                         # en el disco de verdad: después se borran copias viejas


def _carpeta_privada(carpeta: Path) -> None:
    """La crea, con las que falten encima, solo para el usuario. A una que ya existía no le cambia los permisos, salvo a la de siempre."""
    for c in reversed((carpeta, *carpeta.parents)):
        if not c.exists():
            c.mkdir(mode=0o700, exist_ok=True)
        elif c == DESTINO.resolve():
            with contextlib.suppress(OSError):
                c.chmod(0o700)


def _retirar_a_medias(carpeta: Path) -> None:
    for p in sorted(carpeta.iterdir()):
        if re.fullmatch(r"golmodel_(completo|compartible)_\d{8}T\d{6}Z\.parcial", p.name):
            p.unlink(missing_ok=True)
            if not p.with_suffix(".dump").exists():
                manifiesto_de(p).unlink(missing_ok=True)
            print(f"Se borró {p.name}: lo dejó a medias un respaldo que se cortó de golpe.", file=sys.stderr)


@contextlib.contextmanager
def _carpeta_en_uso(carpeta: Path) -> Iterator[None]:
    """Marca la carpeta mientras dura el respaldo; el sistema quita la marca aunque el proceso muera de golpe. Si nadie más la tiene
    marcada, los `.parcial` que haya son de un respaldo que ya no corre."""
    marca = os.open(carpeta, os.O_RDONLY)
    try:
        try:
            fcntl.flock(marca, fcntl.LOCK_EX | fcntl.LOCK_NB)
            solo = True
        except OSError:                                   # hay otro corriendo, o el disco no admite marcas
            solo = False
        if solo:
            _retirar_a_medias(carpeta)
        with contextlib.suppress(OSError):
            fcntl.flock(marca, fcntl.LOCK_SH)
        yield
    finally:
        os.close(marca)


def _origen(url: str) -> str:
    """Distingue de qué base es cada copia sin decir cuál: el manifiesto de una compartible se presta."""
    p = parametros(url)
    lugar = (p.get("host", "").lower(), p.get("hostaddr", ""), p.get("port") or "5432", p["dbname"], p.get("service", ""))
    return hashlib.sha256(os.fsencode("\n".join(lugar))).hexdigest()[:16]


def _origen_de(archivo: Path) -> str | None:
    try:
        return json.loads(manifiesto_de(archivo).read_text(encoding="utf-8"))["origen"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def rotar(carpeta: Path, tipo: str, conservar: int, nuevo: Path | None = None) -> list[Path]:
    """Borra los más viejos de ese tipo, solo entre los archivos que nombró este script. Con `nuevo`, solo los anteriores a él y de su
    misma base: puede haber otro respaldo terminando a la vez."""
    if conservar < 1:
        raise Error("--conservar debe ser 1 o más.")
    propios = sorted(p for p in carpeta.iterdir() if re.fullmatch(rf"golmodel_{tipo}_\d{{8}}T\d{{6}}Z\.dump", p.name))
    if nuevo is not None:
        origen = _origen_de(nuevo)
        propios = [*(p for p in propios if origen and p.name < nuevo.name and _origen_de(p) == origen), nuevo]
    viejos = propios[:-conservar]
    for p in viejos:
        p.unlink(missing_ok=True)
        manifiesto_de(p).unlink(missing_ok=True)
    return viejos


def respaldar(url: str, destino: Path, *, compartible: bool = False, conservar: int = CONSERVAR, ahora: datetime | None = None) -> Path:
    destino = Path(destino).expanduser().resolve()
    if destino == RAIZ or RAIZ in destino.parents:
        raise Error("No se guarda un respaldo dentro del repositorio (es público). Elige otra carpeta con --destino.")
    if conservar < 1:
        raise Error("--conservar debe ser 1 o más.")
    _carpeta_privada(destino)
    with _carpeta_en_uso(destino):
        return _respaldar(url, destino, compartible, conservar, ahora or datetime.now(timezone.utc))


def _respaldar(url: str, destino: Path, compartible: bool, conservar: int, ahora: datetime) -> Path:
    cliente = elegir_cliente(url)
    tipo = "compartible" if compartible else "completo"
    parcial = _apartar(destino, tipo, ahora)
    archivo, entregado = parcial.with_suffix(".dump"), hashlib.sha256()
    try:
        with Sesion(cliente, url) as s:
            s.filas("SET statement_timeout = 0; SET idle_in_transaction_session_timeout = 0;\n"
                    "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
            foto = s.filas("SELECT pg_export_snapshot();")[0][0]
            servidor = mayor_de(s)
            conteos, triggers = contar(s), contar_triggers(s)
            if not conteos:
                raise Error("Esa base no tiene tablas: revisa que la URL sea la de golmodel.")
            privadas = tablas_privadas(s) if compartible else {}
            _volcar(cliente, url, parcial, foto, list(privadas.values()), entregado)
        conteos.update(dict.fromkeys(privadas, 0))
        if huella(parcial) != entregado.hexdigest():      # antes de releerlo: con un byte cambiado, pg_restore puede no terminar nunca
            raise Error("Lo que quedó en el disco no es lo que entregó pg_dump; no se guardó. Revisa el disco y repite el respaldo.")
        trae = filas_del_archivo(cliente, parcial)
        malas = [f"{t}: se contaron {n} y trae {trae.get(t, 0)}" for t, n in conteos.items() if trae.get(t, 0) != n]
        if malas:
            raise Error("El archivo no trae lo que se contó en la base; no se guardó. Repite el respaldo:\n  " + "\n  ".join(malas))
        manifiesto = {
            "creado_en": ahora.isoformat(), "tipo": tipo, "origen": _origen(url), "sha256": entregado.hexdigest(), "bytes": parcial.stat().st_size,
            "postgres_minimo": max(servidor, cliente.mayor),      # un servidor más viejo no entiende el archivo
            "sin_datos": list(privadas), "triggers": triggers, "conteos": conteos,
        }
        with os.fdopen(_abrir_privado(manifiesto_de(archivo)), "w", encoding="utf-8") as f:
            json.dump(manifiesto, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        parcial.replace(archivo)
    except BaseException:
        parcial.unlink(missing_ok=True)
        if not archivo.exists():
            manifiesto_de(archivo).unlink(missing_ok=True)
        raise
    try:
        _asentar(destino)
        rotar(destino, tipo, conservar, archivo)
    except (OSError, Interrumpido, KeyboardInterrupt) as e:
        raise Error(f"La copia nueva sí quedó completa, en {archivo}, pero no se terminó de retirar las viejas. {que_paso(e)}") from None
    return archivo


def _asentar(carpeta: Path) -> None:
    """Que los nombres nuevos lleguen al disco antes de borrar los viejos. No todos los discos lo admiten."""
    with contextlib.suppress(OSError):
        d = os.open(carpeta, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)


# ---------------------------------------------------------------------------------------------------------------- terminal
class Argumentos(argparse.ArgumentParser):
    """argparse repite en sus errores lo que no entendió: si es la URL, se dice dónde va sin repetirla."""

    def parse_args(self, args: Sequence[str] | None = None, namespace: argparse.Namespace | None = None) -> argparse.Namespace:
        args = sys.argv[1:] if args is None else args
        if any(re.search(r"://|password=|:.*@", a) for a in args):
            self.error("la URL no se escribe en la orden, porque quedaría a la vista: usa --pedir-url o la variable de entorno.")
        return super().parse_args(args, namespace)


def leer_url(variable: str, pedir: bool) -> str:
    url = getpass.getpass("URL de la base (no se verá al escribir): ") if pedir else os.environ.get(variable, "")
    if not url.strip():
        raise Error(f"Falta la URL de la base: ponla en {variable} o usa --pedir-url.")
    return url


def que_paso(e: BaseException) -> str:
    """El error en una línea para la persona. El texto de uno inesperado no se muestra: podría traer la URL."""
    if isinstance(e, (Error, OSError)):
        return str(e)
    if isinstance(e, (Interrumpido, KeyboardInterrupt)):
        return "Interrumpido."
    pasos = traceback.extract_tb(e.__traceback__)
    aqui = next((p for p in reversed(pasos) if Path(p.filename).name in ("respaldar.py", "restaurar.py")), pasos[-1])
    return f"Falla inesperada: {type(e).__name__} en {Path(aqui.filename).name}:{aqui.lineno}."


def _interrumpir(*_: object) -> None:
    raise Interrumpido


@contextlib.contextmanager
def errores_claros() -> Iterator[None]:
    """Todo error termina en un mensaje para la persona y código 1."""
    previas = {}
    for s in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(s) is signal.SIG_DFL:         # con nohup, SIGHUP viene apagada y así se queda
            with contextlib.suppress(ValueError):         # solo se puede en el hilo principal
                previas[s] = signal.signal(s, _interrumpir)
    try:
        yield
        return
    except (Interrumpido, KeyboardInterrupt):
        mensaje = "Interrumpido: no se terminó, y lo que estaba a medias se retiró."
    except Exception as e:
        mensaje = que_paso(e)
    finally:
        for s, antes in previas.items():
            signal.signal(s, antes)
    print(f"✗ {mensaje}", file=sys.stderr)
    raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    ap = Argumentos(description="Respalda la base de golmodel (solo lectura).")
    ap.add_argument("--destino", type=Path, default=DESTINO, help=f"carpeta privada, fuera del repo (por defecto {DESTINO})")
    ap.add_argument("--compartible", action="store_true", help="sin los datos de personas (quién entra, IP, códigos)")
    ap.add_argument("--conservar", type=int, default=CONSERVAR, help=f"cuántos de esta base y tipo se quedan (por defecto {CONSERVAR})")
    ap.add_argument("--pedir-url", action="store_true", help="escribir la URL aquí, oculta, en vez de usar DATABASE_URL")
    a = ap.parse_args(argv)
    with errores_claros():
        archivo = respaldar(leer_url("DATABASE_URL", a.pedir_url), a.destino, compartible=a.compartible, conservar=a.conservar)
        try:
            m = json.loads(manifiesto_de(archivo).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise Error(f"{archivo.name} quedó bien, pero otro respaldo más nuevo de la misma base ya la retiró (--conservar).") from None
        print(f"✓ {archivo}\n  {m['bytes'] / 1e6:.1f} MB · {len(m['conteos'])} tablas · {sum(m['conteos'].values()):,} filas")
        if m["sin_datos"]:
            print("  Van vacías: " + ", ".join(m["sin_datos"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
