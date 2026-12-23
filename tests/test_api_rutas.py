"""`api/rutas/`: cada tema declara sus rutas y `registrar_todas` las une a la app con la clase común."""
from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import Mount

from golmodel import diag, limites
from golmodel.api import main, rutas


def _tema(prefijo: str) -> SimpleNamespace:
    def agregar(ruta, servicio, conexion):
        @ruta.get(f"/{prefijo}/{{n}}")
        def ver(n: int, s=Depends(servicio), conn=Depends(conexion)):
            return {"n": n, "servicio": s, "conexion": conn}
    return SimpleNamespace(agregar=agregar)


def test_registrar_todas_une_cada_tema(monkeypatch):
    monkeypatch.setattr(rutas, "TEMAS", (_tema("uno"), _tema("dos")))
    app = FastAPI(openapi_url=None)
    rutas.registrar_todas(app, lambda: "s", lambda: "c")
    cli = TestClient(app)
    assert [cli.get(f"/{t}/7").json() for t in ("uno", "dos")] == [{"n": 7, "servicio": "s", "conexion": "c"}] * 2
    assert cli.get(f"/uno/{2**63}").status_code == 422, "la ruta usa limites.Ruta"


def test_lo_registrado_queda_en_la_app_como_cualquier_otra_ruta(monkeypatch):
    """Las pruebas que recorren `app.routes` (candado, contrato con la PWA, límites) la ven con su dirección, sus métodos y su función."""
    monkeypatch.setattr(rutas, "TEMAS", (_tema("uno"),))
    app = FastAPI(openapi_url=None)
    rutas.registrar_todas(app, lambda: "s", _conexion)
    assert [(type(r), r.path, r.methods, r.endpoint.__name__) for r in app.routes] == [(limites.Ruta, "/uno/{n}", {"GET"}, "ver")]
    app.dependency_overrides[_conexion] = lambda: "otra"
    assert TestClient(app).get("/uno/7").json()["conexion"] == "otra"


def _conexion():
    return "c"


@pytest.mark.parametrize("app", [main.app, diag.app], ids=["api", "diag"])
def test_ninguna_ruta_queda_dentro_de_otro_router(app):
    """Si falla: declara la ruta con `@app.…`, o con el `ruta` que recibe `agregar`, sin `include_router`."""
    assert [getattr(r, "path", None) for r in app.routes] == [c.path for c in iter_route_contexts(app.routes)]


def test_un_router_anidado_se_nota():
    app, otro = FastAPI(openapi_url=None), APIRouter()
    otro.get("/x")(_conexion)
    app.include_router(otro)
    with pytest.raises(AssertionError):
        test_ninguna_ruta_queda_dentro_de_otro_router(app)


def test_cada_tema_trae_agregar():
    assert [t.__name__ for t in rutas.TEMAS if list(inspect.signature(t.agregar).parameters) != ["ruta", "servicio", "conexion"]] == []


def test_la_app_las_registra_antes_de_montar_la_pwa():
    codigo = inspect.getsource(main)
    assert 0 < codigo.find("\nrutas.registrar_todas(app, servicio, conexion)") < codigo.find("app.mount(")
    assert isinstance(main.app.routes[-1], Mount)
