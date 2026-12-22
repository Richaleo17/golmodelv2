"""Los impuestos en las pruebas. No es un archivo de pruebas: lo importan las que hablan de dinero.

Las cuentas a mano de las pruebas se hacen con lo que se cobra: «cobrar 2.00 con p 0.53 deja 6 %». La casa publica más, porque de ahí
sale el impuesto: `paga(2.00)` es la cuota que hay que ver en la casa, 2.1505 con el 7 % del perfil `mx_cdmx`.
"""
from __future__ import annotations

from golmodel import config
from golmodel.casas import PerfilImpuestos, perfil_impuestos

MX = perfil_impuestos(config.cargar_casas(), {})
SIN = PerfilImpuestos("sin_impuestos", (("isr", 0.0),), "pago_bruto", "verificada")          # se cobra la cuota que publica la casa


def paga(neta: float, perfil: PerfilImpuestos = MX) -> float:
    return neta if perfil is SIN else neta / 0.93


def despliegue_sin_impuestos(monkeypatch, tmp_path) -> None:
    """Un despliegue cuyo perfil no retiene nada: decide como antes de descontar impuestos."""
    ruta = tmp_path / "casas.yaml"
    ruta.write_text("impuestos_por_defecto: sin_impuestos\nimpuestos:\n  sin_impuestos: {retenciones: {isr: 0.0}, base: pago_bruto, "
                    "base_estado: verificada, push: sin_retencion, parlay: una_vez_por_boleto}\n", encoding="utf-8")
    monkeypatch.setattr(config, "RUTA_CASAS", ruta)
