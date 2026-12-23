"""Nombres de equipo que llegaron de un proveedor y nadie ha dicho de qué equipo son."""
from __future__ import annotations

import os

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

from golmodel import usuarios
from golmodel.api import seguridad
from golmodel.servicios import catalogo


class ResolverAlias(BaseModel):
    equipo_id: int | None = None            # equipo existente
    crear_nuevo: bool = False               # equipo nuevo (p. ej. un ascendido)


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/alias/pendientes")
    def get_alias(conn=Depends(conexion)):
        return catalogo.pendientes(conn)

    @ruta.post("/alias/pendientes/{aid}")
    def post_alias(aid: int, r: ResolverAlias, request: Request, conn=Depends(conexion)):
        try:
            c = catalogo.resolver_alias(conn, aid, r.equipo_id, r.crear_nuevo)
        except catalogo.ErrorCatalogo as e:
            raise HTTPException(e.codigo, str(e))
        usuarios.anotar_accion(conn, "alias_resuelto", f"alias_pendiente:{aid}", c["antes"], c["despues"], **seguridad.quien(request, os.environ))
        return {"equipo_id": c["despues"]["equipo_id"]}
