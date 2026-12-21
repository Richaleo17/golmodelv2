"""Tamaño máximo del cuerpo que acepta `POST /auth/login`: arriba del tope responde 413 y deja de leer; abajo, el acceso funciona como siempre.

Sin base de datos y sin red. El tope se cuenta sobre los bytes recibidos, no sobre lo que declare la cabecera `Content-Length`."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from golmodel import acceso
from golmodel.api import main, seguridad

ADMIN = "clave-admin-1"
TOPE = 64 * 1024


class ControlMudo:
    """El registro de accesos escribe en la base; aquí no hace falta."""

    def anotar(self, *a, **k):
        pass


@pytest.fixture
def cli(monkeypatch):
    for v in ("APP_VIEWER_PASSWORD", "APP_SECRET"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("APP_PASSWORD", ADMIN)
    monkeypatch.setenv("UI_BIND", "0.0.0.0")
    monkeypatch.setattr(seguridad, "limitador", acceso.Limitador())
    monkeypatch.setattr(main, "control", ControlMudo)
    return TestClient(main.app)


def cuerpo_de(n: int) -> bytes:
    """JSON de login de exactamente `n` bytes."""
    base = len(json.dumps({"clave": ""}))
    return json.dumps({"clave": "A" * (n - base)}).encode()


def por_partes(partes: list[bytes], cabeceras=()) -> tuple[int, bytes, int]:
    """Entrega el cuerpo a la app en varios mensajes ASGI. Devuelve (status, respuesta, partes que la app llegó a leer)."""
    leidas, enviados = 0, []

    async def receive():
        nonlocal leidas
        if leidas == len(partes):
            return {"type": "http.disconnect"}
        leidas += 1
        return {"type": "http.request", "body": partes[leidas - 1], "more_body": leidas < len(partes)}

    async def send(m):
        enviados.append(m)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/auth/login",
             "raw_path": b"/auth/login", "root_path": "", "query_string": b"", "client": ("127.0.0.1", 1), "server": ("prueba", 80),
             "headers": [(b"host", b"prueba"), (b"content-type", b"application/json"), *cabeceras]}
    asyncio.run(main.app(scope, receive, send))
    return enviados[0]["status"], b"".join(m.get("body", b"") for m in enviados[1:]), leidas


def test_cuerpo_grande_da_413(cli):
    r = cli.post("/auth/login", content=cuerpo_de(5 * 1024 * 1024), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert isinstance(r.json()["detail"], str) and len(r.content) < 500                # mensaje corto y fijo, que la PWA muestra tal cual


@pytest.mark.parametrize("cabeceras", [(), ((b"transfer-encoding", b"chunked"),), ((b"content-length", b"20"),)])
def test_cuerpo_chunked_tambien_se_corta(cli, cabeceras):
    kb16 = b"A" * 16 * 1024
    status, _, leidas = por_partes([b'{"clave":"'] + [kb16] * 40 + [b'"}'], cabeceras)
    assert status == 413
    assert leidas == 5                                                                 # 10 bytes + 4 partes de 16 KB pasan el tope: ahí deja de leer


def test_el_tope_es_exacto(cli):
    cab = {"Content-Type": "application/json"}
    assert cli.post("/auth/login", content=cuerpo_de(TOPE), headers=cab).status_code == 422          # cabe: lo juzga la validación del campo
    assert cli.post("/auth/login", content=cuerpo_de(TOPE + 1), headers=cab).status_code == 413


def test_login_normal_sigue_igual(cli):
    r = cli.post("/auth/login", json={"clave": ADMIN})
    assert r.status_code == 200 and r.json()["rol"] == "admin" and r.json()["token"]
    status, cuerpo, _ = por_partes([b'{"cla', b'', b've": "', ADMIN.encode(), b'"}'])                 # el mismo cuerpo repartido en varios mensajes
    assert status == 200 and json.loads(cuerpo)["rol"] == "admin"


def test_el_tope_es_solo_del_login(cli):
    r = cli.post("/boleto/leer", content=cuerpo_de(TOPE * 2), headers={"Content-Type": "application/json"})
    assert r.status_code == 401                                                        # las demás rutas conservan su respuesta
