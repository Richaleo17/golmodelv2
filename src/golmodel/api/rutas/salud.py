"""Señales de vida: las consulta quien vigila el servicio, sin sesión."""
from __future__ import annotations


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/salud")
    def salud():
        return {"ok": True}

    @ruta.get("/_stcore/health", include_in_schema=False)
    def salud_compatible():
        """Render revisa esta ruta (era la de Streamlit); se mantiene para que el cambio de arranque no rompa el despliegue."""
        return "ok"
