"""TheSportsDB v1 (llave gratuita pública).

Último respaldo de fixtures para las 5 ligas (es el único gratuito que cubre
Liga MX y MLS además de API-Football). Sus datos son comunitarios: sus
RESULTADOS se tratan como NO equivalentes y no liquidan picks sin una
segunda fuente que los confirme.  Documentación: https://www.thesportsdb.com/free_sports_api
"""
from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from golmodel.ingesta.proveedores.base import ErrorPlan, ErrorProveedor, ErrorTransitorio, Incompletos, Proveedor, no_se_entendio
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.ingesta.tipos import Capacidad, PartidoExterno, Solicitud

LLAVE_PUBLICA = "123"  # VERIFICAR EN DOCUMENTACIÓN (antes era "3")
NOMBRES_LIGA = {  # VERIFICAR EN DOCUMENTACIÓN
    "EPL": "English Premier League",
    "SA": "Italian Serie A",
    "MX1": "Mexican Primera League",
    "MLS": "American Major League Soccer",
    "BR1": "Brazilian Serie A",
    "LL": "Spanish La Liga",
    "BUN": "German Bundesliga",
    "L1": "French Ligue 1",
    "ERE": "Dutch Eredivisie",
    "BEL": "Belgian First Division A",
    "POR": "Portuguese Primeira Liga",
    "MXF": "Mexican Liga Femenil",
}
# Ids de liga para pedir una temporada completa (eventsseason.php). VERIFICAR EN DOCUMENTACIÓN.
IDS_LIGA = {"MXF": "5206"}


def _estado(ev: dict) -> str:
    s = (ev.get("strStatus") or "").lower()
    if s in ("match finished", "ft", "aet", "pen") or (ev.get("intHomeScore") not in (None, "")
                                                      and s not in ("not started", "ns", "")):
        return "finalizado"
    if "postpon" in s:
        return "pospuesto"
    if "cancel" in s:
        return "cancelado"
    return "programado"


def parse_eventos(cuerpo: dict, liga: str) -> list[PartidoExterno]:
    salida = []
    for ev in cuerpo.get("events") or []:
        ts = ev.get("strTimestamp")
        if ts:
            inicio = datetime.fromisoformat(ts.replace("Z", "")).replace(tzinfo=timezone.utc)
        else:
            inicio = datetime.fromisoformat(f"{ev['dateEvent']}T{ev.get('strTime') or '00:00:00'}"
                                            ).replace(tzinfo=timezone.utc)
        estado = _estado(ev)
        def _int(v):
            return int(v) if v not in (None, "") else None
        salida.append(PartidoExterno(
            fuente="thesportsdb", liga=liga, inicio=inicio, local=ev["strHomeTeam"],
            visitante=ev["strAwayTeam"], estado=estado, temporada=ev.get("strSeason"),
            goles_local=_int(ev.get("intHomeScore")) if estado == "finalizado" else None,
            goles_visitante=_int(ev.get("intAwayScore")) if estado == "finalizado" else None,
            id_externo=str(ev["idEvent"]),
        ))
    return salida


class TheSportsDb(Proveedor):
    nombre = "thesportsdb"
    capacidades = frozenset({Capacidad.FIXTURES, Capacidad.RESULTADOS})
    ligas = frozenset(NOMBRES_LIGA)

    def __init__(self, api_key: str = LLAVE_PUBLICA, max_dias: int = 10, *, dias_adelante: int = 6,
                 pausa_s: float = 2.5, cache_s: float = 600.0, dormir: Callable[[float], None] = time.sleep,
                 reloj: Callable[[], float] = time.monotonic, **kw: Any):
        self.max_dias = max_dias
        self.dias_adelante = dias_adelante      # ligas con id: días futuros que se piden uno por uno
        self.pausa_s = pausa_s                  # entre consultas por día (la llave gratuita da 429 si se le satura)
        self.cache_s = cache_s                  # FIXTURES y RESULTADOS de la misma corrida no repiten consultas
        self._dormir, self._reloj = dormir, reloj
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self.http = ClienteHTTP(self.nombre, f"https://www.thesportsdb.com/api/v1/json/{api_key}",
                                secretos=() if api_key == LLAVE_PUBLICA else (api_key,), **kw)

    def _get(self, ruta: str, params: dict) -> Any:
        k = (ruta, tuple(sorted(params.items())))
        hit = self._cache.get(k)
        if hit and self._reloj() - hit[0] < self.cache_s:
            return hit[1]
        cuerpo = self.http.get_json(ruta, params)
        self._cache[k] = (self._reloj(), cuerpo)
        return cuerpo

    def _parte(self, ruta: str, params: dict, liga: str, que: str, faltan: dict[str, ErrorProveedor]) -> list[PartidoExterno]:
        """Los partidos de una de las consultas. Si falla o no se entiende, `que` queda en `faltan` con su error y lo de las otras se conserva; una
        llave que no sirve no es de una consulta: sale."""
        propia = IDS_LIGA.get(liga)
        try:
            evs = [e for e in (self._get(ruta, params) or {}).get("events") or []
                   if propia is None or str(e.get("idLeague") or propia) == propia]   # por si la API ignora «l»
            return parse_eventos({"events": evs}, liga)
        except ErrorPlan:
            raise
        except ErrorProveedor as e:
            faltan[que] = e
        except Exception as e:                      # noqa: BLE001 — una respuesta que el parser no esperaba
            faltan[que] = no_se_entendio(self.nombre, e)
        return []

    def _dias_liga(self, liga: str, desde: date, hasta: date, faltan: dict[str, ErrorProveedor]) -> list[PartidoExterno]:
        """Partidos día por día, con una pausa entre consultas. Con dos días seguidos en `faltan` ya no se piden los que quedan."""
        salida: list[PartidoExterno] = []
        dias = [desde + timedelta(days=k) for k in range((hasta - desde).days + 1)]
        seguidos = 0
        for k, d in enumerate(dias):
            if k:
                self._dormir(self.pausa_s)
            salida += self._parte("/eventsday.php", {"d": d.isoformat(), "l": NOMBRES_LIGA[liga]}, liga, d.isoformat(), faltan)
            seguidos = seguidos + 1 if d.isoformat() in faltan else 0
            if seguidos == 2:
                faltan.update({x.isoformat(): faltan[d.isoformat()] for x in dias[k + 1:]})
                break
        return salida

    def _completos(self, salida: list[PartidoExterno], faltan: dict[str, ErrorProveedor], pedidas: int) -> list[PartidoExterno]:
        """Lo obtenido, con el aviso de lo que faltó. Si no contestó nada, es una falla y no una lista vacía."""
        if not faltan:
            return salida
        if len(faltan) == pedidas:                  # lo que no es de la red se dice como fue: no se arregla con volver a preguntar
            raise next((e for e in faltan.values() if not e.transitorio), ErrorTransitorio(self.nombre, "no contestó ninguna consulta"))
        return Incompletos(salida, f"{self.nombre} no entregó {len(faltan)} de {pedidas} consultas: {', '.join(faltan)}.")

    def temporada(self, liga: str, temporada: str) -> list[PartidoExterno]:
        """Temporada completa (histórico de ligas sin CSV de football-data). La llave gratuita puede recortar
        el número de eventos por consulta: lo que falte se completa con API-Football."""
        cuerpo = self.http.get_json("/eventsseason.php", {"id": IDS_LIGA[liga], "s": temporada})
        return parse_eventos(cuerpo or {}, liga)

    def obtener(self, s: Solicitud) -> list[Any]:
        if s.temporada and s.desde is None and s.hasta is None and s.liga in IDS_LIGA:
            y = int(s.temporada[:4])                     # «2025-Apertura» y «2026-Clausura» → «2025-2026»
            y = y - 1 if s.temporada.endswith("Clausura") else y
            salida = self.temporada(s.liga, f"{y}-{y + 1}")
            if s.capacidad is Capacidad.RESULTADOS:
                salida = [p for p in salida if p.estado == "finalizado"]
            return salida
        hoy = datetime.now(timezone.utc).date()
        desde, hasta = s.desde or hoy, s.hasta or (s.desde or hoy)
        if s.liga in IDS_LIGA:
            # Ligas con id: 2 consultas (próximos y últimos partidos de la liga) en vez de una por día. La llave
            # gratuita responde 429 si se le pide día por día para todas las ligas.
            salida, faltan, pedidas = [], {}, 2
            for ruta, que in (("/eventsnextleague.php", "próximos"), ("/eventspastleague.php", "últimos")):
                salida += self._parte(ruta, {"id": IDS_LIGA[s.liga]}, s.liga, que, faltan)
            if s.capacidad is Capacidad.FIXTURES:
                d0, d1 = max(desde, hoy), min(hasta, hoy + timedelta(days=self.dias_adelante))
                salida.extend(self._dias_liga(s.liga, d0, d1, faltan))
                pedidas += max((d1 - d0).days + 1, 0)
            unicos = {p.id_externo or (p.local, p.visitante, p.inicio): p for p in salida}
            salida = [p for p in unicos.values() if desde <= p.inicio.date() <= hasta]
            if s.capacidad is Capacidad.RESULTADOS:
                salida = [p for p in salida if p.estado == "finalizado"]
            return self._completos(salida, faltan, pedidas)
        if (hasta - desde).days > self.max_dias:
            desde = hasta - timedelta(days=self.max_dias)
        faltan = {}
        salida = self._dias_liga(s.liga, desde, hasta, faltan)
        if s.capacidad is Capacidad.RESULTADOS:
            salida = [p for p in salida if p.estado == "finalizado"]
        return self._completos(salida, faltan, (hasta - desde).days + 1)
