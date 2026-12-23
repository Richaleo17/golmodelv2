"""Los trabajos de los otros deportes: cada uno arma su fuente de datos y llama al servicio de su paquete. Los corre `jobs/trabajos.py`.

NFL y tenis bajan datos durante minutos: aquí se confirma cada etapa (R16), para que un corte no pierda lo ya bajado ni queden filas apartadas mientras
responde el proveedor. NBA se confirma entera al terminar.
"""
from __future__ import annotations

import os

from golmodel.motor_nba import servicio as motor_nba
from golmodel.motor_nba.datos import FuenteNBA
from golmodel.motor_nfl import servicio as motor_nfl
from golmodel.motor_nfl.datos import FuenteNFL
from golmodel.motor_tenis import servicio as motor_tenis
from golmodel.motor_tenis.datos import FuenteTenis


def _registro(s) -> dict:
    return {"registrar": s.registrador} if s.registrador else {}


def nfl(s, conn) -> dict:
    """Calendario y marcadores (nflverse), EPA (solo lo que falta) y cuotas (The Odds API, ≈ 3 créditos)."""
    return motor_nfl.actualizar(conn, FuenteNFL(os.environ.get("ODDS_API_KEY"), s.cfg, **_registro(s)), s.cfg, s.reloj(),
                                al_terminar_etapa=conn.commit)


def nba(s, conn) -> dict:
    """Calendario, líneas, resultados y lesiones (ESPN, gratis)."""
    return motor_nba.actualizar(conn, FuenteNBA(**_registro(s)), s.cfg, s.reloj())


def tenis(s, conn) -> dict:
    """Resultados, partidos nuevos y momios (The Odds API, ≈ 1 crédito por torneo)."""
    return motor_tenis.actualizar(conn, FuenteTenis(os.environ.get("ODDS_API_KEY"), s.cfg, **_registro(s)), s.cfg, s.reloj(),
                                  al_terminar_etapa=conn.commit)


def tenis_calendario(s, conn) -> dict:
    """Tenis sin The Odds API (ESPN y LiveScore, gratis): resultados y partidos nuevos."""
    return motor_tenis.actualizar(conn, FuenteTenis(None, s.cfg, **_registro(s)), s.cfg, s.reloj(), momios=False,
                                  al_terminar_etapa=conn.commit)
