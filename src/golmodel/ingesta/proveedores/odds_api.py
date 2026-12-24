"""The Odds API v4 (plan Free: 500 créditos/mes; costo = mercados × regiones).

Documentación: https://the-odds-api.com/liveapi/guides/v4/
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from golmodel.ingesta.proveedores.base import ErrorFormato, Proveedor
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.ingesta.tipos import Capacidad, CuotaExterna, PartidoExterno, Solicitud

BASE_URL = "https://api.the-odds-api.com"

SPORT_KEYS = {  # VERIFICAR EN DOCUMENTACIÓN con GET /v4/sports (no cuesta créditos)
    "EPL": "soccer_epl",
    "SA": "soccer_italy_serie_a",
    "MX1": "soccer_mexico_ligamx",
    "MLS": "soccer_usa_mls",
    "BR1": "soccer_brazil_campeonato",
    "LL": "soccer_spain_la_liga",
    "BUN": "soccer_germany_bundesliga",
    "L1": "soccer_france_ligue_one",
    "ERE": "soccer_netherlands_eredivisie",
    "BEL": "soccer_belgium_first_div",
    "POR": "soccer_portugal_primeira_liga",
}
# Ligas cuya clave no está confirmada: se busca (gratis) en GET /v4/sports la primera clave activa que contenga
# todas las palabras de un grupo. Si no aparece, el proveedor entrega vacío y la cadena pasa al siguiente.
CLAVES_A_DESCUBRIR = {"MXF": [("mexico", "women"), ("mexico", "femenil"), ("ligamx", "women")]}
LINEAS = {1.5, 2.5, 3.5}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fin(hasta: date | datetime) -> str:
    """Hasta cuándo se piden partidos: ese instante o, si solo se sabe el día, el final de ese día UTC."""
    return _iso(hasta if isinstance(hasta, datetime) else datetime.combine(hasta, datetime.min.time(), timezone.utc) + timedelta(days=1))


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def parse_eventos(cuerpo: Any, tipo: str, observada_en: datetime | None = None) -> list[CuotaExterna]:
    """observada_en: momento de NUESTRA consulta. La frescura se mide desde ahí, no desde el
    last_update de la casa (una cuota que no cambió en 2 h sigue siendo la cuota actual)."""
    if not isinstance(cuerpo, list):
        raise ErrorFormato("odds_api", "se esperaba una lista de eventos")
    salida = []
    for ev in cuerpo:
        local, visit = ev["home_team"], ev["away_team"]
        inicio = _parse_iso(ev["commence_time"])
        for casa in ev.get("bookmakers", []):
            capt = observada_en or _parse_iso(casa.get("last_update") or ev["commence_time"])
            for m in casa.get("markets", []):
                for o in m.get("outcomes", []):
                    sel = None
                    if m["key"] == "h2h":
                        sel = {local: "1X2:1", visit: "1X2:2", "Draw": "1X2:X"}.get(o["name"])
                    elif m["key"] == "totals" and o.get("point") in LINEAS:
                        sel = f"OU:{o['point']}:{o['name'].lower()}"
                    elif m["key"] == "btts":
                        sel = {"Yes": "BTTS:si", "No": "BTTS:no"}.get(o["name"])
                    if sel:
                        salida.append(CuotaExterna("odds_api", casa["key"], sel, float(o["price"]),
                                                   tipo, capt, local, visit, inicio, ev["id"]))
    return salida


def parse_resultados(cuerpo: Any, liga: str) -> list[PartidoExterno]:
    """/scores → partidos finalizados con marcador (los no terminados se ignoran)."""
    if not isinstance(cuerpo, list):
        raise ErrorFormato("odds_api", "se esperaba una lista de resultados")
    out = []
    for ev in cuerpo:
        if not ev.get("completed") or not ev.get("scores"):
            continue
        goles = {str(x.get("name")): x.get("score") for x in ev["scores"]}
        try:
            gl, gv = int(goles[ev["home_team"]]), int(goles[ev["away_team"]])
        except (KeyError, TypeError, ValueError):
            continue
        out.append(PartidoExterno("odds_api", liga, _parse_iso(ev["commence_time"]), ev["home_team"], ev["away_team"],
                                  "finalizado", goles_local=gl, goles_visitante=gv, id_externo=ev.get("id")))
    return out


def parse_calendario(cuerpo: Any, liga: str) -> list[PartidoExterno]:
    """Calendario de la liga a partir del listado de eventos (sin cuotas)."""
    if not isinstance(cuerpo, list):
        raise ErrorFormato("odds_api", "se esperaba una lista de eventos")
    return [PartidoExterno("odds_api", liga, _parse_iso(ev["commence_time"]), ev["home_team"], ev["away_team"],
                           "programado", id_externo=ev["id"]) for ev in cuerpo]


class OddsApi(Proveedor):
    nombre = "odds_api"
    capacidades = frozenset({Capacidad.CUOTAS, Capacidad.CUOTAS_CIERRE, Capacidad.FIXTURES})
    ligas = frozenset(SPORT_KEYS) | frozenset(CLAVES_A_DESCUBRIR)
    presupuesto = "odds_api"

    def __init__(self, api_key: str, *, regiones: list[str], mercados: list[str], **kw: Any):
        self.api_key = api_key
        self.regiones = regiones
        self.mercados = mercados
        self.http = ClienteHTTP(self.nombre, BASE_URL, **kw)
        self._descubiertas: dict[str, str | None] = {}

    @property
    def ligas_claves(self) -> dict[str, str]:
        """Claves de las ligas con modelo propio (incluidas las ya descubiertas): no entran como «solo mercado»."""
        return {**SPORT_KEYS, **{k: v for k, v in self._descubiertas.items() if v}}

    def clave_liga(self, liga: str) -> str | None:
        if liga in SPORT_KEYS:
            return SPORT_KEYS[liga]
        if liga not in self._descubiertas:
            self.deportes_futbol()                       # descubre todas las claves pendientes de una vez
        return self._descubiertas.get(liga)

    def _descubrir(self, deportes: list[dict]) -> None:
        claves = [str(d["key"]).lower() for d in deportes]
        for liga, grupos in CLAVES_A_DESCUBRIR.items():
            self._descubiertas[liga] = next((k for grupo in grupos for k in claves if all(w in k for w in grupo)), None)

    def costo_estimado(self, s: Solicitud) -> int:
        if s.capacidad is Capacidad.FIXTURES:
            return 0     # VERIFICAR EN DOCUMENTACIÓN: /events no consume créditos (el contador real lo confirma)
        return self._por_cuotas

    @property
    def _por_cuotas(self) -> int:
        """Lo que cuesta una consulta de /odds."""
        return len(self.regiones) * len(self.mercados)

    def consultar(self, ruta: str, params: dict[str, Any], *, previsto: int, para_cierre: bool = False) -> Any:
        """Toda petición a The Odds API. `previsto`: los créditos que debe costar; se anotan los que diga la respuesta o, si contestó bien sin decirlo,
        los previstos."""
        def costo(r) -> int:
            v = r.headers.get("x-requests-last")
            return int(v) if v and v.isdigit() else previsto if r.status_code < 400 else 0
        return self.http.get_json(ruta, {"apiKey": self.api_key, **params}, costo=costo, previsto=previsto, para_cierre=para_cierre, restante=self._restante)

    def exigir(self, creditos: int) -> None:
        """`SinPresupuesto` si esos créditos ya no caben fuera de la reserva de los cierres. No pide nada."""
        if self.http.presupuesto is not None:
            self.http.presupuesto.exigir(creditos)

    @staticmethod
    def _restante(r):
        v = r.headers.get("x-requests-remaining")
        try:
            return int(float(v)) if v else None
        except ValueError:
            return None

    # --- competiciones sin modelo (solo mercado): descubrimiento gratis y cuotas por clave de deporte ---
    def deportes_futbol(self) -> list[dict]:
        """GET /v4/sports (no consume créditos): deportes de fútbol activos [{key, title, active}]."""
        cuerpo = self.consultar("/v4/sports", {}, previsto=0)
        if not isinstance(cuerpo, list):
            raise ErrorFormato("odds_api", "se esperaba una lista de deportes")
        futbol = [d for d in cuerpo if str(d.get("key", "")).startswith("soccer_") and d.get("active")]
        self._descubrir(futbol)
        return futbol

    def eventos_deporte(self, clave: str, hasta: date | datetime) -> list[PartidoExterno]:
        """Calendario por clave de deporte (/events, sin cuotas)."""
        return parse_calendario(self.consultar(f"/v4/sports/{clave}/events", {"dateFormat": "iso", "commenceTimeTo": _fin(hasta)}, previsto=0), clave)

    def cuotas_deporte(self, clave: str, hasta: date | datetime) -> list[CuotaExterna]:
        params: dict[str, Any] = {
            "regions": ",".join(self.regiones), "markets": ",".join(self.mercados),
            "oddsFormat": "decimal", "dateFormat": "iso",
            "commenceTimeTo": _fin(hasta)}
        cuerpo = self.consultar(f"/v4/sports/{clave}/odds", params, previsto=self._por_cuotas)
        return parse_eventos(cuerpo, "actual", observada_en=datetime.now(timezone.utc))

    def resultados_deporte(self, clave: str, dias: int = 3) -> list[PartidoExterno]:
        """GET /v4/sports/{clave}/scores?daysFrom=N (2 créditos): partidos TERMINADOS de los últimos N días (máx. 3).
        Así las competiciones solo-mercado (selecciones) dejan de quedarse en «programado» y el modelo aprende del resultado."""
        cuerpo = self.consultar(f"/v4/sports/{clave}/scores", {"daysFrom": max(1, min(int(dias), 3)), "dateFormat": "iso"}, previsto=2)
        return parse_resultados(cuerpo, clave)

    def obtener(self, s: Solicitud) -> list[Any]:
        ahora = datetime.now(timezone.utc)
        clave = self.clave_liga(s.liga)
        if clave is None:
            return []                    # la liga no está en The Odds API: la cadena usa el siguiente proveedor
        if s.capacidad is Capacidad.FIXTURES:
            # Solo partidos por venir; la consulta registra su costo real según el header del proveedor.
            params = {"dateFormat": "iso"}
            if s.hasta:
                params["commenceTimeTo"] = _fin(s.fin or s.hasta)
            return parse_calendario(self.consultar(f"/v4/sports/{clave}/events", params, previsto=0), s.liga)
        params: dict[str, Any] = {
            "regions": ",".join(self.regiones),
            "markets": ",".join(self.mercados), "oddsFormat": "decimal", "dateFormat": "iso",
        }
        if s.desde:
            params["commenceTimeFrom"] = _iso(datetime.combine(s.desde, datetime.min.time(), timezone.utc))
        if s.hasta:
            params["commenceTimeTo"] = _fin(s.fin or s.hasta)
        if s.ids_partido.get(self.nombre):
            params["eventIds"] = s.ids_partido[self.nombre]
        cuerpo = self.consultar(f"/v4/sports/{clave}/odds", params, previsto=self._por_cuotas, para_cierre=s.para_cierre)
        tipo = "cierre" if s.capacidad is Capacidad.CUOTAS_CIERRE else "actual"
        return parse_eventos(cuerpo, tipo, observada_en=ahora)
