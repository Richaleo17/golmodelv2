"""El proceso de cuotas de cierre: cada minuto toma la de los partidos que están por empezar (`servicios/cierre.py`).

    python -m golmodel.jobs.cierre

Con dos contenedores a la vez, la vuelta la hace el que tiene el candado. En Render lo relanza `scripts/arranque_nube.sh`; en local, Docker.
Si no se consigue la cuota, el cierre se completa después con el CSV de football-data (liquidación); si tampoco hay, el pick queda "sin CLV".
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.proveedores.http import callar_librerias
from golmodel.ingesta.proveedores.presupuesto import Presupuesto, sincronizar
from golmodel.ingesta.proveedores.registro import armar
from golmodel.servicios import cierre

log = logging.getLogger("golmodel.cierre")

CADA_S = 60
PLAZO_APAGADO_S = 20                                        # Render espera 30 s entre el aviso y matar el contenedor


@dataclass(frozen=True)
class Proceso:
    cfg: dict
    cadenas: dict
    registrador: repo.RegistradorApi
    dsn: str | None = None
    reloj: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    presupuestos: dict[str, Presupuesto] = field(default_factory=dict)


def preparar() -> Proceso:
    cfg = cargar()
    reg = repo.registrador_api()
    cadenas, presupuestos = armar(cfg, dict(os.environ), reg)
    return Proceso(cfg, cadenas, reg, presupuestos=presupuestos)


def un_ciclo(s: Proceso, seguir: Callable[[], bool] = lambda: True) -> dict | None:
    """Una vuelta. Si algo falla queda en el registro y se intenta en la siguiente; None si no se hizo entera o le toca a otro proceso.
    Da señal de vida al empezar, con cada cierre y también si la vuelta es de otro: el que espera está vivo."""
    try:
        s.registrador.vaciar()                              # lo que un corte de la base dejó sin anotar
        with contextlib.closing(db.conectar(s.dsn)) as conn:
            def confirmar() -> None:
                conn.commit()
                repo.latido(conn, repo.CIERRE)
            try:
                with db.bloqueo(s.dsn, db.CLAVE_CIERRE):
                    if s.presupuestos:
                        try:
                            with db.espera_corta(conn, repo.PLAZO_S, "statement_timeout"):
                                sincronizar(s.presupuestos, conn, s.registrador)          # con lo que gastaron los demás procesos
                        except db.CORTES as e:
                            log.warning("La cuenta de lo gastado no contestó (%s): los cierres siguen con lo último que se supo", type(e).__name__)
                        conn.commit()
                    r = cierre.procesar_pendientes(conn, s.cfg, s.cadenas, s.reloj, al_terminar_etapa=confirmar, seguir=seguir)
            except db.Ocupado:
                repo.latido(conn, repo.CIERRE)
                log.info("esta vuelta la lleva otro proceso")
                return None
    except Exception:
        log.exception("fallo en el job de cierre")
        return None
    if any(r.values()):
        log.info("cierres: %s", r)
    return r


class Apagado:
    """SIGTERM: se termina el cierre que va a la mitad y no se empieza otro. Si pasado el plazo sigue sin respuesta, se sale sin él."""

    def __init__(self):
        self.pedido = False
        signal.signal(signal.SIGTERM, self._pedir)
        signal.signal(signal.SIGALRM, self._salir)

    def _pedir(self, *_) -> None:
        if not self.pedido:                                 # el aviso se puede repetir; el plazo es uno
            self.pedido = True
            signal.alarm(PLAZO_APAGADO_S)

    def _salir(self, *_) -> None:
        raise SystemExit("cierre: se apaga sin esperar a que conteste el proveedor")

    def dormir(self, segundos: int) -> None:
        for _ in range(segundos):
            if self.pedido:
                break
            time.sleep(1)


def configurar_logs() -> None:
    """Registros propios desde INFO; de las librerías de red, solo avisos."""
    logging.basicConfig(level=logging.INFO)
    callar_librerias()


def _despedirse(registrador: repo.RegistradorApi) -> None:
    """Lo que el registrador tenga en espera se escribe en la base o, si no se puede, en el registro del servidor."""
    signal.alarm(0)
    registrador.vaciar()
    for f in registrador.pendientes():
        log.warning("El proceso termina sin anotar en la base esta llamada: %s %s, costo %s, estado %s, restante %s, %s",
                    f.proveedor, f.endpoint, f.costo, f.status, f.restante, f.hora.isoformat())


def main() -> None:
    configurar_logs()
    apagado = Apagado()
    s = preparar()
    try:
        while not apagado.pedido:
            un_ciclo(s, seguir=lambda: not apagado.pedido)
            apagado.dormir(CADA_S)
    finally:
        _despedirse(s.registrador)


if __name__ == "__main__":
    main()
