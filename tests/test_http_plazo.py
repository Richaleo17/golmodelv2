"""El plazo total de `ClienteHTTP`: cuenta desde que se pide hasta el último byte, con todos los intentos. `timeout_s` solo mide cada lectura."""
from __future__ import annotations

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from golmodel.ingesta.proveedores.base import ErrorTransitorio
from golmodel.ingesta.proveedores.http import ClienteHTTP

CUERPO = {"a": 12345, "b": ["x"] * 5}


@pytest.fixture
def servidor():
    """Un servidor de verdad. `/gotea` manda el cuerpo de a poco; `/comprimido` igual, en gzip; `/salta` redirige a otro que gotea; `/caido` da 503."""
    class Manejador(BaseHTTPRequestHandler):
        pedidas: list[str] = []
        pausa = 0.2

        def do_GET(self):
            self.pedidas.append(self.path)
            cuerpo = json.dumps(CUERPO).encode()
            self.send_response({"/salta": 302, "/caido": 503}.get(self.path, 200))
            if self.path == "/salta":
                self.send_header("Location", "/gotea")
            if self.path == "/comprimido":
                cuerpo = gzip.compress(cuerpo)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            try:
                for i in range(len(cuerpo)):
                    self.wfile.write(cuerpo[i:i + 1])
                    time.sleep(self.pausa if self.path in ("/gotea", "/comprimido") else 0)
            except OSError:                                  # quien pedía ya se fue
                pass

        def log_message(self, *_):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    s.manejador, s.url = Manejador, f"http://127.0.0.1:{s.server_port}"
    yield s
    s.shutdown()
    s.server_close()


@pytest.mark.parametrize("ruta", ["/gotea", "/comprimido", "/salta"])
def test_goteo_respeta_plazo_total(servidor, ruta):
    """Cada byte llega a tiempo; la respuesta completa, no. Se corta y no se vuelve a pedir: ya no queda plazo."""
    anotadas = []
    http = ClienteHTTP("t", servidor.url, timeout_s=1.0, plazo_total_s=1.0, registrar=lambda *a: anotadas.append(a))
    t = time.monotonic()
    with pytest.raises(ErrorTransitorio, match="plazo agotado"):
        http.get_json(ruta)
    assert time.monotonic() - t < 3
    assert servidor.manejador.pedidas.count(ruta) == 1 and anotadas == [("t", ruta, 0, None, None)]


@pytest.mark.parametrize("ruta", ["/gotea", "/comprimido", "/salta"])
def test_lo_lento_que_termina_a_tiempo_llega_completo(servidor, ruta):
    servidor.manejador.pausa = 0.002
    assert ClienteHTTP("t", servidor.url, timeout_s=1.0).get_json(ruta) == CUERPO


def test_no_se_espera_a_un_intento_que_ya_no_cabe(servidor):
    dormidas = []
    http = ClienteHTTP("t", servidor.url, plazo_total_s=5.0, espera_base_s=2.0, dormir=dormidas.append)
    with pytest.raises(ErrorTransitorio, match="HTTP 503"):
        http.get("/caido")
    assert dormidas == [2.0, 4.0] and len(servidor.manejador.pedidas) == 3       # `dormir` no pasa el tiempo: caben los tres
    servidor.manejador.pedidas.clear()
    http = ClienteHTTP("t", servidor.url, plazo_total_s=1.0, espera_base_s=2.0, dormir=dormidas.append)
    with pytest.raises(ErrorTransitorio, match="HTTP 503"):
        http.get("/caido")
    assert len(dormidas) == 2 and len(servidor.manejador.pedidas) == 1


@pytest.mark.parametrize("timeout_s", [20.0, 30.0, 45.0, 90.0, 120.0])               # los que usan los proveedores
def test_sin_pedirlo_caben_todos_los_intentos_de_antes(timeout_s):
    http = ClienteHTTP("t", "https://x.test", timeout_s=timeout_s, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    esperas = sum(http.espera_base_s * 2**i for i in range(http.reintentos))
    assert http.plazo_total_s >= (http.reintentos + 1) * timeout_s + esperas
