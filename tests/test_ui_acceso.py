"""Entrar y salir de la pantalla completa (Streamlit): ninguna sesión se queda en la dirección (docs/arquitectura/08_pantallas.md, «Acceso»).

La pantalla ya no crea enlaces `?s=…`. Los que alguien guardó antes siguen abriendo hasta que vencen, con un aviso, y se quitan de la dirección."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

pytest.importorskip("streamlit")
import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

from golmodel import acceso  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / "ui" / "app.py")
CLAVES = {acceso.ADMIN: "clave-admin-1", acceso.LECTOR: "clave-lector-2"}
SECRETO = "secreto-de-prueba-3"
RESPUESTAS = {
    "estado": {"frescura": {}, "ahora_local": "10/11 07:30", "alertas": [], "consumo_api": {}, "modelo": None, "ejecucion_en_curso": None},
    "costo": {"costo_estimado": {}}, "dia": [],
}


@pytest.fixture(autouse=True)
def llamadas(monkeypatch) -> list[str]:
    """La pantalla con contraseña y una API mínima de mentira. Devuelve los tokens con los que se presentó a la API."""
    tokens = []

    def request(metodo, url, headers=None, **_):
        tokens.append(headers["Authorization"].removeprefix("Bearer "))
        dato = RESPUESTAS.get(url.split("/")[3])
        return httpx.Response(200, json=dato) if dato is not None else httpx.Response(404, json={"detail": "sin datos"})
    monkeypatch.setattr(httpx, "request", request)
    for k, v in {"UI_BIND": "0.0.0.0", "APP_PASSWORD": CLAVES[acceso.ADMIN], "APP_VIEWER_PASSWORD": CLAVES[acceso.LECTOR], "APP_SECRET": SECRETO}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("RENDER", raising=False)
    st.cache_resource.clear()
    return tokens


def _enlace(rol: str = acceso.LECTOR, **kw) -> str:
    return acceso.crear_token(rol, acceso.secreto(CLAVES[acceso.ADMIN], CLAVES[acceso.LECTOR], {"APP_SECRET": SECRETO}), **kw)


def _correr(at: AppTest) -> AppTest:
    at = at.run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    return at


def _abrir(enlace: str | None = None) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=60)
    if enlace:
        at.query_params["s"] = enlace
    return _correr(at)


def _boton(at: AppTest, etiqueta: str):
    return next(b for b in at.button if etiqueta in b.label)


def _entrar(rol: str) -> AppTest:
    at = _abrir()
    at.text_input[0].set_value(CLAVES[rol])
    for c in at.checkbox:                                                                       # si se ofrece recordar la sesión, se acepta
        c.check()
    return _correr(_boton(at, "Entrar").click())


def _pide_clave(at: AppTest) -> bool:
    return [t.label for t in at.text_input][:1] == ["Contraseña"] and "rol" not in at.session_state


def _avisos(at: AppTest) -> str:
    return " ".join(w.value for w in at.warning)


def test_token_de_usuario_bloqueado_no_entra_por_s(llamadas):
    """La pantalla no sabe a quién bloqueó el administrador: el token de una persona con código propio solo vale en la API, que sí lo revisa."""
    at = _abrir(_enlace(uid=7))
    assert _pide_clave(at) and not llamadas
    assert "s" not in at.query_params and "código personal" in _avisos(at)


@pytest.mark.parametrize("enlace", [lambda: _enlace(dias=-1), lambda: "basura", lambda: "lector.9999999999.abc", lambda: acceso.crear_token(acceso.ADMIN, b"otra llave")],
                         ids=["vencido", "basura", "sin firma", "de otra llave"])
def test_un_enlace_que_ya_no_sirve_pide_la_clave_y_lo_dice(enlace, llamadas):
    at = _abrir(enlace())
    assert _pide_clave(at) and not llamadas
    assert "s" not in at.query_params and "enlace" in _avisos(at)


@pytest.mark.parametrize("rol", list(CLAVES))
def test_un_enlace_guardado_vigente_entra_avisa_y_se_quita_de_la_direccion(rol, llamadas):
    at = _abrir(_enlace(rol))
    assert at.session_state["rol"] == rol and llamadas
    assert "s" not in at.query_params
    assert "es una llave" in _avisos(at) and "contraseña" in _avisos(at)
    at = _correr(at)                                                                            # la sesión sigue abierta sin el enlace
    assert at.session_state["rol"] == rol and "s" not in at.query_params


@pytest.mark.parametrize("rol", list(CLAVES))
def test_admin_no_recibe_recordarme_en_url(rol, llamadas):
    """Ni el administrador ni nadie: entrar con contraseña no deja la sesión en la dirección. La pantalla de acceso dice que no la recuerda."""
    at = _entrar(rol)
    assert at.session_state["rol"] == rol and not at.query_params
    assert "es una llave" not in _avisos(at)
    assert {t.split(".")[0] for t in llamadas} == {rol}
    assert any("cada vez que la abres" in c.value for c in _abrir().caption)


@pytest.mark.parametrize("rol", list(CLAVES))
def test_salir_limpia_s(rol):
    at = _abrir(_enlace(rol))
    at.query_params["s"] = _enlace(rol)
    at = _correr(_boton(at, "Salir").click())
    assert _pide_clave(at) and not at.query_params and "es una llave" not in _avisos(at)


def test_sin_contrasena_en_local_tampoco_se_queda_un_enlace_viejo(monkeypatch):
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "APP_SECRET"):
        monkeypatch.delenv(v)
    monkeypatch.setenv("UI_BIND", "127.0.0.1")
    monkeypatch.setattr(httpx, "request", lambda *a, **kw: httpx.Response(500, json={"detail": "sin base"}))
    at = _abrir(_enlace())
    assert at.session_state["rol"] == acceso.ADMIN and "s" not in at.query_params
