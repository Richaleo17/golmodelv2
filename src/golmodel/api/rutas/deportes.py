"""Los otros deportes (NFL, tenis y NBA): el botón que los actualiza, su semana y su efectividad. Todos tienen las mismas tres rutas, que salen de
`DEPORTES`: un deporte nuevo es su paquete `motor_<x>` y una línea ahí (docs/arquitectura/06_deportes.md)."""
from __future__ import annotations

import inspect
from collections.abc import Callable
from functools import partial
from types import ModuleType
from typing import NamedTuple

import psycopg
from fastapi import Depends, HTTPException, Query, Request

from golmodel import db, repositorio as repo
from golmodel.api import lector
from golmodel.jobs import deportes as jobs, trabajos
from golmodel.jobs.servicio import Servicio
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import vistas


def _sin_filtros() -> dict:
    return {}


def _filtros_nfl(semana: int | None = Query(default=None, ge=1, le=25)) -> dict:
    return {"semana_sel": semana}


class Deporte(NamedTuple):
    clave: str                                                  # la de sus rutas, su corrida en `ejecuciones` y su paquete `motor_<clave>`
    servicio: ModuleType                                        # cumple el contrato de R13
    trabajo: Callable                                           # el de `jobs/deportes.py`; se busca al usarlo
    nombre: str                                                 # «Ya hay una actualización <nombre> en curso»
    tablas: str                                                 # «Faltan las tablas <tablas>»
    migracion: str                                              # la que crea esas tablas
    filtros: Callable = _sin_filtros                            # lo que recibe su ruta «semana» → lo que se le pasa a `servicio.semana`
    notas: tuple[str | None, str | None, str | None] = (None, None, None)     # para la documentación: actualizar, semana y dashboard


DEPORTES = (
    Deporte("nfl", nfl, lambda s, conn: jobs.nfl(s, conn), "NFL", "NFL", "007", _filtros_nfl, (
        "Descarga calendario y marcadores (nflverse), EPA (play-by-play, solo lo que falta) y cuotas (The Odds API, ≈ 3 créditos).\n"
        "Corre en segundo plano; el avance se ve en GET /nfl/semana → actualizacion.",
        "NFL: juegos por jugar de una semana (la más próxima por omisión) con moneyline, spread y totales (modelo Elo + EPA, Normal)\n"
        "frente a la cuota de una casa. `semanas` = las que quedan, para el filtro.",
        "Efectividad del modelo NFL (temporada actual vs Las Vegas, curva acumulada, cambio vs la semana anterior).")),
    Deporte("tenis", tenis, lambda s, conn: jobs.tenis(s, conn), "de tenis", "de tenis", "011", notas=(
        "Descarga resultados y momios de cierre (tennis-data.co.uk, solo lo que falta) y momios de los torneos activos\n"
        "(The Odds API, ≈ 1 crédito por torneo). Corre en segundo plano; el avance se ve en GET /tenis/semana → actualizacion.",
        "Tenis: próximos partidos (Elo por superficie mezclado con el mercado), ranking Elo y efectividad de la temporada.", None)),
    Deporte("nba", nba, lambda s, conn: jobs.nba(s, conn), "de NBA", "de la NBA", "016", notas=(
        "Descarga calendario, líneas, resultados, lesiones y promedios (ESPN, gratis). Corre en segundo plano.",
        "NBA «mercado primero»: próximos juegos con la línea de DraftKings, probabilidades (moneyline, spreads y totales alternativos),\n"
        "lesiones y descanso. El modelo propio no mejoró al mercado en el backtest, por eso no se usa.", None)),
)


def _actualizacion(request: Request, conn, tipo: str) -> dict:
    """La última actualización de otro deporte, como la ve quien pregunta."""
    a = repo.ultima_ejecucion(conn, tipo)
    if a and a["estado"] == "en_curso" and vistas.limpiar_huerfanas(conn):       # la que se quedó sin proceso no sigue «en curso»
        a = repo.ultima_ejecucion(conn, tipo)
    a = a or {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}
    return lector.para_rol(request, {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in a.items()}, lector.actualizacion)


def _con_tablas(d: Deporte, conn, consulta: Callable, *args, **filtros) -> dict:
    try:
        return consulta(conn, *args, **filtros)
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        raise HTTPException(503, f"Faltan las tablas {d.tablas}: reinicia la API para aplicar la migración {d.migracion}.")


def _recibe(atender: Callable, filtros: Callable) -> Callable:
    """`atender` con los parámetros de `filtros` en su propia firma: la ruta solo revisa los suyos (`limites.Ruta`), no los de una dependencia."""
    firma = inspect.signature(atender, eval_str=True)
    suyos = [p for p in firma.parameters.values() if p.kind is not p.VAR_KEYWORD]
    otros = [p.replace(kind=p.KEYWORD_ONLY) for p in inspect.signature(filtros, eval_str=True).parameters.values()]
    atender.__signature__ = firma.replace(parameters=[*suyos, *otros])
    atender.__annotations__ = {p.name: p.annotation for p in [*suyos, *otros] if p.annotation is not p.empty}
    return atender


def _boton(ruta, d: Deporte, servicio) -> None:
    @ruta.post(f"/{d.clave}/actualizar", status_code=202, name=f"post_{d.clave}_actualizar", description=d.notas[0])
    def actualizar(s: Servicio = Depends(servicio)):
        try:
            trabajos.lanzar(s, d.clave, partial(d.trabajo, s))
        except db.Ocupado:
            raise HTTPException(409, f"Ya hay una actualización {d.nombre} en curso")
        return {"estado": "en_curso"}


def _consultas(ruta, d: Deporte, servicio, conexion) -> None:
    def semana(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion), **pedido):
        out = _con_tablas(d, conn, d.servicio.semana, s.cfg, s.reloj(), **d.filtros(**pedido))
        out["actualizacion"] = _actualizacion(request, conn, d.clave)
        return out
    ruta.get(f"/{d.clave}/semana", name=f"get_{d.clave}_semana", description=d.notas[1])(_recibe(semana, d.filtros))

    @ruta.get(f"/{d.clave}/dashboard", name=f"get_{d.clave}_dashboard", description=d.notas[2])
    def dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
        return _con_tablas(d, conn, d.servicio.dashboard, s.cfg, s.reloj())


def agregar(ruta, servicio, conexion) -> None:
    for d in DEPORTES:
        _boton(ruta, d, servicio)
    for d in DEPORTES:
        _consultas(ruta, d, servicio, conexion)
