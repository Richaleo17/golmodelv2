"""Protección de la API para el acceso desde el celular (PWA): contraseña con DOS ROLES, reutilizando `golmodel.acceso`.

* Modo `abierto` (sin contraseñas y escuchando solo en la computadora local, `UI_BIND=127.0.0.1`): la API funciona como siempre (desarrollo, tests).
* Modo `login` (hay `APP_PASSWORD`): toda ruta que no sea pública exige `Authorization: Bearer <token>`; el token lo emite `POST /auth/login`. El rol `lector` solo puede
  consultar (GET/HEAD/OPTIONS): cualquier otro método devuelve 403, aunque alguien manipule la pantalla.
* Modo `sin_clave` (abierta a la red SIN contraseña), `config_invalida` (contraseña de lector sin contraseña de administrador) y `sin_secreto` (`APP_SECRET` con
  menos de 16 caracteres o, en Render, sin definir): nada se sirve (503). Fail-closed.
* En Render (la plataforma define `RENDER`) la app siempre está abierta a la red, diga lo que diga `UI_BIND`; fuera de Render, sin `UI_BIND`, solo local.

La pantalla de Streamlit (`ui/app.py`) decide con la misma función `modo`.

Públicas: `/salud`, `/auth/*` y la PWA estática (`/app/...`, que no contiene datos). Los datos siempre pasan por el candado.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import Request

from golmodel import acceso, usuarios
from golmodel.config import config

log = logging.getLogger("golmodel.acceso")

PUBLICAS = {"/", "/salud", "/_stcore/health", "/auth/login", "/auth/estado"}
MIN_SECRETO = 16                                     # caracteres de APP_SECRET, el mismo mínimo que DIAG_TOKEN
_DONDE = "(en Render, en Environment del servicio; en tu computadora, en el archivo .env) y reinicia"
MENSAJE_MODO = {
    "sin_clave": f"La app está abierta a la red pero no tiene contraseña: define APP_PASSWORD {_DONDE}.",
    "config_invalida": f"Hay APP_VIEWER_PASSWORD pero falta APP_PASSWORD: define también la contraseña de administrador {_DONDE}.",
    "sin_secreto": f"Falta APP_SECRET, la llave que firma las sesiones, o tiene menos de {MIN_SECRETO} caracteres: define una larga y al azar {_DONDE}.",
}
# Por qué ya no vale la sesión, o el código, de una persona (`usuarios.Control.motivo`): qué pasó y qué hacer.
MENSAJE_PERSONA = {
    "bloqueado": "Tu acceso fue bloqueado por el administrador.",
    "codigo_nuevo": "Tienes un código nuevo y tu sesión anterior se cerró. Entra con el nuevo; si no lo tienes, pídelo a quien administra la app.",
    "caducado": "Tu código de acceso caducó. Pide uno nuevo a quien administra la app: tu acceso sigue ahí, solo cambia el código.",
}
METODOS_LECTURA = {"GET", "HEAD", "OPTIONS"}


def es_publica(ruta: str) -> bool:
    return ruta in PUBLICAS or ruta == "/app" or ruta.startswith("/app/")


def modo(env: Mapping[str, str]) -> str:
    """'abierto' | 'login' | los modos de `MENSAJE_MODO`, en los que no se sirve nada."""
    en_render = bool(env.get("RENDER"))
    admin, lector = acceso.claves_desde_env(env)
    m = acceso.modo_acceso(admin, lector, "0.0.0.0" if en_render else env.get("UI_BIND", "127.0.0.1"))
    largo = len(acceso.app_secret(env))
    return "sin_secreto" if m == "login" and largo < MIN_SECRETO and (en_render or largo) else m


def proxies_confiables(env: Mapping[str, str]) -> int | None:
    """Cuántos proxies agregan una dirección a X-Forwarded-For delante de la app en Render. None: sin medir, o fuera de Render."""
    return config()["acceso"]["proxies_confiables"] if env.get("RENDER") else None


def ip(request: Request, env: Mapping[str, str]) -> str:
    """Dirección de quien hace la petición, según los proxies que hay delante de la app. La usan el freno de acceso, el registro y la bitácora."""
    return usuarios.ip_cliente(",".join(request.headers.getlist("x-forwarded-for")), request.client.host if request.client else "",
                               proxies_confiables(env))


def quien(request: Request, env: Mapping[str, str]) -> dict[str, str]:
    """Quién hace la petición, para la bitácora (`usuarios.anotar_accion`). El actor es el rol: todo administrador entra con la misma contraseña."""
    return {"actor": request.state.rol, "ip": ip(request, env), "dispositivo": usuarios.dispositivo_corto(request.headers.get("user-agent"))}


def avisar_proxies(reenviadas: list[str], env: Mapping[str, str]) -> None:
    """Mientras falte medir `acceso.proxies_confiables`, cada entrada del administrador en Render deja en el log cuántas direcciones trae su
    petición (nunca cuáles). Cómo se usa: docs/operacion.md, sección 14."""
    if env.get("RENDER") and proxies_confiables(env) is None:
        n = sum(1 for p in ",".join(reenviadas).split(",") if p.strip())
        log.warning("acceso: la entrada del administrador llegó con %d direcciones reenviadas; falta definir acceso.proxies_confiables", n)


def token_de(authorization: str | None) -> str | None:
    return authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else None


def decidir(metodo: str, ruta: str, authorization: str | None, env: Mapping[str, str]) -> tuple[int | None, str | None, str | None]:
    """(status_de_error | None, detalle | None, rol | None). Función pura: el middleware solo la aplica."""
    m = modo(env)
    if es_publica(ruta):
        return None, None, None
    if m == "abierto":
        return None, None, acceso.ADMIN
    if m != "login":
        return 503, MENSAJE_MODO[m], None
    admin, lector = acceso.claves_desde_env(env)
    rol = acceso.validar_token(token_de(authorization), acceso.secreto(admin, lector, env))
    if rol is None:
        return 401, "No autenticado: inicia sesión.", None
    if rol != acceso.ADMIN and (metodo.upper() not in METODOS_LECTURA or ruta.startswith("/admin")):
        return 403, "Solo el administrador puede hacer esto.", rol
    return None, None, rol


def identidad(authorization: str | None, env: Mapping[str, str]) -> tuple[str, int | None] | None:
    """(rol, uid) del token de la petición (uid solo si la persona entró con su código propio). None si no hay token válido."""
    admin, lector = acceso.claves_desde_env(env)
    return acceso.leer_token(token_de(authorization), acceso.secreto(admin, lector, env))


limitador = acceso.Limitador()
