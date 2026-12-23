"""La puerta de red cuida las llaves (R28): no salen en registros, en errores ni en `llamadas_api`, y una redirección a otro dominio no las lleva."""
import logging
import os
import subprocess
import sys
import threading
import traceback
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote

import httpx
import psycopg
import pytest

from golmodel import repositorio as repo
from golmodel.api import main
from golmodel.ingesta.proveedores import api_football, espn, football_data_org, fotmob, odds_api, thesportsdb, understat
from golmodel.ingesta.proveedores import http as puerta
from golmodel.ingesta.proveedores.base import ErrorFormato, ErrorPermanente, ErrorPlan, ErrorTransitorio, SinPresupuesto
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.ingesta.tipos import Capacidad, Solicitud
from golmodel.jobs import automatico, cierre
from golmodel.motor_nfl.datos import FuenteNFL

LLAVE = "LLAVE+INVENTADA/123"                                       # con signos: en una dirección viaja codificada
FORMAS = (LLAVE, "LLAVE%2BINVENTADA%2F123", "INVENTADA")
MITADES = ("INVENTADAUNO", "INVENTADADOS")                          # solo letras: se reconocen aunque lo que va en medio se escriba de otra forma
RARAS = {"salto": "{}\n{}", "retorno": "{}\r\n{}", "nulo": "{}\0{}", "comilla": "{}'\\{}\n", "comillas": "{}'\"{}\n", "salto al final": "{}{}\n",
         "ñ": "{}ñ{}", "invisible": "{}\u200b{}", "espacio duro": "{}\xa0{}", "byte suelto": "{}\udcf1{}"}
SOL = Solicitud(Capacidad.CUOTAS, "EPL", desde=date(2026, 11, 8), hasta=date(2026, 11, 9))


def _cliente(manejar, base="https://api.ejemplo.test", **kw):
    return ClienteHTTP("t", base, transport=httpx.MockTransport(manejar), dormir=lambda s: None, **kw)


def _limpio(texto: str) -> None:
    assert not [f for f in FORMAS + MITADES if f in texto]


def _todo(e: BaseException | None) -> str:
    """Lo que se puede mostrar de un error y de los que trae detrás."""
    return "" if e is None else "".join(traceback.format_exception(e)) + repr(e) + _todo(e.__cause__) + _todo(e.__context__)


class Red:
    """Red simulada: `saltos` dice a dónde redirige cada dirección (sin parámetros); lo demás contesta 200."""

    def __init__(self, saltos: dict[str, str], cuerpo="{}", estado=302):
        self.saltos, self.cuerpo, self.estado, self.pedidas = saltos, cuerpo, estado, []

    def __call__(self, pedida: httpx.Request) -> httpx.Response:
        self.pedidas.append(pedida)
        destino = self.saltos.get(str(pedida.url.copy_with(query=None)))
        return httpx.Response(self.estado, headers={"Location": destino}) if destino else httpx.Response(200, text=self.cuerpo)

    @property
    def hosts(self) -> list[str]:
        return [p.url.host for p in self.pedidas]


# ---------- registros ----------

@pytest.mark.parametrize("nivel", [logging.INFO, logging.DEBUG])
def test_log_no_contiene_la_llave(caplog, nivel):
    caplog.set_level(nivel)
    _cliente(lambda p: httpx.Response(200, json=[])).get_json("/v4/sports", {"apiKey": LLAVE})
    _limpio(caplog.text)


@pytest.fixture
def servidor():
    """Servidor local de verdad: con él hablan httpx y httpcore. /salta redirige a la dirección que diga `destino`."""
    class Manejador(BaseHTTPRequestHandler):
        pedidas: list = []
        destino = ""

        def do_GET(self):
            self.pedidas.append((self.path, dict(self.headers)))
            self.send_response(302 if self.path.startswith("/salta") else 200)
            if self.path.startswith("/salta"):
                self.send_header("Location", self.destino)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_):
            pass
    Manejador.pedidas = []
    s = HTTPServer(("127.0.0.1", 0), Manejador)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s, Manejador
    s.shutdown()
    s.server_close()


def test_las_librerias_de_red_no_registran_la_llave_ni_en_depuracion(caplog, servidor):
    s, manejador = servidor
    manejador.destino = f"/llega?apiKey={LLAVE}"
    caplog.set_level(logging.DEBUG)
    for nombre in puerta.LIBRERIAS:                                 # aunque alguien suba su nivel a mano
        caplog.set_level(logging.DEBUG, logger=nombre)
    c = ClienteHTTP("t", f"http://127.0.0.1:{s.server_port}", headers={"x-apisports-key": LLAVE}, dormir=lambda s: None)
    assert c.get_json("/salta", {"apiKey": LLAVE}) == {}
    c.cerrar()
    assert [r.split("?")[0] for r, _ in manejador.pedidas] == ["/salta", "/llega"]
    _limpio(caplog.text)
    assert not [r for r in caplog.records if r.name.startswith("http")]


def test_se_conocen_todos_los_registros_de_las_librerias():
    import httpcore
    import httpx._client
    archivos = [Path(httpx._client.__file__), *Path(httpcore.__file__).parent.rglob("*.py")]
    nombres = {t.split('"')[1] for a in archivos for t in a.read_text(encoding="utf-8").split("getLogger(")[1:]}
    assert nombres and nombres <= set(puerta.LIBRERIAS)


def test_un_aviso_de_las_librerias_si_se_ve(caplog):
    logging.getLogger("httpx").warning("algo anda mal")
    assert "algo anda mal" in caplog.text


@pytest.mark.parametrize("entrada", ["import golmodel.api.main", "from golmodel.jobs import cierre; cierre.configurar_logs()"])
def test_cada_proceso_calla_a_las_librerias_de_red(entrada):
    codigo = (f"import logging\n{entrada}\nlogging.basicConfig(level=logging.DEBUG)\nimport httpx\n"
              "from golmodel.ingesta.proveedores.http import LIBRERIAS\n"
              "print([n for n in LIBRERIAS if logging.getLogger(n).isEnabledFor(logging.INFO)])\n"
              f"httpx.Client(transport=httpx.MockTransport(lambda p: httpx.Response(200))).get('https://a.test', params={{'apiKey': '{LLAVE}'}})")
    r = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")})
    assert (r.returncode, r.stdout.strip()) == (0, "[]"), r.stderr[-1500:]
    _limpio(r.stderr)


def test_configurar_logs_conserva_los_registros_propios(monkeypatch):
    pedido = {}
    monkeypatch.setattr(cierre.logging, "basicConfig", lambda **kw: pedido.update(kw))
    cierre.configurar_logs()
    assert pedido == {"level": logging.INFO}
    assert {logging.getLogger(n).level for n in puerta.LIBRERIAS} == {logging.WARNING}


# ---------- errores ----------

@pytest.mark.parametrize("pedir", [
    lambda t, kw: ClienteHTTP("t", "https://a.test", headers={"X-Auth-Token": LLAVE}, transport=t, **kw).get("/x"),
    lambda t, kw: ClienteHTTP("t", "https://a.test", transport=t, **kw).get("/x", {"apiKey": LLAVE}),
    lambda t, kw: ClienteHTTP("t", "https://a.test", transport=t, **kw).get("/x", headers={"Authorization": LLAVE}),
    lambda t, kw: thesportsdb.TheSportsDb(LLAVE, transport=t, **kw).http.get("/x"),
], ids=["cabecera", "parametro", "cabecera de la petición", "ruta base"])
def test_un_error_de_red_no_repite_la_llave(pedir):
    def falla(p):
        raise httpx.LocalProtocolError(f"dato ilegal {LLAVE!r} en {p.url} ?token=OTRA")
    anotado = []
    with pytest.raises(ErrorTransitorio) as e:
        pedir(httpx.MockTransport(falla), {"dormir": lambda s: None, "registrar": lambda *a: anotado.append(a)})
    _limpio(_todo(e.value) + repr(anotado))
    assert "OTRA" not in _todo(e.value)
    assert "LocalProtocolError" in str(e.value) and anotado == [("t" if e.value.proveedor == "t" else "thesportsdb", "/x", 0, None, None)] * 3


def test_la_cadena_no_guarda_ni_registra_la_llave(caplog):
    """Lo que queda del fallo de un proveedor: el aviso del log, los intentos de la corrida y lo que `/estado` enseña del interruptor."""
    def falla(p):
        raise httpx.ConnectError(f"sin conexión con {p.url}")
    caplog.set_level(logging.DEBUG)
    odds = odds_api.OddsApi(LLAVE, regiones=["eu"], mercados=["h2h"], transport=httpx.MockTransport(falla), dormir=lambda s: None)
    inter = Interruptor(fallos_para_abrir=1)
    r = Cadena(Capacidad.CUOTAS, [Eslabon(odds)], interruptor=inter).obtener(SOL)
    assert "ConnectError" in caplog.text and "ConnectError" in r.intentos[0].detalle and inter.estado()["odds_api"]["motivo"]
    _limpio(caplog.text + repr(r) + repr(inter.estado()))


def test_el_mensaje_del_proveedor_no_repite_la_llave():
    af = api_football.ApiFootball(LLAVE, transport=httpx.MockTransport(
        lambda p: httpx.Response(200, json={"response": [], "errors": {"token": f"la llave {p.headers['x-apisports-key']} no sirve"}})))
    with pytest.raises(ErrorPlan) as e:
        af._get("/fixtures", {})
    assert str(e.value) == "[api_football] respondió con errores: token"
    _limpio(_todo(e.value))


@pytest.mark.parametrize("errores, clase, nombres", [
    ({"plan": "x"}, ErrorPlan, "plan"), ({"access": "x"}, ErrorPlan, "access"), ({"requests": "x"}, SinPresupuesto, "requests"),
    ({"rateLimit": "10 per minute"}, ErrorTransitorio, "ratelimit"), ({"rateLimit": "limit for the day"}, SinPresupuesto, "ratelimit"),
    ({"season": "x", "league": "x"}, ErrorFormato, "league, season"), ({"INVENTADAUNO": "x"}, ErrorFormato, "otro"),
    ({"token": "x", "INVENTADADOS": "x"}, ErrorPlan, "otro, token"), (["INVENTADAUNO"], ErrorFormato, "otro"),
])
def test_un_error_del_proveedor_se_dice_por_su_nombre(errores, clase, nombres):
    """Solo los nombres que el código conoce: el texto que manda el proveedor no se copia."""
    with pytest.raises(clase) as e:
        api_football.revisar_errores("api_football", {"response": [], "errors": errores})
    assert type(e.value) is clase and str(e.value) == f"[api_football] respondió con errores: {nombres}"


def test_un_error_de_la_libreria_no_repite_la_llave(servidor):
    s, _ = servidor
    c = ClienteHTTP("t", f"http://127.0.0.1:{s.server_port}", headers={"x-apisports-key": LLAVE + "\n"}, reintentos=0)
    with pytest.raises(ErrorTransitorio, match="LocalProtocolError") as e:
        c.get("/x")
    _limpio(str(e.value))


@pytest.mark.parametrize("forma", ["salto", "retorno", "nulo", "comilla", "comillas", "salto al final"])
@pytest.mark.parametrize("hacer", [api_football.ApiFootball, lambda k, **kw: football_data_org.FootballDataOrg(k, pausa_s=0, **kw)],
                         ids=["api_football", "football_data_org"])
def test_una_llave_mal_pegada_no_sale_en_ningun_lado(caplog, servidor, hacer, forma):
    """Con las librerías de verdad: el aviso del log, los intentos, lo que `/estado` enseña y lo que se anota dicen el proveedor y el tipo de error."""
    caplog.set_level(logging.DEBUG)
    anotado = []
    p = hacer(RARAS[forma].format(*MITADES), registrar=lambda *a: anotado.append(a), dormir=lambda s: None)
    p.http._http.base_url = f"http://127.0.0.1:{servidor[0].server_port}"
    inter = Interruptor(fallos_para_abrir=1)
    r = Cadena(Capacidad.RESULTADOS, [Eslabon(p)], interruptor=inter).obtener(Solicitud(Capacidad.RESULTADOS, "EPL", desde=SOL.desde, hasta=SOL.hasta))
    mensaje = f"[{p.nombre}] red: LocalProtocolError"
    assert r.intentos[0].detalle == inter.estado()[p.nombre]["motivo"] == mensaje and mensaje in caplog.text
    assert [a[2:] for a in anotado] == [(0, None, None)] * 3
    _limpio(caplog.text + repr(r) + repr(inter.estado()) + repr(anotado))


@pytest.mark.parametrize("hacer, forma, tipo", [
    *[(api_football.ApiFootball, f, "UnicodeEncodeError") for f in ("ñ", "invisible", "espacio duro", "byte suelto")],
    *[(football_data_org.FootballDataOrg, f, "UnicodeEncodeError") for f in ("ñ", "invisible", "espacio duro", "byte suelto")],
    (thesportsdb.TheSportsDb, "salto", "InvalidURL"), (thesportsdb.TheSportsDb, "byte suelto", "UnicodeEncodeError"),
])
def test_una_llave_que_no_se_puede_enviar_se_avisa_sin_repetirla(hacer, forma, tipo):
    with pytest.raises(ErrorPermanente) as e:
        hacer(RARAS[forma].format(*MITADES))
    assert str(e.value).endswith(f"] no se pudo armar la petición: {tipo}") and e.value.proveedor in str(e.value)
    _limpio(_todo(e.value))


@pytest.mark.parametrize("kw", [{"params": {"apiKey": RARAS["byte suelto"].format(*MITADES)}}, {"headers": {"Authorization": RARAS["ñ"].format(*MITADES)}}],
                         ids=["parametro", "cabecera"])
def test_una_peticion_que_no_se_puede_armar_no_repite_la_llave(kw):
    with pytest.raises(ErrorPermanente, match="no se pudo armar la petición: UnicodeEncodeError") as e:
        _cliente(lambda p: httpx.Response(200)).get("/x", **kw)
    _limpio(_todo(e.value))


def test_un_error_de_red_dice_su_causa():
    """El tipo de lo que falló por debajo distingue un nombre que no resuelve de una conexión rechazada o de un certificado."""
    c = ClienteHTTP("t", "http://127.0.0.1:1", reintentos=0)                              # puerto sin nadie: no sale de esta máquina
    with pytest.raises(ErrorTransitorio) as e:
        c.get("/x")
    assert str(e.value) == "[t] red: ConnectError (ConnectionRefusedError)"


@pytest.mark.parametrize("en_la_ruta", [LLAVE, quote(LLAVE, safe="")], ids=["tal cual", "codificada"])
def test_la_ruta_se_anota_y_se_muestra_sin_la_llave(en_la_ruta):
    ruta, limpia, anotado = f"/v1/{en_la_ruta}/x?token=OTRA&id=7", "/v1/***/x?token=***&id=7", []
    for respuesta, clase in ((httpx.Response(404), ErrorPermanente), (httpx.Response(200, text="<html>"), ErrorFormato)):
        with pytest.raises(clase) as e:
            _cliente(lambda p: respuesta, headers={"x-api-key": LLAVE}, registrar=lambda *a: anotado.append(a[1])).get_json(ruta)
        assert f" en {limpia}" in str(e.value)
        _limpio(_todo(e.value))
    assert anotado == [limpia] * 2


def test_un_json_invalido_no_repite_la_respuesta():
    for cuerpo in (f"la llave {LLAVE} no sirve".encode(), b"\xff" + LLAVE.encode()):
        with pytest.raises(ErrorFormato, match=r"JSON inválido en /x: (JSONDecodeError|UnicodeDecodeError)$") as e:
            _cliente(lambda p: httpx.Response(200, content=cuerpo)).get_json("/x")
        _limpio(_todo(e.value))


@pytest.mark.parametrize("dsn", [
    "postgresql://u:INVENTADAUNO%zz@127.0.0.1:1/x", "postgresql://u:INVENTADAUNO INVENTADADOS@127.0.0.1:1/x", "password=INVENTADAUNO INVENTADADOS",
    "postgresql://u:x@INVENTADAUNO@h/x?hostaddr=127.0.0.1&port=1",
], ids=["signo suelto", "espacio", "clave y valor", "arroba"])
def test_una_conexion_mal_escrita_no_se_repite(caplog, monkeypatch, dsn):
    """La contraseña de la base va dentro de la conexión: ni el registrador de llamadas ni el arranque la muestran."""
    with pytest.raises(psycopg.Error, match="DATABASE_URL") as e:
        repo.registrador_api(dsn)
    _limpio(_todo(e.value))
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("GOLMODEL_AUTO", "1")
    monkeypatch.setattr(main, "_servicio", None)
    monkeypatch.setattr(automatico, "arrancar", lambda servicio: None)        # el hilo volvería a intentarlo cuando esta prueba ya terminó
    main._arrancar_automatico()
    assert f"No arrancó el job automático: No se pudo abrir la base donde se anotan las llamadas ({type(e.value).__name__})" in caplog.text
    _limpio(caplog.text)


# ---------- redirecciones ----------

CON_LLAVE = {
    "api_football": lambda **kw: (api_football.ApiFootball(LLAVE, **kw).http, {}),
    "football_data_org": lambda **kw: (football_data_org.FootballDataOrg(LLAVE, **kw).http, {}),
    "odds_api": lambda **kw: (odds_api.OddsApi(LLAVE, regiones=["eu"], mercados=["h2h"], **kw).http, {"apiKey": LLAVE}),
    "thesportsdb": lambda **kw: (thesportsdb.TheSportsDb(LLAVE, **kw).http, {}),
}


def _base(http) -> str:
    return str(http._http.base_url).rstrip("/")


@pytest.mark.parametrize("destino", ["https://otro.test/x", "//otro.test/x", "http://{host}/x", "https://{host}:8443/x", "https://{host}.otro.test/x",
                                     "https://{host}@otro.test/x", "https://x.{host}/x", "https://pegado{host}/x"])
@pytest.mark.parametrize("proveedor", CON_LLAVE)
def test_redireccion_a_otro_dominio_no_lleva_cabecera(proveedor, destino):
    """Ni cabecera ni parámetro ni ruta: con una llave de por medio, la segunda petición no sale."""
    red, anotado = Red({}), []
    http, params = CON_LLAVE[proveedor](transport=httpx.MockTransport(red), dormir=lambda s: None, registrar=lambda *a: anotado.append(a))
    host = http._http.base_url.host
    red.saltos = {_base(http) + "/x": destino.format(host=host) + f"?apiKey={LLAVE}"}
    with pytest.raises(ErrorPermanente, match="HTTP 302") as e:
        http.get("/x", params)
    assert red.hosts == [host]
    assert anotado == [(proveedor, "/x", 1, 302, None)]                                  # una fila, con lo que pasó
    _limpio(str(e.value))


@pytest.mark.parametrize("estado", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("proveedor", CON_LLAVE)
def test_redireccion_mismo_dominio_con_llave_sigue_funcionando(proveedor, estado):
    red, anotado = Red({}, estado=estado), []
    http, params = CON_LLAVE[proveedor](transport=httpx.MockTransport(red), registrar=lambda *a: anotado.append(a))
    base = _base(http)
    red.saltos = {base + "/x": base + "/y", base + "/y": "z"}
    assert http.get_json("/x", params) == {}
    assert len(red.pedidas) == 3 and len(set(red.hosts)) == 1
    for nombre in ("x-apisports-key", "x-auth-token"):
        assert len({p.headers.get(nombre) for p in red.pedidas}) == 1
    assert anotado == [(proveedor, "/x", 1, 200, None)]                                  # una sola fila y un solo costo por llamada


def test_con_o_sin_www_es_el_mismo_dominio():
    red = Red({"https://www.thesportsdb.com/api/v1/json/LLAVE/x": "https://thesportsdb.com/api/v1/json/LLAVE/x"})
    assert thesportsdb.TheSportsDb("LLAVE", transport=httpx.MockTransport(red)).http.get("/x").status_code == 200
    assert red.hosts == ["www.thesportsdb.com", "thesportsdb.com"]


@pytest.mark.parametrize("fuente", [lambda **kw: espn.FuenteESPN(**kw).http, lambda **kw: fotmob.FuenteFotMob(**kw).http,
                                    lambda **kw: understat.Understat(**kw).http], ids=["espn", "fotmob", "understat"])
def test_redireccion_mismo_dominio_sigue_funcionando(fuente):
    red = Red({})
    http = fuente(transport=httpx.MockTransport(red))
    red.saltos = {_base(http) + "/x": "/y"}
    assert http.get_json("/x", {"id": 1}, headers={"Referer": "https://a.test"}) == {}
    assert [p.url.path for p in red.pedidas] == ["/x", "/y"]


def test_sin_llave_se_sigue_a_otro_dominio():
    """GitHub entrega los archivos de nflverse desde otro dominio; ese cliente no lleva llave aunque la fuente tenga una."""
    red = Red({"https://github.com/nflverse/nfldata/raw/master/data/games.csv": "https://raw.githubusercontent.com/games.csv"}, cuerpo="season\n")
    fuente = FuenteNFL(LLAVE, {}, transport=httpx.MockTransport(red))
    assert fuente.games([2026]) == []
    assert red.hosts == ["github.com", "raw.githubusercontent.com"]
    _limpio("".join(f"{p.url} {p.headers}" for p in red.pedidas))


def test_la_llave_publica_no_cuenta_como_llave():
    """La de TheSportsDB es la misma para todos y viene en su documentación: no limita las redirecciones ni se tapa."""
    red, anotado = Red({"https://www.thesportsdb.com/api/v1/json/123/x/123": "https://otro.test/x"}), []
    fuente = thesportsdb.TheSportsDb(thesportsdb.LLAVE_PUBLICA, transport=httpx.MockTransport(red), registrar=lambda *a: anotado.append(a[1]))
    assert fuente.http.get("/x/123").status_code == 200
    assert red.hosts == ["www.thesportsdb.com", "otro.test"] and anotado == ["/x/123"]


def test_la_sesion_que_abre_una_redireccion_se_conserva():
    def manejar(p):
        if p.url.path == "/entra":
            return httpx.Response(302, headers={"Location": "/dentro", "Set-Cookie": "sesion=1; Path=/"})
        return httpx.Response(200, json={"sesion": p.headers.get("cookie")})
    c = _cliente(manejar)
    assert c.get_json("/entra") == c.get_json("/otra") == {"sesion": "sesion=1"}


def test_una_redireccion_sin_fin_se_corta():
    red, anotado = Red({"https://api.ejemplo.test/x": "/x"}), []
    with pytest.raises(ErrorPermanente, match="HTTP 302"):
        _cliente(red, registrar=lambda *a: anotado.append(a)).get("/x")
    assert len(red.pedidas) == puerta.MAX_SALTOS + 1 == 21 and len(anotado) == 1


def test_veinte_redirecciones_seguidas_si_llegan():
    red = Red({f"https://api.ejemplo.test/{n}": f"/{n + 1}" for n in range(20)})
    assert _cliente(red).get("/0").status_code == 200 and len(red.pedidas) == 21


def test_un_error_despues_de_redirigir_se_reintenta_desde_el_principio():
    pedidas = []

    def manejar(p):
        pedidas.append(p.url.path)
        return httpx.Response(302, headers={"Location": "/y"}) if p.url.path == "/x" else httpx.Response(503 if len(pedidas) < 4 else 200, json=7)
    anotado = []
    assert _cliente(manejar, headers={"x-api-key": LLAVE}, registrar=lambda *a: anotado.append(a[3])).get_json("/x") == 7
    assert pedidas == ["/x", "/y"] * 2 and anotado == [503, 200]
