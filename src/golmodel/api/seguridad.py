"""Protección de la API para el acceso desde el celular (PWA): contraseña con DOS ROLES, reutilizando `golmodel.acceso`.

* Modo `abierto` (sin contraseñas y escuchando solo en la computadora local, `UI_BIND=127.0.0.1`): la API funciona como siempre (desarrollo, tests).
* Modo `login` (hay `APP_PASSWORD`): toda ruta que no sea pública exige `Authorization: Bearer <token>`; el token lo emite `POST /auth/login`. El rol `lector` solo puede
  consultar (GET/HEAD/OPTIONS): cualquier otro método devuelve 403, aunque alguien manipule la pantalla.
* Modo `sin_clave` (abierta a la red SIN contraseña), `config_invalida` (contraseña de lector sin contraseña de administrador) y `sin_secreto` (en Render, sin
  `APP_SECRET`): nada se sirve (503). Fail-closed.
* En Render (la plataforma define `RENDER`) la app siempre está abierta a la red, diga lo que diga `UI_BIND`; fuera de Render, sin `UI_BIND`, solo local.

La pantalla de Streamlit (`ui/app.py`) decide con la misma función `modo`.

Públicas: `/salud`, `/auth/*` y la PWA estática (`/app/...`, que no contiene datos). Los datos siempre pasan por el candado.
"""
from __future__ import annotations

from collections.abc import Mapping

from golmodel import acceso

PUBLICAS = {"/", "/salud", "/_stcore/health", "/auth/login", "/auth/estado"}
_DONDE = "(en Render, en Environment del servicio; en tu computadora, en el archivo .env) y reinicia"
MENSAJE_MODO = {
    "sin_clave": f"La app está abierta a la red pero no tiene contraseña: define APP_PASSWORD {_DONDE}.",
    "config_invalida": f"Hay APP_VIEWER_PASSWORD pero falta APP_PASSWORD: define también la contraseña de administrador {_DONDE}.",
    "sin_secreto": "Falta APP_SECRET, la llave que firma las sesiones: en Render, en Environment del servicio, agrégala con un valor largo al azar, "
                   "guarda y vuelve a desplegar.",
}
METODOS_LECTURA = {"GET", "HEAD", "OPTIONS"}


def es_publica(ruta: str) -> bool:
    return ruta in PUBLICAS or ruta == "/app" or ruta.startswith("/app/")


def modo(env: Mapping[str, str]) -> str:
    """'abierto' | 'login' | los modos de `MENSAJE_MODO`, en los que no se sirve nada."""
    en_render = bool(env.get("RENDER"))
    admin, lector = acceso.claves_desde_env(env)
    m = acceso.modo_acceso(admin, lector, "0.0.0.0" if en_render else env.get("UI_BIND", "127.0.0.1"))
    return "sin_secreto" if m == "login" and en_render and not acceso.app_secret(env) else m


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
    token = authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else None
    rol = acceso.validar_token(token, acceso.secreto(admin, lector, env))
    if rol is None:
        return 401, "No autenticado: inicia sesión.", None
    if rol != acceso.ADMIN and (metodo.upper() not in METODOS_LECTURA or ruta.startswith("/admin")):
        return 403, "Solo el administrador puede hacer esto.", rol
    return None, None, rol


def identidad(authorization: str | None, env: Mapping[str, str]) -> tuple[str, int | None] | None:
    """(rol, uid) del token de la petición (uid solo si la persona entró con su código propio). None si no hay token válido."""
    admin, lector = acceso.claves_desde_env(env)
    token = authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else None
    return acceso.leer_token(token, acceso.secreto(admin, lector, env))


limitador = acceso.Limitador()
