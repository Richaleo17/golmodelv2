"""Parlays del responsable: cuánto deja un boleto con el momio que da la casa."""
from __future__ import annotations

from typing import Annotated

from fastapi import HTTPException, Query

from golmodel.servicios import parlays_usuario


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/pago_boleto")
    def get_pago_boleto(momio: Annotated[str, Query(max_length=12)], p: Annotated[float, Query(gt=0, le=1, allow_inf_nan=False)]):
        """Pago, ganancia y valor por unidad apostada, después de impuestos. `momio`: del boleto completo, decimal o americano. `p`: su probabilidad."""
        try:
            return parlays_usuario.pago_de_la_casa(momio, p)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
