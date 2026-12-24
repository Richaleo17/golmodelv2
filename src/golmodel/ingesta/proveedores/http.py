"""Cliente HTTP compartido: timeouts, plazo total, reintentos, traducción de errores y cuidado de las llaves (R28)."""
from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterable
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from golmodel.ingesta.proveedores.base import (
    ErrorFormato,
    ErrorPermanente,
    ErrorPlan,
    ErrorTransitorio,
)

if TYPE_CHECKING:
    from golmodel.ingesta.proveedores.presupuesto import Presupuesto

# registrar(proveedor, endpoint, costo, http_status, restante_reportado). http_status 0: la petición salió y no contestaron; None: no salió
Registrador = Callable[[str, str, int, int | None, int | None], None]

ESPERA_MAX_S = 30.0                                         # lo más que se espera porque un 429 lo pide
MAX_SALTOS = 20                                             # redirecciones seguidas en una llamada
NO_SE_ARMA = (UnicodeError, httpx.InvalidURL)               # una llave o una dirección con algo que no se puede enviar
# No hubo conexión o la petición no se pudo escribir. Con cualquier otro error pudo llegar, y cobrarse, aunque no haya respuesta.
NO_SALIO = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ProxyError, httpx.UnsupportedProtocol, httpx.LocalProtocolError)
_NOMBRE = r"key|token|auth|secret|passw"                    # así se llaman las cabeceras y los parámetros que llevan una llave
_ES_LLAVE = re.compile(_NOMBRE, re.I)
_PARAMETRO = re.compile(rf"([\w-]*(?:{_NOMBRE})[\w-]*=)[^&\s'\"]+", re.I)
LIBRERIAS = ("httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks")


def _solo_avisos(registro: logging.LogRecord) -> bool:
    return registro.levelno >= logging.WARNING


def callar_librerias() -> None:
    """Las librerías de red solo registran avisos, sea cual sea el nivel que pida el proceso. Lo que se pidió queda en `llamadas_api`."""
    for nombre in LIBRERIAS:
        registro = logging.getLogger(nombre)
        registro.setLevel(logging.WARNING)
        registro.addFilter(_solo_avisos)                    # el nivel se puede subir después; el filtro no depende de él


callar_librerias()                                          # al cargar la puerta: vale para la API, los jobs y los guiones


def _no_registrar(*_: Any) -> None:
    return None


def _llaves(pares: Iterable[tuple[str, str]]) -> frozenset[str]:
    return frozenset(valor.strip() for nombre, valor in pares if _ES_LLAVE.search(nombre)) - {""}


def sin_llaves(texto: str, llaves: Iterable[str]) -> str:
    """Una ruta nuestra sin esas llaves ni el valor de un parámetro de llave: así se anota y se muestra. No sirve para un texto ajeno."""
    for llave in sorted({s.strip() for s in llaves} - {""}, key=len, reverse=True):
        texto = texto.replace(llave, "***").replace(quote(llave, safe=""), "***")
    return _PARAMETRO.sub(r"\1***", texto)


def _tipo(e: BaseException) -> str:
    """Qué error fue y cuál lo causó debajo de las librerías de red, solo por sus nombres: «ConnectError (gaierror)»."""
    raiz = e
    while type(raiz).__module__.split(".")[0] in LIBRERIAS and (debajo := raiz.__cause__ or raiz.__context__):
        raiz = debajo
    nombre, causa = type(e).__name__, type(raiz).__name__
    return nombre if causa == nombre else f"{nombre} ({causa})"


def _probar(errores: type[Exception] | tuple[type[Exception], ...], hacer: Callable[[], Any]) -> tuple[Any, str]:
    """Lo que devuelve `hacer`, o el tipo de su error. El error de la librería se queda aquí: su texto puede repetir lo que se envió."""
    try:
        return hacer(), ""
    except errores as e:
        return None, _tipo(e)


def _armar(proveedor: str, hacer: Callable[[], Any]) -> Any:
    hecho, fallo = _probar(NO_SE_ARMA, hacer)
    if fallo:
        raise ErrorPermanente(proveedor, f"no se pudo armar la petición: {fallo}")
    return hecho


def _mismo_dominio(a: httpx.URL, b: httpx.URL) -> bool:
    """El mismo servidor, con o sin `www.`, y sin pasar de https a http."""
    return (a.host.removeprefix("www."), a.port) == (b.host.removeprefix("www."), b.port) and b.scheme in ("https", a.scheme)


def _recibir(cliente: httpx.Client, peticion: httpx.Request, timeout_s: float, hasta: float, salidas: list[httpx.Request]) -> httpx.Response | None:
    """La respuesta completa, o None si se acaba el plazo aunque el proveedor siga mandando: se revisa en cada bloque que llega de la red.
    `salidas`: ahí se agrega la petición si salió a la red."""
    if (queda := hasta - time.monotonic()) <= 0:
        return None
    peticion.extensions["timeout"] = httpx.Timeout(min(timeout_s, queda)).as_dict()
    salidas.append(peticion)
    try:
        r, bloques = cliente.send(peticion, stream=True), []
    except NO_SALIO:
        salidas.pop()
        raise
    with contextlib.closing(r.stream) as red:
        for bloque in red:
            if time.monotonic() >= hasta:
                return None
            bloques.append(bloque)
    r.stream = httpx.ByteStream(b"".join(bloques))          # ya sin red; la descomprime quien la usa
    return r


def _enviar(cliente: httpx.Client, peticion: httpx.Request, con_llave: bool, timeout_s: float, hasta: float,
            salidas: list[httpx.Request]) -> httpx.Response | None:
    """Sigue las redirecciones; con una llave en la petición, solo dentro del mismo dominio. La que no se sigue se devuelve tal cual."""
    for _ in range(MAX_SALTOS + 1):
        r = _recibir(cliente, peticion, timeout_s, hasta, salidas)
        if r is None or r.next_request is None or (con_llave and not _mismo_dominio(peticion.url, r.next_request.url)):
            break
        peticion = r.next_request
    return r


def _pide_esperar(r: httpx.Response | None) -> float:
    """Los segundos que pide un 429 en `Retry-After`; 0 si no los dice en segundos."""
    pide = r.headers["retry-after"] if r is not None and r.status_code == 429 and "retry-after" in r.headers else ""
    return min(float(pide), ESPERA_MAX_S) if pide.isdecimal() else 0.0


class ClienteHTTP:
    def __init__(
        self,
        proveedor: str,
        base_url: str,
        *,
        headers: dict[str, str] | None = None,
        secretos: Iterable[str] = (),               # llaves que no van en una cabecera ni en un parámetro
        timeout_s: float = 20.0,                    # de cada lectura
        plazo_total_s: float | None = None,         # de la llamada completa, con reintentos y esperas; sin pedirlo caben todos
        reintentos: int = 2,
        espera_base_s: float = 2.0,
        registrar: Registrador = _no_registrar,
        presupuesto: Presupuesto | None = None,     # de un proveedor con costo o con cupo (R17): cada intento tiene que caber en él
        transport: httpx.BaseTransport | None = None,
        dormir: Callable[[float], None] = time.sleep,
    ):
        self.proveedor = proveedor
        self.timeout_s = timeout_s
        self.plazo_total_s = 4 * timeout_s if plazo_total_s is None else plazo_total_s
        self.reintentos = reintentos
        self.espera_base_s = espera_base_s
        self.registrar = registrar
        self.presupuesto = presupuesto
        self._dormir = dormir
        self._http = _armar(proveedor, lambda: httpx.Client(
            base_url=base_url,
            headers={"User-Agent": "golmodelv2/0.1", **(headers or {})},
            timeout=timeout_s,
            transport=transport,
            follow_redirects=False,                 # las sigue `_enviar`
        ))
        self._secretos = _llaves(self._http.headers.items()) | {s.strip() for s in secretos if s.strip()}

    def get(
        self,
        ruta: str,
        params: dict[str, Any] | None = None,
        *,
        costo: int | Callable[[httpx.Response], int] = 1,
        previsto: int | None = None,                # lo que se aparta del presupuesto antes de cada intento; sin decirlo, `costo` (o 1 si depende de la respuesta)
        para_cierre: bool = False,                  # puede usar la reserva
        restante: Callable[[httpx.Response], int | None] | None = None,
        headers: dict[str, str] | None = None,
        cuerpo: Any = None,                         # con él es un POST que lo manda como JSON
    ) -> httpx.Response:
        motivo = ""
        hasta = time.monotonic() + self.plazo_total_s
        punto = sin_llaves(ruta, self._secretos)
        if previsto is None:
            previsto = 1 if callable(costo) else costo
        for intento in range(self.reintentos + 1):
            peticion = _armar(self.proveedor, lambda: self._http.build_request("GET" if cuerpo is None else "POST", ruta, params=params, headers=headers,
                                                                              json=cuerpo))
            con_llave = bool(self._secretos or _llaves([*peticion.headers.items(), *peticion.url.params.multi_items()]))
            registrar = partial(self.registrar, self.proveedor, punto) if self.presupuesto is None else \
                self.presupuesto.apartar(self.registrar, punto, previsto, para_cierre=para_cierre)
            salidas: list[httpx.Request] = []
            r, fallo = _probar(httpx.RequestError, lambda: _enviar(self._http, peticion, con_llave, self.timeout_s, hasta, salidas))
            if r is None:                                   # timeout, DNS, conexión, o se acabó el plazo
                registrar(*((previsto, 0) if salidas and self.presupuesto else (0, None)), None)            # pudo cobrarse: cuenta lo previsto
                motivo = f"red: {fallo or 'plazo agotado'}"
            else:
                _, ilegible = _probar(httpx.DecodingError, r.read)                      # antes de anotarla: `restante` puede venir en el cuerpo
                c = costo(r) if callable(costo) else costo
                registrar(c, r.status_code, restante(r) if restante else None)
                if r.status_code < 400 and r.next_request is None:
                    if not ilegible:
                        return r
                    clase, detalle = ErrorFormato, f" en {punto}: respuesta ilegible ({ilegible})"          # ya se cobró: no se vuelve a pedir
                else:
                    clase, detalle = ErrorPermanente, f" en {punto}" + (": redirección que no se sigue" if r.next_request else "")
                if r.status_code == 429 or r.status_code >= 500:
                    motivo = f"HTTP {r.status_code}"
                else:
                    if r.status_code in (401, 403):
                        clase, detalle = ErrorPlan, ": llave inválida o fuera del plan"
                    raise clase(self.proveedor, f"HTTP {r.status_code}{detalle}", r.status_code)
            espera = max(self.espera_base_s * (2**intento), _pide_esperar(r))
            if intento == self.reintentos or time.monotonic() + espera >= hasta:      # el siguiente intento ya no cabe
                break
            self._dormir(espera)
        raise ErrorTransitorio(self.proveedor, motivo, None if r is None else r.status_code)

    def get_json(self, ruta: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        cuerpo, fallo = _probar(ValueError, self.get(ruta, params, **kw).json)
        if fallo:
            raise ErrorFormato(self.proveedor, f"JSON inválido en {sin_llaves(ruta, self._secretos)}: {fallo}")
        return cuerpo

    def post_json(self, ruta: str, cuerpo: Any, **kw: Any) -> Any:
        """Manda `cuerpo` como JSON y devuelve el JSON que contesten, con el mismo registro, presupuesto y errores que `get_json`."""
        return self.get_json(ruta, cuerpo=cuerpo, **kw)

    def cerrar(self) -> None:
        self._http.close()
