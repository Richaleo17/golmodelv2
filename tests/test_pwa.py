"""PWA del celular: candado de la API (contraseña con dos roles), login, y la parte estática (HTML, manifiesto, iconos, service worker).

Sin base de datos: el candado y la PWA estática no la necesitan (las rutas con datos se prueban en test_pwa_navegador.py con un navegador real).
Se verifica que: sin contraseña y en red NADA se sirve; con contraseña los datos exigen token; el lector no puede escribir; el limitador frena la adivinanza; la PWA nunca cachea la API."""
from __future__ import annotations

import importlib.util
import json
import re
import struct
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from golmodel import acceso
from golmodel.api import main, seguridad

RAIZ = Path(__file__).resolve().parents[1]
WEB = RAIZ / "web"
ADMIN, LECTOR, SECRETO = "clave-admin-1", "clave-lector-2", "secreto-de-prueba-3"


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "APP_SECRET", "UI_BIND", "RENDER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(seguridad, "limitador", acceso.Limitador())


@pytest.fixture
def cli():
    return TestClient(main.app)


def con_claves(monkeypatch, admin=ADMIN, lector=LECTOR, bind="0.0.0.0"):
    if admin:
        monkeypatch.setenv("APP_PASSWORD", admin)
    if lector:
        monkeypatch.setenv("APP_VIEWER_PASSWORD", lector)
    monkeypatch.setenv("UI_BIND", bind)


def login(cli, clave):
    return cli.post("/auth/login", json={"clave": clave})


def cabecera(token):
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ decisión pura
SEC = acceso.secreto(ADMIN, LECTOR, {})
ENV_LOGIN = {"APP_PASSWORD": ADMIN, "APP_VIEWER_PASSWORD": LECTOR, "UI_BIND": "0.0.0.0"}


@pytest.mark.parametrize("env,metodo,ruta,auth,esperado", [
    ({}, "GET", "/estado", None, (None, "admin")),                                          # sin claves y en local: abierta, como siempre
    ({"UI_BIND": "127.0.0.1"}, "POST", "/actualizar/recalcular", None, (None, "admin")),
    ({"UI_BIND": "0.0.0.0"}, "GET", "/estado", None, (503, None)),                           # en red SIN contraseña: nada
    ({"UI_BIND": "0.0.0.0"}, "GET", "/salud", None, (None, None)),                            # salvo lo público
    ({"APP_VIEWER_PASSWORD": "x", "UI_BIND": "0.0.0.0"}, "GET", "/panel/hoy", None, (503, None)),   # lector sin administrador
    (ENV_LOGIN, "GET", "/panel/hoy", None, (401, None)),                                     # con contraseña: exige token
    (ENV_LOGIN, "GET", "/panel/hoy", "Bearer basura", (401, None)),
    (ENV_LOGIN, "GET", "/panel/hoy", "Basic xxx", (401, None)),
    (ENV_LOGIN, "GET", "/app/", None, (None, None)),                                          # la PWA estática es pública (no trae datos)
    (ENV_LOGIN, "GET", "/app", None, (None, None)),
    (ENV_LOGIN, "GET", "/app/app.js", None, (None, None)),
    (ENV_LOGIN, "GET", "/", None, (None, None)),
    (ENV_LOGIN, "POST", "/auth/login", None, (None, None)),
    (ENV_LOGIN, "GET", "/auth/estado", None, (None, None)),
    (ENV_LOGIN, "GET", "/application", None, (401, None)),                                    # prefijo parecido pero NO público
    (ENV_LOGIN, "GET", "/appx/app.js", None, (401, None)),
    (ENV_LOGIN, "GET", "/docs", None, (401, None)),                                           # ni siquiera la documentación
])
def test_decidir_tabla(env, metodo, ruta, auth, esperado):
    status, _, rol = seguridad.decidir(metodo, ruta, auth, env)
    assert (status, rol) == esperado


def test_decidir_roles_con_token_valido():
    tok_a, tok_l = acceso.crear_token(acceso.ADMIN, SEC), acceso.crear_token(acceso.LECTOR, SEC)
    for metodo in ("GET", "HEAD", "OPTIONS"):
        assert seguridad.decidir(metodo, "/estado", f"Bearer {tok_l}", ENV_LOGIN) == (None, None, "lector")
    for metodo in ("POST", "PUT", "DELETE", "PATCH"):
        status, detalle, rol = seguridad.decidir(metodo, "/actualizar/solo_cuotas", f"Bearer {tok_l}", ENV_LOGIN)
        assert status == 403 and rol == "lector" and "administrador" in detalle                # el lector JAMÁS escribe
        assert seguridad.decidir(metodo, "/actualizar/solo_cuotas", f"Bearer {tok_a}", ENV_LOGIN) == (None, None, "admin")
    assert seguridad.decidir("get", "/estado", f"bearer {tok_a}", ENV_LOGIN)[2] == "admin"       # esquema sin distinguir mayúsculas


def test_token_vencido_manipulado_o_de_otra_llave_no_pasa():
    viejo = acceso.crear_token(acceso.ADMIN, SEC, ahora=time.time() - 40 * 86400)               # emitido hace 40 días (vigencia 30)
    assert seguridad.decidir("GET", "/estado", f"Bearer {viejo}", ENV_LOGIN)[0] == 401
    bueno = acceso.crear_token(acceso.LECTOR, SEC)
    rol, exp, firma = bueno.split(".")
    for falso in (f"admin.{exp}.{firma}", f"{rol}.{int(exp) + 999}.{firma}", f"{rol}.{exp}.{'0' * 32}"):    # subir de rol / alargar vigencia / firma falsa
        assert seguridad.decidir("POST", "/actualizar/recalcular", f"Bearer {falso}", ENV_LOGIN)[0] == 401
    otra = acceso.crear_token(acceso.ADMIN, acceso.secreto("otra", "cosa", {}))
    assert seguridad.decidir("GET", "/estado", f"Bearer {otra}", ENV_LOGIN)[0] == 401
    cambiada = {**ENV_LOGIN, "APP_PASSWORD": "nueva"}                                         # cambiar la contraseña invalida los tokens viejos
    assert seguridad.decidir("GET", "/estado", f"Bearer {acceso.crear_token(acceso.ADMIN, SEC)}", cambiada)[0] == 401


# ------------------------------------------------------------------ login por HTTP
def test_login_entrega_token_con_el_rol_correcto(cli, monkeypatch):
    con_claves(monkeypatch)
    a, l = login(cli, ADMIN), login(cli, LECTOR)
    assert a.status_code == l.status_code == 200
    assert a.json()["rol"] == "admin" and l.json()["rol"] == "lector" and a.json()["dias"] == 30
    assert acceso.validar_token(a.json()["token"], SEC) == "admin" and acceso.validar_token(l.json()["token"], SEC) == "lector"


def test_login_con_clave_incorrecta_es_401_y_no_da_token(cli, monkeypatch):
    con_claves(monkeypatch)
    for mala in ("", "x", ADMIN + " ", ADMIN.upper(), "clave-admin"):
        r = login(cli, mala)
        assert r.status_code == 401 and "token" not in r.json()


def test_el_limitador_frena_la_adivinanza_incluso_con_la_clave_buena(cli, monkeypatch):
    con_claves(monkeypatch)
    for _ in range(5):
        assert login(cli, "mala").status_code == 401
    r = login(cli, ADMIN)                                                                      # bloqueado: ni la buena entra
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    seguridad.limitador = acceso.Limitador()


def test_un_login_exitoso_no_cambia_los_fallos_anteriores(cli, monkeypatch):
    con_claves(monkeypatch)
    for _ in range(4):
        assert login(cli, "mala").status_code == 401
    assert login(cli, ADMIN).status_code == 200
    assert login(cli, "mala").status_code == 401                                                # quinto fallo en 10 min
    assert login(cli, ADMIN).status_code == 429


def test_modo_abierto_no_pide_nada(cli, monkeypatch):
    monkeypatch.setenv("UI_BIND", "127.0.0.1")
    assert cli.get("/auth/estado").json() == {"modo": "abierto"}
    r = login(cli, "")
    assert r.json() == {"modo": "abierto", "rol": "admin", "token": None}
    assert cli.get("/docs").status_code == 200


@pytest.mark.parametrize("claves,modo", [({"admin": None, "lector": None}, "sin_clave"), ({"admin": None, "lector": LECTOR}, "config_invalida")])
def test_en_red_sin_contrasena_o_configuracion_invalida_no_se_sirve_nada(cli, monkeypatch, claves, modo):
    con_claves(monkeypatch, **claves)
    assert cli.get("/auth/estado").json() == {"modo": modo}
    assert login(cli, "lo-que-sea").status_code == 503
    assert cli.get("/docs").status_code == 503 and cli.get("/estado").status_code == 503
    assert cli.get("/salud").status_code == 200 and cli.get("/app/").status_code == 200       # la cáscara estática no tiene datos


@pytest.mark.parametrize("env,esperado", [
    ({"RENDER": "true"}, "sin_clave"),                                                        # la plataforma define RENDER: ahí la app está en red
    ({"RENDER": "true", "APP_SECRET": "x"}, "sin_clave"),
    ({"RENDER": "true", "APP_PASSWORD": "   "}, "sin_clave"),                                 # una clave en blanco no cuenta como clave
    ({"RENDER": "true", "UI_BIND": ""}, "sin_clave"),
    ({"RENDER": "true", "UI_BIND": "0.0.0.0"}, "sin_clave"),
    ({"RENDER": "true", "UI_BIND": "127.0.0.1"}, "sin_clave"),                                # en Render ningún UI_BIND cuenta como uso local
    ({"RENDER": "true", "UI_BIND": "localhost", "APP_SECRET": "x"}, "sin_clave"),
    ({"RENDER": "true", "UI_BIND": "::1"}, "sin_clave"),
    ({"RENDER": "true", "APP_VIEWER_PASSWORD": LECTOR}, "config_invalida"),
    ({"RENDER": "true", "APP_VIEWER_PASSWORD": LECTOR, "APP_SECRET": "x"}, "config_invalida"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN}, "sin_secreto"),                               # en Render, APP_SECRET es obligatoria
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_SECRET": "  "}, "sin_secreto"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "UI_BIND": "127.0.0.1"}, "sin_secreto"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_SECRET": SECRETO}, "login"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_VIEWER_PASSWORD": LECTOR, "APP_SECRET": SECRETO, "UI_BIND": "127.0.0.1"}, "login"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_SECRET": "a" * 15}, "sin_secreto"),       # mínimo 16 caracteres, como DIAG_TOKEN
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_SECRET": f"  {'a' * 15}  "}, "sin_secreto"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_SECRET": "a" * 16}, "login"),
    ({"APP_PASSWORD": ADMIN, "APP_SECRET": "a" * 15}, "sin_secreto"),                         # si se define, el mínimo vale en todas partes
    ({"APP_PASSWORD": ADMIN, "APP_SECRET": "a" * 16}, "login"),
    ({"APP_SECRET": "a" * 15}, "abierto"),                                                    # sin contraseñas y en local no se firma nada
    ({}, "abierto"),                                                                          # en tu computadora: como siempre
    ({"UI_BIND": "127.0.0.1"}, "abierto"),
    ({"UI_BIND": ""}, "sin_clave"),
    ({"APP_PASSWORD": ADMIN}, "login"),                                                       # fuera de Render, APP_SECRET no es obligatoria
])
def test_modo_segun_el_entorno(env, esperado):
    assert seguridad.modo(env) == esperado


def test_render_sin_clave_no_muestra_nada(cli, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    assert cli.get("/auth/estado").json() == {"modo": "sin_clave"}
    assert login(cli, "lo-que-sea").status_code == 503
    for ruta in ("/estado", "/panel/hoy", "/docs", "/openapi.json"):
        assert cli.get(ruta).status_code == 503
    for ruta in ("/salud", "/_stcore/health", "/app/"):                                       # lo público (incluido el chequeo de salud) sigue respondiendo
        assert cli.get(ruta).status_code == 200


def test_render_con_clave_pide_login(cli, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("APP_PASSWORD", ADMIN)
    monkeypatch.setenv("APP_SECRET", SECRETO)
    assert cli.get("/auth/estado").json() == {"modo": "login"}
    assert cli.get("/docs").status_code == 401
    r = login(cli, ADMIN)
    assert r.status_code == 200 and r.json()["rol"] == "admin"
    assert cli.get("/docs", headers=cabecera(r.json()["token"])).status_code == 200


def test_render_sin_app_secret_no_deja_entrar_y_dice_que_falta(cli, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    con_claves(monkeypatch)
    token = acceso.crear_token(acceso.ADMIN, SEC)
    assert cli.get("/auth/estado").json() == {"modo": "sin_secreto"}
    r = login(cli, ADMIN)
    assert r.status_code == 503 and "APP_SECRET" in r.json()["detail"] and "Render" in r.json()["detail"]      # la PWA enseña este texto
    for ruta in ("/estado", "/panel/hoy", "/docs"):
        assert cli.get(ruta, headers=cabecera(token)).status_code == 503
    for ruta in ("/salud", "/_stcore/health", "/app/"):                                       # el chequeo de salud no tira el despliegue
        assert cli.get(ruta).status_code == 200


def test_cada_modo_cerrado_dice_que_variable_poner_y_donde():
    esperado = {"sin_clave": "APP_PASSWORD", "config_invalida": "APP_PASSWORD", "sin_secreto": "APP_SECRET"}
    assert set(seguridad.MENSAJE_MODO) == set(esperado)
    for modo, variable in esperado.items():
        assert variable in seguridad.MENSAJE_MODO[modo] and "Environment" in seguridad.MENSAJE_MODO[modo], modo      # así se llama la pestaña en Render
    assert "16 caracteres" in seguridad.MENSAJE_MODO["sin_secreto"]


# ------------------------------------------------------------------ sesiones ligadas a las contraseñas
@pytest.mark.parametrize("cambio", [{"APP_PASSWORD": "otra-admin-3"}, {"APP_VIEWER_PASSWORD": "otra-lector-4"}, {"APP_VIEWER_PASSWORD": None},
                                    {"APP_SECRET": "otro-secreto-de-prueba-4"}])
def test_cambiar_clave_invalida_tokens_con_app_secret(cli, monkeypatch, cambio):
    con_claves(monkeypatch)
    monkeypatch.setenv("APP_SECRET", SECRETO)
    tokens = [login(cli, c).json()["token"] for c in (ADMIN, LECTOR)]
    tokens.append(acceso.crear_token(acceso.LECTOR, acceso.secreto(ADMIN, LECTOR, {"APP_SECRET": SECRETO}), uid=7))      # persona con código propio
    assert [cli.get("/docs", headers=cabecera(t)).status_code for t in tokens] == [200, 200, 200]
    for k, v in cambio.items():
        monkeypatch.setenv(k, v) if v else monkeypatch.delenv(k)
    assert [cli.get("/docs", headers=cabecera(t)).status_code for t in tokens] == [401, 401, 401]


def test_firma_no_ascii_da_401(cli, monkeypatch):
    con_claves(monkeypatch)
    for token in ("admin.9999999999.ñ", "lector.9999999999.7.ñ", "admin.9999999999." + "é" * 32, "ñ"):
        r = cli.get("/estado", headers={"Authorization": f"Bearer {token}".encode("latin-1")})
        assert r.status_code == 401 and r.json() == {"detail": "No autenticado: inicia sesión."}


@pytest.mark.parametrize("cabecera_", [
    b"", b"Bearer", b"Bearer ", b"Basic abc", b"\xff\xfe", b"Bearer \xff", "Bearer admin.9999999999.ñ".encode(),
    b"Bearer admin9999999999", b"Bearer ..", b"Bearer ...", b"Bearer admin.9999999999.", b"Bearer lector.9999999999..x", b"Bearer lector.9999999999.x.y",
    b"Bearer !!!=.===.%%%", b"Bearer eyJhbGciOi=.eyJ.@@", b"Bearer admin.1e400.x", "Bearer admin.²³.x".encode("latin-1"),
    b"Bearer " + b"a" * 60_000, b"Bearer " + b"." * 60_000, b"Bearer admin." + b"9" * 5_000 + b".x", b"Bearer lector.9999999999." + b"9" * 5_000 + b".x",
], ids=range(21))
def test_un_token_mal_formado_da_401(cli, monkeypatch, cabecera_):
    con_claves(monkeypatch)
    r = cli.get("/estado", headers={"Authorization": cabecera_})
    assert r.status_code == 401 and r.json() == {"detail": "No autenticado: inicia sesión."}


# ------------------------------------------------------------------ arranque en la nube
def _arranque(monkeypatch, capsys, **entorno) -> str:
    spec = importlib.util.spec_from_file_location("iniciar_nube", RAIZ / "scripts/iniciar_nube.py")
    iniciar_nube = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(iniciar_nube)
    monkeypatch.delenv("DATABASE_URL", raising=False)                                         # termina antes de buscar la base
    for k, v in entorno.items():
        monkeypatch.setenv(k, v)
    assert iniciar_nube.main() == 1
    salida = capsys.readouterr()
    return salida.out + salida.err


@pytest.mark.parametrize("entorno,variable", [
    ({"APP_PASSWORD": ADMIN, "APP_VIEWER_PASSWORD": LECTOR}, "APP_SECRET"),
    ({"APP_PASSWORD": ADMIN, "APP_SECRET": "valor-corto-9"}, "APP_SECRET"),
    ({"APP_SECRET": "valor-secreto-9"}, "APP_PASSWORD"),
    ({"APP_VIEWER_PASSWORD": LECTOR, "APP_SECRET": "valor-secreto-9"}, "APP_PASSWORD"),
])
def test_el_arranque_dice_en_el_log_que_variable_falta_sin_mostrar_valores(monkeypatch, capsys, entorno, variable):
    log = _arranque(monkeypatch, capsys, RENDER="true", **entorno)
    assert "ACCESO CERRADO" in log and variable in log
    assert not any(v in log for v in entorno.values())


def test_el_arranque_no_avisa_si_el_acceso_esta_completo(monkeypatch, capsys):
    log = _arranque(monkeypatch, capsys, RENDER="true", APP_PASSWORD=ADMIN, APP_SECRET=SECRETO)
    assert "ACCESO" not in log and ADMIN not in log and SECRETO not in log


def test_el_despliegue_declara_la_app_en_red_y_pide_las_variables_de_acceso():
    servicio = next(s for s in yaml.safe_load((RAIZ / "render.yaml").read_text())["services"] if s["name"] == "golmodelv2")
    variables = {v["key"]: v for v in servicio["envVars"]}
    assert variables["UI_BIND"] == {"key": "UI_BIND", "value": "0.0.0.0"}
    assert variables["APP_SECRET"] == {"key": "APP_SECRET", "generateValue": True}            # Render la genera; el valor nunca está en el repo
    assert variables["APP_PASSWORD"] == {"key": "APP_PASSWORD", "sync": False}
    lineas = (RAIZ / "scripts/arranque_nube.sh").read_text().splitlines()
    assert lineas.index("export UI_BIND=0.0.0.0") < lineas.index("python scripts/iniciar_nube.py")


def test_la_api_protegida_responde_401_sin_token_y_403_al_lector(cli, monkeypatch):
    con_claves(monkeypatch)
    assert cli.get("/estado").status_code == 401 and cli.get("/panel/hoy").status_code == 401
    assert cli.post("/actualizar/solo_cuotas").status_code == 401
    tok_l = login(cli, LECTOR).json()["token"]
    r = cli.post("/actualizar/solo_cuotas", headers=cabecera(tok_l))
    assert r.status_code == 403 and "administrador" in r.json()["detail"]
    for ruta, cuerpo in (("/cuotas/manual/texto", {"fecha": "hoy", "texto": "a - b 2 3 4"}), ("/auth/login-no-existe", {})):
        assert cli.post(ruta, json=cuerpo, headers=cabecera(tok_l)).status_code in (403, 404)
    assert cli.get("/docs", headers=cabecera(tok_l)).status_code == 200                       # el lector sí consulta
    assert cli.get("/docs", headers=cabecera(login(cli, ADMIN).json()["token"])).status_code == 200


def test_todas_las_rutas_de_datos_estan_detras_del_candado(cli, monkeypatch):
    """Recorre las rutas REALES de la app: las únicas que responden sin token son las públicas declaradas."""
    con_claves(monkeypatch)
    for r in main.app.routes:
        ruta = getattr(r, "path", "")
        if not ruta or ruta.startswith("/app"):
            continue
        for m in getattr(r, "methods", None) or {"GET"}:
            if m in ("HEAD", "OPTIONS"):
                continue
            concreta = re.sub(r"\{[^}]+\}", "1", ruta)
            resp = cli.request(m, concreta, json={} if m != "GET" else None)
            if seguridad.es_publica(ruta):
                assert resp.status_code != 401, (m, ruta)
            else:
                assert resp.status_code == 401, (m, ruta, resp.status_code)                      # sin token: nada de datos


# ------------------------------------------------------------------ PWA estática
def test_la_raiz_lleva_a_la_pwa_y_la_pwa_se_sirve(cli):
    r = cli.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/app/"
    h = cli.get("/app/")
    assert h.status_code == 200 and "text/html" in h.headers["content-type"]
    assert "<title>GolModel</title>" in h.text and 'name="viewport"' in h.text and "viewport-fit=cover" in h.text
    assert 'rel="manifest"' in h.text and 'rel="apple-touch-icon"' in h.text and 'name="theme-color"' in h.text
    assert [m for m in re.findall(r'data-v="(\w+)"', h.text)] == ["hoy", "dashboard", "parlays", "cuotas", "datos"]      # menú inferior (rediseño multideporte 2026-11-18)
    assert [m for m in re.findall(r'data-dep="(\w+)"', h.text)] == ["futbol", "nfl", "tenis", "nba"]                             # selector de deporte
    for recurso in ("app.css", "app.js", "sw.js", "icon.svg", "manifest.webmanifest", "icon-192.png", "icon-512.png", "icon-180.png"):
        r = cli.get(f"/app/{recurso}")
        assert r.status_code == 200, recurso
        assert r.headers.get("cache-control") == "no-cache", recurso          # siempre se revalida: nunca un app.js viejo tras desplegar


def test_el_manifiesto_es_instalable():
    m = json.loads((WEB / "manifest.webmanifest").read_text(encoding="utf-8"))
    assert m["display"] == "standalone" and m["start_url"] == "/app/" and m["scope"] == "/app/" and m["name"] == "GolModel"
    assert m["background_color"] == m["theme_color"] == "#070816"
    por_tam = {(i["sizes"], i["purpose"]) for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= por_tam
    for i in m["icons"]:
        assert (WEB / i["src"]).is_file(), i["src"]
        if i["src"].endswith(".png"):
            ancho, alto = struct.unpack(">II", (WEB / i["src"]).read_bytes()[16:24])                  # cabecera PNG: dimensiones reales
            assert f"{ancho}x{alto}" == i["sizes"], i["src"]
    ancho, alto = struct.unpack(">II", (WEB / "icon-180.png").read_bytes()[16:24])
    assert (ancho, alto) == (180, 180)


def test_el_service_worker_solo_toca_la_cascara_y_nunca_la_api():
    sw = (WEB / "sw.js").read_text(encoding="utf-8")
    assert 'startsWith("/app/")' in sw and 'method !== "GET"' in sw and "origin !== location.origin" in sw       # todo lo demás pasa directo a la red
    cascara = re.search(r"const CASCARA = \[(.*?)\]", sw, re.S).group(1)
    for ruta_api in ("panel", "estado", "parlays", "sonadoras", "tickets", "auth", "cuotas", "actualizar", "clv"):
        assert ruta_api not in cascara                                                          # ninguna ruta de datos en la caché
    for archivo in re.findall(r'"([^"]+)"', cascara):
        assert archivo == "./" or (WEB / archivo).is_file(), archivo


def test_el_js_no_usa_apis_peligrosas_y_cada_ruta_que_llama_existe_en_la_api():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"\beval\(|document\.write|new Function\(", js)
    rutas = [(frozenset(app.methods), app.path) for app in main.app.routes if getattr(app, "methods", None)]
    llamadas = re.findall(r'api\(\s*"(GET|POST)"\s*,\s*"(/[a-z/_]*)', js)
    assert len(llamadas) >= 10
    leidas = {("GET", x) for x in set(re.findall(r'"(/[a-z][a-z/_]*)', js)) - {x for m, x in llamadas if m == "POST"}}       # las que pasan por `guardado` y `pieza`
    assert {"/panel/", "/estado", "/nfl/semana", "/nba/semana", "/tenis/semana", "/dashboard", "/parlays/", "/parlays_usuario/", "/aciertos", "/mercados/"} <= {x for _, x in leidas}
    for metodo, prefijo in [*llamadas, *leidas]:
        raiz = prefijo.rstrip("/")
        assert any(metodo in ms and (p == raiz or p.startswith(raiz + "/")) for ms, p in rutas), (metodo, prefijo)    # contrato PWA ↔ API


def test_la_cuota_minima_se_pinta_como_llega_del_servidor():
    """El servidor la redondea hacia arriba (`momios.momio_minimo`); la pantalla no la vuelve a redondear ni la convierte."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"\.cuota_min\b", js) and js.count(".cuota_min_mostrar") >= 2 and ".momio_min" in js
    assert js.count("${cuotaMin(") == 2 and "CUOTA MÍN. ${num(m.cuota_min_mostrar)}" in js
    assert "cuota_justa_conservadora" not in js and not re.search(r"\bcm\.cuota_justa\b", js)                      # el boleto leído: solo la de mostrar


def test_lo_que_no_descuenta_impuestos_lo_dice():
    """Ticket V3 sigue en bruto: cada cifra lleva el aviso, y los textos generales no prometen más de lo que hay. El boleto leído y los parlays ya son netos."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for rotulo in ("Cuota mín. conserv. con impuestos</div>", "EV conservador después de impuestos</div>", "EV después de impuestos con ${cm.cuota_parcial",
                   ": EV después de impuestos con la prob. media ${", '${num(cm.cuota_min_mostrar)}</div><div class="l">Cuota mín. con impuestos</div>',
                   '${num(c.cuota_min_mostrar)}</div><div class="l">Cuota mín. conserv. con impuestos</div>',
                   "<th>Probabilidad</th><th>Cuota justa antes de impuestos</th>", "la cuota justa indicada, que está antes de impuestos", '<div class="l">EV antes de impuestos</div>',
                   "Este stake está calculado antes de impuestos y ya cuenta en tu tope diario."):
        assert rotulo in js, rotulo
    assert "Ganancia antes de impuestos" not in js and '<span>Ganancia neta</span> <b class="dtk-gan">' in js          # la de los parlays ya es neta
    # ningún rótulo de EV, ganancia o mínima conservadora queda sin decir si descuenta impuestos
    assert not re.search(r">(EV|EV conservador|EV con [^<]*|Ganancia|Cuota mín\. conserv\.)</", js)
    datos = js[js.index("💸 Impuestos"):][:900]
    assert "la cuota mínima ya lo descuentan" not in datos
    assert all(x in datos for x in ("Diario", "Qué meter", "NFL", "antes de impuestos", "Ticket V3", "análisis de tu boleto", "ganancia de los parlays"))
    assert datos.index("análisis de tu boleto") < datos.index("ganancia de los parlays") < datos.index("Lo que todavía no lo descuenta") < datos.index("Ticket V3")
    assert "la de estas tarjetas ya trae descontados los impuestos" in js


def test_el_boleto_no_promete_ventaja_ni_dependencia_que_no_estan_medidas():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    boleto = js[js.index("function htmlBoletoResultado"):js.index("function montarBoleto")]
    assert boleto.count("Efecto dependencia") == 1 and '(c.dependencia_medida ? `<div class="kpi"><div class="v">${num(c.lift, 2)}×</div><div class="l">Efecto dependencia' in boleto
    assert boleto.count('<div class="l">Conservadora: escenario pesimista, no validado</div>') == 2 and '<div class="l">Conservadora</div>' not in boleto
    assert "`Sin stake de referencia: ${esc(c.stake_motivo)}.`" in boleto and "c.stake_referencia_u ? `Referencia de stake: ${num(c.stake_referencia_u)} u. No cuenta lo que ya apostaste hoy.`" in boleto
    assert '${f.fuente ? "mercado + modelo" : "mercado"}</span>' in boleto                 # una p con modelo mezclado no se rotula «mercado»
    assert "exposición" not in boleto and "El modelo" not in boleto and "<th>Modelo</th>" not in boleto


def test_el_ticket_v3_pinta_su_stake_solo_si_lo_lleva():
    """Si lleva stake lo dice el servicio (`stake_motivo`); la pantalla no lo decide."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert js.count("p.stake_u") == 1 and '${p.stake_motivo ? "—" : num(p.stake_u) + " u"}' in js and "Sin stake: ${esc(p.stake_motivo)}" in js


def test_el_html_no_trae_scripts_en_linea_ni_manejadores_inline():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", html) and not re.search(r"\son[a-z]+=", html)


# ------------------------------------------------------------------ cabeceras de la PWA
def _csp(cli) -> dict[str, list[str]]:
    partes = [p.split() for p in cli.get("/app/").headers["content-security-policy"].split(";")]
    assert len({p[0] for p in partes}) == len(partes)                                          # el navegador ignora una directiva repetida
    return {p[0]: p[1:] for p in partes}


@pytest.mark.parametrize("metodo,ruta,enviar,estado", [
    ("GET", "/app/", {}, 200), ("GET", "/app/app.js", {}, 200), ("GET", "/app/sw.js", {}, 200), ("GET", "/app/manifest.webmanifest", {}, 200),
    ("HEAD", "/app/", {}, 200), ("GET", "/app/icon.svg", {"If-None-Match": "etag"}, 304), ("GET", "/app/no-existe.png", {}, 404), ("GET", "/app", {}, 307),
    ("POST", "/app/", {}, 405),
])
def test_cabeceras_de_seguridad(cli, metodo, ruta, enviar, estado):
    if enviar:
        enviar = {"If-None-Match": cli.get(ruta).headers["etag"]}
    r = cli.request(metodo, ruta, headers=enviar, follow_redirects=False)
    assert r.status_code == estado
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "no-cache"


def test_un_error_de_la_parte_estatica_tambien_lleva_las_cabeceras(monkeypatch):
    async def falla(*_):
        raise RuntimeError("detalle interno")
    monkeypatch.setattr(main.StaticFiles, "get_response", falla)
    r = TestClient(main.app, raise_server_exceptions=False).get("/app/")
    assert r.status_code == 500 and "detalle interno" not in r.text and "incidente" in r.json()
    assert "script-src 'self'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("ruta", ["/docs", "/openapi.json", "/salud", "/auth/estado", "/no-existe"])
def test_la_csp_es_solo_de_la_pwa(cli, ruta):
    """/docs carga su propia pantalla de otro origen, y quien usa la API no necesita estas cabeceras."""
    r = cli.get(ruta)
    assert "content-security-policy" not in r.headers and "referrer-policy" not in r.headers


def test_la_csp_deja_cargar_lo_que_usa_la_pwa_y_nada_mas(cli):
    """Cada origen que aparece en web/ está en su directiva: sin escudos, sin fuentes o sin subir el boleto la app no sirve. Y no sobra ninguno."""
    csp = _csp(cli)
    html, css, js = ((WEB / a).read_text(encoding="utf-8") for a in ("index.html", "app.css", "app.js"))
    externos = {f"https://{h}" for h in re.findall(r"https:(?://|\\/\\/)([\w.-]+\.[a-z]+)", html + css + js)}
    assert externos == {o for origenes in csp.values() for o in origenes if o.startswith("https:")}
    hojas = set(re.findall(r'<link href="(https://[\w.-]+)[^>]*rel="stylesheet"', html))
    assert hojas and hojas <= set(csp["style-src"]) and hojas <= set(csp["style-src-elem"])
    assert csp["font-src"] == ["https://fonts.gstatic.com"]
    escudos = set(re.findall(r"`(https://[\w.-]+)/", js))
    assert escudos == {"https://a.espncdn.com", "https://flagcdn.com"} and escudos <= set(csp["img-src"])      # `background-image` también es img-src
    assert "URL.createObjectURL(archivo)" in js and "blob:" in csp["img-src"]                                    # la foto del boleto
    assert "url(" not in css                                                                                      # las hojas no cargan imágenes
    for directiva in ("default-src", "script-src", "img-src"):
        assert "'self'" in csp[directiva]                                                                         # API, service worker, manifiesto e iconos


def test_la_csp_no_deja_correr_nada_en_linea(cli):
    csp = _csp(cli)
    assert csp["script-src"] == ["'self'"] and "'unsafe-inline'" not in csp["style-src-elem"]
    assert [d for d, v in csp.items() if "'unsafe-inline'" in v] == ["style-src"]                                 # solo atributos `style`: barras y colores
    for d in ("object-src", "base-uri", "form-action", "frame-ancestors"):
        assert csp[d] == ["'none'"]
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "<style" not in html and "style=" not in html and "http-equiv" not in html


# ------------------------------------------------------------------ la pantalla completa (Streamlit) con la API ya protegida
from tests.test_integracion import cargado, cfg, dsn, mundo  # noqa: E402,F401
from tests.test_integracion_benchmark import bd  # noqa: E402,F401
from tests.test_integracion_candidatas import _dia, poblada  # noqa: E402,F401

try:
    from streamlit.testing.v1 import AppTest
    from tests.test_ui_smoke import APP, _ir_a_panel, _textos, entorno  # noqa: E402,F401
except Exception:                                    # pragma: no cover
    AppTest = None


@pytest.mark.skipif(AppTest is None, reason="streamlit no disponible")
@pytest.mark.parametrize("rol", ["admin", "lector"])
def test_la_ui_de_streamlit_funciona_con_la_api_protegida_enviando_su_token(entorno, bd, monkeypatch, rol):  # noqa: F811
    """Regresión del 401 en 8501: con APP_PASSWORD puesto, la API exige token y la UI debe presentarse con el de su rol."""
    from golmodel import db
    from golmodel.integracion import benchmark as bm
    from tests.test_integracion_benchmark import _ticket_con_partidos_reales
    monkeypatch.setenv("APP_PASSWORD", ADMIN)
    monkeypatch.setenv("APP_VIEWER_PASSWORD", LECTOR)
    monkeypatch.setenv("UI_BIND", "0.0.0.0")
    with db.conectar(bd) as c:
        bm.persistir(c, _ticket_con_partidos_reales(c, _dia(c)))
    token = acceso.crear_token(rol, acceso.secreto(ADMIN, LECTOR, {}))            # el enlace «recordado» de la pantalla de acceso
    at = AppTest.from_file(APP, default_timeout=60)
    at.query_params["s"] = token
    at = _ir_a_panel(at)
    assert not at.exception, [e.value for e in at.exception]
    textos = _textos(at)
    assert "401" not in textos and "No autenticado" not in textos and "La API respondió con un error" not in textos
    assert any(m.value.startswith('<div class="parlay"><h4>🎫 Ticket V3') for m in at.markdown)         # los datos SÍ llegaron a la pantalla


def _pantalla(monkeypatch, respuesta=None, enlace=None, **entorno):
    """Abre la pantalla completa sin API ni base. Devuelve (AppTest, todo el texto, llamadas a la API)."""
    import httpx
    llamadas = []

    def request(metodo, url, **kw):
        llamadas.append(url)
        return respuesta
    monkeypatch.setattr(httpx, "request", request)
    for k, v in entorno.items():
        monkeypatch.setenv(k, v)
    at = AppTest.from_file(str(RAIZ / "ui/app.py"), default_timeout=60)
    if enlace:
        at.query_params["s"] = enlace
    at.run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    return at, "\n".join(str(x.value) for grupo in (at.markdown, at.code, at.caption, at.error) for x in grupo), llamadas


@pytest.mark.skipif(AppTest is None, reason="streamlit no disponible")
@pytest.mark.parametrize("entorno,variable", [
    ({"UI_BIND": "0.0.0.0"}, "APP_PASSWORD"),
    ({"RENDER": "true"}, "APP_PASSWORD"),
    ({"RENDER": "true", "UI_BIND": "127.0.0.1"}, "APP_PASSWORD"),
    ({"UI_BIND": "0.0.0.0", "APP_VIEWER_PASSWORD": LECTOR}, "APP_PASSWORD"),
    ({"RENDER": "true", "APP_PASSWORD": ADMIN}, "APP_SECRET"),
    ({"UI_BIND": "0.0.0.0", "APP_PASSWORD": ADMIN, "APP_SECRET": "valor-corto-9"}, "APP_SECRET"),
])
def test_la_pantalla_completa_usa_la_misma_regla_de_acceso_que_la_api(monkeypatch, entorno, variable):
    at, texto, llamadas = _pantalla(monkeypatch, **entorno)
    assert seguridad.modo(entorno) not in ("abierto", "login")
    assert variable in texto and not llamadas and not at.text_input                           # explica qué falta: ni datos ni formulario
    assert ADMIN not in texto and LECTOR not in texto and "valor-corto-9" not in texto


@pytest.mark.skipif(AppTest is None, reason="streamlit no disponible")
def test_la_pantalla_completa_pide_la_clave_si_el_enlace_guardado_no_es_valido(monkeypatch):
    for enlace in ("admin.9999999999.ñ", "lector.9999999999.7.ñ", "basura"):
        at, _, llamadas = _pantalla(monkeypatch, enlace=enlace, UI_BIND="0.0.0.0", APP_PASSWORD=ADMIN, APP_SECRET=SECRETO)
        assert [t.label for t in at.text_input] == ["Contraseña"] and not llamadas


@pytest.mark.skipif(AppTest is None, reason="streamlit no disponible")
@pytest.mark.parametrize("entorno,avisa", [({}, True), ({"APP_SECRET": SECRETO}, False)])
def test_si_la_api_no_reconoce_a_la_pantalla_se_explica_que_comparten_app_secret(monkeypatch, entorno, avisa):
    import httpx
    enlace = acceso.crear_token(acceso.ADMIN, acceso.secreto(ADMIN, "", entorno))
    _, texto, llamadas = _pantalla(monkeypatch, httpx.Response(401, json={"detail": "No autenticado: inicia sesión."}), enlace,
                                   UI_BIND="0.0.0.0", APP_PASSWORD=ADMIN, **entorno)
    assert len(llamadas) == 1 and "401" in texto
    assert ("APP_SECRET" in texto) is avisa and SECRETO not in texto


@pytest.mark.skipif(AppTest is None, reason="streamlit no disponible")
def test_la_pantalla_completa_frena_a_los_5_fallos_y_entrar_no_los_cambia(monkeypatch):
    import httpx
    import streamlit as st
    st.cache_resource.clear()
    respuesta = httpx.Response(500, json={"detail": "sin base"})

    def pantalla():
        return _pantalla(monkeypatch, respuesta, UI_BIND="0.0.0.0", APP_PASSWORD=ADMIN, APP_SECRET=SECRETO)[0]

    def enviar(at, clave):
        at.text_input[0].input(clave)
        at.button[0].click().run(timeout=60)
        return " ".join(e.value for e in at.error)
    at = pantalla()
    for _ in range(4):
        assert "incorrecta" in enviar(at, "mala")
    otra = pantalla()
    enviar(otra, ADMIN)
    assert otra.session_state["rol"] == acceso.ADMIN
    assert "incorrecta" in enviar(at, "mala")                                                   # quinto fallo
    assert "Espera 5 min" in enviar(at, ADMIN) and "rol" not in at.session_state
    st.cache_resource.clear()
