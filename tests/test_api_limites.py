"""Límites y errores de la API (`limites.py`): arriba del tope de tamaño responde 413 y deja de leer; las entradas no válidas dan 4xx sin repetir lo
recibido, y los errores internos dan un número de incidente.

Sin red. El tope se cuenta sobre los bytes recibidos, no sobre lo que declare la cabecera `Content-Length`. Lo que guarda o consulta usa PostgreSQL real."""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import re
from pathlib import Path
from typing import get_args, get_type_hints
from unittest.mock import Mock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient

from golmodel import acceso, diag, limites
from golmodel.api import main, seguridad
from golmodel.config import cargar
from golmodel.servicios import boleto
from tests.test_usuarios_acceso import ADMIN as ADMIN_BD, LECTOR as LECTOR_BD, _h, api_bd  # noqa: F401

ADMIN = "clave-admin-1"
TOPE = 64 * 1024


class ControlMudo:
    """El registro de accesos escribe en la base; aquí no hace falta."""

    def anotar(self, *a, **k):
        pass

    latido = anotar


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


def por_partes(partes: list[bytes], cabeceras=(), ruta="/auth/login", root_path="") -> tuple[int, bytes, int]:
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

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": root_path + ruta,
             "raw_path": (root_path + ruta).encode(), "root_path": root_path, "query_string": b"", "client": ("127.0.0.1", 1), "server": ("prueba", 80),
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


def test_una_foto_sin_sesion_la_contesta_el_candado(cli):
    r = cli.post("/boleto/leer", content=cuerpo_de(TOPE * 2), headers={"Content-Type": "application/json"})
    assert r.status_code == 401                                                        # la ruta de la foto tiene su propio tope; sin sesión contesta el candado


# ------------------------------------------------------------------ el mismo tope para todas las rutas
KB16 = b"A" * 16 * 1024
SIN_TAMANO, TROZOS, TAMANO_FALSO = (), ((b"transfer-encoding", b"chunked"),), ((b"content-length", b"20"),)


def _token(rol):
    return acceso.crear_token(rol, acceso.secreto(ADMIN, "", {}))


def _aut(rol=acceso.ADMIN):
    return (b"authorization", b"Bearer " + _token(rol).encode())


@pytest.fixture
def sin_base(monkeypatch):
    """La ruta se atiende sin PostgreSQL: solo interesa si el cuerpo llegó."""
    monkeypatch.setattr(main, "_servicio", main.Servicio(cadenas={}, dsn="postgresql:///x?host=/nonexistent&port=1"))
    main.app.dependency_overrides[main.conexion] = lambda: None
    yield
    main.app.dependency_overrides.pop(main.conexion)


@pytest.mark.parametrize("ruta", ["/cuotas/manual/texto", "/cuotas/manual/lote", "/boleto/analizar", "/catalogo/alias", "/admin/usuarios", "/sgp/probabilidad"])
@pytest.mark.parametrize("cabeceras", [SIN_TAMANO, TROZOS, TAMANO_FALSO])
def test_el_tope_general_vale_para_las_demas_rutas(cli, sin_base, ruta, cabeceras):
    status, cuerpo, leidas = por_partes([b'{"texto":"'] + [KB16] * 40 + [b'"}'], (_aut(), *cabeceras), ruta=ruta)
    assert status == 413 and leidas == 5
    assert isinstance(json.loads(cuerpo)["detail"], str) and b"AAAA" not in cuerpo


@pytest.mark.parametrize("ruta", ["/auth/login", "/auth/login/", "//auth/login", "/auth//login", "/./auth/login", "/AUTH/LOGIN", "/auth/login ", "/app/../auth/login"])
@pytest.mark.parametrize("root_path", ["", "/prefijo"])
def test_ninguna_variante_de_la_ruta_de_acceso_lee_de_mas(cli, ruta, root_path):
    status, _, leidas = por_partes([b'{"clave":"'] + [KB16] * 40 + [b'"}'], ruta=ruta, root_path=root_path)
    assert 300 <= status < 500 and leidas <= 5
    if ruta == "/auth/login" and not root_path:
        assert status == 413


@pytest.mark.parametrize("ruta", ["/auth/login?x=1", "/auth/%6Cogin", "/auth/login/"])
def test_las_variantes_por_url_tambien_dan_413(cli, ruta):
    r = cli.post(ruta, content=cuerpo_de(TOPE + 1), headers={"Content-Type": "application/json"})
    assert r.status_code == (401 if ruta.endswith("/") else 413)                       # con diagonal final no es la ruta pública: el candado contesta antes


# ------------------------------------------------------------------ la foto del boleto
LECTURA = '{"partidos":[{"local":"A","visita":"B","selecciones":[{"mercado_texto":"GANA","seleccion_texto":"A","linea":null,"cuota":1.8}]}],"monto":100,"cuota_total":1.8}'


@pytest.fixture
def lector_de_fotos(cli, sin_base, monkeypatch):
    """`POST /boleto/leer` con el servicio de visión simulado. Devuelve los tamaños de las imágenes que le llegaron y el texto que contesta."""
    visto = {"tamanos": [], "texto": LECTURA}

    def falso(payload, llave):
        visto["tamanos"] = [len(base64.b64decode(x["source"]["data"])) for x in payload["messages"][0]["content"] if x["type"] == "image"]
        return {"content": [{"type": "text", "text": visto["texto"]}]}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "llave-de-prueba")
    monkeypatch.setattr(boleto, "_enviar_anthropic", falso)
    monkeypatch.setattr(main, "_conectar", lambda dsn: Mock())                          # se abre después de leer, no como dependencia
    monkeypatch.setattr(boleto, "resolver", lambda conn, ahora, zona, lectura: {"legs": []})
    return visto


def _foto(tamanos, rotulo="imagenes_base64"):
    tramos = [base64.b64encode(b"\xff\xd8\xff" + b"\x00" * (n - 3)).decode() for n in tamanos]
    return json.dumps({rotulo: tramos if rotulo == "imagenes_base64" else tramos[0], "media_type": "image/jpeg"}).encode()


@pytest.mark.parametrize("tamanos,rotulo", [([300_000], "imagenes_base64"), ([450_000] * boleto.MAX_IMAGENES, "imagenes_base64"), ([boleto.MAX_BYTES], "imagen_base64")])
def test_una_foto_de_boleto_de_tamano_normal_entra(cli, lector_de_fotos, tamanos, rotulo):
    r = cli.post("/boleto/leer", content=_foto(tamanos, rotulo), headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == 200 and lector_de_fotos["tamanos"] == tamanos              # llega completa


def test_una_foto_en_trozos_y_sin_tamano_declarado_entra(cli, lector_de_fotos):
    cuerpo = _foto([450_000] * 3)
    trozos = [cuerpo[i:i + 65536] for i in range(0, len(cuerpo), 65536)]
    status, _, leidas = por_partes(trozos, (_aut(), *TROZOS), ruta="/boleto/leer")
    assert status == 200 and leidas == len(trozos) and lector_de_fotos["tamanos"] == [450_000] * 3
    assert por_partes(trozos, (_aut(), *TROZOS), ruta="/boleto/leer", root_path="/prefijo")[0] == 200      # detrás de un prefijo, igual


@pytest.mark.parametrize("cabeceras", [SIN_TAMANO, TROZOS, TAMANO_FALSO])
def test_la_foto_tambien_tiene_tope(cli, lector_de_fotos, cabeceras):
    mb = b"A" * 1024 * 1024
    status, _, leidas = por_partes([b'{"imagen_base64":"'] + [mb] * 20 + [b'"}'], (_aut(), *cabeceras), ruta="/boleto/leer")
    assert status == 413 and leidas == 9 and lector_de_fotos["tamanos"] == []


def test_sin_permiso_no_se_lee_el_cuerpo(cli):
    for cab, esperado in (((), 401), ((_aut(acceso.LECTOR),), 403)):
        status, _, leidas = por_partes([KB16] * 40, cab, ruta="/boleto/leer")
        assert (status, leidas) == (esperado, 0)


def test_los_topes_salen_de_la_configuracion():
    assert cargar()["api"]["max_cuerpo_kb"] == {"general": 64, "boleto": 8192}


# ------------------------------------------------------------------ errores de validación
MARCA = "valor-que-mando-el-usuario"


@pytest.mark.parametrize("ruta,cuerpo", [
    ("/auth/login", json.dumps({"clave": MARCA * 20})),
    ("/auth/login", json.dumps({"clave": {MARCA: MARCA}})),
    ("/auth/login", json.dumps({MARCA: MARCA})),
    ("/auth/login", json.dumps(MARCA)),
    ("/auth/login", '{"clave": "' + MARCA),
    ("/cuotas/manual", json.dumps({"partido_id": MARCA, "seleccion": "1X2:1", "cuota": MARCA})),
    ("/cuotas/manual", json.dumps({"partido_id": 1, "seleccion": MARCA, "cuota": 2.0})),
    ("/cuotas/manual", json.dumps({"partido_id": 1, "seleccion": "1X2:1", "seleccion_b": MARCA, "cuota": 2.0})),
    ("/cuotas/manual/lote", json.dumps({"items": [{"partido_id": 1, "seleccion": MARCA, "cuota": 2.0}]})),
    ("/cuotas/manual/texto", json.dumps({"fecha": MARCA, "texto": "x"})),
    ("/boleto/analizar", json.dumps({"legs": [{"partido_id": 1, "seleccion": MARCA}]})),
    ("/boleto/leer", json.dumps({"imagen_base64": "AAAA", "media_type": MARCA})),
    ("/picks/1/evento", json.dumps({"tipo": MARCA})),
    ("/picks/" + MARCA + "/evento", json.dumps({"tipo": "apostado_real"})),
])
def test_422_no_repite_la_entrada(cli, sin_base, ruta, cuerpo):
    r = cli.post(ruta, content=cuerpo.encode(), headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == 422 and MARCA not in r.text
    d = r.json()["detail"]
    assert d if isinstance(d, str) else all(set(e) == {"type", "loc", "msg"} for e in d)                   # sigue diciendo qué campo y por qué


@pytest.mark.parametrize("ruta,campo,resto", [
    ("/cuotas/manual", "cuota", {"partido_id": 1, "seleccion": "1X2:1"}), ("/picks/1/evento", "cuota_real", {"tipo": "apostado_real"}),
    ("/boleto/analizar", "monto", {"legs": [{"partido_id": 1, "seleccion": "1X2:1"}]}), ("/boleto/analizar", "cuota_total", {"legs": [{"partido_id": 1, "seleccion": "1X2:1"}]}),
])
@pytest.mark.parametrize("numero", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_un_decimal_no_finito_da_422(cli, sin_base, ruta, campo, resto, numero):
    cuerpo = json.dumps(resto)[:-1] + f', "{campo}": {numero}}}'
    r = TestClient(main.app, raise_server_exceptions=False).post(ruta, content=cuerpo, headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", campo]


# ------------------------------------------------------------------ errores internos
def _token_bd(rol):
    return acceso.crear_token(rol, acceso.secreto(ADMIN_BD, LECTOR_BD, {}))


@pytest.mark.parametrize("rol", [acceso.ADMIN, acceso.LECTOR])
def test_500_no_entrega_traza_al_lector(api_bd, monkeypatch, caplog, rol):  # noqa: F811
    def truena(*a, **k):
        raise RuntimeError("detalle-interno")
    monkeypatch.setattr(main.vistas, "clv", truena)
    with caplog.at_level(logging.ERROR):
        r = TestClient(main.app, raise_server_exceptions=False).get("/clv", headers=_h(_token_bd(rol)))
    assert r.status_code == 500
    j = r.json()
    assert set(j) == {"detail", "incidente"} and j["incidente"] and j["incidente"] in j["detail"]
    assert not any(x in r.text for x in ("detalle-interno", "RuntimeError", "Traceback", ".py"))
    reg = [x for x in caplog.records if j["incidente"] in x.getMessage()]
    assert len(reg) == 1 and reg[0].exc_info and "detalle-interno" in str(reg[0].exc_info[1])              # el detalle completo queda en el registro


def test_la_traza_de_una_etapa_solo_la_ve_el_administrador(api_bd):  # noqa: F811
    cli, c = api_bd
    eid = c.execute("INSERT INTO ejecuciones (tipo, estado) VALUES ('solo_cuotas', 'error') RETURNING id").fetchone()["id"]
    c.execute("""INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, error, resumen)
                 VALUES (%s, 0, 'cuotas', 'error', 'KeyError: detalle-interno', '{"traza": "Traceback (most recent call last)", "n": 3}'),
                        (%s, 1, 'lesiones', 'ok', NULL, '{"n": 4}'), (%s, 2, 'cierre', 'pendiente', NULL, NULL)""", (eid, eid, eid))
    c.commit()
    for ruta, saca in ((f"/ejecuciones/{eid}", lambda j: j), ("/estado", lambda j: j["ultima_ejecucion"])):
        lector = cli.get(ruta, headers=_h(_token_bd(acceso.LECTOR)))
        assert lector.status_code == 200 and "Traceback" not in lector.text and "traza" not in lector.text and "detalle-interno" not in lector.text
        et = saca(lector.json())["etapas"]
        assert et[0]["estado"] == "error" and et[0]["error"] and et[0]["resumen"] == {"n": 3}              # sí se entera de que falló
        assert et[1]["error"] is None and et[1]["resumen"] == {"n": 4} and et[2]["resumen"] is None
        admin = saca(cli.get(ruta, headers=_h(_token_bd(acceso.ADMIN))).json())["etapas"]
        assert "detalle-interno" in admin[0]["error"] and "Traceback" in admin[0]["resumen"]["traza"]


# ------------------------------------------------------------------ entradas en el borde
@pytest.fixture
def datos(api_bd):  # noqa: F811
    """Un partido por jugar y dos nombres de equipo pendientes: uno nuevo y uno igual a un equipo que ya existe."""
    _, c = api_bd
    liga = c.execute("SELECT id, pais FROM ligas WHERE codigo = 'EPL'").fetchone()
    eq = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, %s) RETURNING id", (n, liga["pais"])).fetchone()["id"] for n in ("Equipo Uno", "Equipo Dos")]
    pid = c.execute("""INSERT INTO partidos (liga_id, temporada, local_id, visitante_id, inicio, estado)
                       VALUES (%s, '2026-27', %s, %s, now() + interval '1 day', 'programado') RETURNING id""", (liga["id"], *eq)).fetchone()["id"]
    c.execute("""INSERT INTO partidos (liga_id, temporada, local_id, visitante_id, inicio, estado, goles_local, goles_visitante)
                 VALUES (%s, '2026-27', %s, %s, now() - interval '9 days', 'finalizado', 1, 0)""", (liga["id"], *eq))
    alias = [c.execute("INSERT INTO alias_pendientes (fuente, nombre_externo, liga_id) VALUES ('odds_api', %s, %s) RETURNING id",
                       (n, liga["id"])).fetchone()["id"] for n in ("Equipo Nuevo", "Equipo Uno")]
    c.commit()
    return {"partido": pid, "nuevo": alias[0], "repetido": alias[1], "equipo": eq[0]}


@pytest.fixture
def adm(api_bd):  # noqa: F811
    c = TestClient(main.app, raise_server_exceptions=False)
    c.headers.update(_h(_token_bd(acceso.ADMIN)))
    return c


@pytest.mark.parametrize("cuota", [1.0001, 1.0004])
def test_entradas_borde_dan_4xx(adm, datos, cuota, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", main._servicio.dsn)
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
    dg = TestClient(diag.app, raise_server_exceptions=False, headers={"Authorization": "Bearer " + "x" * 24})
    pid = datos["partido"]
    sel = {"partido_id": pid, "seleccion": "1X2:1", "cuota": cuota}
    casos = {
        "cuota": adm.post("/cuotas/manual", json=sel),
        "cuota de dos selecciones": adm.post("/cuotas/manual", json={**sel, "seleccion_b": "OU:2.5:over"}),
        "lote": adm.post("/cuotas/manual/lote", json={"items": [sel]}),
        "equipo inexistente": adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"equipo_id": 99_999_999}),
        "equipo que ya existe": adm.post(f"/alias/pendientes/{datos['repetido']}", json={"crear_nuevo": True}),
        "fecha extrema": adm.get("/parlays_usuario/9999-12-31"),
        "fecha extrema en el texto": adm.post("/cuotas/manual/texto", json={"fecha": "0001-01-01", "texto": "x"}),
        "diag: no es fecha": dg.get("/diag/panel?fecha=abc"),
        "diag: fecha extrema": dg.get("/diag/panel?fecha=9999-12-31"),
    }
    assert {k: r.status_code for k, r in casos.items()} == {"cuota": 422, "cuota de dos selecciones": 422, "lote": 422, "equipo inexistente": 404,
                                                            "equipo que ya existe": 409, "fecha extrema": 422, "fecha extrema en el texto": 422,
                                                            "diag: no es fecha": 422, "diag: fecha extrema": 422}


def test_la_cuota_minima_que_se_puede_guardar_entra(adm, datos):
    sel = {"partido_id": datos["partido"], "seleccion": "1X2:1"}
    assert adm.post("/cuotas/manual", json={**sel, "cuota": 1.001}).status_code == 201
    assert adm.post("/cuotas/manual", json={**sel, "cuota": 1.95}).status_code == 201


@pytest.mark.parametrize("inicio, estado", [("now() - interval '1 second'", "programado"), ("now() + interval '20 minutes'", "en_juego")],
                         ids=["sigue_programado", "empezo_antes"])
def test_una_cuota_de_un_partido_que_ya_empezo_no_se_guarda(adm, datos, api_bd, inicio, estado):  # noqa: F811
    """Ninguna de las tres capturas la guarda, y las tres dicen por qué. En la lista, las demás líneas siguen."""
    _, c = api_bd
    dia = c.execute(f"UPDATE partidos SET inicio = {inicio}, estado = %s WHERE id = %s RETURNING dia_mx(inicio) AS dia",
                    (estado, datos["partido"])).fetchone()["dia"]
    c.commit()
    sel = {"partido_id": datos["partido"], "seleccion": "1X2:1", "cuota": 1.95}
    lista = {"fecha": str(dia), "texto": "Equipo Uno - Equipo Dos 1.95 3.40 4.10"}
    for r, codigo in ((adm.post("/cuotas/manual", json=sel), 409), (adm.post("/cuotas/manual", json={**sel, "seleccion_b": "OU:2.5:over"}), 409),
                      (adm.post("/cuotas/manual/lote", json={"items": [sel]}), 404)):
        assert r.status_code == codigo and re.search("ya empez(ó|ados)", r.json()["detail"])
    for guardar in (False, True):
        r = adm.post("/cuotas/manual/texto", json={**lista, "guardar": guardar}).json()
        assert r["guardadas"] == 0 and [ln["ok"] for ln in r["lineas"]] == [False]
        assert re.search("ya empezó", r["lineas"][0]["error"]) or estado == "en_juego"      # ese ya no sale entre los del día: «no encontré»
    assert c.execute("""SELECT (SELECT count(*) FROM cuotas WHERE partido_id = %(p)s) + (SELECT count(*) FROM cuotas_sgp WHERE partido_id = %(p)s) AS n""",
                     {"p": datos["partido"]}).fetchone()["n"] == 0


def test_crear_dos_veces_el_mismo_equipo_da_409_y_no_cambia_nada(adm, datos, api_bd):  # noqa: F811
    _, c = api_bd
    assert adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"crear_nuevo": True}).status_code == 200
    r = adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"crear_nuevo": True})
    assert r.status_code == 409 and "Equipo Nuevo" in r.json()["detail"]
    assert c.execute("SELECT count(*) AS n FROM equipos WHERE nombre = 'Equipo Nuevo'").fetchone()["n"] == 1
    assert adm.post(f"/alias/pendientes/{datos['repetido']}", json={"crear_nuevo": True}).status_code == 409
    assert c.execute("SELECT resuelto FROM alias_pendientes WHERE id = %s", (datos["repetido"],)).fetchone()["resuelto"] is False
    assert adm.post(f"/alias/pendientes/{datos['repetido']}", json={"equipo_id": datos["equipo"]}).status_code == 200


def test_un_alias_para_un_equipo_que_no_existe_da_404_y_sigue_pendiente(adm, datos, api_bd):  # noqa: F811
    _, c = api_bd
    r = adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"equipo_id": 99_999_999})
    assert r.status_code == 404 and r.json()["detail"] == "Ese equipo no existe."
    assert c.execute("SELECT resuelto FROM alias_pendientes WHERE id = %s", (datos["nuevo"],)).fetchone()["resuelto"] is False
    assert adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"equipo_id": datos["equipo"]}).status_code == 200


def test_la_api_no_pasa_el_tope_de_sql_de_la_norma():
    """R7 (docs/arquitectura/02_capas_y_dependencias.md): 16 sentencias en `api/`, y el tope solo baja."""
    api = Path(main.__file__).parent
    assert sum(f.read_text().count(".execute(") for f in api.rglob("*.py")) <= 16


def test_las_fechas_se_aceptan_hasta_400_dias(adm):
    from datetime import timedelta
    hoy = main._dia("hoy", main._servicio)
    for dias, esperado in ((400, 200), (-400, 200), (401, 422), (-401, 422)):
        assert adm.get(f"/tickets/{hoy + timedelta(days=dias)}").status_code == esperado, dias


def test_insertar_cuotas_compara_la_cuota_ya_redondeada(datos, api_bd):  # noqa: F811
    from datetime import datetime, timezone

    from golmodel import repositorio as repo
    _, c = api_bd
    casa, ahora = repo.casa_id(c, "manual"), datetime.now(timezone.utc)
    assert repo.insertar_cuotas(c, datos["partido"], casa, [("1X2:1", 1.0004), ("1X2:X", 3.2), ("1X2:2", 1.0006)], "actual", "manual", ahora)
    filas = c.execute("SELECT seleccion, cuota FROM cuotas WHERE partido_id = %s ORDER BY seleccion", (datos["partido"],)).fetchall()
    assert {f["seleccion"]: float(f["cuota"]) for f in filas} == {"1X2:X": 3.2, "1X2:2": 1.001}            # se descarta solo la fila que no vale
    assert repo.insertar_cuotas(c, datos["partido"], casa, [("1X2:1", 1.0004)], "actual", "manual", ahora) is None


# ------------------------------------------------------------------ números de la lectura del boleto
@pytest.mark.parametrize("numero", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999", "9" * 400, "9" * 5000])
def test_lector_de_boleto_ignora_nan_e_infinito(numero):
    texto = ('{"partidos":[{"local":"A","visita":"B","selecciones":[{"mercado_texto":"TOTAL DE GOLES","seleccion_texto":"Más","linea":%s,"cuota":%s,"cuota_americana":%s},'
             '{"mercado_texto":"GANA","seleccion_texto":"A","linea":2.5,"cuota":1.8,"cuota_americana":-600}]}],'
             '"monto":%s,"cobro":%s,"cuota_total":%s,"cuota_total_americana":%s,"confianza_lectura":%s}') % ((numero,) * 8)
    r = boleto.leer_captura(b"x", "image/png", enviar=lambda ruta, p: {"content": [{"type": "text", "text": texto}]})
    json.dumps(r, allow_nan=False)
    mala, buena = r["partidos"][0]["selecciones"]
    assert mala["linea"] is mala["cuota"] is mala["cuota_americana"] is None
    assert [r[k] for k in ("monto", "cobro", "cuota_total", "cuota_total_americana", "confianza_lectura")] == [None] * 5
    assert (buena["linea"], buena["cuota"], buena["cuota_americana"]) == (2.5, 1.8, -600)


@pytest.mark.parametrize("decimal,americana,esperado", [(1.8, None, 1.8), (None, -600, 1 + 100 / 600), (1000, None, None), (5e6, None, None), (None, 1e9, None), (1.0, None, None)])
def test_la_cuota_leida_queda_en_rango(decimal, americana, esperado):
    assert boleto._cuota_leida(decimal, americana) == (None if esperado is None else pytest.approx(esperado))


def test_leer_un_boleto_con_numeros_no_finitos_responde_200(cli, lector_de_fotos):
    lector_de_fotos["texto"] = LECTURA.replace('"monto":100', '"monto":1e999').replace('"linea":null', '"linea":NaN')
    r = TestClient(main.app, raise_server_exceptions=False).post("/boleto/leer", content=_foto([1000]), headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == 200 and r.json()["lectura"]["monto"] is None


@pytest.mark.parametrize("campo,valor,queda", [
    ("local", "Cruz \ud83d", "Cruz "), ("local", "Cruz\x00 Azul", "Cruz Azul"), ("local", "Ñandú \U0001f600", "Ñandú \U0001f600"), ("local", ["Cruz \ud83d"], None),
    ("moneda", "\ud83d", ""), ("moneda", {"\ud83d": 1}, None), ("monto", [[[[1]]]], None), ("fecha", "12/11\ud83d", "12/11"),
])
def test_los_textos_leidos_del_boleto_siempre_se_pueden_devolver(cli, lector_de_fotos, campo, valor, queda):
    d = json.loads(LECTURA)
    (d if campo in ("moneda", "monto") else d["partidos"][0])[campo] = valor
    lector_de_fotos["texto"] = json.dumps(d)
    r = TestClient(main.app, raise_server_exceptions=False).post("/boleto/leer", content=_foto([1000]), headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == 200
    leido = r.json()["lectura"]
    assert (leido if campo in ("moneda", "monto") else leido["partidos"][0])[campo] == queda
    assert leido["partidos"][0]["visita"] == "B" and leido["partidos"][0]["selecciones"][0]["cuota"] == 1.8                 # lo demás llega igual


@pytest.mark.parametrize("texto,esperado", [
    (LECTURA.replace('"selecciones":[', '"selecciones":5,"x":['), 200), (LECTURA.replace('"selecciones":[', '"selecciones":[7,"\\ud83d",'), 200),
    ('{"partidos":' + "[" * 100_000 + "]" * 100_000 + "}", 422), (LECTURA.replace('"monto":100', '"monto":' + "[" * 900 + "]" * 900), 200),
], ids=["selecciones que no son lista", "selecciones que no son objetos", "demasiados niveles", "muchos niveles en un campo"])
def test_una_lectura_con_otra_forma_no_es_un_error_interno(cli, lector_de_fotos, texto, esperado):
    lector_de_fotos["texto"] = texto
    r = TestClient(main.app, raise_server_exceptions=False).post("/boleto/leer", content=_foto([1000]), headers={"Content-Type": "application/json", **_h(_token(acceso.ADMIN))})
    assert r.status_code == esperado


@pytest.mark.parametrize("cuerpo", [{"imagen_base64": "iVBOñ"}, {"imagenes_base64": ["iVBO", "iVBOñ"]}, {"imagen_base64": "iVB"}, {"imagenes_base64": ["漢字"]}])
def test_una_imagen_mal_codificada_da_422(cli, lector_de_fotos, cuerpo):
    r = TestClient(main.app, raise_server_exceptions=False).post("/boleto/leer", json=cuerpo, headers=_h(_token(acceso.ADMIN)))
    assert r.status_code == 422 and "codificada" in r.json()["detail"] and lector_de_fotos["tamanos"] == []


# ------------------------------------------------------------------ lo que PostgreSQL no puede guardar: ninguna ruta lo deja pasar
CUERPOS = {                                                                            # un cuerpo aceptable por ruta; se prueba cada texto y cada entero que lleva
    "/auth/login": {"clave": "x"},
    "/admin/usuarios": {"nombre": "Luis", "nota": "primo"},
    "/admin/usuarios/{uid}/bloquear": {"bloqueado": True},
    "/sgp/probabilidad": {"partido_id": 1, "selecciones": ["1X2:1"]},
    "/cuotas/manual": {"partido_id": 1, "seleccion": "1X2:1", "seleccion_b": "OU:2.5:over", "cuota": 2.5},
    "/cuotas/manual/lote": {"items": [{"partido_id": 1, "seleccion": "1X2:1", "cuota": 2.5}]},
    "/cuotas/manual/texto": {"fecha": "hoy", "texto": "A vs B 1.8 3.4 4.2"},
    "/boleto/leer": {"imagen_base64": "iVBO", "imagenes_base64": ["iVBO"], "media_type": "image/png"},
    "/boleto/analizar": {"legs": [{"partido_id": 1, "seleccion": "1X2:1", "texto": "GANA"}]},
    "/catalogo/alias": {"equipo_id": 1, "alias": "BHA"},
    "/picks/{pick_id}/evento": {"tipo": "apostado_real"},
    "/alias/pendientes/{aid}": {"equipo_id": 1},
    "/conflictos/{cid}": {"correcto": "nuevo"},
}
FUERA = (2**31, -2**31 - 1, 3_000_000_000, 2**63, 10**30)
RUTAS = [r for a in (main.app, diag.app) for r in a.routes if isinstance(r, APIRoute)]


def _hojas(x, camino=()):
    if isinstance(x, (dict, list)):
        for k, v in x.items() if isinstance(x, dict) else enumerate(x):
            yield from _hojas(v, (*camino, k))
    elif isinstance(x, str) or type(x) is int:
        yield camino, (["a\x00b", "Cruz \ud83d"] if isinstance(x, str) else FUERA)


def _parametros():
    for r in RUTAS:
        for nombre, t in get_type_hints(r.endpoint).items():
            if nombre != "return" and {str, int} & {t, *get_args(t)}:
                yield r, nombre, int in (t, *get_args(t))


@pytest.fixture
def ambas(cli, sin_base, monkeypatch):
    """La API (con permiso de administrador) y diag, sin PostgreSQL: lo que no sea válido se rechaza antes de consultarla."""
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
    diag.app.dependency_overrides[diag.conexion] = lambda: None
    yield lambda r: (TestClient(main.app, raise_server_exceptions=False, headers=_h(_token(acceso.ADMIN))) if r in main.app.routes
                     else TestClient(diag.app, raise_server_exceptions=False, headers=_h("x" * 24)))
    diag.app.dependency_overrides.pop(diag.conexion)


DE_FASTAPI = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}               # la documentación automática: sin parámetros ni cuerpo
DE_LA_PWA = {"/app"}                                                                     # archivos estáticos


def _sin_la_clase_comun(app) -> set[str]:
    """Direcciones de `app` que no usan `limites.Ruta`, también las de un router unido con `include_router`."""
    return {c.path for c in iter_route_contexts(app.routes) if not isinstance(c.original_route, limites.Ruta)}


def test_todas_las_rutas_de_la_api_y_de_diag_usan_la_clase_comun():
    """Si falla: la ruta nueva va en `@app.…` o en un `APIRouter(route_class=limites.Ruta)`."""
    assert _sin_la_clase_comun(main.app) == DE_FASTAPI | DE_LA_PWA
    assert _sin_la_clase_comun(diag.app) == set()


@pytest.mark.parametrize("clase,faltan,estado", [(limites.Ruta, set(), 422), (APIRoute, {"/tema/hoja/{n}", "/tema/{n}"}, 200)])
def test_las_rutas_de_un_router_unido_tambien_se_comprueban(clase, faltan, estado):
    def nueva(n: int, q: str = "") -> int:
        return n
    app, tema, hoja = FastAPI(openapi_url=None), APIRouter(route_class=clase), APIRouter(route_class=clase)
    app.router.route_class = limites.Ruta
    hoja.get("/{n}")(nueva)
    tema.get("/{n}")(nueva)
    tema.include_router(hoja, prefix="/hoja")
    app.include_router(tema, prefix="/tema")
    assert _sin_la_clase_comun(app) == faltan
    cli = TestClient(app)
    for ruta in ("/tema/", "/tema/hoja/"):
        assert cli.get(f"{ruta}5?q=x").json() == 5
        assert cli.get(f"{ruta}{2**31}").status_code == cli.get(f"{ruta}5?q=%00").status_code == estado


def test_cada_ruta_con_cuerpo_esta_en_la_tabla():
    assert {r.path for r in RUTAS if r.body_field} == set(CUERPOS)


@pytest.mark.parametrize("ruta", CUERPOS)
def test_un_texto_o_entero_que_la_base_no_admite_da_422_en_el_cuerpo(ambas, ruta):
    r = next(x for x in RUTAS if x.path == ruta and x.body_field)
    c, url = ambas(r), ruta.replace("{uid}", "1").replace("{pick_id}", "1").replace("{aid}", "1").replace("{cid}", "1")
    for camino, malos in _hojas(CUERPOS[ruta]):
        for malo in malos:
            cuerpo = copy.deepcopy(CUERPOS[ruta])
            x = cuerpo
            for k in camino[:-1]:
                x = x[k]
            x[camino[-1]] = malo
            resp = c.post(url, content=json.dumps(cuerpo), headers={"Content-Type": "application/json"})
            assert resp.status_code == 422, (camino, malo)
            (e,) = resp.json()["detail"]
            assert e["loc"] == ["body", *camino] and set(e) == {"type", "loc", "msg"} and str(malo) not in resp.text


@pytest.mark.parametrize("clave", [r"\ud83d", r"\udc00", r"Cruz \ud83d", r"\u0000", r"Cruz\u0000"])
def test_una_clave_que_no_es_texto_valido_da_422_sin_repetirla(cli, clave):
    r = cli.post("/auth/login", content='{"clave": "%s"}' % clave, headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and "Cruz" not in r.text and "\\u" not in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "clave"]
    assert cli.post("/auth/login", json={"clave": "Ñandú \U0001f600"}).status_code == 401              # un texto válido lo sigue juzgando el acceso
    assert cli.post("/auth/login", json={"clave": ADMIN}).status_code == 200


@pytest.mark.parametrize("r,nombre,entero", [pytest.param(r, n, e, id=f"{r.path}-{n}") for r, n, e in _parametros()])
def test_un_texto_o_entero_que_la_base_no_admite_da_422_en_la_direccion(ambas, r, nombre, entero):
    en_ruta = "{" + nombre + "}" in r.path
    for malo in (map(str, FUERA) if entero else ("abc%00", "%00abc")):
        url = r.path.replace("{" + nombre + "}", malo) if en_ruta else f"{r.path.replace('{fecha}', 'hoy')}?{nombre}={malo}"
        metodo = next(iter(r.methods))
        resp = ambas(r).request(metodo, url, json=CUERPOS.get(r.path) if metodo == "POST" else None)
        assert resp.status_code == 422, url
        assert malo not in resp.text


def test_los_enteros_del_limite_y_los_textos_raros_validos_pasan(adm, datos, api_bd):  # noqa: F811
    _, c = api_bd
    assert adm.get(f"/ejecuciones/{2**31 - 1}").status_code == 404 and adm.get(f"/admin/accesos?usuario_id={2**31 - 1}").status_code == 200
    assert adm.get("/catalogo/equipos", params={"q": "3000000000"}).status_code == 200                                    # es texto, no un id
    for nombre in ("Ñandú \U0001f600", "O'Higgins; --", "漢字"):
        assert adm.post("/admin/usuarios", json={"nombre": nombre, "nota": "línea\notra\tlínea"}).status_code == 200
        assert c.execute("SELECT nota FROM usuarios_app WHERE nombre = %s", (nombre,)).fetchone()["nota"] == "línea\notra\tlínea"
    assert adm.post("/catalogo/alias", json={"equipo_id": datos["equipo"], "alias": "Ñ😀"}).status_code == 200


def test_la_cuota_manual_exige_una_seleccion_del_catalogo(adm, datos, api_bd):  # noqa: F811
    _, c = api_bd
    base = {"partido_id": datos["partido"], "cuota": 1.95}
    for sel in ("", " ", "1x2:1", "NADA"):
        r = adm.post("/cuotas/manual", json={**base, "seleccion": sel})
        assert r.status_code == 422 and r.json()["detail"] == "selección fuera de catálogo", sel
        assert adm.post("/cuotas/manual", json={**base, "seleccion": sel, "seleccion_b": "1X2:1"}).status_code == 422
    assert c.execute("SELECT (SELECT count(*) FROM cuotas) + (SELECT count(*) FROM cuotas_sgp) AS n").fetchone()["n"] == 0
    assert adm.post("/cuotas/manual", json={**base, "seleccion": "1X2:1", "seleccion_b": ""}).status_code == 201           # sin segunda selección: es una simple
