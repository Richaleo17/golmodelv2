"""Acceso a la app: contraseña con dos roles y "recordarme" con token firmado.

* admin  (APP_PASSWORD)        : todo, incluidos actualizar, capturar cuotas y resolver nombres.
* lector (APP_VIEWER_PASSWORD) : solo consulta (ideal para compartir con un amigo).

Sin contraseña la app solo se permite si escucha únicamente en la computadora local
(UI_BIND=127.0.0.1). Si está abierta a la red y no hay contraseña, NO muestra nada.
La regla completa (qué modo toca en cada entorno) está en `api/seguridad.py::modo`: la API y la pantalla usan esa.
Los tokens se firman con una llave que mezcla APP_SECRET y las dos contraseñas: cambiar cualquiera cierra las sesiones.
Las comparaciones usan hmac.compare_digest (tiempo constante) y los intentos fallidos
se limitan por conexión (`Limitador`, freno en memoria de cada proceso): 5 en 10 minutos bloquean 5 minutos.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

log = logging.getLogger("golmodel.acceso")

ADMIN, LECTOR = "admin", "lector"
DIAS_TOKEN = 30
HOSTS_LOCALES = {"127.0.0.1", "localhost", "::1"}
_ALEATORIO = secrets.token_hex(32)      # sustituye a APP_SECRET si falta: vive en este proceso, así que reiniciar cierra las sesiones


def claves_desde_env(env: Mapping[str, str]) -> tuple[str, str]:
    return env.get("APP_PASSWORD", "").strip(), env.get("APP_VIEWER_PASSWORD", "").strip()


def modo_acceso(admin: str, lector: str, bind: str) -> str:
    """'abierto' | 'login' | 'sin_clave' (abierta a la red sin contraseña) | 'config_invalida'."""
    if not admin and not lector:
        return "abierto" if bind.strip() in HOSTS_LOCALES else "sin_clave"
    if not admin:
        return "config_invalida"          # contraseña de lector sin contraseña de administrador
    return "login"


def verificar(clave: str, admin: str, lector: str) -> str | None:
    c = clave.encode()
    es_admin = bool(admin) and hmac.compare_digest(c, admin.encode())
    es_lector = bool(lector) and hmac.compare_digest(c, lector.encode())
    return ADMIN if es_admin else (LECTOR if es_lector else None)


def app_secret(env: Mapping[str, str]) -> str:
    """APP_SECRET, o "" si falta (en blanco cuenta como ausente)."""
    return env.get("APP_SECRET", "").strip()


def secreto(admin: str, lector: str, env: Mapping[str, str]) -> bytes:
    """Llave de los tokens. Cambiar cualquier contraseña (o APP_SECRET) invalida los tokens ya emitidos.
    Dos procesos solo comparten llave si comparten APP_SECRET."""
    return hashlib.sha256(json.dumps(["golmodelv2", app_secret(env) or _ALEATORIO, admin, lector]).encode()).digest()


def _firma(sec: bytes, rol: str, exp: int, uid: int | None = None) -> str:
    base = f"{rol}.{exp}" if uid is None else f"{rol}.{exp}.u{uid}"
    return hmac.new(sec, base.encode(), hashlib.sha256).hexdigest()[:32]


def crear_token(rol: str, sec: bytes, ahora: float | None = None, dias: int = DIAS_TOKEN, uid: int | None = None) -> str:
    """Sin `uid` (admin y lector compartido): `rol.exp.firma`. Con `uid` (persona con código propio): `rol.exp.uid.firma`."""
    exp = int((ahora if ahora is not None else time.time()) + dias * 86400)
    if uid is None:
        return f"{rol}.{exp}.{_firma(sec, rol, exp)}"
    return f"{rol}.{exp}.{int(uid)}.{_firma(sec, rol, exp, int(uid))}"


def leer_token(token: str | None, sec: bytes, ahora: float | None = None) -> tuple[str, int | None] | None:
    """(rol, uid | None) si el token es válido y no venció; None si no."""
    partes = (token or "").split(".")
    try:
        if len(partes) == 3:
            rol, exp_txt, firma = partes
            uid = None
        elif len(partes) == 4:
            rol, exp_txt, uid_txt, firma = partes
            uid = int(uid_txt)
        else:
            return None
        exp = int(exp_txt)
    except ValueError:
        return None
    if rol not in (ADMIN, LECTOR) or (uid is not None and rol == ADMIN):
        return None
    if not hmac.compare_digest(firma.encode(errors="replace"), _firma(sec, rol, exp, uid).encode()):      # en bytes: la firma recibida puede traer cualquier carácter
        return None
    return (rol, uid) if (ahora if ahora is not None else time.time()) <= exp else None


def emitido_en(token: str) -> int:
    """El segundo en que se creó un token que ya pasó por `leer_token`. Sale de su vencimiento: si cambia DIAS_TOKEN, los emitidos antes del
    cambio darían otra hora, y las sesiones que cerró un código nuevo podrían volver a valer."""
    return int(token.split(".")[1]) - DIAS_TOKEN * 86400


def validar_token(token: str | None, sec: bytes, ahora: float | None = None) -> str | None:
    r = leer_token(token, sec, ahora)
    return r[0] if r else None


def sujeto_freno(ip: str, proxies: int | None) -> str:
    """A quién se le cuentan los intentos de entrar: la dirección de quien entra, o su red /64 en IPv6 (lo que recibe una sola conexión).
    Sin `proxies` (acceso.proxies_confiables sin definir) la dirección no está confirmada y todos comparten una cuenta: ""."""
    if proxies is None:
        return ""
    try:
        d = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    return str(ipaddress.ip_network((d.packed, 64), strict=False)) if d.version == 6 else str(d)


@dataclass(eq=False)
class Intento:
    """Un intento de entrar. Con `espera` > 0 no se admitió (faltan esos segundos); si se admitió, ocupa un lugar del freno hasta resolverse."""

    sujeto: str
    ts: float
    espera: float = 0.0
    resuelto: bool = False


@dataclass(eq=False)
class _Cuenta:
    fallos: list[float] = field(default_factory=list)
    en_curso: list[Intento] = field(default_factory=list)
    hasta: float = 0.0
    visto: float = 0.0


@dataclass(eq=False)
class Limitador:
    """Freno de intentos de entrar, con una cuenta por sujeto (`sujeto_freno`).

    Uso: `reservar` antes de revisar la clave y después `exito` o `fallo` con ese mismo intento. Todo ocurre bajo candado, así que nunca se
    revisan más de `max_fallos` claves por ventana, aunque lleguen juntas. `exito` devuelve solo su lugar: los fallos caducan con la ventana.
    El total de fallos entre todos los sujetos (`aviso_total`) solo se escribe en el log; no bloquea a nadie."""

    max_fallos: int = 5
    ventana_s: int = 600
    bloqueo_s: int = 300
    max_sujetos: int = 10_000
    aviso_total: int = 60
    _cuentas: dict[str, _Cuenta] = field(default_factory=dict, repr=False)       # en orden de uso: la más reciente al final
    _candado: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _ultimos: deque[float] = field(init=False, repr=False)
    _avisado: float = field(default=float("-inf"), repr=False)

    def __post_init__(self):
        self._ultimos = deque(maxlen=self.aviso_total)

    def _cuenta(self, sujeto: str, ahora: float) -> _Cuenta:
        """La cuenta del sujeto, al día. Retira las vencidas y, si no caben, la que lleva más tiempo sin usarse. Con el candado tomado."""
        c = self._cuentas.pop(sujeto, None) or _Cuenta()
        c.fallos = [t for t in c.fallos if ahora - t <= self.ventana_s]
        c.en_curso = [i for i in c.en_curso if ahora - i.ts <= self.ventana_s]
        c.visto = max(c.visto, ahora)
        self._cuentas[sujeto] = c
        while (k := next(iter(self._cuentas))) != sujeto and (
                len(self._cuentas) > self.max_sujetos or ahora - self._cuentas[k].visto > max(self.ventana_s, self.bloqueo_s)):
            del self._cuentas[k]
        return c

    def bloqueado(self, sujeto: str = "", ahora: float | None = None) -> float:
        """Segundos que le faltan al sujeto para poder intentar de nuevo (0 = libre)."""
        ahora = time.time() if ahora is None else ahora
        with self._candado:
            c = self._cuentas.get(sujeto)
            return max(0.0, c.hasta - ahora) if c else 0.0

    def reservar(self, sujeto: str = "", ahora: float | None = None) -> Intento:
        """Aparta un lugar para revisar UNA clave. Si no hay, el intento vuelve con `espera` > 0 y la clave no se revisa."""
        ahora = time.time() if ahora is None else ahora
        with self._candado:
            c = self._cuenta(sujeto, ahora)
            espera = max(0.0, c.hasta - ahora)
            if not espera and len(c.fallos) + len(c.en_curso) >= self.max_fallos:
                espera = 1.0                          # los lugares están ocupados por intentos que aún se revisan
            i = Intento(sujeto, ahora, espera, resuelto=espera > 0)
            if not i.resuelto:
                c.en_curso.append(i)
            return i

    def fallo(self, intento: Intento | None = None, ahora: float | None = None) -> None:
        """El intento falló: su lugar pasa a ser un fallo. Si ya estaba resuelto no cambia nada. Sin intento, cuenta para el sujeto común."""
        ahora = time.time() if ahora is None else ahora
        avisar = False
        with self._candado:
            if intento is None:
                intento = Intento("", ahora)
            if intento.resuelto:
                return
            c = self._resolver(intento, ahora)
            c.fallos.append(ahora)
            if len(c.fallos) >= self.max_fallos:
                c.hasta = ahora + self.bloqueo_s
                c.fallos = []
            self._ultimos.append(ahora)
            if len(self._ultimos) == self.aviso_total and ahora - self._ultimos[0] <= self.ventana_s < ahora - self._avisado:
                self._avisado, avisar = ahora, True
        if avisar:
            log.warning("acceso: %d intentos fallidos en %d min entre todas las conexiones", self.aviso_total, self.ventana_s // 60)

    def exito(self, intento: Intento) -> None:
        """El intento entró: devuelve solo su lugar. Los fallos anteriores siguen contando hasta que pase la ventana."""
        with self._candado:
            if not intento.resuelto:
                self._resolver(intento, intento.ts)

    def _resolver(self, intento: Intento, ahora: float) -> _Cuenta:
        intento.resuelto = True
        c = self._cuenta(intento.sujeto, ahora)
        c.en_curso = [i for i in c.en_curso if i is not intento]
        return c
