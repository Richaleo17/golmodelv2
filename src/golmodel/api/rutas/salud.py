"""Señales de vida. La sonda (`/salud` y `/_stcore/health`), sin sesión y sin mirar nada: si falla, Render reinicia la app. Lo que pasa con los
procesos se consulta aparte y pide sesión."""
from __future__ import annotations

from fastapi import Depends

from golmodel.jobs import automatico
from golmodel.servicios import salud as vigilancia


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/salud")
    def salud():
        return {"ok": True}

    @ruta.get("/_stcore/health", include_in_schema=False)
    def salud_compatible():
        """Render revisa esta ruta (era la de Streamlit); se mantiene para que el cambio de arranque no rompa el despliegue."""
        return "ok"

    @ruta.get("/salud/trabajos")
    def salud_trabajos(s=Depends(servicio), conn=Depends(conexion)):
        """Cuándo dio señal cada proceso de fondo y cuántos cierres están atrasados. Contesta 200 aunque algo esté mal: lo dice `ok`."""
        return vigilancia.trabajos(conn, s.cfg, s.reloj(), automatico.vigilados())
