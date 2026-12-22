"""Lo que la persona marca en un pick (`POST /picks/{id}/evento`): qué cambios admite y cómo se ven. API real sobre PostgreSQL real."""
from __future__ import annotations

import threading
import time
from datetime import timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from golmodel import db
from golmodel.api import main
from golmodel.servicios import prediccion, vistas
from tests.test_integracion import AHORA, JORNADA, cadenas, cargado, cfg, correr, dsn, mundo  # noqa: F401  (fixtures de la BD real)

INICIO = pd.Timestamp(JORNADA).to_pydatetime()
APOSTADO, DESCARTADO = {"tipo": "apostado_real", "cuota_real": 1.9}, {"tipo": "descartado_usuario"}


@pytest.fixture(scope="module")
def con_picks(dsn, cfg, mundo, cargado):  # noqa: F811
    correr(dsn, cfg, mundo, "actualizar_todo", AHORA)[0].close()
    return dsn


class Api:
    """La API sobre una conexión que no confirma: los eventos no se pueden borrar después."""

    def __init__(self, conn):
        self.conn, self.ahora = conn, AHORA + timedelta(minutes=10)
        self.cli = TestClient(main.app)
        self.pick, self.otro = (r["id"] for r in conn.execute("SELECT id FROM picks ORDER BY id LIMIT 2"))

    def marcar(self, cuerpo: dict, pick: int | None = None):
        return self.cli.post(f"/picks/{pick or self.pick}/evento", json=cuerpo)

    def eventos(self) -> list[tuple]:
        return [(r["tipo"], r["cuota"]) for r in self.conn.execute(
            "SELECT tipo, (detalle ->> 'cuota_real')::float AS cuota FROM pick_eventos WHERE pick_id = %s ORDER BY id", (self.pick,))]

    def evento(self, tipo: str) -> None:
        self.conn.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, %s)", (self.pick, tipo))

    def usado(self) -> float:
        return prediccion.stake_comprometido(self.conn, AHORA.astimezone(vistas.ZoneInfo("America/Mexico_City")).date())


@pytest.fixture
def api(con_picks, cfg, mundo, monkeypatch):  # noqa: F811
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("UI_BIND", "127.0.0.1")
    conn = db.conectar(con_picks)
    a = Api(conn)
    monkeypatch.setattr(main, "_servicio", main.Servicio(cfg, cadenas(mundo, cfg), dsn=con_picks, reloj=lambda: a.ahora))
    monkeypatch.setitem(main.app.dependency_overrides, main.conexion, lambda: conn)
    yield a
    conn.rollback()
    conn.close()


def test_descartado_no_pasa_a_apostado_sin_reabrir(api):
    lleno = api.usado()
    assert api.marcar(DESCARTADO).status_code == 201 and api.usado() < lleno
    suelto = api.usado()
    r = api.marcar(APOSTADO)
    assert r.status_code == 409 and "descartado" in r.json()["detail"]
    assert api.eventos() == [("descartado_usuario", None)] and api.usado() == suelto


@pytest.mark.parametrize("despues", [(), ("valor_perdido",), ("cuota_no_vigente", "cuota_vigente")])
def test_apostado_no_pasa_a_descartado_aunque_luego_cambie_el_precio(api, despues):
    lleno = api.usado()
    assert api.marcar(APOSTADO).status_code == 201
    for tipo in despues:
        api.evento(tipo)
    r = api.marcar(DESCARTADO)
    assert r.status_code == 409 and "apostado" in r.json()["detail"]
    assert api.eventos() == [("apostado_real", 1.9), *((t, None) for t in despues)] and api.usado() == lleno


@pytest.mark.parametrize("cuerpo", [APOSTADO, DESCARTADO])
def test_un_pick_que_perdio_valor_todavia_se_puede_marcar(api, cuerpo):
    api.evento("valor_perdido")
    assert api.marcar(cuerpo).status_code == 201 and api.eventos()[-1][0] == cuerpo["tipo"]


@pytest.mark.parametrize("cuerpo", [APOSTADO, DESCARTADO])
def test_repetir_la_misma_decision_no_agrega_otra_fila(api, cuerpo):
    assert [api.marcar(cuerpo).status_code for _ in range(3)] == [201] * 3 and len(api.eventos()) == 1


def test_la_cuota_real_se_corrige_con_otra_fila(api):
    api.marcar({"tipo": "apostado_real"})
    api.marcar(APOSTADO)
    api.marcar({"tipo": "apostado_real"})                                                    # sin cuota: no borra la que ya dijo
    api.marcar({**APOSTADO, "cuota_real": 1.95})
    assert api.eventos() == [("apostado_real", None), ("apostado_real", 1.9), ("apostado_real", 1.95)]


@pytest.mark.parametrize("cuerpo", [APOSTADO, DESCARTADO])
def test_un_pick_anulado_o_liquidado_no_se_marca(api, cuerpo):
    api.conn.execute("INSERT INTO pick_liquidaciones (pick_id, resultado, ganancia_u, sin_clv) VALUES (%s, 'nulo', 0, true)", (api.pick,))
    assert api.marcar(cuerpo).status_code == 409 and api.eventos() == []
    api.conn.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, 'anulado')", (api.otro,))
    assert api.marcar(cuerpo, api.otro).status_code == 409


def test_con_el_partido_empezado_se_registra_lo_apostado_pero_ya_no_se_descarta(api):
    lleno, api.ahora = api.usado(), INICIO
    r = api.marcar(DESCARTADO)
    assert r.status_code == 409 and "empezó" in r.json()["detail"] and api.usado() == lleno
    assert api.marcar(APOSTADO).status_code == 201 and api.usado() == lleno
    api.ahora = INICIO - timedelta(seconds=1)
    assert api.marcar(DESCARTADO, api.otro).status_code == 201


def test_un_pick_que_no_existe_da_404(api):
    assert api.marcar(APOSTADO, 987654).status_code == 404


def test_lo_apostado_se_ve_como_apostado_aunque_despues_pierda_valor(api, cfg):  # noqa: F811
    api.marcar(APOSTADO)
    api.conn.execute("INSERT INTO pick_eventos (pick_id, tipo, creado_en) VALUES (%s, 'valor_perdido', now() + interval '1 minute')", (api.pick,))
    hoy = AHORA.astimezone(vistas.ZoneInfo("America/Mexico_City")).date()
    pick = next(k for p in vistas.dia(api.conn, cfg, hoy, api.ahora) for k in p["picks"] if k["id"] == api.pick)
    assert (pick["decision"], pick["estado"], pick["en_tope"], pick["abierto"]) == ("apostado_real", "valor_perdido", True, False)
    assert sum("estado apostado_real" in x for x in vistas.resumen_texto(api.conn, cfg, hoy, api.ahora).splitlines()) == 1


def test_dos_decisiones_contrarias_a_la_vez_solo_vale_la_primera(con_picks):
    ahora, salida = AHORA + timedelta(minutes=10), []
    with db.conectar(con_picks) as c:
        pick = c.execute("SELECT max(id) AS id FROM picks").fetchone()["id"]

    def descartar():
        with db.conectar(con_picks) as otra:
            try:
                prediccion.registrar_decision(otra, pick, "descartado_usuario", None, ahora)
            except prediccion.ErrorPick as e:
                salida.append(e.codigo)
    with db.conectar(con_picks) as una:
        prediccion.registrar_decision(una, pick, "apostado_real", 1.9, ahora)
        hilo = threading.Thread(target=descartar)
        hilo.start()
        time.sleep(0.5)
        assert hilo.is_alive()                                                              # espera a que la primera termine
    hilo.join(timeout=30)
    assert salida == [409]
    with db.conectar(con_picks) as c:
        assert [r["tipo"] for r in c.execute("SELECT tipo FROM pick_eventos WHERE pick_id = %s", (pick,))] == ["apostado_real"]


def test_marcar_un_pick_no_espera_a_un_recalculo_que_ya_lo_reviso(con_picks):
    with db.conectar(con_picks) as recalculo, db.conectar(con_picks) as persona:
        pick = recalculo.execute("SELECT min(id) AS id FROM picks").fetchone()["id"]
        recalculo.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, 'cuota_no_vigente')", (pick,))
        persona.execute("SET LOCAL lock_timeout = '2s'")
        prediccion.registrar_decision(persona, pick, "descartado_usuario", None, AHORA + timedelta(minutes=10))
        persona.rollback()
        recalculo.rollback()
