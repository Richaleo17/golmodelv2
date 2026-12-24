"""Lo que comparten la API y los trabajos de fondo de un proceso: configuración, proveedores, presupuesto y pipeline."""
from __future__ import annotations

import contextlib
import logging
import os
from datetime import datetime, timezone

import psycopg

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.ingesta.proveedores.cadena import Interruptor
from golmodel.ingesta.proveedores.espn import FuenteESPN
from golmodel.ingesta.proveedores.fotmob import FuenteFotMob
from golmodel.ingesta.proveedores.presupuesto import sincronizar
from golmodel.ingesta.proveedores.registro import armar


class Servicio:
    """Estado compartido de la app (inyectable en pruebas). Recibe la base ya migrada: quien la comprueba es la API (`api/main.py`)."""

    def __init__(self, cfg: dict | None = None, cadenas: dict | None = None, dsn: str | None = None,
                 reloj=lambda: datetime.now(timezone.utc)):
        self.cfg = cfg or cargar()
        self.dsn = dsn
        self.reloj = reloj
        self.interruptor = Interruptor()
        self.registrador = None
        if cadenas is None:
            self.registrador = repo.registrador_api(dsn)
            cadenas, self.presupuestos = armar(self.cfg, dict(os.environ), self.registrador, self.interruptor)
        espn = fotmob = None
        if self.registrador is not None:                          # construcción real; las pruebas inyectan proveedores simulados y no usan la red
            espn = FuenteESPN(registrar=self.registrador)
            fotmob = FuenteFotMob(registrar=self.registrador)
        self.pipeline = Pipeline(self.cfg, cadenas, dsn=dsn, reloj=reloj, registrador=self.registrador, espn=espn, fotmob=fotmob)
        if self.registrador is not None:
            self._ordenar_ligas()

    def _ordenar_ligas(self) -> None:
        log = logging.getLogger(__name__)
        try:
            with contextlib.closing(db.conectar(self.dsn)) as c:
                repo.sincronizar_ligas(c, self.cfg)
                for nombre, dup, liga in repo.reparar_duplicados_mercado(c):
                    log.warning("Equipo duplicado fundido: %s (%s → %s)", nombre, dup, liga)
                c.commit()
        except psycopg.Error as e:
            log.warning("No se pudieron sincronizar las ligas ni fundir los equipos duplicados: %s", e)

    def sincronizar_presupuestos(self, conn) -> None:
        sincronizar(getattr(self, "presupuestos", {}), conn, getattr(self, "registrador", None))
