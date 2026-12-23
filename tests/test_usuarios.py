"""Códigos personales con caducidad, cambio de código y bitácora de acciones de administrador (docs/arquitectura/07_decision.md, invariante 14)."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from golmodel import acceso, db, migraciones, usuarios
from golmodel.api import main, seguridad
from golmodel.config import cargar, config
from tests.test_api_limites import CUERPOS, adm, datos  # noqa: F401
from tests.test_usuarios_acceso import ADMIN, LECTOR, _h, api_bd  # noqa: F401

RAIZ = Path(__file__).resolve().parents[1]
MIGRACION = "025_acciones_admin.sql"
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17) AppleWebKit Safari/604.1"
DE_AFUERA = {"User-Agent": IPHONE, "X-Forwarded-For": "203.0.113.9, 10.0.0.1"}


def _llave() -> bytes:
    return acceso.secreto(ADMIN, LECTOR, {})


def _entrar(cli, clave: str):
    return cli.post("/auth/login", json={"clave": clave})


@pytest.fixture
def luis(api_bd):  # noqa: F811
    """Una persona con código propio y la sesión abierta."""
    cli, c = api_bd
    jefe = _h(_entrar(cli, ADMIN).json()["token"])
    r = cli.post("/admin/usuarios", json={"nombre": "Luis"}, headers=jefe).json()
    return {"id": r["id"], "codigo": r["codigo"], "token": _entrar(cli, r["codigo"]).json()["token"], "jefe": jefe}


def _codigo_nuevo(cli, luis) -> str:
    r = cli.post(f"/admin/usuarios/{luis['id']}/codigo", headers=luis["jefe"])
    assert r.status_code == 200, r.text
    return r.json()["codigo"]


def _acciones(c) -> list[dict]:
    c.rollback()
    return c.execute("SELECT * FROM acciones_admin ORDER BY id").fetchall()


def _vencer(c, uid: int) -> None:
    c.execute("UPDATE usuarios_app SET codigo_caduca_en = now() - interval '1 second' WHERE id = %s", (uid,))
    c.commit()
    main.control().invalidar()                                    # como si hubieran pasado los segundos que dura la caché


# ------------------------------------------------------------------ caducidad
def test_codigo_caduca(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    dias = config()["usuarios"]["codigo_dias"]
    f = c.execute("SELECT codigo_caduca_en - creado_en AS vale FROM usuarios_app WHERE id = %s", (luis["id"],)).fetchone()
    assert f["vale"] == timedelta(days=dias)
    assert _entrar(cli, luis["codigo"]).status_code == 200        # mientras no vence se puede volver a entrar
    _vencer(c, luis["id"])
    r = _entrar(cli, luis["codigo"])
    assert r.status_code == 401
    assert "caducó" in r.json()["detail"] and "Pide uno nuevo" in r.json()["detail"]
    assert _entrar(cli, usuarios.generar_codigo()).json()["detail"] == "Contraseña o código incorrecto."


def test_el_codigo_vencido_cierra_la_sesion_que_quedo_abierta(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    assert cli.get("/estado", headers=_h(luis["token"])).status_code == 200
    _vencer(c, luis["id"])
    r = cli.get("/estado", headers=_h(luis["token"]))
    assert r.status_code == 403 and "caducó" in r.json()["detail"] and r.json()["sesion"] == "cerrada"


def test_las_contrasenas_compartidas_no_caducan(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    _vencer(c, luis["id"])
    assert [_entrar(cli, k).status_code for k in (ADMIN, LECTOR)] == [200, 200]
    assert cli.get("/admin/usuarios", headers=luis["jefe"]).status_code == 200


def test_el_administrador_ve_cuando_vence_cada_codigo(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    def fila():
        return next(u for u in cli.get("/admin/usuarios", headers=luis["jefe"]).json()["usuarios"] if u["id"] == luis["id"])
    dias = config()["usuarios"]["codigo_dias"]
    assert fila()["codigo_dias"] == dias and fila()["codigo_caduca_en"] and "codigo_hash" not in fila()
    c.execute("UPDATE usuarios_app SET codigo_caduca_en = now() + interval '36 hours' WHERE id = %s", (luis["id"],))
    c.commit()
    assert fila()["codigo_dias"] == 2
    _vencer(c, luis["id"])
    assert fila()["codigo_dias"] == 0


def test_un_intento_con_el_codigo_vencido_queda_con_el_nombre_de_la_persona(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    _vencer(c, luis["id"])
    assert {_entrar(cli, luis["codigo"]).status_code for _ in range(8)} == {401}        # el código es suyo: no ocupa el freno de los demás
    assert _entrar(cli, ADMIN).status_code == 200
    filas = cli.get("/admin/accesos?limite=50", headers=luis["jefe"]).json()["accesos"]
    assert ("Luis", "login_fallido", luis["id"]) in {(f["quien"], f["evento"], f["usuario_id"]) for f in filas}


@pytest.mark.parametrize("dias", [0, 366, -1, 1.5, "90", True, None])
def test_la_config_no_acepta_una_caducidad_sin_sentido(dias, tmp_path):
    texto = (RAIZ / "config/config.yaml").read_text(encoding="utf-8")
    ruta = tmp_path / "config.yaml"
    ruta.write_text(re.sub(r"(?m)^  codigo_dias: \S+", f"  codigo_dias: {json.dumps(dias)}", texto), encoding="utf-8")
    with pytest.raises(ValueError, match="usuarios.codigo_dias"):
        cargar(ruta)


# ------------------------------------------------------------------ código nuevo y sesiones
def test_rotar_codigo_invalida_token_viejo(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    assert cli.get("/estado", headers=_h(luis["token"])).status_code == 200              # ya está en la caché: el cambio debe verse igual
    nuevo = _codigo_nuevo(cli, luis)
    r = cli.get("/estado", headers=_h(luis["token"]))
    assert r.status_code == 403 and "código nuevo" in r.json()["detail"] and r.json()["sesion"] == "cerrada"
    assert _entrar(cli, luis["codigo"]).status_code == 401
    e = _entrar(cli, nuevo)
    assert e.status_code == 200 and cli.get("/estado", headers=_h(e.json()["token"])).status_code == 200
    f = c.execute("SELECT codigo_caduca_en > now() + interval '1 day' AS vigente FROM usuarios_app WHERE id = %s", (luis["id"],)).fetchone()
    assert f["vigente"]
    assert cli.post("/admin/usuarios/9999/codigo", headers=luis["jefe"]).status_code == 404


def test_control_compara_la_emision_del_token_con_tokens_desde(api_bd, luis):  # noqa: F811
    _, c = api_bd
    desde = datetime(2026, 11, 8, 13, 0, 7, tzinfo=timezone.utc)
    c.execute("UPDATE usuarios_app SET tokens_desde = %s WHERE id = %s", (desde, luis["id"]))
    c.commit()
    ctl = usuarios.Control(main._dsn())
    def emitido(t: float) -> int:
        return acceso.emitido_en(acceso.crear_token(acceso.LECTOR, _llave(), ahora=t, uid=luis["id"]))
    antes, justo = emitido(desde.timestamp() - 0.001), emitido(desde.timestamp())
    assert ctl.activa(luis["id"], antes) == (False, "Luis") and ctl.activa(luis["id"], justo) == (True, "Luis")
    assert ctl.motivo(luis["id"], antes) == ("codigo_nuevo", "Luis")


def test_un_token_del_mismo_segundo_que_el_cambio_no_sobrevive(api_bd, luis):  # noqa: F811
    """El token guarda su hora sin fracciones. El anterior al cambio se rechaza aunque sea del mismo segundo; el que da el código nuevo entra
    de inmediato, aunque también lo sea."""
    cli, _ = api_bd
    codigo = luis["codigo"]
    for _ in range(12):
        viejo = _entrar(cli, codigo).json()["token"]
        codigo = _codigo_nuevo(cli, luis)
        assert cli.get("/estado", headers=_h(viejo)).status_code == 403
        suyo = _entrar(cli, codigo).json()["token"]
        assert cli.get("/estado", headers=_h(suyo)).status_code == 200


def test_entrar_mientras_cambia_el_codigo_no_deja_una_sesion_viva(api_bd, luis):  # noqa: F811
    """Quien entró primero hace esperar al cambio, y su sesión se cierra con él; si el cambio va primero, el código anterior ya no entra."""
    _, c = api_bd
    dsn, resultado = main._dsn(), {}

    def rotar():
        with db.conectar(dsn) as otra:
            resultado["nuevo"] = usuarios.rotar(otra, luis["id"])
    with db.conectar(dsn) as login:
        persona = usuarios.entrar(login, luis["codigo"])
        hilo = threading.Thread(target=rotar)
        hilo.start()
        hilo.join(0.4)
        assert hilo.is_alive()
    hilo.join(10)
    token = acceso.crear_token(acceso.LECTOR, _llave(), ahora=persona["emitido"], uid=luis["id"])
    assert usuarios.Control(dsn).activa(luis["id"], acceso.emitido_en(token)) == (False, "Luis")

    with db.conectar(dsn) as cambio, db.conectar(dsn) as login:
        usuarios.rotar(cambio, luis["id"])
        hilo = threading.Thread(target=lambda: resultado.update(tarde=usuarios.entrar(login, resultado["nuevo"]["codigo"])))
        hilo.start()
        hilo.join(0.4)
        assert hilo.is_alive()
        cambio.commit()
        hilo.join(10)
        assert resultado["tarde"] is None


def test_una_lectura_en_curso_no_revive_el_estado_anterior(api_bd, luis, monkeypatch):  # noqa: F811
    """`invalidar` también vale para la petición que ya había leído la base cuando se cambió el código."""
    _, c = api_bd
    ctl = usuarios.Control(main._dsn())
    emitido, conectar = acceso.emitido_en(luis["token"]), ctl._conectar

    class ConPausa:
        def __init__(self):
            self.conn = conectar()

        def execute(self, *a):
            return self.conn.execute(*a)

        def close(self):                                          # ya leyó y todavía no guarda: justo aquí se cambia el código
            self.conn.close()
            usuarios.rotar(c, luis["id"])
            c.commit()
            ctl.invalidar(luis["id"])
    monkeypatch.setattr(ctl, "_conectar", ConPausa)
    ctl.activa(luis["id"], emitido)
    monkeypatch.setattr(ctl, "_conectar", conectar)
    assert ctl.activa(luis["id"], emitido) == (False, "Luis")


@pytest.mark.parametrize("como", ["codigo_nuevo", "bloqueo", "vencido"])
def test_la_sesion_se_corta_en_todas_las_rutas(api_bd, luis, como):  # noqa: F811
    cli, c = api_bd
    assert cli.get("/estado", headers=_h(luis["token"])).status_code == 200
    if como == "codigo_nuevo":
        _codigo_nuevo(cli, luis)
    elif como == "bloqueo":
        cli.post(f"/admin/usuarios/{luis['id']}/bloquear", json={"bloqueado": True}, headers=luis["jefe"])
    else:
        _vencer(c, luis["id"])
    rutas = [(m, r.path) for r in main.app.routes if isinstance(r, APIRoute) and not seguridad.es_publica(r.path) for m in r.methods]
    assert len(rutas) > 40
    abiertas = [(m, ruta) for m, ruta in rutas
                if cli.request(m, re.sub(r"{\w*fecha\w*}", "hoy", re.sub(r"{\w*id}", "1", ruta)), headers=_h(luis["token"])).status_code != 403]
    assert abiertas == []


def test_bloquear_y_reactivar_no_cambia_el_codigo_ni_su_vencimiento(api_bd, luis):  # noqa: F811
    cli, c = api_bd
    lee = "SELECT codigo_hash, codigo_caduca_en, tokens_desde FROM usuarios_app"
    antes = c.execute(lee).fetchall()
    for v in (True, False):
        assert cli.post(f"/admin/usuarios/{luis['id']}/bloquear", json={"bloqueado": v}, headers=luis["jefe"]).json() == {
            "id": luis["id"], "nombre": "Luis", "bloqueado": v}
    c.rollback()
    assert c.execute(lee).fetchall() == antes


def test_un_codigo_nuevo_no_reactiva_a_quien_esta_bloqueado(api_bd, luis):  # noqa: F811
    cli, _ = api_bd
    cli.post(f"/admin/usuarios/{luis['id']}/bloquear", json={"bloqueado": True}, headers=luis["jefe"])
    r = cli.post(f"/admin/usuarios/{luis['id']}/codigo", headers=luis["jefe"]).json()
    assert r["bloqueado"] is True and set(r) == {"id", "nombre", "bloqueado", "codigo", "codigo_caduca_en"}
    assert _entrar(cli, r["codigo"]).status_code == 403


# ------------------------------------------------------------------ bitácora
@pytest.fixture
def mundo_admin(api_bd, datos, luis):  # noqa: F811
    """Un partido, dos alias por resolver, un conflicto de resultado y otro de xG, y un pick: algo que cambiar en cada ruta."""
    _, c = api_bd
    fin = c.execute("SELECT id FROM partidos WHERE estado = 'finalizado'").fetchone()["id"]
    c.execute("UPDATE partidos SET resultado_fuente = 'football_data_csv', xg_local = 1.25, xg_visitante = 0.5, fuente_xg = 'understat' WHERE id = %s", (fin,))
    conf = {k: c.execute("""INSERT INTO conflictos_datos (partido_id, campo, valor_actual, valor_nuevo, fuente_nueva)
                            VALUES (%s, %s, %s, %s, 'api_football') RETURNING id""", (fin, k, a, b)).fetchone()["id"]
            for k, a, b in (("resultado", "1-0", "2-1"), ("xg", "1.25-0.5", "1.75-0.4"))}
    otro = c.execute("SELECT id FROM equipos WHERE nombre = 'Equipo Dos'").fetchone()["id"]
    c.execute("""INSERT INTO versiones_modelo (id, origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version)
                 VALUES (1, 'produccion', 'diario', now(), 1, '{}', '{}', 'x', 'x')""")
    c.execute("""INSERT INTO predicciones (id, partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante, rho, matriz,
                                           masa_truncada) VALUES (1, %s, 1, 'produccion', now(), now(), 1.4, 1.1, -0.05, array_fill(1.0/121, ARRAY[121]), 0)""",
              (datos["partido"],))
    c.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_mercado, metodo_devig, alpha,
                                                     alpha_calibrado, p_adj) VALUES (1, '1X2:1', 'produccion', 0.5, 0.5, 0.46, 'shin', 0.4, true, 0.476)""")
    c.execute("""INSERT INTO cuotas (id, partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                 VALUES (900, %s, 1, '1X2:1', 2.25, 'actual', 'odds_api', now(), gen_random_uuid())""", (datos["partido"],))
    c.execute("""INSERT INTO picks (id, prediccion_id, seleccion, partido_id, origen, cuota_id, casa_id, cuota_sugerida, p_modelo, p_mercado, p_adj, ev,
                                    umbral_edge, kelly_completo, stake_u, config_hash)
                 VALUES (1, 1, '1X2:1', %s, 'paper', 900, 1, 2.25, 0.5, 0.46, 0.476, 0.071, 0.04, 0.057, 1.43, 'x')""", (datos["partido"],))
    c.commit()
    return {**datos, **luis, "fin": fin, "otro": otro, "conflicto": conf["resultado"], "conflicto_xg": conf["xg"]}


def _casos(m) -> dict[str, tuple[str, dict]]:
    """Una petición válida por cada ruta que deja bitácora."""
    sel = {"partido_id": m["partido"], "seleccion": "1X2:1", "cuota": 2.1}
    return {
        "/admin/usuarios": ("/admin/usuarios", {"nombre": "Marta", "nota": "prima"}),
        "/admin/usuarios/{uid}/bloquear": (f"/admin/usuarios/{m['id']}/bloquear", {"bloqueado": True}),
        "/admin/usuarios/{uid}/codigo": (f"/admin/usuarios/{m['id']}/codigo", {}),
        "/catalogo/alias": ("/catalogo/alias", {"equipo_id": m["equipo"], "alias": "UNO"}),
        "/alias/pendientes/{aid}": (f"/alias/pendientes/{m['nuevo']}", {"equipo_id": m["equipo"]}),
        "/conflictos/{cid}": (f"/conflictos/{m['conflicto']}", {"correcto": "nuevo"}),
        "/cuotas/manual": ("/cuotas/manual", sel),
        "/cuotas/manual/lote": ("/cuotas/manual/lote", {"items": [sel, {**sel, "seleccion": "1X2:2"}]}),
        "/cuotas/manual/texto": ("/cuotas/manual/texto", {"fecha": m["dia"], "texto": "Equipo Uno vs Equipo Dos 1.8 3.4 4.2", "guardar": True}),
        "/picks/{pick_id}/evento": ("/picks/1/evento", {"tipo": "apostado_real", "cuota_real": 2.2}),
        "/actualizar/{tipo}": ("/actualizar/solo_cuotas", {}),
        "/dashboard/cierre": ("/dashboard/cierre", {}),
    }


# Las que no dejan fila, y por qué. Una ruta nueva que no sea de consulta va aquí o en `_casos`.
SIN_BITACORA = {
    "/auth/login": "entrar queda en accesos_app",
    "/nfl/actualizar": "corrida de un proceso; su registro es la fila de ejecuciones (R22)", "/tenis/actualizar": "igual", "/nba/actualizar": "igual",
    "/catalogo/competiciones/revisar": "solo consulta", "/sgp/probabilidad": "solo calcula", "/boleto/leer": "solo lee la captura",
    "/boleto/analizar": "solo calcula",
}


@pytest.fixture
def casos(api_bd, mundo_admin, monkeypatch):  # noqa: F811
    _, c = api_bd
    monkeypatch.setattr(main._servicio.pipeline, "ejecutar", lambda *a, **k: None)       # la corrida no forma parte de la acción
    dia = c.execute("SELECT (inicio AT TIME ZONE %s)::date::text AS d FROM partidos WHERE id = %s",
                    (main._servicio.cfg["zona_horaria"], mundo_admin["partido"])).fetchone()["d"]
    c.rollback()
    return _casos({**mundo_admin, "dia": dia})


def test_toda_ruta_que_cambia_algo_deja_bitacora_o_dice_por_que_no(api_bd, casos, adm):  # noqa: F811
    _, c = api_bd
    cambian = {r.path for r in main.app.routes if isinstance(r, APIRoute) and r.methods - {"GET", "HEAD"}}
    assert cambian == set(casos) | set(SIN_BITACORA) and not set(casos) & set(SIN_BITACORA)
    c.execute("INSERT INTO acciones_admin (actor, accion, objeto) VALUES ('prueba', 'marca', 'inicio')")
    c.commit()
    for ruta, (direccion, cuerpo) in casos.items():
        n = len(_acciones(c))
        r = adm.post(direccion, json=cuerpo, headers=DE_AFUERA)
        assert r.status_code < 300, (ruta, r.text)
        nuevas = _acciones(c)[n:]
        assert [(f["actor"], f["ip"], f["dispositivo"]) for f in nuevas] == [("admin", "203.0.113.9", "iPhone Safari")], ruta
        assert nuevas[0]["accion"] and nuevas[0]["objeto"] and nuevas[0]["despues"], ruta
        assert abs(datetime.now(timezone.utc) - nuevas[0]["hecho_en"]) < timedelta(minutes=1)


def test_accion_admin_deja_bitacora(api_bd, mundo_admin, adm):  # noqa: F811
    """Quién, qué y el valor anterior."""
    _, c = api_bd
    m, uid = mundo_admin, mundo_admin["id"]
    def hace(direccion: str, cuerpo: dict | None = None) -> dict:
        r = adm.post(direccion, json=cuerpo or {}, headers=DE_AFUERA)
        assert r.status_code < 300, r.text
        f = _acciones(c)[-1]
        assert (f["actor"], f["ip"], f["dispositivo"]) == ("admin", "203.0.113.9", "iPhone Safari")
        return f
    alta = _acciones(c)[0]                                         # la de Luis, al preparar la prueba
    assert (alta["accion"], alta["objeto"], alta["antes"], alta["despues"]["nombre"]) == ("usuario_alta", f"usuario:{uid}", None, "Luis")

    f = hace(f"/admin/usuarios/{uid}/bloquear", {"bloqueado": True})
    assert (f["accion"], f["objeto"], f["antes"], f["despues"]) == ("usuario_bloqueado", f"usuario:{uid}", {"nombre": "Luis", "bloqueado": False},
                                                                   {"nombre": "Luis", "bloqueado": True})
    f = hace(f"/admin/usuarios/{uid}/bloquear", {"bloqueado": False})
    assert (f["accion"], f["antes"]["bloqueado"], f["despues"]["bloqueado"]) == ("usuario_reactivado", True, False)
    vencia = c.execute("SELECT codigo_caduca_en FROM usuarios_app WHERE id = %s", (uid,)).fetchone()["codigo_caduca_en"]
    f = hace(f"/admin/usuarios/{uid}/codigo")
    assert f["accion"] == "usuario_codigo_nuevo" and datetime.fromisoformat(f["antes"]["codigo_caduca_en"]) == vencia
    assert datetime.fromisoformat(f["despues"]["codigo_caduca_en"]) > vencia

    f = hace("/catalogo/alias", {"equipo_id": m["equipo"], "alias": "UNO"})
    assert (f["accion"], f["objeto"], f["despues"]) == ("alias_manual", f"equipo:{m['equipo']}", {"equipo": "Equipo Uno", "alias": "UNO"})
    n = len(_acciones(c))
    assert adm.post("/catalogo/alias", json={"equipo_id": m["equipo"], "alias": "UNO"}).json()["nuevo"] is False
    assert len(_acciones(c)) == n                                  # ya estaba: no cambió nada

    primera = hace(f"/alias/pendientes/{m['nuevo']}", {"equipo_id": m["equipo"]})
    segunda = hace(f"/alias/pendientes/{m['nuevo']}", {"equipo_id": m["otro"]})
    assert primera["accion"] == segunda["accion"] == "alias_resuelto" and segunda["objeto"] == f"alias_pendiente:{m['nuevo']}"
    assert primera["antes"] == {"equipo_id": None, "resuelto": False}
    assert segunda["antes"] == {"equipo_id": m["equipo"], "resuelto": True}
    assert segunda["despues"] == {"equipo_id": m["otro"], "equipo_nuevo": False, "fuente": "odds_api", "nombre_externo": "Equipo Nuevo"}

    f = hace(f"/conflictos/{m['conflicto']}", {"correcto": "nuevo"})
    assert (f["accion"], f["objeto"]) == ("conflicto_resuelto", f"conflicto:{m['conflicto']}")
    assert f["antes"] == {"partido_id": m["fin"], "goles_local": 1, "goles_visitante": 0, "resultado_fuente": "football_data_csv",
                          "resultado_confirmado": False, "xg_local": 1.25, "xg_visitante": 0.5}
    assert f["despues"] == {**f["antes"], "correcto": "nuevo", "campo": "resultado", "goles_local": 2, "goles_visitante": 1,
                            "resultado_fuente": "api_football", "resultado_confirmado": True}
    f = hace(f"/conflictos/{m['conflicto_xg']}", {"correcto": "nuevo"})
    assert (f["antes"]["goles_local"], f["antes"]["xg_local"]) == (2, 1.25)
    assert (f["despues"]["campo"], f["despues"]["xg_local"], f["despues"]["xg_visitante"]) == ("xg", 1.75, 0.4)
    p = c.execute("SELECT goles_local, goles_visitante, xg_local::float8, xg_visitante::float8 FROM partidos WHERE id = %s", (m["fin"],)).fetchone()
    assert p == {"goles_local": 2, "goles_visitante": 1, "xg_local": 1.75, "xg_visitante": 0.4}


@pytest.mark.parametrize("campo,correcto,cambia", [("resultado", "actual", {"resultado_confirmado": True}), ("xg", "actual", {})])
def test_dar_por_bueno_lo_guardado_tambien_queda(api_bd, mundo_admin, adm, campo, correcto, cambia):  # noqa: F811
    _, c = api_bd
    cid = mundo_admin["conflicto" if campo == "resultado" else "conflicto_xg"]
    assert adm.post(f"/conflictos/{cid}", json={"correcto": correcto}).status_code == 200
    f = _acciones(c)[-1]
    assert f["despues"] == {**f["antes"], **cambia, "correcto": correcto, "campo": campo}
    n = len(_acciones(c))
    assert adm.post(f"/conflictos/{cid}", json={"correcto": correcto}).status_code == 404 and len(_acciones(c)) == n


def test_la_bitacora_no_guarda_codigos_contrasenas_ni_tokens(api_bd, casos, adm, luis):  # noqa: F811
    _, c = api_bd
    codigos = [luis["codigo"]]
    for direccion, cuerpo in casos.values():
        r = adm.post(direccion, json=cuerpo, headers=DE_AFUERA)
        if "codigo" in r.json():
            codigos.append(r.json()["codigo"])
    assert len(codigos) == 3
    todo = " ".join(json.dumps(f, default=str, ensure_ascii=False) for f in _acciones(c))
    huellas = [f["codigo_hash"] for f in c.execute("SELECT codigo_hash FROM usuarios_app")]
    secretos = [ADMIN, LECTOR, luis["token"], adm.headers["Authorization"].split()[1], *huellas, *codigos, *map(usuarios.normalizar, codigos)]
    assert [s for s in secretos if s in todo or s.split(".")[-1] in todo] == []
    assert "prima" not in todo                                     # la nota es texto libre: tampoco va


def _foto(c) -> dict:
    c.rollback()
    return {t: c.execute(f"SELECT array_agg(t::text ORDER BY t::text) AS f FROM {t} t").fetchone()["f"] for t in (
        "usuarios_app", "equipos", "equipo_alias", "alias_pendientes", "conflictos_datos", "partidos", "cuotas", "pick_eventos", "ejecuciones",
        "dashboard_registro")}


def test_si_la_bitacora_falla_la_accion_no_queda_hecha(api_bd, casos, adm):  # noqa: F811
    _, c = api_bd
    c.execute("ALTER TABLE acciones_admin RENAME TO acciones_admin_ausente")
    c.commit()
    antes = _foto(c)
    codigos = {ruta: adm.post(direccion, json=cuerpo).status_code for ruta, (direccion, cuerpo) in casos.items()}
    assert set(codigos.values()) == {500}, codigos
    assert _foto(c) == antes


def test_si_la_accion_no_se_hace_no_queda_fila(api_bd, mundo_admin, adm):  # noqa: F811
    _, c = api_bd
    m, n = mundo_admin, len(_acciones(c))
    rechazadas = [adm.post(d, json=b).status_code for d, b in (
        ("/admin/usuarios", {"nombre": "luis"}), ("/admin/usuarios/9999/bloquear", {"bloqueado": True}), ("/admin/usuarios/9999/codigo", {}),
        ("/catalogo/alias", {"equipo_id": 99_999_999, "alias": "BHA"}), (f"/alias/pendientes/{m['nuevo']}", {"equipo_id": 99_999_999}),
        (f"/alias/pendientes/{m['repetido']}", {"crear_nuevo": True}), ("/conflictos/99999", {"correcto": "nuevo"}),
        ("/picks/99999/evento", {"tipo": "apostado_real"}), ("/cuotas/manual", {"partido_id": 99_999, "seleccion": "1X2:1", "cuota": 2}),
        ("/cuotas/manual/texto", {"fecha": "hoy", "texto": "A vs B 1.8 3.4 4.2", "guardar": False}))]
    assert min(rechazadas[:-1]) >= 400 and rechazadas[-1] == 200
    assert len(_acciones(c)) == n
    usuarios.anotar_accion(c, "prueba", "x:1", {"a": 1}, {"a": 2}, actor="admin")
    c.rollback()                                                   # quien llama deshace: la fila se va con lo demás
    assert len(_acciones(c)) == n


def test_la_direccion_es_la_misma_que_usa_el_freno(api_bd, luis, monkeypatch):  # noqa: F811
    cli, c = api_bd
    monkeypatch.setattr(seguridad, "proxies_confiables", lambda env: 1)
    cli.post(f"/admin/usuarios/{luis['id']}/codigo", headers={**luis["jefe"], "X-Forwarded-For": "192.0.2.1, 198.51.100.7"})
    assert _acciones(c)[-1]["ip"] == "198.51.100.7"


def test_el_administrador_lee_la_bitacora_y_el_lector_no(api_bd, luis):  # noqa: F811
    cli, _ = api_bd
    _codigo_nuevo(cli, luis)
    a = cli.get("/admin/acciones?limite=1", headers=luis["jefe"]).json()["acciones"]
    assert [x["accion"] for x in a] == ["usuario_codigo_nuevo"]
    assert set(a[0]) == {"id", "hecho_en", "actor", "ip", "dispositivo", "accion", "objeto", "antes", "despues"}
    assert len(cli.get("/admin/acciones", headers=luis["jefe"]).json()["acciones"]) == 2
    lector = _h(_entrar(cli, LECTOR).json()["token"])
    assert cli.get("/admin/acciones", headers=lector).status_code == 403
    assert cli.post(f"/admin/usuarios/{luis['id']}/codigo", headers=lector).status_code == 403
    assert cli.get("/admin/acciones").status_code == 401


# ------------------------------------------------------------------ recuperar el control
def test_expulsar_a_quien_tomo_el_admin(api_bd, luis, monkeypatch):  # noqa: F811
    """Los pasos de docs/operacion.md, «Si alguien tomó el admin», en su orden."""
    cli, c = api_bd
    ajeno = luis["jefe"]
    intruso = cli.post("/admin/usuarios", json={"nombre": "Intruso"}, headers=ajeno).json()
    suyo = _h(_entrar(cli, intruso["codigo"]).json()["token"])
    de_luis = _codigo_nuevo(cli, luis)                             # la otra persona también cambió un código y lo conoce

    # 1. Las tres variables en Render, de una vez.
    nuevas = {"APP_PASSWORD": "otra-clave-admin-9", "APP_VIEWER_PASSWORD": "otra-clave-lector-9", "APP_SECRET": "un-secreto-nuevo-y-largo"}
    for k, v in nuevas.items():
        monkeypatch.setenv(k, v)
    assert [cli.get("/admin/usuarios", headers=h).status_code for h in (ajeno, suyo)] == [401, 401]
    assert cli.post(f"/admin/usuarios/{intruso['id']}/bloquear", json={"bloqueado": False}, headers=ajeno).status_code == 401
    assert [_entrar(cli, k).status_code for k in (ADMIN, LECTOR)] == [401, 401]
    # 2. Entrar con la contraseña nueva.
    jefe = _h(_entrar(cli, nuevas["APP_PASSWORD"]).json()["token"])
    # 3. Bloquear a quien no se reconoce.
    assert cli.post(f"/admin/usuarios/{intruso['id']}/bloquear", json={"bloqueado": True}, headers=jefe).status_code == 200
    assert _entrar(cli, intruso["codigo"]).status_code == 403
    # 4. Código nuevo para las demás personas.
    codigo = cli.post(f"/admin/usuarios/{luis['id']}/codigo", headers=jefe).json()["codigo"]
    assert _entrar(cli, de_luis).status_code == 401 and _entrar(cli, codigo).status_code == 200
    # 5. La bitácora dice qué hizo.
    vistas = [(x["accion"], x["objeto"]) for x in cli.get("/admin/acciones", headers=jefe).json()["acciones"]]
    assert ("usuario_alta", f"usuario:{intruso['id']}") in vistas and vistas.count(("usuario_codigo_nuevo", f"usuario:{luis['id']}")) == 2


def test_el_procedimiento_escrito_va_en_ese_orden():
    texto = (RAIZ / "docs/operacion.md").read_text(encoding="utf-8").split("### Si alguien tomó el admin")[1].split("\n## ")[0].split("\n### ")[0]
    pasos = dict(re.findall(r"(?ms)^(\d+)\. (.*?)(?=^\d+\. |\Z)", texto))
    assert list(pasos) == [str(k) for k in range(1, len(pasos) + 1)] and len(pasos) >= 5
    assert all(v in pasos["1"] for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "APP_SECRET"))
    assert "Bloquear" in pasos["3"] and "Código nuevo" in pasos["4"] and "Acciones de administración" in pasos["5"]


# ------------------------------------------------------------------ la migración
@pytest.fixture
def base(admin_dsn):
    """Crea bases con esquema, semilla y las migraciones cuyo nombre acepta `entra`."""
    adm = psycopg.connect(admin_dsn, autocommit=True)
    nombres = []

    def nueva(carpeta: Path | None = None) -> str:
        nombres.append(f"golmodel_usr_{uuid.uuid4().hex[:8]}")
        adm.execute(f"CREATE DATABASE {nombres[-1]}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombres[-1]}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text(encoding="utf-8"))
            c.execute((RAIZ / "db/seed.sql").read_text(encoding="utf-8"))
        with db.conectar(dsn) as c:
            migraciones.aplicar(c, carpeta)
        return dsn
    yield nueva
    for n in nombres:
        adm.execute(f"DROP DATABASE {n} WITH (FORCE)")
    adm.close()


def _carpeta(destino: Path, entra) -> Path:
    destino.mkdir()
    for f in migraciones.DIRECTORIO.glob("*.sql"):
        if entra(f.name):
            (destino / f.name).write_bytes(f.read_bytes())
    return destino


# Lo que escribe la versión anterior (33ffeb1): sigue valiendo con la migración puesta, por si hay que regresar a ella.
ALTA_ANTERIOR = "INSERT INTO usuarios_app (nombre, codigo_hash, nota) VALUES (%s, %s, NULL) RETURNING id"


def test_la_migracion_da_90_dias_a_los_codigos_vigentes(base, tmp_path):
    dsn = base(_carpeta(tmp_path / "antes", lambda n: n < MIGRACION))
    with db.conectar(dsn) as c:
        for n in ("Ana", "Beto"):
            c.execute(ALTA_ANTERIOR, (n, usuarios.huella(f"ABCD-EFGH-JKM{n[0]}")))
        c.execute("UPDATE usuarios_app SET creado_en = now() - interval '200 days'")
        c.commit()
        viejas = c.execute("SELECT * FROM usuarios_app ORDER BY id").fetchall()
        assert migraciones.aplicar(c, _carpeta(tmp_path / "hasta", lambda n: n <= MIGRACION)) == [MIGRACION]
        aplicada = c.execute("SELECT aplicada_en FROM migraciones WHERE nombre = %s", (MIGRACION,)).fetchone()["aplicada_en"]
        filas = c.execute("SELECT * FROM usuarios_app ORDER BY id").fetchall()
        assert [{k: v for k, v in f.items() if k not in ("codigo_caduca_en", "tokens_desde")} for f in filas] == viejas
        assert [(f["codigo_caduca_en"], f["tokens_desde"]) for f in filas] == [(aplicada + timedelta(days=90), None)] * 2
        persona = usuarios.entrar(c, "abcd efgh jkma")
        assert persona["nombre"] == "Ana" and not persona["caducado"]
        c.commit()
        assert usuarios.Control(dsn).activa(filas[0]["id"], int(time.time()) - 29 * 86400) == (True, "Ana")    # su sesión de antes sigue
        time.sleep(0.05)
        c.execute((migraciones.DIRECTORIO / MIGRACION).read_text(encoding="utf-8"))       # repetirla no alarga nada
        c.commit()
        assert c.execute("SELECT * FROM usuarios_app ORDER BY id").fetchall() == filas


def test_la_version_anterior_funciona_con_la_migracion_puesta(api_bd):  # noqa: F811
    _, c = api_bd
    uid = c.execute(ALTA_ANTERIOR, ("Ana", usuarios.huella("ABCD-EFGH-JKMN"))).fetchone()["id"]
    assert c.execute("SELECT id, nombre, bloqueado FROM usuarios_app WHERE codigo_hash = %s", (usuarios.huella("ABCD-EFGH-JKMN"),)).fetchone()["id"] == uid
    f = c.execute("SELECT codigo_caduca_en - now() AS vale, tokens_desde FROM usuarios_app WHERE id = %s", (uid,)).fetchone()
    assert f == {"vale": timedelta(days=90), "tokens_desde": None}


def test_base_nueva_y_actualizada_quedan_iguales(base, tmp_path):
    def esquema(dsn: str) -> list:
        with db.conectar(dsn) as c:
            return [c.execute(q).fetchall() for q in (
                """SELECT table_name, column_name, ordinal_position, data_type, is_nullable, column_default FROM information_schema.columns
                   WHERE table_schema = 'golmodel' ORDER BY 1, 3""",
                "SELECT pg_get_triggerdef(oid) AS d FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1",
                "SELECT conrelid::regclass::text AS t, pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE connamespace = 'golmodel'::regnamespace ORDER BY 1, 2",
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'golmodel' ORDER BY 1")]
    nueva, vieja = base(), base(_carpeta(tmp_path / "antes", lambda n: n < MIGRACION))
    with db.conectar(vieja) as c:
        migraciones.aplicar(c)
    assert esquema(nueva) == esquema(vieja)


def test_la_migracion_solo_agrega():
    sql = re.sub(r"--.*", "", (migraciones.DIRECTORIO / MIGRACION).read_text(encoding="utf-8")).upper()
    assert not re.search(r"\b(BEGIN|COMMIT|DROP|RENAME|ALTER COLUMN|DELETE FROM|UPDATE \w+ SET|TRUNCATE TABLE)\b", sql)
