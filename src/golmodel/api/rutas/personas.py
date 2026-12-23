"""Personas con código propio: altas, bloqueos, su código y sus accesos. Y la bitácora de lo que ha hecho el administrador. Solo administrador (`/admin`)."""
from __future__ import annotations

import os

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from golmodel import usuarios
from golmodel.api import seguridad
from golmodel.config import config


class NuevaPersona(BaseModel):
    nombre: str = Field(max_length=80)
    nota: str | None = Field(default=None, max_length=200)


class Bloqueo(BaseModel):
    bloqueado: bool


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/admin/usuarios")
    def get_admin_usuarios(conn=Depends(conexion)):
        """Solo administrador (ver api/seguridad.py): personas con código propio, su última entrada y si están bloqueadas."""
        return {"usuarios": usuarios.listar(conn)}

    @ruta.post("/admin/usuarios")
    def post_admin_usuario(b: NuevaPersona, request: Request, conn=Depends(conexion)):
        """Crea una persona y devuelve su código UNA sola vez (en la base queda solo la huella)."""
        try:
            r = usuarios.crear(conn, b.nombre, b.nota, config()["usuarios"]["codigo_dias"])
        except ValueError as e:
            raise HTTPException(422, str(e))
        usuarios.anotar_accion(conn, "usuario_alta", f"usuario:{r['id']}", None,
                               {"nombre": r["nombre"], "codigo_caduca_en": r["codigo_caduca_en"]}, **seguridad.quien(request, os.environ))
        return r

    @ruta.post("/admin/usuarios/{uid}/bloquear")
    def post_admin_bloquear(uid: int, b: Bloqueo, request: Request, conn=Depends(conexion)):
        """Bloquea o reactiva a una persona. Efecto inmediato en este servidor (la caché de estado se invalida)."""
        r = usuarios.bloquear(conn, uid, b.bloqueado)
        if r is None:
            raise HTTPException(404, "No existe esa persona.")
        antes = r.pop("antes")
        usuarios.anotar_accion(conn, "usuario_bloqueado" if b.bloqueado else "usuario_reactivado", f"usuario:{uid}",
                               {"nombre": r["nombre"], "bloqueado": antes}, {"nombre": r["nombre"], "bloqueado": r["bloqueado"]},
                               **seguridad.quien(request, os.environ))
        conn.commit()
        request.app.state.control().invalidar(uid)
        return r

    @ruta.get("/admin/accesos")
    def get_admin_accesos(limite: int = 100, usuario_id: int | None = None, conn=Depends(conexion)):
        return {"accesos": usuarios.recientes(conn, limite, usuario_id)}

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
