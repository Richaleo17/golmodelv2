"""Los otros deportes (NFL, tenis y NBA): su semana y su efectividad. El botón que los actualiza está en `api/main.py`."""
from __future__ import annotations

import psycopg
from fastapi import Depends, HTTPException, Query, Request

from golmodel import repositorio as repo
from golmodel.api import lector
from golmodel.jobs.servicio import Servicio
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import vistas


def _actualizacion(request: Request, conn, tipo: str) -> dict:
    """La última actualización de otro deporte, como la ve quien pregunta."""
    a = repo.ultima_ejecucion(conn, tipo)
    if a and a["estado"] == "en_curso" and vistas.limpiar_huerfanas(conn):       # la que se quedó sin proceso no sigue «en curso»
        a = repo.ultima_ejecucion(conn, tipo)
    a = a or {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}
    return lector.para_rol(request, {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in a.items()}, lector.actualizacion)


def _tablas_tenis(fn):
    try:
        return fn()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(503, "Faltan las tablas de tenis: reinicia la API para aplicar la migración 011.")


def _tablas_nba(fn):
    try:
        return fn()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(503, "Faltan las tablas de la NBA: reinicia la API para aplicar la migración 016.")


def agregar(ruta, servicio, conexion) -> None:
    @ruta.get("/nfl/semana")
    def get_nfl_semana(request: Request, semana: int | None = Query(default=None, ge=1, le=25), s: Servicio = Depends(servicio), conn=Depends(conexion)):
        """NFL: juegos por jugar de una semana (la más próxima por omisión) con moneyline, spread y totales (modelo Elo + EPA, Normal)
        frente a la cuota de una casa. `semanas` = las que quedan, para el filtro."""
        try:
            out = nfl.semana(conn, s.cfg, s.reloj(), semana)
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            raise HTTPException(503, "Faltan las tablas NFL: reinicia la API para aplicar la migración 007.")
        out["actualizacion"] = _actualizacion(request, conn, "nfl")
        return out

    @ruta.get("/nfl/dashboard")
    def get_nfl_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
        """Efectividad del modelo NFL (temporada actual vs Las Vegas, curva acumulada, cambio vs la semana anterior)."""
        try:
            return nfl.dashboard(conn, s.cfg, s.reloj())
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            raise HTTPException(503, "Faltan las tablas NFL: reinicia la API para aplicar la migración 007.")

    @ruta.get("/tenis/semana")
    def get_tenis_semana(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
        """Tenis: próximos partidos (Elo por superficie mezclado con el mercado), ranking Elo y efectividad de la temporada."""
        out = _tablas_tenis(lambda: tenis.semana(conn, s.cfg, s.reloj()))
        out["actualizacion"] = _actualizacion(request, conn, "tenis")
        return out

    @ruta.get("/tenis/dashboard")
    def get_tenis_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
        return _tablas_tenis(lambda: tenis.dashboard(conn, s.cfg, s.reloj()))

    @ruta.get("/nba/semana")
    def get_nba_semana(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
        """NBA «mercado primero»: próximos juegos con la línea de DraftKings, probabilidades (moneyline, spreads y totales alternativos),
        lesiones y descanso. El modelo propio no mejoró al mercado en el backtest, por eso no se usa."""
        out = _tablas_nba(lambda: nba.semana(conn, s.cfg, s.reloj()))
        out["actualizacion"] = _actualizacion(request, conn, "nba")
        return out

    @ruta.get("/nba/dashboard")
    def get_nba_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
        return _tablas_nba(lambda: nba.dashboard(conn, s.cfg, s.reloj()))
