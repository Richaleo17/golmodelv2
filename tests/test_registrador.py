"""El registrador de llamadas (`repositorio.py::RegistradorApi`) con la base cortada: cada llamada queda anotada una sola vez, nadie espera a la base
y lo que falta por escribir cuenta en el gasto.

Los cortes son de verdad: se terminan las sesiones de PostgreSQL, o la conexión pasa por `Puente`, que la corta en el momento pedido."""
from __future__ import annotations

import contextlib
import os
import select
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from golmodel import db, migraciones, repositorio as repo
from golmodel.api import lector, main
from golmodel.config import cargar
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.jobs import automatico
from golmodel.servicios import vistas

RAIZ = Path(__file__).resolve().parents[1]
TOPE_S = 30                                                  # solo se agota si algo se atoró


# ------------------------------------------------------------------ armado
@pytest.fixture(scope="module")
def base(admin_dsn):
    nombre = f"golmodel_reg_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        dsn = make_conninfo(admin_dsn, dbname=nombre)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute((RAIZ / "db/seed.sql").read_text())
        with contextlib.closing(db.conectar(dsn)) as c:
            migraciones.aplicar(c)
        yield dsn
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.fixture
def con(base):
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        c.execute("DELETE FROM llamadas_api")
        c.execute("DELETE FROM ejecuciones")
        yield c


class Puente:
    """Lleva la conexión a la base y la corta cuando se le pide. `modo`: 'pasa', 'caida' (cuelga al llegar), 'mudo' (acepta y no contesta) o
    'congelada' (igual, y las que ya estaban siguen abiertas sin que llegue nada hasta que vuelva)."""

    def __init__(self, base: str):
        self._real = conninfo_to_dict(base)
        self._puerta = socket.create_server(("127.0.0.1", 0))
        self.dsn = make_conninfo(base, host="127.0.0.1", port=self._puerta.getsockname()[1], application_name=uuid.uuid4().hex)
        self.modo, self.entradas, self._abiertos = "pasa", 0, []
        self.corta: str | None = None                        # 'antes': el INSERT no llega; 'despues': se guarda y la respuesta no vuelve
        threading.Thread(target=self._atender, daemon=True).start()

    def _atender(self):
        with contextlib.suppress(OSError):
            while True:
                cliente, _ = self._puerta.accept()
                self.entradas += 1
                if self.modo == "caida":
                    cliente.close()
                    continue
                self._abiertos.append(cliente)
                if self.modo == "pasa":
                    threading.Thread(target=self._pasar, args=(cliente,), daemon=True).start()

    def _pasar(self, cliente):
        host, puerto = self._real.get("host", "localhost"), int(self._real.get("port", 5432))
        if host.startswith("/"):
            servidor = socket.socket(socket.AF_UNIX)
            servidor.connect(f"{host}/.s.PGSQL.{puerto}")
        else:
            servidor = socket.create_connection((host, puerto))
        self._abiertos.append(servidor)
        with contextlib.suppress(OSError, ValueError):
            while True:
                for de in select.select([cliente, servidor], [], [])[0]:
                    datos = de.recv(65536)
                    marca = {"antes": (cliente, b"INSERT INTO llamadas_api"), "despues": (servidor, b"INSERT 0 1")}.get(self.corta)
                    if not datos or (marca and marca[0] is de and marca[1] in datos):
                        if datos:
                            self.corta = None
                        cliente.close()
                        servidor.close()
                        return
                    while self.modo == "congelada":
                        time.sleep(0.02)
                    (servidor if de is cliente else cliente).sendall(datos)

    def tirar(self, modo="caida"):
        self.modo = modo
        for s in self._abiertos:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
        self._abiertos.clear()

    def cerrar(self):
        self.tirar()
        self._puerta.close()


@pytest.fixture
def puente(base, con):
    p = Puente(base)
    yield p
    p.cerrar()


def cortar(con) -> int:
    """Termina todas las sesiones de la base menos la de la prueba, como un reinicio de PostgreSQL."""
    return len(con.execute("""SELECT pg_terminate_backend(pid, 10000) FROM pg_stat_activity
                              WHERE datname = current_database() AND pid <> pg_backend_pid()""").fetchall())


def filas(con) -> list[dict]:
    return con.execute("SELECT * FROM llamadas_api ORDER BY realizada_en, id").fetchall()


def ya(reg):
    """Pasó el tiempo de espera entre un intento y otro."""
    reg._no_antes_de = 0.0
    reg.vaciar()


# ------------------------------------------------------------------ el corte
def test_registrador_sobrevive_a_un_corte(base, con):
    anotar = repo.registrador_api(base)
    anotar("odds_api", "/uno", 1, 200, 499)
    assert cortar(con) >= 1
    anotar("odds_api", "/dos", 2, 200, 497)
    anotar("odds_api", "/tres", 3, 200, 494)
    assert [(f["endpoint"], f["costo"], f["http_status"], f["restante_reportado"]) for f in filas(con)] == [
        ("/uno", 1, 200, 499), ("/dos", 2, 200, 497), ("/tres", 3, 200, 494)]


def test_dos_hilos_no_reemplazan_la_conexion_a_la_vez(base, con, monkeypatch):
    anotar, abiertas, real = repo.registrador_api(base), [], db.conectar
    anotar("odds_api", "/antes", 1, 200, None)
    monkeypatch.setattr(db, "conectar", lambda *a, **kw: abiertas.append(1) or real(*a, **kw))
    cortar(con)
    juntos, errores = threading.Barrier(8), []

    def hilo(n):
        try:
            juntos.wait(TOPE_S)
            for i in range(10):
                anotar("odds_api", f"/{n}/{i}", 1, 200, None)
        except Exception as e:                               # noqa: BLE001 — se revisa abajo
            errores.append(e)
    hilos = [threading.Thread(target=hilo, args=(n,)) for n in range(8)]
    [h.start() for h in hilos]
    [h.join(TOPE_S) for h in hilos]
    anotar("odds_api", "/fin", 1, 200, None)
    assert errores == [] and len(abiertas) == 1
    assert sorted(f["endpoint"] for f in filas(con)) == sorted(["/antes", "/fin", *(f"/{n}/{i}" for n in range(8) for i in range(10))])


@pytest.mark.parametrize("momento", ["antes", "despues"])
def test_un_corte_al_escribir_no_pierde_ni_repite_la_fila(con, puente, momento):
    anotar = repo.registrador_api(puente.dsn)
    puente.corta = momento
    anotar("odds_api", "/pagada", 5, 200, 495)
    assert puente.corta is None                              # el corte ocurrió
    anotar("odds_api", "/otra", 1, 200, 494)
    assert [(f["endpoint"], f["costo"]) for f in filas(con)] == [("/pagada", 5), ("/otra", 1)]
    assert anotar.pendientes() == []


@pytest.mark.parametrize("momento", ["antes", "despues"])
def test_corte_al_escribir_y_la_base_sigue_caida(con, puente, monkeypatch, momento):
    anotar = repo.registrador_api(puente.dsn)
    puente.corta, puente.modo = momento, "caida"             # la conexión abierta llega hasta el INSERT; las nuevas no entran
    anotar("odds_api", "/pagada", 5, 200, 495)
    assert len(filas(con)) == (momento == "despues") and len(anotar.pendientes()) == 1
    gasto = repo.consumo_actual(con, anotar)["odds_api"]
    assert (gasto["hoy_utc"], gasto["mes_utc"], gasto["restante_reportado"]) == (5, 5, 495)          # una vez, esté o no guardada
    puente.modo = "pasa"
    ya(anotar)
    assert [(f["endpoint"], f["costo"]) for f in filas(con)] == [("/pagada", 5)] and anotar.pendientes() == []


def test_con_la_base_caida_varios_minutos_no_se_pierde_nada(con, puente, monkeypatch):
    anotar = repo.registrador_api(puente.dsn)
    eid = repo.nueva_ejecucion(con, "nba", [], {})
    puente.tirar()
    inicio, reloj, esperado = datetime.now(timezone.utc) - timedelta(minutes=10), time.monotonic(), []
    monkeypatch.setattr(repo.time, "monotonic", lambda: reloj + 15 * len(esperado))                  # pasan 15 s entre una y otra
    monkeypatch.setattr(repo, "ahora", lambda: inicio + timedelta(seconds=15 * len(esperado)))
    for i in range(40):
        repo.EJECUCION_ACTUAL.set(eid if i % 2 else None)
        esperado.append((f"/{i}", 1, eid if i % 2 else None, inicio + timedelta(seconds=15 * i)))
        anotar("odds_api", f"/{i}", 1, 200, 400 - i)
    repo.EJECUCION_ACTUAL.set(None)
    assert filas(con) == [] and len(anotar.pendientes()) == 40
    puente.modo = "pasa"
    ya(anotar)
    # con la hora y la corrida de cuando se hizo cada llamada, no las de cuando volvió la base
    hora = {e[0]: e[3] for e in esperado}
    assert [(f["endpoint"], f["costo"], f["ejecucion_id"]) for f in filas(con)] == [e[:3] for e in esperado]
    assert all(abs(f["realizada_en"] - hora[f["endpoint"]]) <= timedelta(seconds=15) for f in filas(con))
    ya(anotar)
    assert len(filas(con)) == 40


# ------------------------------------------------------------------ nadie espera a la base
def test_una_base_que_no_contesta_no_frena_las_llamadas(con, puente):
    anotar = repo.registrador_api(puente.dsn)
    puente.tirar("mudo")
    antes = puente.entradas
    t = time.monotonic()
    anotar("odds_api", "/0", 1, 200, None)
    assert time.monotonic() - t < 4 * repo.PLAZO_S
    t = time.monotonic()
    for i in range(1, 100):
        anotar("odds_api", f"/{i}", 1, 200, None)
    assert time.monotonic() - t < repo.PLAZO_S and puente.entradas - antes == 1                      # un intento; las demás solo se forman
    assert len(anotar.pendientes()) == 100


def test_una_base_congelada_no_detiene_a_quien_escribe(con, puente):
    """La sesión sigue abierta y la base no corta nada: el plazo lo pone este lado. Al volver, la que se quedó a medias no se repite."""
    anotar = repo.registrador_api(puente.dsn)
    anotar("odds_api", "/antes", 1, 200, None)
    puente.modo = "congelada"
    t = time.monotonic()
    anotar("odds_api", "/a_medias", 5, 200, None)
    assert time.monotonic() - t < 5 * repo.PLAZO_S and len(anotar.pendientes()) == 1
    puente.modo = "pasa"
    ya(anotar)
    anotar("odds_api", "/despues", 1, 200, None)
    assert [(f["endpoint"], f["costo"]) for f in filas(con)] == [("/antes", 1), ("/a_medias", 5), ("/despues", 1)] and anotar.pendientes() == []


def test_una_tabla_bloqueada_solo_la_espera_uno_y_con_plazo(base, con, monkeypatch):
    anotar = repo.registrador_api(base)
    anotar("odds_api", "/antes", 1, 200, None)
    with con.transaction():
        con.execute("LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE")
        uno = threading.Thread(target=anotar, args=("odds_api", "/espera", 1, 200, None))
        uno.start()
        limite = time.monotonic() + TOPE_S
        while not anotar.pendientes():
            assert time.monotonic() < limite
        t = time.monotonic()
        anotar("odds_api", "/no_espera", 1, 200, None)
        assert time.monotonic() - t < repo.PLAZO_S / 2
        uno.join(TOPE_S)
        assert not uno.is_alive() and len(anotar.pendientes()) == 2
    ya(anotar)
    assert [f["endpoint"] for f in filas(con)] == ["/antes", "/espera", "/no_espera"]


def test_lo_ya_pagado_llega_a_quien_lo_pidio_aunque_no_haya_base(con, puente):
    http = ClienteHTTP("odds_api", "https://x.test", registrar=repo.registrador_api(puente.dsn),
                       transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"cuota": 2.1})))
    puente.tirar()
    assert http.get_json("/cierre", costo=10) == {"cuota": 2.1}


# ------------------------------------------------------------------ el tope
def test_al_llenarse_la_cola_se_resume_sin_perder_gasto(con, puente, monkeypatch):
    anotar = repo.registrador_api(puente.dsn)
    puente.tirar()
    ayer, hoy = datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc), datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc)
    for i in range(3 * repo.TOPE_COLA):
        monkeypatch.setattr(repo, "ahora", lambda i=i: (ayer if i < 200 else hoy) + timedelta(microseconds=i))
        anotar("odds_api" if i % 3 else "api_football", f"/{i}", 2, 200, 5000 - i)
        assert len(anotar.pendientes()) <= repo.TOPE_COLA
    puente.modo = "pasa"
    ya(anotar)
    assert anotar.pendientes() == [] and len(filas(con)) < repo.TOPE_COLA
    # el gasto queda en su proveedor y en su día (y por lo tanto en su mes), con el último saldo que dijo el proveedor
    suma = {(r["proveedor"], r["dia"]): r["n"] for r in con.execute("""SELECT proveedor, (realizada_en AT TIME ZONE 'UTC')::date::text AS dia,
                                                                              sum(costo) AS n FROM llamadas_api GROUP BY 1, 2""")}
    assert suma == {("api_football", "2026-11-30"): 134, ("odds_api", "2026-11-30"): 266, ("api_football", "2026-12-01"): 866, ("odds_api", "2026-12-01"): 1734}
    assert repo.consumo_actual(con)["odds_api"]["restante_reportado"] == 5000 - (3 * repo.TOPE_COLA - 1)


# ------------------------------------------------------------------ el gasto y el aviso
def test_el_freno_cuenta_lo_que_esta_en_la_cola(con, puente, monkeypatch):
    s = main.Servicio(cadenas={}, dsn=puente.dsn)
    s.registrador = anotar = repo.registrador_api(puente.dsn)
    from golmodel.ingesta.proveedores.registro import construir_presupuestos
    s.presupuestos = construir_presupuestos(s.cfg)
    limite = s.presupuestos["odds_api"].limite
    anotar("odds_api", "/guardada", 7, 200, None)
    puente.tirar()
    anotar("odds_api", "/en_cola", limite - 10, 200, None)
    anotar("api_football", "/en_cola", 1, 200, 42)
    s.sincronizar_presupuestos(con)
    assert s.presupuestos["odds_api"].usado == limite - 3 and not s.presupuestos["odds_api"].puede_gastar(4, para_cierre=True)
    assert (s.presupuestos["api_football"].usado, s.presupuestos["api_football"].restante_reportado) == (1, 42)
    antes = {p: {k: c[k] for k in ("hoy_utc", "mes_utc", "restante_reportado")} for p, c in repo.consumo_actual(con, anotar).items()}
    assert vistas.estado(con, s.cfg, datetime.now(timezone.utc), registrador=anotar)["consumo_api"]["odds_api"]["usado"] == limite - 3
    puente.modo = "pasa"
    ya(anotar)
    assert {p: {k: c[k] for k in ("hoy_utc", "mes_utc", "restante_reportado")} for p, c in repo.consumo_actual(con).items()} == antes


def test_estado_avisa_mientras_haya_llamadas_sin_anotar(con, puente, monkeypatch):
    anotar = repo.registrador_api(puente.dsn)

    def alertas():
        return [a for a in vistas.estado(con, cargar(), datetime.now(timezone.utc), registrador=anotar)["alertas"] if "proveedores" in a]
    anotar("odds_api", "/0", 1, 200, None)
    assert alertas() == []
    puente.tirar()
    anotar("odds_api", "/1", 1, 200, None)
    assert len(alertas()) == 1 and alertas()[0].startswith("1 llamada a proveedores") and lector.frase(alertas()[0]) == alertas()[0]
    anotar("odds_api", "/2", 1, 200, None)
    assert alertas()[0].startswith("2 llamadas a proveedores") and lector.frase(alertas()[0]) == alertas()[0]
    puente.modo = "pasa"
    ya(anotar)
    assert alertas() == []


def test_la_ruta_de_estado_pasa_el_registrador(con, puente, monkeypatch):
    s = main.Servicio(cadenas={}, dsn=puente.dsn)
    s.registrador = repo.registrador_api(puente.dsn)
    puente.tirar()
    s.registrador("odds_api", "/1", 9, 200, None)
    pide = SimpleNamespace(state=SimpleNamespace(rol="admin"))
    e = main.get_estado(pide, s, con)
    assert e["consumo_api"]["odds_api"]["usado"] == 9 and any("sin anotar" in a for a in e["alertas"])


def test_al_fallar_queda_en_el_registro_todo_lo_que_espera(con, puente, caplog):
    """También lo de quien solo dejó su fila porque otro estaba escribiendo. Cada una se dice una vez; sin costo no hace falta."""
    anotar = repo.registrador_api(puente.dsn)
    with anotar._turno:
        for ruta, costo in (("/uno", 10), ("/dos", 20), ("/gratis", 0)):
            anotar("odds_api", ruta, costo, 200, None)
    assert "sin anotar" not in caplog.text
    puente.tirar()
    anotar.vaciar()
    anotar("odds_api", "/tres", 30, 200, None)
    ya(anotar)
    assert [m.split("odds_api ")[1].split(",")[0] for m in caplog.messages if m.startswith("Llamada sin anotar")] == ["/uno", "/dos", "/tres"]


# ------------------------------------------------------------------ filas que la base no acepta
def test_un_id_que_ya_es_de_otra_llamada_no_se_traga_la_fila(base, con):
    """La secuencia puede ir atrás de la tabla, por ejemplo tras restaurar una copia."""
    anotar = repo.registrador_api(base)
    for ruta in ("/uno", "/dos"):
        anotar("odds_api", ruta, 1, 200, None)
    con.execute("SELECT setval('llamadas_api_id_seq', (SELECT min(id) FROM llamadas_api), false)")
    anotar("odds_api", "/tres", 7, 200, None)
    assert [(f["endpoint"], f["costo"]) for f in filas(con)] == [("/uno", 1), ("/dos", 1), ("/tres", 7)] and anotar.pendientes() == []


def test_una_fila_rechazada_no_detiene_a_las_demas(base, con, caplog):
    anotar = repo.registrador_api(base)
    antes = anotar.rechazadas
    anotar("proveedor_sin_alta", "/x", 0, 200, None)
    anotar("odds_api", "/y", 1, 200, None)
    assert [f["endpoint"] for f in filas(con)] == ["/y"] and anotar.pendientes() == []
    assert anotar.rechazadas == antes + 1 and "proveedor_sin_alta" in caplog.text
    alertas = [a for a in vistas.estado(con, cargar(), datetime.now(timezone.utc), registrador=anotar)["alertas"] if "rechazó" in a]
    assert len(alertas) == 1 and lector.frase(alertas[0]) == alertas[0]


def test_si_la_corrida_ya_no_existe_se_anota_sin_ella(base, con):
    anotar = repo.registrador_api(base)
    repo.EJECUCION_ACTUAL.set(987654321)
    anotar("odds_api", "/x", 1, 200, None)
    repo.EJECUCION_ACTUAL.set(None)
    assert [(f["endpoint"], f["ejecucion_id"]) for f in filas(con)] == [("/x", None)]


# ------------------------------------------------------------------ quién vacía la cola si nadie vuelve a llamar
def test_un_registrador_por_base(base, con, puente):
    assert repo.registrador_api(base) is repo.registrador_api(base) is not repo.registrador_api(puente.dsn)


def test_la_vuelta_del_automatico_vacia_la_cola(base, con, puente, monkeypatch):
    anotar = repo.registrador_api(puente.dsn)
    puente.tirar()
    anotar("odds_api", "/x", 1, 200, None)
    puente.modo = "pasa"
    anotar._no_antes_de = 0.0
    monkeypatch.setattr(automatico, "decidir", lambda *a: None)
    assert automatico.un_paso(SimpleNamespace(dsn=base, cfg=cargar(), registrador=anotar, reloj=lambda: datetime.now(timezone.utc))) is None
    assert [f["endpoint"] for f in filas(con)] == ["/x"]


def test_al_terminar_bien_el_proceso_escribe_lo_pendiente(base, con):
    guion = ("import sys, time; from golmodel import repositorio as repo\n"
             "r = repo.registrador_api(sys.argv[1]); r._no_antes_de = time.monotonic() + 60\n"
             "r('odds_api', '/x', 1, 200, None); assert len(r.pendientes()) == 1; r._no_antes_de = 0.0")
    subprocess.run([sys.executable, "-c", guion, base], check=True, timeout=TOPE_S * 2, env={**os.environ, "PYTHONPATH": str(RAIZ / "src")})
    assert [f["endpoint"] for f in filas(con)] == ["/x"]
