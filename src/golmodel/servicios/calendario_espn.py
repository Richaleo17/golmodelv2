"""Calendario y resultados con ESPN (sin llave y sin costo) para las ligas y competiciones que ESPN cubre.

Por qué (2026-11-27): la Liguilla de Liga MX quedó con partidos duplicados, con fechas tentativas y SIN resultados. The Odds API
publica cada cruce con una fecha provisional y después con la real; con más de 36 h de diferencia se creaba otro partido. Y
football-data no trae la Liguilla. Resultado: Toluca 2-0 Atlas (25-nov) seguía «programado», Chivas-Pachuca aparecía el viernes 27
(es el domingo 29) y se ofrecía «PA(1) Cruz Azul» para un Cruz Azul-León del viernes 27 que no existe.

Qué hace, por liga, con los días de ESPN (su scoreboard agrupa por día de Nueva York):

Mira `dias_atras` días atrás. Si una competición «solo mercado» tiene partidos jugados sin marcador más viejos, llega hasta
`dias_atras_solo_mercado`: cuando cierra una fase, The Odds API deja de publicarla y su última jornada se quedaba sin resultado.

1. Empareja cada evento de ESPN con NUESTRO partido del mismo local y visitante a ≤ `ventana_dias` días: primero el que ya tiene ese
   espn_id; si no, el más cercano en hora. Es uno a uno: dos eventos reales del mismo cruce (series de MLS) se quedan con dos partidos.
2. Al emparejado le pone el espn_id, la hora y el estado de ESPN, y si ESPN lo da por terminado, el marcador (fuente 'espn'). Nunca pisa un
   resultado distinto: lo registra como conflicto. Mientras no tenga resultado también le pone la fase (regular, liguilla o playoff).
3. Duplicado = partido NO emparejado, sin resultado, del mismo cruce que un evento de ESPN a ≤ `ventana_dias` días, en un día que ESPN
   cubre sin ese cruce a ±6 h → 'cancelado' (no existe). Lo que ESPN no lista ni de cerca no se toca.

No crea partidos nuevos ni cambia probabilidades: deja el calendario como es para que el resto (cuotas, predicciones, parlays) trabaje
sobre los partidos reales.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Collection
from datetime import date, datetime, timedelta

from golmodel import repositorio as repo
from golmodel.ingesta.proveedores import espn as E

log = logging.getLogger("golmodel.calendario_espn")
ET = E.ET
MISMO_PARTIDO = timedelta(hours=6)
_ULTIMA: dict[str, datetime] = {}                  # última conciliación del proceso (el job de alineaciones corre cada 10 min)


def _dias(ahora: datetime, atras: int, adelante: int) -> list[date]:
    hoy = ahora.astimezone(ET).date()
    return [hoy + timedelta(days=k) for k in range(-atras, adelante + 1)]


def conciliar(conn, fuente: E.FuenteESPN, cfg: dict, ahora: datetime, *, forzar: bool = False, solo_estos: Collection[int] | None = None) -> dict:
    """solo_estos: ids de los únicos partidos que se pueden cambiar (lo usa el barrido de `scripts/cerrar_pendientes_solo_mercado.py`). Los demás
    cuentan para saber de quién es cada evento, pero no se tocan, y una competición sin ninguno de ellos no se consulta."""
    c = cfg.get("calendario_espn") or {}
    if not c.get("activo", True):
        return {"omitida": "apagada en config"}
    if not forzar and "ultima" in _ULTIMA and ahora - _ULTIMA["ultima"] < timedelta(hours=float(c.get("refresco_h", 3))):
        return {"omitida": "reciente"}
    _ULTIMA["ultima"] = ahora
    ventana = timedelta(days=float(c.get("ventana_dias", 10)))
    atras, adelante = int(c.get("dias_atras", 5)), int(c.get("dias_adelante", 7))
    dias, dias_mercado = _dias(ahora, atras, adelante), _dias(ahora, max(atras, int(c.get("dias_atras_solo_mercado", 14))), adelante)
    t0, t0_mercado = (datetime.combine(d[0], datetime.min.time(), ET) for d in (dias, dias_mercado))
    t1 = datetime.combine(dias[-1] + timedelta(days=1), datetime.min.time(), ET)
    filas = [dict(f) for f in conn.execute("""
        SELECT p.id, p.liga_id, p.inicio, p.estado, p.local_id, p.visitante_id, p.espn_id, p.goles_local, p.goles_visitante,
               p.resultado_confirmado, p.fase, l.codigo, l.odds_api_sport_key, l.solo_mercado
        FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE l.activa AND p.inicio >= %s AND p.inicio < %s""",
        (t0_mercado - ventana, t1 + ventana)).fetchall()]
    por_liga: dict[int, list[dict]] = defaultdict(list)
    for f in filas:
        por_liga[f["liga_id"]].append(f)
    res = {"ligas": 0, "consultas": 0, "errores": 0, "emparejados": 0, "resultados": 0, "reprogramados": 0, "duplicados": 0,
           "conflictos": 0, "sin_resolver": 0, "cambios": []}
    from golmodel.servicios.alineaciones import _resolver_para
    resolvers: dict = {}
    for liga_id, ps in por_liga.items():
        slug = E.liga_espn(ps[0]["codigo"], ps[0]["odds_api_sport_key"])
        mios = ps if solo_estos is None else [p for p in ps if p["id"] in solo_estos]
        pendientes = [p for p in mios if p["estado"] != "finalizado" and t0 <= p["inicio"] < t1]
        # De «solo mercado» se mira más atrás, y solo hasta el jugado más viejo que sigue sin marcador.
        viejos = [p["inicio"] for p in mios if p["solo_mercado"] and p["estado"] in ("programado", "en_juego") and t0_mercado <= p["inicio"] < t0]
        dias_liga = [d for d in dias_mercado if d >= min(viejos).astimezone(ET).date()] if viejos else dias
        if not slug or not (pendientes or viejos):
            continue                                                     # ESPN no cubre esta liga, o no hay nada que arreglar
        res["ligas"] += 1
        eventos: dict[str, E.EventoESPN] = {}
        cubiertos: set[date] = set()
        for d in dias_liga:
            try:
                for ev in fuente.eventos(slug, datetime.combine(d, datetime.min.time(), ET)):
                    eventos[ev.id] = ev
                cubiertos.add(d)
            except Exception:                                            # noqa: BLE001 — un día que falla no se juzga
                res["errores"] += 1
            res["consultas"] += 1
        r = _resolver_para(conn, resolvers, bool(ps[0]["solo_mercado"]))
        cruces: list[tuple[E.EventoESPN, int, int]] = []
        for ev in eventos.values():
            try:
                with conn.transaction():
                    lid, vid = r.resolver("espn", ev.local, liga_id), r.resolver("espn", ev.visitante, liga_id)
            except Exception:                                            # noqa: BLE001
                lid = vid = None
            if lid is None or vid is None:
                res["sin_resolver"] += 1
                continue
            cruces.append((ev, lid, vid))
        _aplicar(conn, ps, cruces, cubiertos, ventana, res, solo_estos)
    res["cambios"] = res["cambios"][:40]
    return res


def jugados_despues(fuente: E.FuenteESPN, codigo: str, despues_de: datetime, antes_de: date, tope: int) -> int:
    """Cuántos partidos de la fase regular de la liga da ESPN por terminados después de esa hora y antes de ese día. Deja de contar al pasar de `tope`.
    Si un día no contesta, el error sale: no se sabe."""
    n, d = 0, despues_de.astimezone(ET).date()
    while d < antes_de and n <= tope:
        eventos = fuente.eventos(E.liga_espn(codigo), datetime.combine(d, datetime.min.time(), ET))
        n += sum(ev.estado == "finalizado" and ev.fase in (None, "regular") and ev.inicio > despues_de + timedelta(hours=1) for ev in eventos)
        d += timedelta(days=1)
    return n


class _HastaQueFalle:
    """ESPN, sin volver a preguntarle después del primer error: con semanas de por medio, esperar cada día detendría la corrida."""

    def __init__(self, fuente: E.FuenteESPN):
        self.fuente, self.error = fuente, None

    def eventos(self, liga: str, dia: datetime) -> list[E.EventoESPN]:
        if self.error is not None:
            raise self.error
        try:
            return self.fuente.eventos(liga, dia)
        except Exception as e:
            self.error = e
            raise


def cerrar_viejos(conn, fuente: E.FuenteESPN, cfg: dict, ahora: datetime, partidos: list[dict]) -> bool:
    """Le pone a esos partidos (`id`, `inicio`), por viejos que sean, lo que ESPN diga de ellos. True si contestó todos los días y se reconocieron
    todos sus equipos: entonces, de los que siguen igual, ESPN no tiene ese partido en su fecha."""
    c = cfg["calendario_espn"] | {"dias_atras": (ahora - min(p["inicio"] for p in partidos)).days + 1, "dias_adelante": 0}
    r = conciliar(conn, _HastaQueFalle(fuente), cfg | {"calendario_espn": c}, ahora, forzar=True, solo_estos={p["id"] for p in partidos})
    return bool(r.get("consultas")) and not r["errores"] and not r["sin_resolver"]


def _aplicar(conn, ps: list[dict], cruces: list, cubiertos: set[date], ventana: timedelta, res: dict,
             solo_estos: Collection[int] | None = None) -> None:
    pares = []
    for ev, lid, vid in cruces:
        for p in ps:
            if (p["local_id"], p["visitante_id"]) != (lid, vid) or abs(p["inicio"] - ev.inicio) > ventana:
                continue
            if p["espn_id"] and p["espn_id"] != ev.id:
                continue                                                 # ya es de otro evento de ESPN
            pares.append(((0 if p["espn_id"] == ev.id else 1, abs((p["inicio"] - ev.inicio).total_seconds())), ev, p))
    usados_ev, usados_p, con_dueno = set(), set(), set()                 # con_dueno: el evento ya quedó en un partido nuestro
    for _, ev, p in sorted(pares, key=lambda x: x[0]):
        if ev.id in usados_ev or p["id"] in usados_p:
            continue
        usados_ev.add(ev.id)
        usados_p.add(p["id"])
        if solo_estos is not None and p["id"] not in solo_estos:
            if p["estado"] == "finalizado":
                con_dueno.add(ev.id)
            continue
        con_dueno.add(ev.id)
        _actualizar(conn, p, ev, res)
    for p in ps:                                                         # duplicados: del mismo cruce, sin evento propio
        if solo_estos is not None and p["id"] not in solo_estos:
            continue
        if p["id"] in usados_p or p["estado"] in ("finalizado", "cancelado", "abandonado") or p["goles_local"] is not None or p["espn_id"]:
            continue
        if p["inicio"].astimezone(ET).date() not in cubiertos:
            continue
        mismos = [ev for ev, lid, vid in cruces if (lid, vid) == (p["local_id"], p["visitante_id"])]
        if not mismos or any(abs(ev.inicio - p["inicio"]) <= MISMO_PARTIDO for ev in mismos):
            continue
        if not any(abs(ev.inicio - p["inicio"]) <= ventana and ev.id in con_dueno for ev in mismos):
            continue
        if not repo.cancelar_duplicado(conn, p["id"]):
            continue
        res["duplicados"] += 1
        res["cambios"].append(f"#{p['id']} {p['codigo']}: duplicado (ESPN no lo tiene ese día) → cancelado")


def _actualizar(conn, p: dict, ev: E.EventoESPN, res: dict) -> None:
    res["emparejados"] += 1
    if p["espn_id"] != ev.id:
        repo.fijar_id_externo(conn, p["id"], "espn", ev.id)
    if ev.fase and ev.fase != p["fase"] and p["goles_local"] is None:
        repo.fijar_fase(conn, p["id"], ev.fase)
    if ev.estado == "finalizado" and ev.goles_local is not None and ev.goles_visitante is not None:
        accion = repo.aplicar_resultado(conn, p, (ev.goles_local, ev.goles_visitante), "espn", "espn", inicio=ev.inicio)
        if accion == "conflicto":
            res["conflictos"] += 1
        elif accion == "resultado":
            res["resultados"] += 1
            res["cambios"].append(f"#{p['id']} {p['codigo']}: resultado {ev.goles_local}-{ev.goles_visitante} (ESPN)")
        return
    if p["estado"] == "finalizado" or p["goles_local"] is not None:
        return
    if ev.estado in ("pospuesto", "cancelado", "abandonado") and abs(ev.inicio - p["inicio"]) > MISMO_PARTIDO:
        return                         # ESPN conserva la fecha vieja de un partido aplazado: si ya tenemos la nueva, no se regresa
    if ev.estado == "en_juego" or ev.estado == p["estado"] and abs((ev.inicio - p["inicio"]).total_seconds()) <= 60:
        if ev.estado != p["estado"]:
            repo.marcar_estado(conn, p["id"], ev.estado)
        return
    if not repo.marcar_estado(conn, p["id"], ev.estado, ev.inicio):
        return
    res["reprogramados"] += 1
    res["cambios"].append(f"#{p['id']} {p['codigo']}: {p['inicio']:%d-%m %H:%M} → {ev.inicio:%d-%m %H:%M} UTC ({ev.estado})")
