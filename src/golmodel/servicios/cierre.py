"""La cuota de cierre de los partidos programados (`cierres_programados`), unos minutos antes de su inicio. La corre `jobs/cierre.py`.

Cada cierre va solo y en pasos que se confirman por separado: se reclama, se consulta y se anota. Mientras contesta el proveedor no hay transacción abierta
ni filas apartadas.

El reclamo cuenta el intento antes de gastarlo y escribe que quedó a la mitad; el resultado lo reemplaza. Si el proceso muere ahí, otra vuelta lo retoma
pasado `RECLAMO_S`, y entre todas no lo consultan más de `cierre.reintentos` veces.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from golmodel import repositorio as repo
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.ingesta.proveedores.cadena import ResultadoCadena
from golmodel.ingesta.tipos import Calidad, Capacidad, Solicitud

log = logging.getLogger("golmodel.cierre")

RECLAMO_S = 60                                              # un cierre reclamado se respeta este tiempo; una consulta normal tarda segundos
A_LA_MITAD = "la consulta se quedó a la mitad"              # `ultimo_error` mientras está reclamado

_LIBRES = """
    FROM cierres_programados c JOIN partidos p ON p.id = c.partido_id JOIN ligas l ON l.id = p.liga_id
    WHERE l.activa AND c.estado = 'pendiente' AND c.intentos < %(tope)s AND c.programado_para <= %(ahora)s AND p.inicio > %(ya_empezado)s
      AND (c.ultimo_error IS DISTINCT FROM %(a_la_mitad)s OR c.actualizado_en <= now() - make_interval(secs => %(reclamo_s)s))"""


def atrasados(conn, ahora: datetime, margen: timedelta) -> int:
    """Los que debieron tomarse hace más de `margen` y siguen pendientes. Los de hace más de un día ya no se cuentan: no hay nada que hacer con ellos."""
    return conn.execute("""SELECT count(*) AS n FROM cierres_programados c JOIN partidos p ON p.id = c.partido_id JOIN ligas l ON l.id = p.liga_id
                           WHERE l.activa AND c.estado = 'pendiente' AND c.programado_para < %s AND p.inicio > %s
                             AND p.estado NOT IN ('pospuesto','cancelado','abandonado')""", (ahora - margen, ahora - timedelta(days=1))).fetchone()["n"]


def _filtro(cfg: dict, ahora: datetime) -> dict:
    return {"tope": cfg["cierre"]["reintentos"], "ahora": ahora, "ya_empezado": ahora - timedelta(minutes=1), "a_la_mitad": A_LA_MITAD,
            "reclamo_s": RECLAMO_S}


def _reclamar(conn, partido_id: int, cfg: dict, ahora: datetime) -> dict | None:
    """Aparta el cierre y cuenta el intento. None si ya no toca: lo tiene otro, el partido empezó o el recálculo está usando su fila."""
    return conn.execute(f"""
        UPDATE cierres_programados c SET intentos = c.intentos + 1, ultimo_error = %(a_la_mitad)s
        FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE p.id = c.partido_id AND c.partido_id = (SELECT c.partido_id {_LIBRES} AND c.partido_id = %(partido)s FOR UPDATE OF c SKIP LOCKED)
        RETURNING c.partido_id, c.intentos, p.liga_id, p.odds_api_id, p.api_football_id, p.local_id, p.visitante_id, l.codigo AS liga,
                  (p.inicio AT TIME ZONE 'UTC')::date AS dia_utc                      -- el día como lo piden los proveedores
    """, {**_filtro(cfg, ahora), "partido": partido_id}).fetchone()


def _ids(c: dict) -> dict[str, str]:
    return {k: str(v) for k, v in (("odds_api", c["odds_api_id"]), ("api_football", c["api_football_id"])) if v}


def _solicitud(c: dict) -> Solicitud:
    return Solicitud(Capacidad.CUOTAS_CIERRE, c["liga"], desde=c["dia_utc"], hasta=c["dia_utc"], ids_partido=_ids(c), para_cierre=True)


def _anotar(conn, c: dict, estado: str, error: str | None) -> bool:
    """El resultado de un cierre reclamado. Si otra vuelta lo retomó, una cuota todavía vale mientras no haya otra; un error, ya no. False si no valió."""
    return conn.execute("""UPDATE cierres_programados SET estado = %(estado)s, ultimo_error = %(error)s
                           WHERE partido_id = %(partido)s AND estado = 'pendiente' AND (%(error)s::text IS NULL OR intentos = %(intento)s)""",
                        {"estado": estado, "error": error, "partido": c["partido_id"], "intento": c["intentos"]}).rowcount == 1


def _guardar(conn, c: dict, r: ResultadoCadena | None, resolver: ResolverEquipos, sello: datetime) -> str | None:
    """Guarda la cuota de cierre de un partido con la hora de su respuesta. Devuelve None si quedó guardada, o el motivo si no."""
    ids, filas = _ids(c), {}
    if r is not None and r.calidad is not Calidad.SIN_DATOS:
        for q in r.datos:
            if q.id_partido_externo and q.id_partido_externo in ids.values():
                mismo = True
            else:
                lid = resolver.resolver(r.proveedor, q.local, c["liga_id"])
                vid = resolver.resolver(r.proveedor, q.visitante, c["liga_id"])
                mismo = (lid, vid) == (c["local_id"], c["visitante_id"])
            if mismo:
                filas.setdefault(q.casa, []).append((q.seleccion, q.cuota))
    if not filas:
        return "; ".join(r.avisos) if r else "sin cadena de cierre"
    if not _anotar(conn, c, "ok", None):
        return A_LA_MITAD                                                       # otra vuelta lo retomó y ya tiene su sello
    for casa, f in filas.items():
        repo.insertar_cuotas(conn, c["partido_id"], repo.casa_id(conn, casa), f, "cierre", r.proveedor, sello)
    return None


def procesar_pendientes(conn, cfg: dict, cadenas: dict, reloj: Callable[[], datetime], *, al_terminar_etapa: Callable[[], None],
                        seguir: Callable[[], bool] = lambda: True) -> dict:
    """Los cierres que tocan ahora, uno por uno; primero los que llevan menos intentos. Si uno falla, solo se deshace ese y sigue el siguiente.
    Con el proveedor caído la vuelta se corta antes de la falla que lo pausa 15 minutos: los que faltan esperan a la siguiente, sin perder un intento.

    al_terminar_etapa: la entrada pasa su `conn.commit`; se llama tras cada reclamo y cada resultado. seguir: en False no se empieza otro."""
    res = {"ok": 0, "fallido": 0, "reintentar": 0}
    pend = [f["partido_id"] for f in conn.execute(f"SELECT c.partido_id {_LIBRES} ORDER BY c.intentos, p.inicio, c.partido_id", _filtro(cfg, reloj()))]
    cad = cadenas.get(Capacidad.CUOTAS_CIERRE)
    resolver = ResolverEquipos(conn)
    al_terminar_etapa()
    fallas = 0                                                                  # partidos seguidos sin cuota por el error de un proveedor
    for partido_id in pend:
        if not seguir() or (cad and fallas == cad.interruptor.fallos_para_abrir - 1):
            break
        c = _reclamar(conn, partido_id, cfg, reloj())
        al_terminar_etapa()
        if c is None:
            continue
        r = None
        try:
            r = cad.obtener(_solicitud(c)) if cad else None
            sello = reloj()                                                     # la de su respuesta: si tardó, el precio puede ser ya en vivo
            with conn.transaction():
                error = _guardar(conn, c, r, resolver, sello)
        except Exception as e:                                                  # noqa: BLE001
            log.exception("falló el cierre del partido %s", partido_id)
            error = f"error inesperado: {type(e).__name__}"                     # el detalle queda solo en el log
        if r:                                                                   # si otro proveedor dio la cuota, no fue una falla
            fallas = fallas + 1 if error not in (None, A_LA_MITAD) and any(i.resultado == "error" for i in r.intentos) else 0
        if error is None:
            res["ok"] += 1
        else:
            estado = "fallido" if c["intentos"] >= cfg["cierre"]["reintentos"] else "pendiente"
            if _anotar(conn, c, estado, error):
                res["fallido" if estado == "fallido" else "reintentar"] += 1
            else:
                log.warning("otra vuelta retomó el cierre del partido %s: el resultado de esta no cuenta", partido_id)
        al_terminar_etapa()
    return res
