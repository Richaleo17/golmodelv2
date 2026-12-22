"""Acceso a la app: contraseña con dos roles y "recordarme" con token firmado.

* admin  (APP_PASSWORD)        : todo, incluidos actualizar, capturar cuotas y resolver nombres.
* lector (APP_VIEWER_PASSWORD) : solo consulta (ideal para compartir con un amigo).

Sin contraseña la app solo se permite si escucha únicamente en la computadora local
(UI_BIND=127.0.0.1). Si está abierta a la red y no hay contraseña, NO muestra nada.
La regla completa (qué modo toca en cada entorno) está en `api/seguridad.py::modo`: la API y la pantalla usan esa.
Los tokens se firman con una llave que mezcla APP_SECRET y las dos contraseñas: cambiar cualquiera cierra las sesiones.
Las comparaciones usan hmac.compare_digest (tiempo constante) y los intentos fallidos
se limitan: 5 en 10 minutos bloquean 5 minutos.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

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


def validar_token(token: str | None, sec: bytes, ahora: float | None = None) -> str | None:
    r = leer_token(token, sec, ahora)
    return r[0] if r else None


@dataclass
class Limitador:
    """Freno a la adivinanza de contraseñas (global: una sola app)."""

    max_fallos: int = 5
    ventana_s: int = 600
    bloqueo_s: int = 300
    _fallos: list[float] = field(default_factory=list)
    _hasta: float = 0.0

    def bloqueado(self, ahora: float | None = None) -> float:
        """Segundos que faltan para poder intentar de nuevo (0 = libre)."""
        ahora = time.time() if ahora is None else ahora
        return max(0.0, self._hasta - ahora)

    def fallo(self, ahora: float | None = None) -> None:
        ahora = time.time() if ahora is None else ahora
        self._fallos = [t for t in self._fallos if ahora - t <= self.ventana_s] + [ahora]
        if len(self._fallos) >= self.max_fallos:
            self._hasta = ahora + self.bloqueo_s
            self._fallos = []

    def exito(self) -> None:
        self._fallos = []
