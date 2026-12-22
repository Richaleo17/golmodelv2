"""Diagnóstico de SOLO LECTURA para revisar los datos reales desde fuera (p. ej. Claude Code).

* Falla cerrado: sin DIAG_TOKEN en el entorno, todo responde 503.
* Solo consultas fijas, en una sesión que PostgreSQL mantiene en solo lectura y con tope de tiempo. No acepta SQL.
* No expone llaves, contraseñas ni la configuración de entorno. Los errores, como en la API: 422 sin la entrada y 500 con número de incidente.
* Sin tope de tamaño a propósito: todas las rutas son GET sin cuerpo, así que nunca se lee lo que venga en él.
"""
from __future__ import annotations

import hmac
import os
from datetime import date, datetime, timedelta, timezone
from typing import Iterator
from zoneinfo import ZoneInfo

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from psycopg.rows import dict_row

from golmodel import db, limites
from golmodel.config import cargar

# Opciones de la SESIÓN: valen para todas sus transacciones, también después de un rollback o un commit.
OPCIONES = ("-c default_transaction_read_only=on -c statement_timeout=15s "
            "-c search_path=golmodel,public -c timezone=UTC")

app = FastAPI(title="golmodelv2-diag", docs_url=None, redoc_url=None, openapi_url=None)
app.router.route_class = limites.Ruta
app.add_exception_handler(RequestValidationError, limites.error_validacion)
app.add_exception_handler(Exception, limites.error_interno)


def autorizar(authorization: str = Header(default="")) -> None:
    token = os.environ.get("DIAG_TOKEN", "").strip()
    if len(token) < 16:
        raise HTTPException(503, "Diagnóstico desactivado: falta DIAG_TOKEN (mínimo 16 caracteres).")
    dado = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(dado.encode(), token.encode()):
        raise HTTPException(401, "Token inválido.")


def conexion() -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(db.url(), row_factory=dict_row, options=OPCIONES)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _hoy(cfg: dict) -> date:
    """El día de hoy en la zona del negocio (`zona_horaria`), no en la del servidor."""
    return datetime.now(ZoneInfo(cfg["zona_horaria"])).date()


@app.get("/salud")
def salud():
    return {"ok": True}


@app.get("/diag/resumen", dependencies=[Depends(autorizar)])
def resumen(conn=Depends(conexion)):
    q = lambda sql: [dict(r) for r in conn.execute(sql)]          # noqa: E731
    return {
        "partidos_por_liga": q("""SELECT l.codigo, count(*) FILTER (WHERE p.estado = 'finalizado') AS finalizados,
                                         count(*) FILTER (WHERE p.estado = 'programado') AS programados
                                  FROM partidos p JOIN ligas l ON l.id = p.liga_id GROUP BY l.codigo ORDER BY 1"""),
        "modelo": q("""SELECT id, origen, tipo_ajuste, creado_en, datos_hasta, n_partidos, hiperparametros - 'alpha' AS hiperparametros
                    FROM versiones_modelo WHERE origen = 'produccion' ORDER BY creado_en DESC LIMIT 3"""),
        "predicciones_por_liga": q("""SELECT l.codigo, count(DISTINCT pr.partido_id) AS partidos FROM predicciones pr
                                      JOIN partidos p ON p.id = pr.partido_id JOIN ligas l ON l.id = p.liga_id
                                      GROUP BY 1 ORDER BY 1"""),
        # LATERAL: la vista se evalúa por partido (con índice) y no sobre todo el histórico de cuotas.
        "cuotas_vigentes_por_casa": q("""SELECT c.nombre AS casa, count(*) AS n FROM partidos p
                                         JOIN LATERAL (SELECT casa_id FROM v_cuota_vigente v WHERE v.partido_id = p.id) q ON true
                                         JOIN casas_apuestas c ON c.id = q.casa_id
                                         WHERE p.estado = 'programado' AND p.inicio > now()
                                         GROUP BY 1 ORDER BY n DESC, 1 LIMIT 10"""),
        "ejecuciones": q("SELECT id, tipo, estado, iniciada_en, terminada_en FROM ejecuciones ORDER BY id DESC LIMIT 5"),
    }


@app.get("/diag/partido", dependencies=[Depends(autorizar)])
def partido(q: str = Query(min_length=3, max_length=60), conn=Depends(conexion)):
    """Por partido: probabilidades modelo/mercado/decisión, λ, CRS y cuánto historial tiene cada equipo."""
    filas = conn.execute("""
        SELECT p.id, p.inicio, p.estado, l.codigo AS liga, el.nombre AS local, ev.nombre AS visitante,
               p.local_id, p.visitante_id, p.goles_local, p.goles_visitante
        FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id
        JOIN equipos ev ON ev.id = p.visitante_id
        WHERE (el.nombre ILIKE %(q)s OR ev.nombre ILIKE %(q)s) AND p.inicio > now() - interval '3 days'
        ORDER BY p.inicio LIMIT 3""", {"q": f"%{q}%"}).fetchall()
    salida = []
    for f in filas:
        pr = conn.execute("""SELECT id, version_id, lambda_local, lambda_visitante, lambda_mercado_local,
                                    lambda_mercado_visitante, rho, crs_total, crs_alerta, crs_completo, ajuste_local, ajuste_visitante
                             FROM predicciones WHERE partido_id = %s AND origen = 'produccion'
                             ORDER BY creada_en DESC LIMIT 1""", (f["id"],)).fetchone()
        item = {"partido": dict(f), "prediccion": dict(pr) if pr else None}
        if pr:
            item["selecciones"] = [dict(r) for r in conn.execute(
                """SELECT seleccion, p_modelo, p_mercado, p_adj, alpha, alpha_calibrado, p_mercado_consenso
                   FROM predicciones_seleccion WHERE prediccion_id = %s AND seleccion IN
                   ('1X2:1','1X2:X','1X2:2','OU:2.5:over','BTTS:si') ORDER BY seleccion""", (pr["id"],))]
            item["equipos"] = [dict(r) for r in conn.execute(
                """SELECT e.nombre, pe.ataque, pe.defensa, pe.peso_efectivo, pe.usa_prior_ascendido,
                          (SELECT count(*) FROM partidos x WHERE x.estado = 'finalizado'
                             AND (x.local_id = pe.equipo_id OR x.visitante_id = pe.equipo_id)) AS partidos_en_base
                   FROM parametros_equipo pe JOIN equipos e ON e.id = pe.equipo_id
                   WHERE pe.version_id = %s AND pe.equipo_id IN (%s, %s)""",
                (pr["version_id"], f["local_id"], f["visitante_id"]))]
        salida.append(item)
    return {"coincidencias": salida}


def _estado_kpi(conn) -> dict[str, str | None]:
    """Estado de la calibración de cada KPI, el mismo que muestra /dashboard (None: todavía sin versión guardada)."""
    from golmodel.servicios import calibracion_kpi

    vigentes = calibracion_kpi.vigentes(conn)
    return {k: (vigentes.get(k) or {}).get("estado") for k in calibracion_kpi.KPIS}


@app.get("/diag/calibracion", dependencies=[Depends(autorizar)])
def calibracion(conn=Depends(conexion)):
    """¿Las probabilidades de decisión acertaron lo que prometían? (partidos terminados; cuenta una vez cada partido, con la
    última predicción hecha hasta su inicio)"""
    return {"1X2_local": [dict(r) for r in conn.execute("""
        SELECT width_bucket(ps.p_adj, 0, 1, 10) AS cubeta, count(*) AS n, round(avg(ps.p_adj)::numeric, 3) AS p_prometida,
               round(avg((p.goles_local > p.goles_visitante)::int)::numeric, 3) AS frecuencia_real
        FROM partidos p
        JOIN LATERAL (SELECT id FROM predicciones x WHERE x.partido_id = p.id AND x.origen = 'produccion'
                      AND x.creada_en <= p.inicio ORDER BY x.creada_en DESC, x.id DESC LIMIT 1) pr ON true
        JOIN predicciones_seleccion ps ON ps.prediccion_id = pr.id
        WHERE ps.seleccion = '1X2:1' AND p.estado = 'finalizado' AND ps.p_adj IS NOT NULL
        GROUP BY 1 ORDER BY 1""")],
        "kpi": _estado_kpi(conn)}


@app.get("/diag/alpha", dependencies=[Depends(autorizar)])
def alpha(conn=Depends(conexion)):
    """α calibrado por liga/mercado y log-loss de modelo, mercado y mezcla (¿el modelo aporta sobre el mercado?)."""
    r = conn.execute("""SELECT hiperparametros -> 'alpha' AS a FROM versiones_modelo
                        WHERE origen = 'produccion' ORDER BY creado_en DESC LIMIT 1""").fetchone()
    return {"alpha": (r or {}).get("a")}


@app.get("/diag/panel", dependencies=[Depends(autorizar)])
def panel_real(fecha: str = "hoy", conn=Depends(conexion)):
    """Lo mismo que ve la UI en Diario / Qué meter, para revisarlo con datos reales."""
    from golmodel.servicios import sugerencias

    cfg = cargar()
    ahora = datetime.now(timezone.utc)
    d = limites.fecha_consultable(fecha or "hoy", _hoy(cfg))
    pan = sugerencias.panel(conn, cfg, d, ahora)
    pan.pop("texto", None)
    for p in pan["partidos"]:
        p.pop("jugadas", None)
    return pan


@app.get("/diag/etapas", dependencies=[Depends(autorizar)])
def etapas(conn=Depends(conexion)):
    """Qué devolvió cada etapa de la última actualización (avisos incluidos) y las últimas llamadas a APIs."""
    ult = conn.execute("SELECT id FROM ejecuciones WHERE tipo = 'actualizar_todo' ORDER BY id DESC LIMIT 1").fetchone()
    et = [dict(r) for r in conn.execute(
        "SELECT etapa, estado, error, resumen FROM ejecucion_etapas WHERE ejecucion_id = %s ORDER BY orden",
        (ult["id"],))] if ult else []
    ll = [dict(r) for r in conn.execute(
        """SELECT proveedor, endpoint, costo, http_status, realizada_en FROM llamadas_api
           ORDER BY id DESC LIMIT 60""")]
    prog = [dict(r) for r in conn.execute(
        """SELECT l.codigo, min(p.inicio) AS primero, max(p.inicio) AS ultimo, count(*) AS n
           FROM partidos p JOIN ligas l ON l.id = p.liga_id WHERE p.estado = 'programado' GROUP BY 1 ORDER BY 1""")]
    return {"ejecucion": ult and ult["id"], "etapas": et, "llamadas": ll, "programados": prog}


@app.get("/diag/aciertos", dependencies=[Depends(autorizar)])
def aciertos_diag(dias: int = 7, conn=Depends(conexion)):
    """Marcador de aciertos por mercado con datos reales (decisión vs mercado)."""
    from golmodel.servicios import aciertos
    hoy = _hoy(cargar())
    return aciertos.marcador(conn, hoy - timedelta(days=max(1, min(dias, 120))), hoy)


@app.get("/diag/dashboard", dependencies=[Depends(autorizar)])
def dashboard_diag(dias: int = 60, conn=Depends(conexion)):
    from golmodel.servicios import aciertos
    return aciertos.dashboard(conn, _hoy(cargar()), max(7, min(dias, 365)))


@app.get("/diag/alias", dependencies=[Depends(autorizar)])
def alias(conn=Depends(conexion)):
    """Nombres de equipo que las fuentes envían y que no se pudieron unir con seguridad (bloquean partidos)."""
    pend = [dict(r) for r in conn.execute(
        """SELECT l.codigo AS liga, a.fuente, a.nombre_externo, a.veces, a.similitud::float8 AS similitud,
                  e.nombre AS sugerencia
           FROM alias_pendientes a JOIN ligas l ON l.id = a.liga_id LEFT JOIN equipos e ON e.id = a.sugerencia_id
           WHERE NOT a.resuelto ORDER BY l.codigo, a.nombre_externo""")]
    equipos = [dict(r) for r in conn.execute(
        """SELECT l.codigo AS liga, e.nombre FROM equipos e JOIN equipo_temporada et ON et.equipo_id = e.id
           JOIN ligas l ON l.id = et.liga_id
           WHERE et.temporada = (SELECT max(temporada) FROM equipo_temporada x WHERE x.liga_id = et.liga_id)
           GROUP BY 1, 2 ORDER BY 1, 2""")]
    return {"pendientes": pend, "equipos_temporada_actual": equipos}
