"""Acceso por persona (2026-11-20): cada quien entra con su código, se registra quién entra y se puede bloquear a una persona
sin tocar a las demás. Aquí se escribe también la bitácora de lo que hace el administrador.

* El administrador (APP_PASSWORD) crea personas: recibe su código para entregarlo (se muestra UNA vez; en la base queda solo su huella
  SHA-256). La persona entra con ese código como «lector» (solo consulta), las veces que haga falta mientras no caduque
  (`usuarios.codigo_dias`); su token lleva su id. Las contraseñas compartidas no caducan.
* Cambiarle el código (`rotar`) deja sin efecto el anterior y cierra las sesiones que abrió con él. Bloquear la deja fuera hasta que se
  reactive. Las dos cosas son inmediatas: cada petición revisa (con caché de segundos) si la sesión sigue valiendo.
* Registro (`accesos_app`): login, intentos fallidos, bloqueos y un latido «sesion» como máximo cada 10 min por persona (con ruta, IP y dispositivo),
  para ver quién y cuándo sin llenar la base: cada persona guarda a lo más `Control.max_hora` filas por hora de cada evento. Registrar NUNCA
  rompe una petición: si la base falla, la petición sigue.
* Bitácora (`acciones_admin`, solo inserción): quién cambió qué y qué había antes. Al revés que el registro, va en la misma transacción que la
  acción: o quedan las dos o ninguna (`anotar_accion`).
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from decimal import Decimal

from psycopg.types.json import Jsonb

from golmodel import db

log = logging.getLogger("golmodel.usuarios")

ALFABETO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"        # sin 0/O, 1/I/L: se dicta y se teclea sin confusiones
LARGO_CODIGO = 12                                    # ≈ 59 bits: no se adivina ni se fuerza
ESPERA_S = db.CONEXION_S                             # lo más que `Control` espera a la base en cada paso: corre antes de atender la petición


def generar_codigo() -> str:
    c = "".join(secrets.choice(ALFABETO) for _ in range(LARGO_CODIGO))
    return "-".join(c[i:i + 4] for i in range(0, LARGO_CODIGO, 4))


def normalizar(codigo: str) -> str:
    return re.sub(r"[\s-]", "", str(codigo or "")).upper()


def huella(codigo: str) -> str:
    return hashlib.sha256(("golmodelv2|codigo|" + normalizar(codigo)).encode()).hexdigest()


def dispositivo_corto(ua: str | None) -> str:
    u = (ua or "").lower()
    if not u:
        return "?"
    so = next((n for k, n in (("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"), ("windows", "Windows"),
                              ("macintosh", "Mac"), ("linux", "Linux")) if k in u), "otro")
    nav = next((n for k, n in (("edg/", "Edge"), ("chrome", "Chrome"), ("safari", "Safari"), ("firefox", "Firefox")) if k in u), "")
    return f"{so} {nav}".strip()


def ip_cliente(reenviada: str, conexion: str, proxies: int | None) -> str:
    """Dirección de quien entra. `reenviada` es X-Forwarded-For completa y `conexion` la dirección de la conexión con la app.
    `proxies` (acceso.proxies_confiables) dice cuántos valores del final agregó la plataforma: el primero de ellos es la dirección buena; si no
    está o no es una IP, vale la de la conexión. None: aún sin medir, se guarda el primer valor (sirve para el registro, no para el freno)."""
    partes = [p.strip() for p in reenviada.split(",")]
    if proxies is None:
        return partes[0] or conexion
    if 0 < proxies <= len(partes):
        try:
            d = ipaddress.ip_address(partes[-proxies])
            return str(getattr(d, "ipv4_mapped", None) or d)
        except ValueError:
            pass
    return conexion


# ---------------------------------------------------------------------------------------------------------------- base de datos
def crear(conn, nombre: str, nota: str | None = None, dias: int = 90) -> dict:
    """Crea la persona y devuelve su código en claro (única vez), que vale `dias`. ValueError si el nombre no sirve o ya existe."""
    nombre = " ".join(str(nombre or "").split())
    if not 2 <= len(nombre) <= 60:
        raise ValueError("El nombre debe tener entre 2 y 60 caracteres.")
    codigo = generar_codigo()
    r = conn.execute("""INSERT INTO usuarios_app (nombre, codigo_hash, nota, codigo_caduca_en)
                        VALUES (%s, %s, %s, now() + make_interval(days => %s)) ON CONFLICT DO NOTHING RETURNING id, codigo_caduca_en""",
                     (nombre, huella(codigo), (nota or "").strip()[:200] or None, dias)).fetchone()
    if r is None:
        raise ValueError("Ya existe una persona con ese nombre.")
    return {"id": r["id"], "nombre": nombre, "codigo": codigo, "codigo_caduca_en": r["codigo_caduca_en"]}


def rotar(conn, uid: int, dias: int = 90) -> dict | None:
    """Le da a la persona un código nuevo, que vale `dias`: el anterior deja de servir y se cierran sus sesiones. Devuelve el código en claro
    (única vez) y en `antes` cuándo caducaba el anterior; None si la persona no existe. Si estaba bloqueada, sigue bloqueada."""
    # Primero el candado de la fila: la hora se toma cuando ya nadie está entrando con el código anterior (`entrar`).
    antes = conn.execute("SELECT codigo_caduca_en FROM usuarios_app WHERE id = %s FOR UPDATE", (uid,)).fetchone()
    if antes is None:
        return None
    codigo = generar_codigo()
    # El token guarda su hora sin fracciones: valen los emitidos desde el segundo siguiente al cambio. Con otro cambio en ese mismo
    # segundo, uno más.
    r = conn.execute("""UPDATE usuarios_app SET codigo_hash = %s, codigo_caduca_en = now() + make_interval(days => %s),
                               tokens_desde = greatest(date_trunc('second', clock_timestamp()), tokens_desde) + interval '1 second'
                        WHERE id = %s RETURNING id, nombre, bloqueado, codigo_caduca_en""", (huella(codigo), dias, uid)).fetchone()
    return {**r, "codigo": codigo, "antes": antes}


def entrar(conn, codigo: str) -> dict | None:
    """La persona dueña del código (aunque esté bloqueada o el código haya caducado: quien llama decide) o None.
    `emitido` es la hora que lleva su token: la de la base, y nunca anterior a `tokens_desde`. La fila queda apartada hasta que se cierre la
    transacción, para que un cambio de código no se cruce con quien está entrando."""
    if len(normalizar(codigo)) != LARGO_CODIGO:
        return None
    return conn.execute("""SELECT id, nombre, bloqueado, codigo_caduca_en <= now() AS caducado,
                                  extract(epoch FROM greatest(clock_timestamp(), tokens_desde))::float8 AS emitido
                           FROM usuarios_app WHERE codigo_hash = %s FOR SHARE""", (huella(codigo),)).fetchone()


def listar(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("""
        SELECT u.id, u.nombre, u.nota, u.bloqueado, u.creado_en, u.bloqueado_en, u.ultimo_acceso, u.codigo_caduca_en,
               greatest(0, ceil(extract(epoch FROM u.codigo_caduca_en - now()) / 86400))::int AS codigo_dias,
               (SELECT count(*) FROM accesos_app a WHERE a.usuario_id = u.id AND a.evento IN ('login', 'sesion')
                  AND a.ts > now() - interval '7 days') AS accesos_7d
        FROM usuarios_app u ORDER BY u.bloqueado, u.ultimo_acceso DESC NULLS LAST, u.nombre""").fetchall()]


def bloquear(conn, uid: int, valor: bool) -> dict | None:
    """Bloquea o reactiva. `antes` dice si estaba bloqueada; None si la persona no existe."""
    return conn.execute("""UPDATE usuarios_app u SET bloqueado = %s, bloqueado_en = CASE WHEN %s THEN now() ELSE NULL END
                           FROM (SELECT id, bloqueado FROM usuarios_app WHERE id = %s FOR UPDATE) a
                           WHERE u.id = a.id RETURNING u.id, u.nombre, u.bloqueado, a.bloqueado AS antes""",
                        (bool(valor), bool(valor), uid)).fetchone()


def _a_json(valor) -> str:
    return json.dumps(valor, ensure_ascii=False, default=lambda v: float(v) if isinstance(v, Decimal) else str(v))


def anotar_accion(conn, accion: str, objeto: str, antes: dict | None = None, despues: dict | None = None, *, actor: str,
                  ip: str | None = None, dispositivo: str | None = None) -> None:
    """Deja en la bitácora quién hizo qué y qué había antes. Usa la conexión de la acción y no confirma: la fila queda si queda la acción. Un
    error sube a quien llama, para que la acción tampoco quede. Nunca recibe códigos, contraseñas, tokens ni sus huellas."""
    conn.execute("INSERT INTO acciones_admin (actor, ip, dispositivo, accion, objeto, antes, despues) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                 (actor[:80], (ip or "")[:64] or None, (dispositivo or "")[:80] or None, accion, objeto,
                  *(None if x is None else Jsonb(x, dumps=_a_json) for x in (antes, despues))))


def acciones(conn, limite: int = 100) -> list[dict]:
    """La bitácora, de lo más reciente a lo más viejo."""
    return [dict(r) for r in conn.execute("""SELECT id, hecho_en, actor, ip, dispositivo, accion, objeto, antes, despues FROM acciones_admin
                                             ORDER BY id DESC LIMIT %s""", (max(1, min(int(limite), 500)),)).fetchall()]


def registrar(conn, quien: str, evento: str, uid: int | None = None, ruta: str | None = None,
              ip: str | None = None, dispositivo: str | None = None) -> None:
    conn.execute("INSERT INTO accesos_app (usuario_id, quien, evento, ruta, ip, dispositivo) VALUES (%s, %s, %s, %s, %s, %s)",
                 (uid, quien[:80], evento, (ruta or "")[:120] or None, (ip or "")[:64] or None, (dispositivo or "")[:80] or None))
    if uid is not None and evento in ("login", "sesion"):
        conn.execute("UPDATE usuarios_app SET ultimo_acceso = now() WHERE id = %s", (uid,))


def recientes(conn, limite: int = 100, uid: int | None = None) -> list[dict]:
    limite = max(1, min(int(limite), 500))
    return [dict(r) for r in conn.execute(
        """SELECT ts, quien, evento, ruta, ip, dispositivo, usuario_id FROM accesos_app
           WHERE (%s::int IS NULL OR usuario_id = %s) ORDER BY ts DESC, id DESC LIMIT %s""", (uid, uid, limite)).fetchall()]


# ---------------------------------------------------------------------------------------------------------------- por petición
class Control:
    """Estado en memoria del proceso: caché de «¿sigue valiendo la sesión de esta persona?» y freno del registro (latidos y tope de filas por hora)."""

    def __init__(self, dsn: str | None, ttl: float = 15.0, latido_s: float = 600.0, reloj=time.time, max_hora: int = 60):
        self.dsn, self.ttl, self.latido_s, self.reloj, self.max_hora = dsn, ttl, latido_s, reloj, max_hora
        self._estado: dict[int, tuple[float, dict | None]] = {}                  # persona → (cuándo se leyó, su fila)
        self._cambios = 0                                                        # cuántas veces se ha invalidado
        self._ultimo: dict[str, float] = {}                                      # última fila de cada persona/dispositivo en la hora pasada
        self._filas: dict[tuple[str, str], deque[float]] = {}                    # (evento, quien) → horas de sus últimas `max_hora` filas
        self._omitidas: set[tuple[str, str]] = set()
        self._candado = threading.Lock()

    def _conectar(self):
        return db.conectar(self.dsn, sentencia_s=ESPERA_S, candado_s=ESPERA_S)

    def invalidar(self, uid: int | None = None) -> None:
        """Lo guardado de esa persona (o de todas) ya no vale. Se llama después de confirmar el cambio en la base."""
        with self._candado:
            self._cambios += 1
            if uid is None:
                self._estado.clear()
            else:
                self._estado.pop(uid, None)

    def activa(self, uid: int, emitido: int | None = None) -> tuple[bool, str]:
        """(¿vale su sesión?, nombre). `emitido`: el segundo en que se creó el token (`acceso.emitido_en`)."""
        motivo, nombre = self.motivo(uid, emitido)
        return motivo is None, nombre

    def motivo(self, uid: int, emitido: int | None = None) -> tuple[str | None, str]:
        """(por qué no vale la sesión de esa persona, nombre): 'bloqueado', 'codigo_nuevo', 'caducado', o None si vale."""
        try:
            f = self._persona(uid)
        except Exception:                                                        # noqa: BLE001
            log.warning("acceso: no se pudo revisar a la persona %s", uid, exc_info=True)
            return None, "?"
        if f is None or f["bloqueado"]:
            return "bloqueado", f["nombre"] if f else "?"
        if emitido is not None and f["desde"] is not None and emitido < f["desde"]:
            return "codigo_nuevo", f["nombre"]
        return "caducado" if f["caducado"] else None, f["nombre"]

    def _persona(self, uid: int) -> dict | None:
        """Su fila, leída hace menos de `ttl` segundos. Si la base no responde vale la última conocida; si no hay ninguna, el error sube."""
        ahora, c, cambios = self.reloj(), self._estado.get(uid), self._cambios
        if c and ahora - c[0] < self.ttl:
            return c[1]
        try:
            conn = self._conectar()
            try:
                f = conn.execute("""SELECT nombre, bloqueado, codigo_caduca_en <= now() AS caducado, extract(epoch FROM tokens_desde)::float8 AS desde
                                    FROM usuarios_app WHERE id = %s""", (uid,)).fetchone()
            finally:
                conn.close()
        except Exception:
            if c is None:
                raise
            log.warning("acceso: no se pudo revisar a la persona %s", uid, exc_info=True)
            return c[1]
        with self._candado:
            if cambios == self._cambios:                                         # si cambió algo mientras se leía, la próxima petición lee de nuevo
                self._estado[uid] = (ahora, f)
        return f

    def _apartar(self, quien: str, evento: str, clave: str, ahora: float, cada: float | None) -> bool:
        """¿Se guarda esta fila? Si sí, la cuenta desde ya: dos peticiones a la vez no pasan del tope."""
        with self._candado:
            if cada and ahora - self._ultimo.get(clave, 0.0) < cada:
                return False
            filas = self._filas.setdefault((evento, quien), deque(maxlen=self.max_hora))
            if len(filas) == self.max_hora and ahora - filas[0] < 3600:
                if (evento, quien) not in self._omitidas:
                    self._omitidas.add((evento, quien))
                    log.warning("acceso: %d filas «%s» de %s en una hora; las siguientes no se guardan", self.max_hora, evento, quien)
                return False
            self._omitidas.discard((evento, quien))
            filas.append(ahora)
            self._ultimo = {k: t for k, t in self._ultimo.items() if ahora - t < 3600}
            self._ultimo[clave] = ahora
            return True

    def anotar(self, quien: str, evento: str, uid: int | None = None, ruta: str | None = None,
               ip: str | None = None, dispositivo: str | None = None, cada: float | None = None) -> None:
        """Guarda un acceso. Con `cada` (segundos, hasta una hora) se omite si esa misma persona/dispositivo ya quedó anotada hace menos.
        Pasadas `max_hora` filas de la misma persona y evento en una hora, las demás se omiten."""
        clave = f"{evento}|{quien}|{dispositivo}|{ip}"
        ahora = self.reloj()
        if not self._apartar(quien, evento, clave, ahora, cada):
            return
        try:
            conn = self._conectar()
            try:
                with conn.transaction():                                         # la conexión es de aquí y está recién abierta: al salir queda guardado
                    registrar(conn, quien, evento, uid, ruta, ip, dispositivo)
            finally:
                conn.close()
        except Exception:                                                        # noqa: BLE001
            with self._candado:                                                  # no quedó guardada: no ocupa lugar
                self._ultimo.pop(clave, None)
                if ahora in (filas := self._filas[(evento, quien)]):
                    filas.remove(ahora)
            log.warning("acceso: no se pudo registrar %s de %s", evento, quien, exc_info=True)

    def latido(self, quien: str, uid: int | None, ruta: str, ip: str | None, dispositivo: str | None) -> None:
        self.anotar(quien, "sesion", uid, ruta, ip, dispositivo, cada=self.latido_s)
