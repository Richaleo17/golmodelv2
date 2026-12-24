"""La lectura de un boleto por foto sale por la puerta de red: cada una deja su fila en `llamadas_api` y hay un tope por día, contado en la base.

El proveedor es falso: contesta en lugar del transporte de httpx. Requiere PostgreSQL."""
from __future__ import annotations

import ast
import base64
import copy
import inspect
import json
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from golmodel import repositorio as repo
from golmodel.api import main
from golmodel.config import cargar
from golmodel.servicios import boleto
from tests.test_registrador import base, con, filas  # noqa: F401 (fixtures)

CFG = cargar()
TOPE = 3
LLAVE = "sk-de-prueba-123"
LECTURA = {"partidos": [{"local": "Uno", "visita": "Dos", "selecciones": [{"mercado_texto": "GANA", "seleccion_texto": "Uno", "linea": None, "cuota": 1.8}]}],
           "monto": 100, "cuota_total": 1.8}


def _bien(peticion=None) -> httpx.Response:
    return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(LECTURA)}], "stop_reason": "end_turn"})


class Red:
    """Lo que hay del otro lado: guarda las peticiones que le llegan y contesta lo que diga `responder`."""

    def __init__(self):
        self.responder, self.pedidas = _bien, []

    def __call__(self, transporte, peticion: httpx.Request) -> httpx.Response:
        peticion.read()
        self.pedidas.append(peticion)
        return self.responder(peticion)


@pytest.fixture
def red(monkeypatch):
    r = Red()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda transporte, peticion: r(transporte, peticion))
    return r


@pytest.fixture
def cli(base, con, red, monkeypatch):  # noqa: F811
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("UI_BIND", "127.0.0.1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", LLAVE)
    cfg = copy.deepcopy(CFG)
    cfg["boleto"] = {"max_lecturas_dia": TOPE}
    s = main.Servicio(cfg, {}, dsn=base)
    s.registrador = repo.RegistradorApi(base)
    monkeypatch.setattr(main, "_servicio", s)
    yield TestClient(main.app)
    s.registrador._conn.close()


def leer(cli) -> httpx.Response:
    return cli.post("/boleto/leer", json={"imagen_base64": base64.b64encode(b"foto").decode(), "media_type": "image/png"})


def _anota(con, hora: datetime, costo: int = 1, status: int | None = 200) -> None:  # noqa: F811
    con.execute("INSERT INTO llamadas_api (proveedor, endpoint, costo, http_status, realizada_en) VALUES ('anthropic', '/v1/messages', %s, %s, %s)",
                (costo, status, hora))


def _anotadas(con) -> list[tuple]:  # noqa: F811
    return [(f["costo"], f["http_status"]) for f in con.execute("SELECT costo, http_status FROM llamadas_api WHERE proveedor = 'anthropic' ORDER BY id")]


# ------------------------------------------------------------------ registro y tope
def test_boleto_deja_fila_y_respeta_tope(cli, con, red):  # noqa: F811
    r = leer(cli)
    assert r.status_code == 200 and r.json()["lectura"]["cuota_total"] == 1.8
    f = con.execute("SELECT * FROM llamadas_api").fetchall()
    assert [(x["proveedor"], x["endpoint"], x["costo"], x["http_status"]) for x in f] == [("anthropic", "/v1/messages", 1, 200)]
    _anota(con, datetime.now(timezone.utc))                                     # la de otro proceso: este no la hizo y también cuenta
    assert leer(cli).status_code == 200
    r = leer(cli)
    assert r.status_code == 429 and len(red.pedidas) == 2                       # no salió
    detalle = r.json()["detail"]
    assert isinstance(detalle, str) and "hoy" in detalle and "Mañana" in detalle and "[" not in detalle      # la app de siempre lo muestra tal cual
    assert _anotadas(con) == [(1, 200)] * 3


def test_lo_que_se_manda_es_lo_de_siempre(cli, red, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", f"  {LLAVE} ")
    monkeypatch.setenv("ANTHROPIC_MODEL", " otro-modelo ")
    assert leer(cli).status_code == 200
    p = red.pedidas[0]
    assert (p.method, str(p.url)) == ("POST", "https://api.anthropic.com/v1/messages")
    assert (p.headers["x-api-key"], p.headers["anthropic-version"], p.headers["content-type"]) == (LLAVE, "2023-06-01", "application/json")
    cuerpo = json.loads(p.content)
    assert (cuerpo["model"], cuerpo["max_tokens"]) == ("otro-modelo", boleto.MAX_TOKENS)
    foto, texto = cuerpo["messages"][0]["content"]
    assert base64.b64decode(foto["source"]["data"]) == b"foto" and texto["text"] == boleto.PROMPT


@pytest.mark.parametrize("vuelta", range(3))
def test_dos_lecturas_a_la_vez_en_el_borde_solo_sale_una(cli, con, red, vuelta):  # noqa: F811
    for _ in range(TOPE - 1):
        _anota(con, datetime.now(timezone.utc))
    juntas, estados = threading.Barrier(2), []

    def una():
        juntas.wait(10)
        estados.append(leer(cli).status_code)
    hilos = [threading.Thread(target=una) for _ in range(2)]
    [h.start() for h in hilos]
    [h.join(30) for h in hilos]
    assert sorted(estados) == [200, 429] and len(red.pedidas) == 1


def test_la_que_no_salio_no_cuenta_y_la_que_no_contesto_si(cli, con, red):  # noqa: F811
    def falla(error):
        def responder(peticion):
            raise error(f"texto de la librería {LLAVE}")
        return responder
    red.responder = falla(httpx.ConnectError)
    r = [leer(cli) for _ in range(TOPE + 1)]
    assert {x.status_code for x in r} == {502} and "ConnectError" in r[0].json()["detail"] and LLAVE not in r[0].text and "librería" not in r[0].text
    assert sum(c for c, _ in _anotadas(con)) == 0
    red.responder = falla(httpx.ReadTimeout)
    assert leer(cli).status_code == 502 and _anotadas(con)[-1] == (1, 0)
    red.responder = _bien
    assert [leer(cli).status_code for _ in range(TOPE)] == [200] * (TOPE - 1) + [429]         # que después conteste no la descuenta


def test_si_ninguna_contesto_tampoco_hay_lecturas_de_mas(cli, con, red):  # noqa: F811
    for _ in range(TOPE):
        _anota(con, datetime.now(timezone.utc), status=0)
    assert leer(cli).status_code == 429 and red.pedidas == []


def test_una_lectura_a_medias_de_un_proceso_que_murio_cuenta(cli, con, red):  # noqa: F811
    for _ in range(TOPE):
        _anota(con, datetime.now(timezone.utc), status=None)
    assert leer(cli).status_code == 429 and red.pedidas == []


def test_el_dia_empieza_a_medianoche_en_la_zona_de_la_app(cli, con):  # noqa: F811
    medianoche = datetime.now(ZoneInfo(CFG["zona_horaria"])).replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(TOPE):
        _anota(con, medianoche - timedelta(seconds=1))
    assert leer(cli).status_code == 200                                         # las de ayer no cuentan, aunque en UTC sean de hoy
    for _ in range(TOPE - 1):
        _anota(con, medianoche)
    assert leer(cli).status_code == 429                                         # las del primer instante del día, sí, aunque en UTC sean de ayer


def test_sin_poder_ver_la_cuenta_no_se_gasta(cli, con, red, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "PLAZO_S", 0.3)
    with con.transaction():
        con.execute("LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE")
        r = leer(cli)
    assert r.status_code == 503 and "hoy" not in r.json()["detail"] and red.pedidas == []
    assert leer(cli).status_code == 200


def test_el_tope_se_cambia_en_la_configuracion(cli, red):
    main._servicio.cfg["boleto"]["max_lecturas_dia"] = 0
    assert leer(cli).status_code == 429 and red.pedidas == []
    main._servicio.cfg["boleto"]["max_lecturas_dia"] = 1
    assert [leer(cli).status_code for _ in range(2)] == [200, 429]


def test_las_lecturas_no_tocan_la_cuenta_de_los_demas(cli, con):  # noqa: F811
    con.execute("INSERT INTO llamadas_api (proveedor, endpoint, costo, http_status, restante_reportado) VALUES ('odds_api', '/x', 5, 200, 70), ('api_football', '/y', 2, 200, 40)")
    antes = {p: c for p, c in repo.consumo_actual(con).items() if p != "anthropic"}
    assert leer(cli).status_code == 200
    despues = repo.consumo_actual(con)
    assert {p: despues[p] for p in antes} == antes and set(antes) == {"odds_api", "api_football"} and despues["anthropic"]["hoy_local"] == 1


# ------------------------------------------------------------------ errores
@pytest.mark.parametrize("respuesta, detalle", [
    (httpx.Response(401), "rechazó la llave"), (httpx.Response(429), "limitó las peticiones"), (httpx.Response(403), "error 403"),
    (httpx.Response(400, text=f"no {LLAVE}"), "error 400"), (httpx.Response(529), "error 529"), (httpx.Response(200, text=f"<html>{LLAVE}"), "no se entiende")])
def test_un_error_de_anthropic_se_dice_claro_y_no_se_repite_la_lectura(cli, con, red, respuesta, detalle):  # noqa: F811
    red.responder = lambda p: respuesta
    r = leer(cli)
    assert r.status_code == 502 and detalle in r.json()["detail"] and LLAVE not in r.text
    assert len(red.pedidas) == 1 and _anotadas(con) == [(1, respuesta.status_code)]


def test_sin_llave_responde_como_siempre(cli, con, red, monkeypatch):  # noqa: F811
    for llave in (None, "   "):
        monkeypatch.delenv("ANTHROPIC_API_KEY") if llave is None else monkeypatch.setenv("ANTHROPIC_API_KEY", llave)
        r = leer(cli)
        assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]
    assert red.pedidas == [] and filas(con) == []


def test_una_llave_que_no_se_puede_enviar_se_dice_sin_mostrarla(cli, red, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ñandú")
    r = leer(cli)
    assert r.status_code == 502 and "ñandú" not in r.text and red.pedidas == []


# ------------------------------------------------------------------ capas y conexiones
def test_boleto_no_lee_entorno_ni_importa_httpx():
    arbol = ast.parse(inspect.getsource(boleto))
    importa = {a.name.split(".")[0] for n in ast.walk(arbol) if isinstance(n, ast.Import) for a in n.names}
    importa |= {(n.module or "").split(".")[0] for n in ast.walk(arbol) if isinstance(n, ast.ImportFrom)}
    assert not importa & {"httpx", "os", "requests", "urllib"}


def test_conexion_no_queda_abierta_durante_la_llamada(cli, base, con, red, monkeypatch):  # noqa: F811
    abiertas, vistas, conectar = [], [], main._conectar

    def anotando(dsn):
        abiertas.append(conectar(dsn))
        return abiertas[-1]

    def responder(peticion):
        vistas.append((len(abiertas), con.execute("""SELECT count(*) AS n FROM pg_stat_activity WHERE datname = current_database() AND pid <> ALL(%s)""",
                                                  ([con.info.backend_pid, main._servicio.registrador._conn.info.backend_pid],)).fetchone()["n"]))
        return _bien()
    monkeypatch.setattr(main, "_conectar", anotando)
    red.responder = responder
    assert leer(cli).status_code == 200
    assert vistas == [(0, 0)]                                                   # ni la de la petición ni otra que se haya abierto para contar
    assert len(abiertas) == 1 and abiertas[0].closed                            # después sí, para buscar los partidos


def test_la_conexion_de_la_lectura_es_la_de_todas_las_rutas(cli, monkeypatch):
    """Si la base no contesta al buscar los partidos, se dice igual que en cualquier otra ruta."""
    def sin_base(dsn):
        raise main.psycopg.OperationalError("no responde")
    monkeypatch.setattr(main, "_conectar", sin_base)
    r = leer(cli)
    assert r.status_code == 503 and "base de datos" in r.json()["detail"]


