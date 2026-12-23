"""Job de cierre: cada partido se procesa aislado y se cuentan sus intentos.

Requiere PostgreSQL (GOLMODEL_TEST_ADMIN_DSN), con el mismo esquema y migraciones que test_integracion.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from golmodel import db
from golmodel.config import cargar
from golmodel.ingesta.proveedores.base import ErrorTransitorio
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.tipos import Capacidad, CuotaExterna
from golmodel.servicios import cierre
from tests.test_integracion import Falso, dsn  # noqa: F401

INICIO = datetime(2026, 3, 7, 18, 0, tzinfo=timezone.utc)
AHORA = INICIO - timedelta(minutes=5)


def procesar_pendientes(conn, cfg: dict, cadenas: dict, ahora: datetime) -> dict:
    """Una vuelta a esa hora, confirmada como lo hace `jobs/cierre.py`."""
    return cierre.procesar_pendientes(conn, cfg, cadenas, lambda: ahora, al_terminar_etapa=conn.commit)


@pytest.fixture
def conn(dsn):  # noqa: F811
    c = db.conectar(dsn)
    c.execute("DELETE FROM cierres_programados")
    c.execute("UPDATE ligas SET activa = true WHERE codigo = 'EPL'")
    c.commit()
    yield c
    c.rollback()
    c.close()


def _programar(conn, n: int) -> list[dict]:
    """n partidos con el cierre pendiente; devuelve id y odds_api_id en orden."""
    liga = conn.execute("SELECT id FROM ligas WHERE codigo = 'EPL'").fetchone()["id"]
    out = []
    for _ in range(n):
        ext = uuid.uuid4().hex
        loc, vis = (conn.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id",
                                 (f"{lado} {ext}",)).fetchone()["id"] for lado in ("Local", "Visita"))
        p = conn.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, odds_api_id)
                            VALUES (%s, '2025-2026', %s, %s, %s, %s) RETURNING id, odds_api_id""",
                         (liga, INICIO, loc, vis, ext)).fetchone()
        conn.execute("INSERT INTO cierres_programados (partido_id, programado_para) VALUES (%s, %s)", (p["id"], AHORA))
        out.append(p)
    conn.commit()
    return out


def _cuota(ext: str, casa: str = "pinnacle", seleccion: str = "1X2:1") -> CuotaExterna:
    return CuotaExterna("odds_api", casa, seleccion, 2.10, "cierre", AHORA, "Local", "Visita", INICIO, id_partido_externo=ext)


def _cadenas(responder) -> dict:
    """Cadena real con un proveedor falso: `responder(id externo del partido)` da las cuotas o lanza el error."""
    prov = Falso("odds_api", {Capacidad.CUOTAS_CIERRE}, lambda s: responder(s.ids_partido["odds_api"]))
    return {Capacidad.CUOTAS_CIERRE: Cadena(Capacidad.CUOTAS_CIERRE, [Eslabon(prov)], interruptor=Interruptor())}


def _estado(dsn, partidos) -> list[tuple]:  # noqa: F811
    """Lo que quedó guardado, leído desde otra conexión."""
    with db.conectar(dsn) as c:
        filas = {r["partido_id"]: r for r in c.execute("SELECT * FROM cierres_programados")}
    return [(filas[p["id"]]["estado"], filas[p["id"]]["intentos"]) for p in partidos]


def _con_cuota_de_cierre(dsn, partidos) -> list[int]:  # noqa: F811
    with db.conectar(dsn) as c:
        return [c.execute("SELECT count(*) AS n FROM cuotas WHERE partido_id = %s AND tipo = 'cierre'",
                          (p["id"],)).fetchone()["n"] for p in partidos]


def test_config_trae_cierre_reintentos():
    cfg = cargar()
    assert cfg["cierre"]["reintentos"] >= 1
    assert "reintentos" not in cfg["auto"]                       # vivía ahí, sin que nadie la leyera


@pytest.mark.parametrize("error", [ErrorTransitorio("odds_api", "HTTP 503"), RuntimeError("respuesta inesperada")],
                         ids=["error_de_proveedor", "error_no_previsto"])
def test_un_cierre_que_falla_no_revierte_el_lote(dsn, conn, error):  # noqa: F811
    partidos = _programar(conn, 3)

    def responder(ext):
        if ext == partidos[1]["odds_api_id"]:
            raise error
        return [_cuota(ext)]

    r = procesar_pendientes(conn, cargar(), _cadenas(responder), AHORA)
    assert r == {"ok": 2, "fallido": 0, "reintentar": 1}
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 1), ("ok", 1)]
    assert _con_cuota_de_cierre(dsn, partidos) == [1, 0, 1]


def test_un_error_de_base_solo_deshace_su_propio_cierre(dsn, conn):  # noqa: F811
    """La segunda casa del partido 2 trae una selección fuera del catálogo: no queda ni la primera casa, y los otros dos sí."""
    partidos = _programar(conn, 3)

    def responder(ext):
        malas = [_cuota(ext, "bet365", "NO:EXISTE")] if ext == partidos[1]["odds_api_id"] else []
        return [_cuota(ext), *malas]

    r = procesar_pendientes(conn, cargar(), _cadenas(responder), AHORA)
    assert r == {"ok": 2, "fallido": 0, "reintentar": 1}
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 1), ("ok", 1)]
    assert _con_cuota_de_cierre(dsn, partidos) == [1, 0, 1]


def test_cierre_agota_reintentos_y_queda_fallido(dsn, conn):  # noqa: F811
    cfg = cargar()
    tope = cfg["cierre"]["reintentos"]
    partidos = _programar(conn, 1)
    cadenas = _cadenas(lambda ext: [])
    for k in range(1, tope):
        assert procesar_pendientes(conn, cfg, cadenas, AHORA)["reintentar"] == 1
        assert _estado(dsn, partidos) == [("pendiente", k)]
    assert procesar_pendientes(conn, cfg, cadenas, AHORA)["fallido"] == 1
    assert _estado(dsn, partidos) == [("fallido", tope)]
    assert procesar_pendientes(conn, cfg, cadenas, AHORA) == {"ok": 0, "fallido": 0, "reintentar": 0}   # ya no se pide


def test_cierre_se_recupera_en_un_reintento(dsn, conn):  # noqa: F811
    partidos = _programar(conn, 1)
    respuestas = [[], [_cuota(partidos[0]["odds_api_id"])]]
    cadenas = _cadenas(lambda ext: respuestas.pop(0))
    procesar_pendientes(conn, cargar(), cadenas, AHORA)
    assert procesar_pendientes(conn, cargar(), cadenas, AHORA + timedelta(minutes=1))["ok"] == 1
    assert _estado(dsn, partidos) == [("ok", 2)]


def test_un_cierre_tardio_se_guarda_y_el_de_un_partido_que_ya_empezo_no(dsn, conn):  # noqa: F811
    """El proceso trabaja hasta un minuto después del inicio. Si mientras consulta le guardan al partido una hora ya pasada, la base rechaza
    ese cierre y los demás siguen."""
    partidos = _programar(conn, 3)

    def responder(ext):
        if ext == partidos[1]["odds_api_id"]:
            with db.conectar(dsn) as otra:
                otra.execute("UPDATE partidos SET inicio = %s WHERE odds_api_id = %s", (INICIO - timedelta(minutes=30), ext))
        return [_cuota(ext)]

    tarde = INICIO + timedelta(seconds=59)
    assert procesar_pendientes(conn, cargar(), _cadenas(responder), tarde) == {"ok": 2, "fallido": 0, "reintentar": 1}
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 1), ("ok", 1)]
    assert _con_cuota_de_cierre(dsn, partidos) == [1, 0, 1]
    assert procesar_pendientes(conn, cargar(), _cadenas(responder), tarde) == {"ok": 0, "fallido": 0, "reintentar": 0}       # ya no se pide
