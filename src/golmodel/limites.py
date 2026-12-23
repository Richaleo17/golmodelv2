"""Límites de entrada y errores de la API y de diag: tope de tamaño del cuerpo, 422 sin la entrada recibida, 503 si la base tarda de más y 500 con
número de incidente.

* `LimiteCuerpo` cuenta los bytes que llegan (no lo que diga `Content-Length`) y al pasar el tope responde 413 sin leer más. El tope general vale para
  toda ruta que no esté en `por_ruta`: una ruta nueva, o escrita de otra forma, queda con el más estricto. Topes en `config.yaml` → `api.max_cuerpo_kb`.
* `Ruta` es la clase de TODAS las rutas: antes de atender la petición revisa, ya con su tipo, cada texto y cada entero que llega por la ruta, la
  consulta o el cuerpo, y responde 422 si PostgreSQL no lo puede guardar ni buscar. Las rutas de `@app.…` la toman de `app.router.route_class`; un
  `APIRouter` conserva la suya al unirlo con `include_router`, así que se crea con `APIRouter(route_class=limites.Ruta)`. Una prueba
  (`tests/test_api_limites.py`) falla si alguna ruta de la API o de diag no usa esta clase. También hace que una dependencia con `yield`, como la
  conexión, termine antes de responder: la persona recibe «listo» cuando su cambio ya está confirmado, y si confirmar o armar la respuesta falla,
  recibe el error y no queda nada.
* `error_validacion` dice qué campo está mal y por qué, nunca qué valor llegó.
* `error_de_espera` dice que la base tardó de más (`db.CORTES`) y si algo pudo quedar guardado.
* `error_interno` responde un texto fijo con el número de incidente; el detalle queda en el registro del servidor con ese mismo número.
"""
from __future__ import annotations

import dataclasses
import functools
import inspect
import logging
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import date

import psycopg
from fastapi import HTTPException, Request, params
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

log = logging.getLogger(__name__)
MAX_DIAS = 400                                      # distancia máxima a hoy de una fecha consultable
MIN_ENTERO, MAX_ENTERO = -2**31, 2**31 - 1          # `integer` de PostgreSQL: el más corto de los ids


def fecha_consultable(texto: str, hoy: date) -> date:
    """'hoy' o una fecha ISO (2026-11-28, 20261128) a lo más a `MAX_DIAS` de hoy; si no, 422."""
    if texto == "hoy":
        return hoy
    try:
        d = date.fromisoformat(texto)
    except ValueError:
        raise HTTPException(422, "fecha debe ser YYYY-MM-DD o 'hoy'")
    if abs((d - hoy).days) > MAX_DIAS:
        raise HTTPException(422, f"fecha fuera de rango: a lo más {MAX_DIAS} días antes o después de hoy")
    return d


def _no_admitidos(valor, loc: tuple) -> Iterator[dict]:
    """Los textos y enteros de `valor` (también dentro de listas y modelos) que PostgreSQL no admite, con la forma de los errores de pydantic."""
    if isinstance(valor, str):
        if "\x00" in valor:
            yield {"type": "texto_no_admitido", "loc": loc, "msg": "El texto no puede llevar el carácter nulo"}
        elif not valor.isascii():
            try:
                valor.encode()
            except UnicodeEncodeError:
                yield {"type": "texto_no_admitido", "loc": loc, "msg": "El texto tiene un carácter incompleto"}
    elif isinstance(valor, int):
        if not MIN_ENTERO <= valor <= MAX_ENTERO:
            yield {"type": "entero_no_admitido", "loc": loc, "msg": "El número está fuera de rango"}
    elif isinstance(valor, BaseModel):
        for campo, v in valor:
            yield from _no_admitidos(v, (*loc, campo))
    elif isinstance(valor, (list, tuple)):
        for i, v in enumerate(valor):
            yield from _no_admitidos(v, (*loc, i))


def _termina_antes(p: inspect.Parameter) -> inspect.Parameter:
    """Si es una dependencia con `yield`, la misma pero que termina con la respuesta ya armada y sin enviar."""
    d = p.default
    if isinstance(d, params.Depends) and inspect.isgeneratorfunction(d.dependency):
        return p.replace(default=dataclasses.replace(d, scope="function"))
    return p


def _con_entrada_admitida(ruta: str, atender: Callable) -> Callable:
    """`atender` con la misma firma; antes de llamarla revisa sus argumentos (las dependencias, como la conexión, no son texto ni entero)."""
    en_ruta = set(re.findall(r"{(\w+)", ruta))

    def revisar(argumentos: dict) -> None:
        malos = [e for nombre, v in argumentos.items()
                 for e in _no_admitidos(v, ("body",) if isinstance(v, BaseModel) else ("path" if nombre in en_ruta else "query", nombre))]
        if malos:
            raise RequestValidationError(malos)

    if inspect.iscoroutinefunction(atender):
        async def envuelta(**argumentos):
            revisar(argumentos)
            return await atender(**argumentos)
    else:
        def envuelta(**argumentos):
            revisar(argumentos)
            return atender(**argumentos)
    functools.update_wrapper(envuelta, atender)
    firma = inspect.signature(atender, eval_str=True)                           # FastAPI lee de aquí los parámetros y sus tipos
    envuelta.__signature__ = firma.replace(parameters=[_termina_antes(p) for p in firma.parameters.values()])
    return envuelta


class Ruta(APIRoute):
    def __init__(self, path: str, endpoint: Callable, **kw):
        super().__init__(path, _con_entrada_admitida(path, endpoint), **kw)


class LimiteCuerpo:
    """Middleware ASGI. Va por dentro del candado (`proteger`): sin permiso no se lee el cuerpo."""

    def __init__(self, app, general_kb: int, por_ruta_kb: Mapping[str, int]):
        self.app = app
        self.general = general_kb * 1024
        self.por_ruta = {ruta: kb * 1024 for ruta, kb in por_ruta_kb.items()}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        tope = self.por_ruta.get(scope["path"].removeprefix(scope.get("root_path", "")), self.general)
        recibidos = 0

        async def contar():
            nonlocal recibidos
            m = await receive()
            recibidos += len(m.get("body", b""))
            if recibidos > tope:
                raise HTTPException(413, "La petición es demasiado grande.")
            return m

        await self.app(scope, contar, send)


async def error_validacion(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse({"detail": [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]}, status_code=422)


CORTO_LA_BASE = {                                    # y con eso deshizo lo que llevaba la petición
    psycopg.errors.QueryCanceled: "La consulta tardó demasiado y se detuvo, sin guardar nada. Vuelve a intentarlo en un momento.",
    psycopg.errors.LockNotAvailable: "Otro proceso está cambiando esos datos: no se guardó nada. Vuelve a intentarlo en un minuto.",
    psycopg.errors.DeadlockDetected: "Otro cambio se cruzó con este: no se guardó nada. Vuelve a intentarlo en un momento.",
}
DEJO_DE_CONTESTAR = "La base de datos dejó de contestar. Si estabas guardando algo, revisa si quedó antes de repetirlo."


async def error_de_espera(request: Request, exc: Exception) -> JSONResponse:
    log.warning("la base tardó de más (%s) en %s %r", type(exc).__name__, request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": CORTO_LA_BASE.get(type(exc), DEJO_DE_CONTESTAR)}, status_code=503)


async def error_interno(request: Request, exc: Exception) -> JSONResponse:
    incidente = uuid.uuid4().hex[:8]
    log.error("incidente %s en %s %r", incidente, request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": f"Error interno del servidor (incidente {incidente}).", "incidente": incidente}, status_code=500)
