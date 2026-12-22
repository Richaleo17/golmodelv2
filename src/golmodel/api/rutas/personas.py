"""Personas con código propio: cambiarles el código. Y la bitácora de lo que ha hecho el administrador. Solo administrador (`/admin`)."""
from __future__ import annotations

import os

from fastapi import Depends, HTTPException, Request

from golmodel import usuarios
from golmodel.api import seguridad
from golmodel.config import config


def agregar(ruta, servicio, conexion) -> None:
    @ruta.post("/admin/usuarios/{uid}/codigo")
    def post_admin_codigo(uid: int, request: Request, conn=Depends(conexion)):
        """Código nuevo para esa persona, que se devuelve UNA sola vez. El anterior deja de servir y sus sesiones se cierran al instante."""
        r = usuarios.rotar(conn, uid, config()["usuarios"]["codigo_dias"])
        if r is None:
            raise HTTPException(404, "No existe esa persona.")
        antes = r.pop("antes")
        usuarios.anotar_accion(conn, "usuario_codigo_nuevo", f"usuario:{uid}", {"nombre": r["nombre"], **antes},
                               {"nombre": r["nombre"], "codigo_caduca_en": r["codigo_caduca_en"]}, **seguridad.quien(request, os.environ))
        conn.commit()
        request.app.state.control().invalidar(uid)
        return r

    @ruta.get("/admin/acciones")
    def get_admin_acciones(limite: int = 100, conn=Depends(conexion)):
        """Qué ha cambiado el administrador, cuándo y desde dónde, con el valor anterior."""
        return {"acciones": usuarios.acciones(conn, limite)}
