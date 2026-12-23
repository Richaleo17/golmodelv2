"""Combinada de un solo partido (SGP)."""
from __future__ import annotations

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field

from golmodel.jobs.servicio import Servicio
from golmodel.servicios import sgp


class SgpIn(BaseModel):
    partido_id: int
    selecciones: list[str] = Field(min_length=1, max_length=6)


def agregar(ruta, servicio, conexion) -> None:
    @ruta.post("/sgp/probabilidad")
    def post_sgp(body: SgpIn, s: Servicio = Depends(servicio), conn=Depends(conexion)):
        """Probabilidad REAL de un SGP con goles, córners y props del mismo partido (cópula + reparto estructural; ver
        motor/dependencia_mercados.py). Devuelve la conjunta, la ingenua por independencia y el lift (>1 = se ayudan entre sí)."""
        try:
            return sgp.probabilidad(conn, s.cfg, body.partido_id, body.selecciones, s.reloj())
        except sgp.ErrorSGP as e:
            raise HTTPException(e.codigo, str(e))
