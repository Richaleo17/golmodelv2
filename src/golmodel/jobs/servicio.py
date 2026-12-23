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
from golmodel.ingesta.proveedores.registro import construir_cadenas, construir_presupuestos, construir_proveedores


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
            provs = construir_proveedores(self.cfg, dict(os.environ), registrar=self.registrador)
            self.presupuestos = construir_presupuestos(self.cfg)
            cadenas = construir_cadenas(self.cfg, provs, self.presupuestos, self.interruptor)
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
        """El presupuesto en memoria arranca con lo ya gastado hoy/este mes (llamadas_api, y lo que el registrador tiene sin escribir)."""
        registrador = getattr(self, "registrador", None)
        consumo = repo.consumo_actual(conn, registrador) if registrador else repo.consumo_actual(conn)
        for prov, c in consumo.items():
            p = getattr(self, "presupuestos", {}).get(prov)
            if p:
                p.usado = int((c["hoy_utc"] if p.periodo == "dia" else c["mes_utc"]) or 0)      # NULL (sin consumo hoy/este mes) = 0; antes `or 0` solo cubría el mes
                p.restante_reportado = c["restante_reportado"]
