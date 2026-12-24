"""Anthropic: lee la foto de un boleto. Tiene costo por uso.

Documentación: https://docs.claude.com/en/api/messages
"""
from __future__ import annotations

from typing import Any

from golmodel.ingesta.proveedores.http import ClienteHTTP

BASE_URL = "https://api.anthropic.com"
ESPERA_S = 150.0                                            # leer una captura larga tarda más de un minuto


class Anthropic:
    """Sin reintentos: cada intento es otra lectura y se paga. No es un `Proveedor`: no entra en ninguna cadena."""

    nombre = "anthropic"

    def __init__(self, llave: str, **kw: Any):
        self.http = ClienteHTTP(self.nombre, BASE_URL, headers={"x-api-key": llave, "anthropic-version": "2023-06-01"},
                                timeout_s=ESPERA_S, reintentos=0, **kw)
