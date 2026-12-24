"""Los trabajos de los otros deportes: cada uno arma su fuente de datos y llama al servicio de su paquete. Los corre `jobs/trabajos.py`.

NFL y tenis bajan datos durante minutos: aquí se confirma cada etapa (R16), para que un corte no pierda lo ya bajado ni queden filas apartadas mientras
responde el proveedor. NBA se confirma entera al terminar.
"""
from __future__ import annotations

import os
from collections.abc import Callable

from golmodel.ingesta.proveedores.base import SinPresupuesto
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.proveedores.presupuesto import sincronizar
from golmodel.ingesta.proveedores.registro import cliente_de_pago, construir_presupuestos
from golmodel.motor_nba import servicio as motor_nba
from golmodel.motor_nba.datos import FuenteNBA
from golmodel.motor_nfl import servicio as motor_nfl
from golmodel.motor_nfl.datos import FuenteNFL
from golmodel.motor_tenis import servicio as motor_tenis
from golmodel.motor_tenis.datos import FuenteTenis


def _registro(s) -> dict:
    return {"registrar": s.registrador} if s.registrador else {}


def _con_odds(s, conn, actualizar: Callable[[OddsApi | None], dict]) -> dict:
    """Corre `actualizar` con el cliente de The Odds API, el mismo del fútbol, y con lo que ya gastaron todos los procesos (R17). Si alguna consulta no
    cupo, se guarda lo que sí llegó y el trabajo termina en error: no se da por hecho."""
    presupuestos = construir_presupuestos(s.cfg)
    sincronizar(presupuestos, conn, s.registrador)
    conn.commit()                                            # las descargas tardan: que no esperen con una transacción abierta
    res = actualizar(cliente_de_pago("odds_api", s.cfg, os.environ, presupuestos, s.registrador))
    if presupuestos["odds_api"].negadas:
        conn.commit()
        raise SinPresupuesto("odds_api", "no alcanzaron los créditos para todas las cuotas; lo demás quedó guardado")
    return res


def nfl(s, conn) -> dict:
    """Calendario y marcadores (nflverse), EPA (solo lo que falta) y cuotas (The Odds API, ≈ 3 créditos)."""
    return _con_odds(s, conn, lambda odds: motor_nfl.actualizar(conn, FuenteNFL(odds, s.cfg, **_registro(s)), s.cfg, s.reloj(),
                                                                al_terminar_etapa=conn.commit))


def nba(s, conn) -> dict:
    """Calendario, líneas, resultados y lesiones (ESPN, gratis)."""
    return motor_nba.actualizar(conn, FuenteNBA(**_registro(s)), s.cfg, s.reloj())


def tenis(s, conn) -> dict:
    """Resultados, partidos nuevos y momios (The Odds API, ≈ 1 crédito por torneo)."""
    return _con_odds(s, conn, lambda odds: motor_tenis.actualizar(conn, FuenteTenis(odds, s.cfg, **_registro(s)), s.cfg, s.reloj(),
                                                                  al_terminar_etapa=conn.commit))


def tenis_calendario(s, conn) -> dict:
    """Tenis sin The Odds API (ESPN y LiveScore, gratis): resultados y partidos nuevos."""
    return motor_tenis.actualizar(conn, FuenteTenis(None, s.cfg, **_registro(s)), s.cfg, s.reloj(), momios=False,
                                  al_terminar_etapa=conn.commit)
