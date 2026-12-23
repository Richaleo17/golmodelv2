"""Contrato de deporte (R13): las mismas rutas para todos, y líneas alternativas de un solo lugar que dan los números de siempre."""
from __future__ import annotations

import inspect
import json
import random
from datetime import datetime, timezone
from math import erf, exp, sqrt
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from golmodel import db, limites
from golmodel.api import main
from golmodel.api.rutas import deportes as rutas
from golmodel.motor_nba import modelo as nba
from golmodel.motor_nfl import derivados as nfl
from tests.test_api_contrato import CONTRATO
from tests.test_arquitectura import CONTRATO_DEPORTE, DEPORTES

AHORA = datetime(2026, 11, 20, 20, tzinfo=timezone.utc)


# ------------------------------------------------------------------ las rutas
def test_mismas_rutas_para_todo_deporte():
    """Todo paquete `motor_<x>` está en el registro, cumple el contrato y tiene sus tres rutas con los mismos permisos."""
    assert {f"motor_{d.clave}" for d in rutas.DEPORTES} == DEPORTES
    hay = [(m, r.path) for r in main.app.routes for m in sorted(getattr(r, "methods", None) or ())]
    for d in rutas.DEPORTES:
        assert d.servicio.__name__ == f"golmodel.motor_{d.clave}.servicio" and all(callable(getattr(d.servicio, f)) for f in CONTRATO_DEPORTE)
        esperadas = {("POST", f"/{d.clave}/actualizar"): "admin", ("GET", f"/{d.clave}/semana"): "lector", ("GET", f"/{d.clave}/dashboard"): "lector"}
        assert {x for x in hay if x[1].startswith(f"/{d.clave}/")} == set(esperadas)
        assert {k: CONTRATO[" ".join(k)].quien for k in esperadas} == esperadas


def test_las_rutas_conservan_su_nombre_y_su_orden():
    esperadas = [f"post_{x}_actualizar" for x in ("nfl", "tenis", "nba")] + [f"get_{x}_{q}" for x in ("nfl", "tenis", "nba") for q in ("semana", "dashboard")]
    assert [r.name for r in main.app.routes if r.path.startswith(("/nfl/", "/tenis/", "/nba/"))] == esperadas


def test_los_filtros_de_cada_deporte_son_los_de_su_semana():
    for d in rutas.DEPORTES:
        inspect.signature(d.servicio.semana).bind("conn", "cfg", "ahora", **d.filtros())
    assert {d.clave: d.filtros for d in rutas.DEPORTES}["nfl"](12) == {"semana_sel": 12}


class _Conexion:
    deshechas = 0

    def rollback(self):
        self.deshechas += 1


def _filtros(jornada: int | None = Query(default=None, ge=1, le=9), sede: str = "") -> dict:
    return {"jornada": jornada}


@pytest.fixture
def juguete(monkeypatch):
    """Un deporte que no existe: su paquete (las cuatro funciones) y su línea en el registro. Nada más."""
    paquete = SimpleNamespace(actualizar=lambda conn, fuente, cfg, ahora: {"juegos": 1},
                              semana=lambda conn, cfg, ahora, jornada=None: {"juegos": [cfg["liga"]], "jornada": jornada, "ahora": ahora.isoformat()},
                              dashboard=lambda conn, cfg, ahora: {"n": 7},
                              piernas_parlay=lambda conn, cfg, ahora, hasta, p_min: [])
    s, conn, lanzados = SimpleNamespace(cfg={"liga": "Canicas"}, reloj=lambda: AHORA), _Conexion(), []
    linea = rutas.Deporte("juguete", paquete, lambda s, conn: paquete.actualizar(conn, None, s.cfg, s.reloj()), "de juguete", "de juguete", "099", _filtros)
    monkeypatch.setattr(rutas, "DEPORTES", (linea,))
    monkeypatch.setattr(rutas.repo, "ultima_ejecucion", lambda conn, tipo: {"estado": "ok", "resumen": {"tipo": tipo}, "error": None, "inicio": AHORA})
    monkeypatch.setattr(rutas.trabajos, "lanzar", lambda s, tipo, fn: lanzados.append((tipo, fn(conn))))
    app = FastAPI()
    app.router.route_class = limites.Ruta
    app.add_exception_handler(RequestValidationError, limites.error_validacion)

    @app.middleware("http")
    async def candado(request, call_next):
        request.state.rol = "admin"
        return await call_next(request)
    rutas.agregar(app.router, lambda: s, lambda: conn)
    return SimpleNamespace(cli=TestClient(app), paquete=paquete, conn=conn, lanzados=lanzados, app=app)


def test_un_deporte_nuevo_es_un_paquete_y_una_linea(juguete):
    assert [r.path for r in juguete.app.routes if r.path.startswith("/juguete")] == ["/juguete/actualizar", "/juguete/semana", "/juguete/dashboard"]
    r = juguete.cli.post("/juguete/actualizar")
    assert (r.status_code, r.json(), juguete.lanzados) == (202, {"estado": "en_curso"}, [("juguete", {"juegos": 1})])
    assert juguete.cli.get("/juguete/semana", params={"jornada": 3}).json() == {
        "juegos": ["Canicas"], "jornada": 3, "ahora": AHORA.isoformat(),
        "actualizacion": {"estado": "ok", "resumen": {"tipo": "juguete"}, "error": None, "inicio": AHORA.isoformat()}}
    for malo in ({"jornada": 10}, {"sede": "a\0"}):                                          # sus filtros pasan la misma revisión que los de cualquier ruta
        r = juguete.cli.get("/juguete/semana", params=malo)
        assert (r.status_code, r.json()["detail"][0]["loc"]) == (422, ["query", *malo])
    assert juguete.cli.get("/juguete/dashboard").json() == {"n": 7}


def test_sin_sus_tablas_o_ya_en_curso_todo_deporte_contesta_igual(juguete, monkeypatch):
    def sin_tabla(*a, **k):
        raise psycopg.errors.UndefinedTable("no existe")

    def ocupado(*a):
        raise db.Ocupado("juguete")
    juguete.paquete.semana = juguete.paquete.dashboard = sin_tabla
    for q in ("semana", "dashboard"):
        r = juguete.cli.get(f"/juguete/{q}")
        assert (r.status_code, r.json()["detail"]) == (503, "Faltan las tablas de juguete: reinicia la API para aplicar la migración 099.")
    assert juguete.conn.deshechas == 2
    monkeypatch.setattr(rutas.trabajos, "lanzar", ocupado)
    r = juguete.cli.post("/juguete/actualizar")
    assert (r.status_code, r.json()["detail"]) == (409, "Ya hay una actualización de juguete en curso")


# ------------------------------------------------------------------ las líneas alternativas
# Lo que cada deporte calculaba con su propia copia, escrito aparte. NBA elevaba 2.718281828 en lugar de usar `exp`.
def _phi(x):
    return 0.5 * (1 + erf(x / sqrt(2)))


def _centradas(centro, amplitud):
    return [int(centro) + 0.5 + k for k in range(-amplitud, amplitud + 1)]


def _mas_menos(media, sigma, amplitud):
    return [{"linea": x, "p_over": round(1 - _phi((x - media) / sigma), 4), "p_under": round(_phi((x - media) / sigma), 4)} for x in _centradas(media, amplitud)]


def _equipos(mu, total, sigma, amplitud):
    return {lado: {"esperado": round(media, 1), "lineas": _mas_menos(media, sigma, amplitud)}
            for lado, media in (("local", (total + mu) / 2), ("visitante", (total - mu) / 2))}


def _tramo(nombre, mu, total, k_total, k_margen, s_total, s_margen, empate, amplitud, elevar):
    m, tt = k_margen * mu, k_total * total
    pl, emp = _phi(m / s_margen), empate * elevar(-m * m / (2 * s_margen ** 2))
    return {"nombre": nombre, "margen_esperado": round(m, 1), "total_esperado": round(tt, 1), "gana_local": round(pl, 4), "gana_visitante": round(1 - pl, 4),
            "x12": {"local": round(pl * (1 - emp), 4), "empate": round(emp, 4), "visitante": round((1 - pl) * (1 - emp), 4)},
            "spreads_local": [{"linea": h, "p": round(_phi((m + h) / s_margen), 4)} for h in _centradas(0, 10)],
            "spreads_visitante": [{"linea": h, "p": round(_phi((-m + h) / s_margen), 4)} for h in _centradas(0, 10)],
            "totales": _mas_menos(tt, s_total, amplitud)}


def _nfl_de_siempre(mu, total):
    return {"equipos": _equipos(mu, total, 9.16, 12), "par_impar": {"impar": 0.53, "par": 0.47},
            "1T": _tramo("1.ª mitad", mu, total, 0.5156, 0.6634, 8.62, 9.89, 0.060, 10, exp)}


def _nba_de_siempre(spread, total):
    def elevar(x):
        return pow(2.718281828, x)
    return {"equipos": _equipos(-spread, total, 11.5, 14),
            "1T": _tramo("1.ª mitad", -spread, total, 0.5041, 0.6044, 12.11, 11.07, 0.024, 14, elevar),
            "1C": _tramo("1.er cuarto", -spread, total, 0.2546, 0.3372, 8.19, 8.20, 0.045, 14, elevar)}


_AZAR = random.Random(70)
CASOS = [(_AZAR.randrange(-34, 35) / 2, _AZAR.randrange(60, 120) / 2, _AZAR.randrange(-44, 45) / 2, _AZAR.randrange(380, 520) / 2) for _ in range(47)]
CASOS += [(0.0, 44.5, 0.0, 220.0), (-0.0, 0.0, -0.0, 0.0), (40.0, 30.0, -60.0, 90.0)]              # parejo, sin puntos y un equipo con esperado negativo


@pytest.mark.parametrize("margen_nfl,total_nfl,spread_nba,total_nba", CASOS)
def test_lineas_compartidas_dan_lo_mismo(margen_nfl, total_nfl, spread_nba, total_nba):
    """Igual hasta el último dígito y en el mismo orden: es lo que recibe la pantalla."""
    assert json.dumps(nfl.derivados(margen_nfl, total_nfl)) == json.dumps(_nfl_de_siempre(margen_nfl, total_nfl))
    assert json.dumps(nba.derivados(spread_nba, total_nba)) == json.dumps(_nba_de_siempre(spread_nba, total_nba))


def test_las_lineas_salen_de_un_solo_lugar():
    from golmodel.modelos import lineas
    assert nfl.mas_cercana is nba.mas_cercana is lineas.mas_cercana
    filas = [{"linea": 1, "p": 0.70}, {"linea": 2, "p": 0.80}, {"linea": 3, "p": 0.90}]
    assert lineas.mas_cercana(filas, "p", 0.72)["linea"] == 1 and lineas.mas_cercana(filas, "p", 0.72, 0.75)["linea"] == 2
    assert lineas.mas_cercana(filas, "p", 0.85, 0.95) is None and lineas.mas_cercana([], "p", 0.85) is None
