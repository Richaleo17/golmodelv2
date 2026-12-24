"""Contrato común de proveedores y jerarquía de errores."""
from __future__ import annotations

import logging
import traceback
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from golmodel.ingesta.tipos import Capacidad, Solicitud

log = logging.getLogger(__name__)


class ErrorProveedor(Exception):
    """Error base. `transitorio` decide si conviene reintentar más tarde."""

    transitorio: ClassVar[bool] = False

    def __init__(self, proveedor: str, mensaje: str, http_status: int | None = None):
        super().__init__(f"[{proveedor}] {mensaje}")
        self.proveedor = proveedor
        self.http_status = http_status              # lo que contestó, si contestó


class ErrorTransitorio(ErrorProveedor):
    """Timeout, error de red, 5xx o 429: se reintenta y luego se pasa al siguiente."""

    transitorio = True


class ErrorPermanente(ErrorProveedor):
    """404, redirección que no se sigue o respuesta inválida: repetir lo mismo no sirve. Descansa solo lo que se pidió, no el proveedor."""


class ErrorPlan(ErrorPermanente):
    """401/403, o el plan no cubre lo pedido (temporada, liga o endpoint): el proveedor queda fuera por más tiempo."""


class ErrorFormato(ErrorPermanente):
    """La respuesta cambió de formato: hay que revisar el parser."""


def no_se_entendio(proveedor: str, err: Exception) -> ErrorFormato:
    """El error de un parser, sin su texto: puede traer parte de la respuesta (R28). Dónde falló queda en el registro, por si el error es nuestro."""
    log.error("Proveedor %s: respuesta mal formada (%s)\n%s", proveedor, type(err).__name__, "".join(traceback.format_tb(err.__traceback__)))
    return ErrorFormato(proveedor, f"respuesta mal formada: {type(err).__name__}")


class SinPresupuesto(ErrorProveedor):
    """No quedan requests/créditos fuera de la reserva. No cuenta como falla."""

    sin_cuenta = False                              # True: no se pudo ver lo ya gastado, así que no se sabe si cabía


class Incompletos(list):
    """Lo que sí entregó un proveedor cuando le faltó una parte. `aviso` dice qué faltó: la cadena lo pasa a quien pidió los datos."""

    def __init__(self, datos: list[Any], aviso: str):
        super().__init__(datos)
        self.aviso = aviso


class Proveedor(ABC):
    nombre: ClassVar[str]
    capacidades: ClassVar[frozenset[Capacidad]]
    # Ligas internas que cubre; None = todas las que el cliente sepa mapear.
    ligas: ClassVar[frozenset[str] | None] = None
    # Familia del modelo de xG (solo proveedores con Capacidad.XG*).
    familia_xg: ClassVar[str | None] = None
    # Presupuesto que consume ('api_football', 'odds_api') o None si es gratis sin límite.
    presupuesto: ClassVar[str | None] = None
    # Capacidades donde una lista vacía es una respuesta válida (p. ej. "no hay bajas").
    vacio_valido: ClassVar[frozenset[Capacidad]] = frozenset()

    def cubre(self, solicitud: Solicitud) -> bool:
        return solicitud.capacidad in self.capacidades and (
            self.ligas is None or solicitud.liga in self.ligas
        )

    def costo_estimado(self, solicitud: Solicitud) -> int:
        """Costo en la unidad de su presupuesto (requests o créditos)."""
        return 1 if self.presupuesto else 0

    @abstractmethod
    def obtener(self, solicitud: Solicitud) -> list[Any]:
        """Devuelve objetos de golmodel.ingesta.tipos o lanza ErrorProveedor."""
