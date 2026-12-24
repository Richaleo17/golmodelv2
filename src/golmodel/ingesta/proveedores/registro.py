"""Construye las cadenas de respaldo a partir de config.yaml.

El orden y la marca de equivalencia de cada eslabón son decisiones de
precisión documentadas en docs/proveedores.md; config.yaml solo permite
reordenar o quitar proveedores, no marcar como equivalente algo que no lo es.
"""
from __future__ import annotations

from collections.abc import Mapping
from functools import cached_property
from typing import Any

from golmodel.ingesta.proveedores.anthropic import Anthropic
from golmodel.ingesta.proveedores.api_football import ApiFootball
from golmodel.ingesta.proveedores.base import Proveedor
from golmodel.ingesta.proveedores.cadena import (
    Cadena,
    Eslabon,
    Interruptor,
    validador_casa_referencia,
)
from golmodel.ingesta.proveedores.football_data_org import FootballDataOrg
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.proveedores.presupuesto import Presupuesto
from golmodel.ingesta.proveedores.thesportsdb import TheSportsDb
from golmodel.ingesta.proveedores.understat import Understat
from golmodel.ingesta.tipos import Capacidad, Solicitud

# (capacidad, proveedor) -> (equivalente, nota). Fuente única de verdad.
EQUIVALENCIA: dict[tuple[Capacidad, str], tuple[bool, str]] = {
    (Capacidad.FIXTURES, "api_football"): (True, ""),
    (Capacidad.FIXTURES, "football_data_org"): (True, "Sin ids de API-Football: lesiones/alineaciones no disponibles."),
    (Capacidad.FIXTURES, "odds_api"): (True, "Calendario tomado del feed de cuotas: sin id de API-Football "
                                             "(lesiones y alineaciones no disponibles)."),
    (Capacidad.FIXTURES, "thesportsdb"): (True, "Datos comunitarios: revisar horarios."),
    (Capacidad.RESULTADOS, "api_football"): (True, ""),
    (Capacidad.RESULTADOS, "football_data_org"): (True, ""),
    (Capacidad.RESULTADOS, "football_data_csv"): (True, "El CSV se publica 1-2 veces por semana."),
    (Capacidad.RESULTADOS, "thesportsdb"): (False, "Resultado no confirmado: no liquida picks hasta "
                                                   "que otra fuente coincida."),
    (Capacidad.XG, "understat"): (True, ""),
    (Capacidad.XG_JUGADORES, "understat"): (True, ""),
    (Capacidad.LESIONES, "api_football"): (True, ""),
    (Capacidad.ALINEACIONES, "api_football"): (True, ""),
    (Capacidad.CUOTAS, "odds_api"): (True, ""),
    (Capacidad.CUOTAS, "api_football"): (True, "Cuesta requests del límite diario."),
    (Capacidad.CUOTAS_CIERRE, "odds_api"): (True, ""),
    (Capacidad.CUOTAS_CIERRE, "api_football"): (True, ""),
    (Capacidad.CUOTAS_CIERRE, "football_data_csv"): (True, "Cierre tomado del CSV (solo 1X2 y OU 2.5)."),
    (Capacidad.CALENDARIO, "api_football"): (True, ""),
}

CONOCIDOS = frozenset(nombre for _, nombre in EQUIVALENCIA)


class _FootballDataCsv(Proveedor):
    """El proveedor de `football_data_csv.py`, que se carga la primera vez que se le pide algo: trae pandas, y el proceso de cierre no lo usa. Lo que se
    sabe de él antes de cargarlo va repetido aquí."""

    nombre = "football_data_csv"
    capacidades = frozenset({Capacidad.RESULTADOS, Capacidad.CUOTAS_CIERRE, Capacidad.CUOTAS})
    ligas = frozenset({"EPL", "SA", "MX1", "MLS", "BR1", "LL", "BUN", "L1", "ERE", "BEL", "POR"})

    def __init__(self, **kw: Any):
        self._kw = kw

    @cached_property
    def _cargado(self) -> Proveedor:
        from golmodel.ingesta.proveedores.football_data_csv import FootballDataCsv
        return FootballDataCsv(**self._kw)

    @property
    def http(self):
        return self._cargado.http

    def obtener(self, solicitud: Solicitud) -> list[Any]:
        return self._cargado.obtener(solicitud)


def cliente_de_pago(nombre: str, cfg: dict[str, Any], llaves: Mapping[str, str | None], presupuestos: dict[str, Presupuesto] | None = None,
                    registrar=None) -> Proveedor | Anthropic | None:
    """El cliente de un proveedor con costo o con cupo (R17), con su presupuesto y su registro. Es el mismo para todos los deportes. None si no hay llave."""
    kw = {"presupuesto": (presupuestos or construir_presupuestos(cfg))[nombre]} | ({"registrar": registrar} if registrar else {})
    if not (llave := llaves.get({"api_football": "API_FOOTBALL_KEY", "odds_api": "ODDS_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}[nombre])):
        return None
    if nombre == "anthropic":
        return Anthropic(llave, **kw)
    if nombre == "api_football":
        return ApiFootball(llave, **kw)
    f = cfg["fuentes"]["odds_api"]
    return OddsApi(llave, regiones=f["regiones"], mercados=f["mercados"], **kw)


def construir_proveedores(cfg: dict[str, Any], llaves: dict[str, str | None],
                          registrar=None, presupuestos: dict[str, Presupuesto] | None = None) -> dict[str, Proveedor]:
    """`presupuestos`: los de `construir_presupuestos`, los mismos que van a las cadenas. Los que tienen costo o cupo nacen con el suyo."""
    kw = {"registrar": registrar} if registrar else {}
    f = cfg["fuentes"]
    p: dict[str, Proveedor] = {
        "football_data_csv": _FootballDataCsv(**kw),
        "thesportsdb": TheSportsDb(llaves.get("THESPORTSDB_KEY") or "123", **kw),
        "understat": Understat(pausa_s=f["understat"]["min_segundos_entre_requests"], **kw),
    }
    p |= {nombre: cliente for nombre in ("api_football", "odds_api") if (cliente := cliente_de_pago(nombre, cfg, llaves, presupuestos, registrar))}
    if llaves.get("FOOTBALL_DATA_ORG_KEY"):
        p["football_data_org"] = FootballDataOrg(llaves["FOOTBALL_DATA_ORG_KEY"], **kw)
    return p


def construir_presupuestos(cfg: dict[str, Any]) -> dict[str, Presupuesto]:
    f = cfg["fuentes"]
    limites = {
        "api_football": (f["api_football"]["limite_diario"], "dia", f["api_football"]["reserva_diaria"]),
        "odds_api": (f["odds_api"]["creditos_mensuales"], "mes", f["odds_api"]["reserva_cierres"]),
        "anthropic": (cfg["boleto"]["max_lecturas_dia"], "dia_local", 0),
    }
    return {nombre: Presupuesto(nombre, limite, periodo, reserva) for nombre, (limite, periodo, reserva) in limites.items()}


def construir_cadenas(cfg: dict[str, Any], proveedores: dict[str, Proveedor],
                      presupuestos: dict[str, Presupuesto],
                      interruptor: Interruptor | None = None) -> dict[Capacidad, Cadena]:
    interruptor = interruptor or Interruptor()
    cadenas: dict[Capacidad, Cadena] = {}
    for nombre_cap, orden in cfg["cadenas"].items():
        cap = Capacidad(nombre_cap)
        eslabones = []
        for nombre in orden:
            if nombre not in CONOCIDOS:
                raise ValueError(f"cadenas.{cap.value}: no existe el proveedor «{nombre}»; hay {', '.join(sorted(CONOCIDOS))}")
            if (cap, nombre) not in EQUIVALENCIA:
                raise ValueError(f"{nombre} no está aprobado para {cap.value} (ver EQUIVALENCIA)")
            if nombre not in proveedores:
                continue  # sin llave configurada: se omite
            eq, nota = EQUIVALENCIA[(cap, nombre)]
            eslabones.append(Eslabon(proveedores[nombre], equivalente=eq, nota=nota))
        if not eslabones:
            continue
        validador = None
        if cap in (Capacidad.CUOTAS, Capacidad.CUOTAS_CIERRE):
            validador = validador_casa_referencia(cfg["mercado"]["casa_referencia"].lower())
        cadenas[cap] = Cadena(cap, eslabones, interruptor=interruptor, presupuestos=presupuestos,
                              validador=validador,
                              familia_xg=cfg["modelo"].get("familia_xg")
                              if cap in (Capacidad.XG, Capacidad.XG_JUGADORES) else None)
    return cadenas


def armar(cfg: dict[str, Any], llaves: dict[str, str | None], registrar=None,
          interruptor: Interruptor | None = None) -> tuple[dict[Capacidad, Cadena], dict[str, Presupuesto]]:
    """Las cadenas de un proceso y sus presupuestos. Los presupuestos van primero: son los mismos en las cadenas y en los clientes que gastan."""
    presupuestos = construir_presupuestos(cfg)
    proveedores = construir_proveedores(cfg, llaves, registrar, presupuestos)
    return construir_cadenas(cfg, proveedores, presupuestos, interruptor), presupuestos
