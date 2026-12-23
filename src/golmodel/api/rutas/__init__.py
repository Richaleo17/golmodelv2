"""Rutas de la API, un archivo por tema (docs/arquitectura/02_capas_y_dependencias.md, R7 y R18).

Cada `api/rutas/<tema>.py` define `agregar(ruta, servicio, conexion)` y declara ahí las suyas con `@ruta.get(…)`, `@ruta.post(…)`. Recibe
`servicio` y `conexion` para usarlos con `Depends`: no importa `api/main.py`, que es quien importa esta carpeta. Un tema nuevo se importa aquí y
se agrega a `TEMAS`. El candado, el tope de tamaño y los errores ya los pone la app.
"""
from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI

from golmodel import limites
from golmodel.api.rutas import alias, deportes, parlays, personas, salud, sgp

TEMAS: tuple = (alias, deportes, parlays, personas, salud, sgp)


def registrar_todas(app: FastAPI, servicio: Callable, conexion: Callable) -> None:
    """`ruta` es el router de la propia app: lo declarado queda en `app.routes`, igual que con `@app.get`, y lo recorren las mismas pruebas."""
    app.router.route_class = limites.Ruta
    for tema in TEMAS:
        tema.agregar(app.router, servicio, conexion)
