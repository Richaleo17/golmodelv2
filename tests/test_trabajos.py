"""Trabajos de fondo (`jobs/trabajos.py`): cada uno corre bajo el candado de su tipo, deja su fila en `ejecuciones` y siempre la cierra.

Nada espera un tiempo fijo: los trabajos de prueba se detienen en un evento y las esperas terminan en cuanto se cumple lo esperado."""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from golmodel import db, diag, migraciones, repositorio as repo
from golmodel.api import main
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.jobs import automatico, trabajos
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import parlays_usuario

RAIZ = Path(__file__).resolve().parents[1]
DEPORTES = {"nfl": nfl, "nba": nba, "tenis": tenis}
TOPE_S = 30                                                  # solo se agota si algo se atoró


# ------------------------------------------------------------------ armado
@pytest.fixture(scope="module")
def base(admin_dsn):
    nombre = f"golmodel_trab_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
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


@pytest.fixture
def s(base, con):
    """Lo que un trabajo usa de `Servicio`."""
    return SimpleNamespace(dsn=base, cfg=cargar(), registrador=None, reloj=lambda: datetime.now(timezone.utc))


@pytest.fixture
def cli(base, con, monkeypatch):
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "APP_SECRET", "UI_BIND", "RENDER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(main, "_servicio", main.Servicio(cadenas={}, dsn=base))
    return TestClient(main.app, raise_server_exceptions=False)


def hasta(cumple, que: str):
    limite = time.monotonic() + TOPE_S
    while not (r := cumple()):
        assert time.monotonic() < limite, f"no pasó: {que}"
        time.sleep(0.01)
    return r


def terminar(tipo: str) -> None:
    """Espera a que acaben los hilos de ese trabajo."""
    for h in threading.enumerate():
        if h.name == f"golmodel-{tipo}":
            h.join(TOPE_S)
            assert not h.is_alive()


class Detenido:
    """Un trabajo que avisa cuando entra y no termina hasta que lo sueltan."""

    def __init__(self, resumen=None, error: BaseException | None = None):
        self.entro, self.sigue, self.veces, self.resumen, self.error = threading.Event(), threading.Event(), 0, resumen, error

    def __call__(self, *_, **__):
        self.veces += 1
        self.entro.set()
        assert self.sigue.wait(TOPE_S)
        if self.error:
            raise self.error
        return self.resumen


@pytest.fixture
def detenido():
    creados = []

    def crear(**kw) -> Detenido:
        creados.append(Detenido(**kw))
        return creados[-1]
    yield crear
    for d in creados:
        d.sigue.set()
    for tipo in ("nfl", "nba", "tenis", "futbol"):
        terminar(tipo)


def filas(c, *tipos: str) -> list[dict]:
    return c.execute("""SELECT e.id, e.tipo, e.estado, e.terminada_en IS NOT NULL AS termino, e.disparada_por AS por, t.error, t.resumen, t.estado AS etapa
                        FROM ejecuciones e LEFT JOIN ejecucion_etapas t ON t.ejecucion_id = e.id WHERE e.tipo = ANY(%s) ORDER BY e.id, t.orden""",
                     (list(tipos),)).fetchall()


def abandonada(c, tipo: str, por: str = "usuario", minutos: int = 10) -> int:
    """La fila que deja un proceso que murió a la mitad."""
    eid = repo.nueva_ejecucion(c, tipo, ["cierre"], {}, por)
    c.execute("UPDATE ejecuciones SET iniciada_en = now() - make_interval(mins => %s) WHERE id = %s", (minutos, eid))
    return eid


def estado_de(c, eid: int) -> str:
    return c.execute("SELECT estado FROM ejecuciones WHERE id = %s", (eid,)).fetchone()["estado"]


def libre(dsn: str, clave: int) -> bool:
    try:
        with db.bloqueo(dsn, clave):
            return True
    except db.Ocupado:
        return False


# ------------------------------------------------------------------ correr: candado, fila, trabajo, cierre
def test_candado_antes_que_fila(s, con, detenido):
    trabajo, salidas = detenido(resumen={"juegos": 1}), []
    primero = threading.Thread(target=lambda: salidas.append(trabajos.correr(s, "nfl", trabajo)))
    primero.start()
    assert trabajo.entro.wait(TOPE_S)
    assert [f["estado"] for f in filas(con, "nfl")] == ["en_curso"]
    assert trabajos.correr(s, "nfl", trabajo) is None                        # ya hay uno: ni corre ni deja fila
    assert trabajos.correr(s, "nba", lambda conn: {}) is not None            # el de otro tipo no estorba
    trabajo.sigue.set()
    primero.join(TOPE_S)
    assert trabajo.veces == 1 and [f["id"] for f in filas(con, "nfl")] == salidas
    assert trabajos.correr(s, "nfl", lambda conn: {}) is not None            # y al terminar queda libre


def test_muchos_a_la_vez_corre_uno(s, con, detenido):
    trabajo, salida, n = detenido(), threading.Barrier(6), []

    def intenta():
        salida.wait(TOPE_S)
        n.append(trabajos.correr(s, "tenis", trabajo))
    hilos = [threading.Thread(target=intenta) for _ in range(6)]
    [h.start() for h in hilos]
    hasta(lambda: len(n) == 5, "los otros cinco se retiran")
    trabajo.sigue.set()
    [h.join(TOPE_S) for h in hilos]
    assert trabajo.veces == 1 and len(filas(con, "tenis")) == 1 and sorted(x is None for x in n) == [False] + [True] * 5


def test_el_calendario_de_tenis_comparte_candado_con_el_tenis(s, con, detenido):
    trabajo = detenido()
    trabajos.lanzar(s, "tenis_calendario", trabajo)
    assert trabajos.correr(s, "tenis", trabajo) is None
    with pytest.raises(db.Ocupado):
        trabajos.lanzar(s, "tenis", trabajo)
    trabajo.sigue.set()
    terminar("tenis_calendario")
    assert trabajo.veces == 1 and [f["tipo"] for f in filas(con, "tenis", "tenis_calendario")] == ["tenis_calendario"]


def test_trabajo_deja_fila_y_error(s, con):
    eid = trabajos.correr(s, "nba", lambda conn: {"juegos": 3, "errores": []})
    assert filas(con, "nba") == [{"id": eid, "tipo": "nba", "estado": "ok", "termino": True, "por": "job", "error": None,
                                  "resumen": {"juegos": 3, "errores": []}, "etapa": "ok"}]

    def falla(conn):
        conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('A medias', 'x')")
        raise ValueError("se cayó ESPN")
    eid = trabajos.correr(s, "nba", falla)
    assert filas(con, "nba")[1] == {"id": eid, "tipo": "nba", "estado": "error", "termino": True, "por": "job", "error": "ValueError: se cayó ESPN",
                                    "resumen": None, "etapa": "error"}
    assert con.execute("SELECT count(*) AS n FROM equipos WHERE nombre = 'A medias'").fetchone()["n"] == 0       # lo que llevaba se deshace
    assert libre(s.dsn, 727_111)


def test_lo_que_hizo_el_trabajo_queda_guardado(s, con):
    trabajos.correr(s, "nba", lambda conn: conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('Guardado', 'x')") and {})
    assert con.execute("DELETE FROM equipos WHERE nombre = 'Guardado'").rowcount == 1


@pytest.mark.parametrize("resumen,error,estado", [
    ({"p": float("nan")}, None, "ok"), ({"nombre": "a\x00b"}, None, "ok"), ({("a", 1): 2}, None, "ok"),
    (None, ValueError("con \x00 dentro"), "error"), (None, ValueError("con \ud800 dentro"), "error"), (None, SystemExit(1), "error"),
], ids=["nan", "nulo", "clave", "error_nulo", "error_sin_codificar", "salida"])
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_la_fila_se_cierra_aunque_no_se_pueda_guardar_el_detalle(s, con, detenido, monkeypatch, resumen, error, estado):
    monkeypatch.setattr(trabajos.log, "disabled", True)             # pytest-xdist no puede transmitir un registro con un texto que no se codifica
    trabajo = detenido(resumen=resumen, error=error)
    trabajo.sigue.set()
    trabajos.lanzar(s, "nfl", trabajo)
    terminar("nfl")
    [f] = filas(con, "nfl")
    assert f["estado"] == f["etapa"] == estado and f["termino"] and bool(f["error"]) == (estado == "error")
    assert libre(s.dsn, 727_110)


def test_si_se_corta_la_conexion_del_candado_la_fila_se_cierra(s, con):
    def corta(conn):
        assert con.execute("""SELECT pg_terminate_backend(pid) AS ok FROM pg_locks WHERE locktype = 'advisory' AND objid = 727110
                              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())""").fetchone()["ok"]
        return {"juegos": 1}
    assert trabajos.correr(s, "nfl", corta) is not None
    assert [(f["estado"], f["resumen"]) for f in filas(con, "nfl")] == [("ok", {"juegos": 1})]


def test_sin_base_el_boton_no_se_queda_esperando():
    s = SimpleNamespace(dsn="postgresql:///x?host=/nonexistent&port=1")
    with pytest.raises(psycopg.OperationalError):
        trabajos.lanzar(s, "nfl", lambda conn: {})
    with pytest.raises(psycopg.OperationalError):
        trabajos.correr(s, "nfl", lambda conn: {})


def test_el_futbol_no_corre_por_aqui(s, con):
    with pytest.raises(KeyError):                                            # su candado lo toma el pipeline
        trabajos.correr(s, "solo_cuotas", lambda conn: {})
    assert filas(con, "solo_cuotas") == []


# ------------------------------------------------------------------ dos procesos, y uno que muere a la mitad
GUION = """
import json, sys, threading
from types import SimpleNamespace
from golmodel.jobs import trabajos
s, forma = SimpleNamespace(dsn=sys.argv[1]), sys.argv[2]
def trabajo(conn):
    print("dentro", flush=True)
    sys.stdin.readline() if forma == "correr" else threading.Event().wait()
    return {"de": "otro proceso"}
if forma == "correr":
    print(json.dumps(trabajos.correr(s, "nfl", trabajo)), flush=True)
else:                                                    # la API: el trabajo va en un hilo y el proceso se apaga cuando se lo piden
    trabajos.lanzar(s, "nfl", trabajo)
    sys.stdin.readline()
"""


@contextlib.contextmanager
def otro_proceso(dsn: str, forma: str = "correr"):
    """Otro contenedor con el trabajo de la NFL a la mitad."""
    p = subprocess.Popen([sys.executable, "-c", GUION, dsn, forma], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "PYTHONPATH": str(RAIZ / "src")})
    try:
        assert p.stdout.readline() == "dentro\n"
        yield p
    finally:
        p.kill()
        p.communicate()


def test_dos_procesos_no_corren_lo_mismo_a_la_vez(s, con, cli, monkeypatch):
    aqui = []
    monkeypatch.setattr(nfl, "actualizar", lambda *a, **k: aqui.append(1) or {})
    with otro_proceso(s.dsn) as p:
        assert trabajos.correr(s, "nfl", lambda conn: aqui.append(1)) is None
        assert cli.post("/nfl/actualizar").status_code == 409 and aqui == []
        con.execute("UPDATE ejecuciones SET iniciada_en = now() - interval '1 hour'")
        assert cli.get("/estado").json()["ejecuciones_interrumpidas"] == 0   # tarda, pero vive
        assert cli.get("/nfl/semana").json()["actualizacion"]["estado"] == "en_curso"
        p.stdin.write("\n")
        p.stdin.flush()
        eid = json.loads(p.stdout.readline())
    assert [(f["id"], f["estado"], f["resumen"]) for f in filas(con, "nfl")] == [(eid, "ok", {"de": "otro proceso"})]


@pytest.mark.parametrize("quien", ["boton", "automatico", "pantalla", "estado"])
def test_si_el_proceso_muere_su_fila_no_se_queda_en_curso(s, con, cli, monkeypatch, quien):
    monkeypatch.setattr(nfl, "actualizar", lambda *a, **k: {"juegos": 2})
    with otro_proceso(s.dsn) as p:
        p.kill()
        p.wait()
        hasta(lambda: libre(s.dsn, 727_110), "la base suelta el candado del proceso muerto")
        muerta = filas(con, "nfl")[0]["id"]
        assert estado_de(con, muerta) == "en_curso"
        if quien in ("boton", "automatico"):                                 # el siguiente no espera: tiene el candado, así que la otra ya no vive
            if quien == "boton":
                assert cli.post("/nfl/actualizar").status_code == 202
                terminar("nfl")
            else:
                assert trabajos.correr(s, "nfl", lambda conn: {}) is not None
            assert [f["estado"] for f in filas(con, "nfl")] == ["error", "ok"]
        else:
            con.execute("UPDATE ejecuciones SET iniciada_en = now() - interval '3 minutes'")
            if quien == "estado":
                assert cli.get("/estado").json()["ejecuciones_interrumpidas"] == 1
            a = cli.get("/nfl/semana").json()["actualizacion"]
            assert a["estado"] == "error" and "interrumpida" in a["error"]
        assert estado_de(con, muerta) == "error"


def test_apagarse_a_medio_trabajo_no_espera_ni_deja_el_candado(s, con):
    with otro_proceso(s.dsn, "lanzar") as p:
        p.communicate("\n", timeout=TOPE_S)                                  # el hilo sigue detenido: apagarse no lo espera
        assert p.returncode == 0
        hasta(lambda: libre(s.dsn, 727_110), "la base suelta el candado")
    assert trabajos.correr(s, "nfl", lambda conn: {}) is not None
    assert [f["estado"] for f in filas(con, "nfl")] == ["error", "ok"]


# ------------------------------------------------------------------ quién cierra las que nadie corre
def test_solo_se_cierra_la_que_nadie_corre(base, con):
    futbol, de_nfl, de_tenis = abandonada(con, "solo_cuotas"), abandonada(con, "nfl"), abandonada(con, "tenis_calendario", "job")
    with db.bloqueo(base, 727_110):                                          # la NFL vive; el fútbol y el tenis, no
        assert repo.cerrar_huerfanas(con) == 2
        assert [estado_de(con, x) for x in (futbol, de_nfl, de_tenis)] == ["error", "en_curso", "error"]
    otra = abandonada(con, "previa_partido", "job")
    with db.bloqueo(base):                                                   # y al revés: el fútbol vive
        assert repo.cerrar_huerfanas(con) == 1
        assert [estado_de(con, x) for x in (otra, de_nfl)] == ["en_curso", "error"]
    assert repo.cerrar_huerfanas(con) == 1


def test_la_recien_creada_tiene_su_margen(con):
    abandonada(con, "nba", minutos=1)
    assert repo.cerrar_huerfanas(con) == 0


def test_revisar_no_estorba_a_quien_va_a_empezar(base, con):
    """Mirar los candados no los toma: si los tomara, el trabajo que empieza en ese momento se daría por repetido."""
    with contextlib.closing(db.conectar(base)) as c:
        repo.cerrar_huerfanas(c)                                             # sin terminar su transacción
        for clave in set(db.CANDADOS.values()):
            assert libre(base, clave)
        assert not c.execute("SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()").fetchone()


def test_un_trabajo_dado_por_muerto_fija_su_estado_al_terminar(s, con):
    """Un contenedor anterior puede cerrar una fila viva: al terminar manda el trabajo."""
    def trabajo(conn):
        repo.cerrar_interrumpidas(con, ["nfl"])
        assert filas(con, "nfl")[0]["estado"] == "error"
        return {"juegos": 5}
    trabajos.correr(s, "nfl", trabajo)
    assert [(f["estado"], f["error"], f["resumen"]) for f in filas(con, "nfl")] == [("ok", None, {"juegos": 5})]


def test_cada_tipo_que_acepta_la_base_tiene_su_candado(con):
    regla = con.execute("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname = 'ejecuciones_tipo_check'").fetchone()["d"]
    assert set(re.findall(r"'(\w+)'", regla)) == set(db.CANDADOS)
    # y dos tipos comparten candado si y solo si comparten el botón en curso (índice `ux_una_ejecucion_manual`)
    for a in db.CANDADOS:
        for b in db.CANDADOS:
            con.execute("DELETE FROM ejecuciones")
            repo.nueva_ejecucion(con, a, [], {})
            if db.CANDADOS[a] == db.CANDADOS[b]:
                with pytest.raises(psycopg.errors.UniqueViolation):
                    repo.nueva_ejecucion(con, b, [], {})
            else:
                repo.nueva_ejecucion(con, b, [], {})


# ------------------------------------------------------------------ las llamadas a proveedores llevan su corrida
def test_llamada_se_anota_en_su_ejecucion(s, con, monkeypatch):
    anotar, juntos = repo.registrador_api(s.dsn), threading.Barrier(3)

    def llama(proveedor, *_):
        juntos.wait(TOPE_S)                                                  # los tres a la mitad
        anotar(proveedor, "/x", 0, 200, None)
        juntos.wait(TOPE_S)
        return {}
    monkeypatch.setattr(Pipeline, "_etapa_alineaciones", lambda self, st: llama("api_football"))
    futbol = Pipeline(s.cfg, {}, dsn=s.dsn, registrador=anotar)
    hilos = [threading.Thread(target=f) for f in (partial(futbol.ejecutar, "solo_alineaciones"), partial(trabajos.correr, s, "nfl", partial(llama, "nflverse")),
                                                  partial(trabajos.correr, s, "nba", partial(llama, "espn")))]
    [h.start() for h in hilos]
    [h.join(TOPE_S) for h in hilos]
    anotar("odds_api", "/fuera", 1, 200, None)
    quien = {r["proveedor"]: r["tipo"] for r in con.execute("SELECT l.proveedor, e.tipo FROM llamadas_api l LEFT JOIN ejecuciones e ON e.id = l.ejecucion_id")}
    assert quien == {"api_football": "solo_alineaciones", "nflverse": "nfl", "espn": "nba", "odds_api": None}


def test_al_terminar_ya_no_se_anota_a_esa_corrida(s, con, monkeypatch):
    anotar = repo.registrador_api(s.dsn)
    monkeypatch.setattr(Pipeline, "_etapa_alineaciones", lambda self, st: {})
    Pipeline(s.cfg, {}, dsn=s.dsn, registrador=anotar).ejecutar("solo_alineaciones")
    trabajos.correr(s, "nba", lambda conn: 1 / 0)
    anotar("espn", "/x", 0, 200, None)
    assert con.execute("SELECT ejecucion_id FROM llamadas_api").fetchall() == [{"ejecucion_id": None}]


# ------------------------------------------------------------------ la API
@pytest.mark.parametrize("ruta", DEPORTES)
def test_estado_de_deporte_sobrevive_a_reinicio(cli, con, base, monkeypatch, detenido, ruta):
    pide = lambda: cli.get(f"/{ruta}/semana").json()["actualizacion"]  # noqa: E731
    assert pide() == {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}
    trabajo = detenido(resumen={"juegos": 7, "avisos": ["uno"], "epa": {2026: 3}})
    monkeypatch.setattr(DEPORTES[ruta], "actualizar", trabajo)
    r = cli.post(f"/{ruta}/actualizar")
    assert (r.status_code, r.json()) == (202, {"estado": "en_curso"})
    antes = pide()                                                           # sin esperar: la fila existe antes de contestar
    assert antes["estado"] == "en_curso" and antes["error"] is None and datetime.fromisoformat(antes["inicio"]).tzinfo
    monkeypatch.setattr(main, "_servicio", main.Servicio(cadenas={}, dsn=base))
    assert pide() == antes
    trabajo.sigue.set()
    terminar(ruta)
    listo = pide()
    assert listo == {**antes, "estado": "ok", "resumen": {"juegos": 7, "avisos": ["uno"], "epa": {"2026": 3}}}
    monkeypatch.setattr(main, "_servicio", main.Servicio(cadenas={}, dsn=base))
    assert pide() == listo
    assert [(f["estado"], f["por"]) for f in filas(con, ruta)] == [("ok", "usuario")]


@pytest.mark.parametrize("ruta", DEPORTES)
def test_dos_toques_seguidos_lanzan_uno(cli, con, monkeypatch, detenido, ruta):
    trabajo, juntos, codigos = detenido(resumen={}), threading.Barrier(2), []
    monkeypatch.setattr(DEPORTES[ruta], "actualizar", trabajo)

    def toca():
        juntos.wait(TOPE_S)
        r = cli.post(f"/{ruta}/actualizar")
        codigos.append((r.status_code, "en curso" in r.json().get("detail", "")))
    dedos = [threading.Thread(target=toca) for _ in range(2)]
    [d.start() for d in dedos]
    [d.join(TOPE_S) for d in dedos]
    assert sorted(codigos) == [(202, False), (409, True)]
    assert cli.post(f"/{ruta}/actualizar").status_code == 409
    trabajo.sigue.set()
    terminar(ruta)
    assert trabajo.veces == 1 and len(filas(con, ruta)) == 1
    assert cli.post(f"/{ruta}/actualizar").status_code == 202                # y después se puede volver a lanzar
    terminar(ruta)


def test_boton_de_futbol_no_cambia(cli, con, s, monkeypatch, detenido):
    """`POST /actualizar` contesta con su `ejecucion_id`, y un deporte corriendo no lo bloquea ni aparece como la actualización en curso."""
    monkeypatch.setattr(nfl, "actualizar", de_nfl := detenido(resumen={}))
    monkeypatch.setattr(Pipeline, "_etapa_recalculo_modulos", recalculo := detenido(resumen={"predicciones": 1}))
    assert cli.post("/nfl/actualizar").status_code == 202
    e = cli.get("/estado").json()
    assert e["ejecucion_en_curso"] is None and e["ultima_ejecucion"] is None
    r = cli.post("/actualizar/recalcular")
    assert r.status_code == 202 and list(r.json()) == ["ejecucion_id"]
    eid = r.json()["ejecucion_id"]
    assert recalculo.entro.wait(TOPE_S)
    assert cli.get("/estado").json()["ejecucion_en_curso"]["id"] == eid
    r = cli.post("/actualizar/solo_cuotas")
    assert (r.status_code, r.json()["detail"]) == (409, "Ya hay una actualización en curso")
    recalculo.sigue.set()
    terminar("futbol")
    e = cli.get(f"/ejecuciones/{eid}").json()
    assert (e["estado"], [(x["etapa"], x["estado"], x["resumen"]) for x in e["etapas"]]) == ("ok", [("recalculo_modulos", "ok", {"predicciones": 1})])
    de_nfl.sigue.set()
    terminar("nfl")
    trabajos.correr(s, "nba", lambda conn: {})
    e = cli.get("/estado").json()
    assert e["ejecucion_en_curso"] is None and e["ultima_ejecucion"]["id"] == eid


def test_boton_de_futbol_con_el_candado_ocupado_lo_dice(cli, con, base):
    """Antes contestaba 202 y la corrida que prometía terminaba en error."""
    acciones = con.execute("SELECT count(*) AS n FROM acciones_admin").fetchone()
    with db.bloqueo(base):
        r = cli.post("/actualizar/recalcular")
        terminar("futbol")
    assert (r.status_code, r.json()) == (409, {"detail": "Ya hay una actualización en curso"})
    assert filas(con, "recalcular") == [] and con.execute("SELECT count(*) AS n FROM acciones_admin").fetchone() == acciones


def test_indice_unico_cubre_job_y_manual(cli, con, s, monkeypatch, detenido):
    """El botón dos veces a la vez y una vuelta del automático encima: corre una."""
    monkeypatch.setattr(Pipeline, "_etapa_recalculo_modulos", recalculo := detenido(resumen={}))
    juntos, codigos = threading.Barrier(2), []

    def toca():
        juntos.wait(TOPE_S)
        codigos.append(cli.post("/actualizar/recalcular").status_code)
    dedos = [threading.Thread(target=toca) for _ in range(2)]
    [d.start() for d in dedos]
    [d.join(TOPE_S) for d in dedos]
    assert sorted(codigos) == [202, 409] and recalculo.entro.wait(TOPE_S)
    monkeypatch.setattr(automatico, "decidir", lambda *a: "recalcular")
    s.pipeline, s.sincronizar_presupuestos = Pipeline(s.cfg, {}, dsn=s.dsn), lambda conn: None
    assert automatico.un_paso(s) is None                                     # el automático tampoco deja fila
    recalculo.sigue.set()
    terminar("futbol")
    assert [(f["estado"], f["por"]) for f in filas(con, "recalcular")] == [("ok", "usuario")] and recalculo.veces == 1
    assert automatico.un_paso(s) == "recalcular"


def test_la_recien_creada_por_el_contenedor_anterior_se_respeta(cli, con):
    """El de antes crea su fila un instante antes de tomar el candado."""
    eid = repo.nueva_ejecucion(con, "solo_cuotas", ["cuotas"], {})
    assert cli.post("/actualizar/recalcular").status_code == 409 and estado_de(con, eid) == "en_curso"


def test_get_estado_no_escribe(cli, con, monkeypatch):
    conectar = main._conectar

    def solo_lee(dsn):
        c = conectar(dsn)
        c.read_only = True
        return c
    monkeypatch.setattr(main, "_conectar", solo_lee)
    muerta = abandonada(con, "actualizar_todo")
    for _ in range(2):
        e = cli.get("/estado")
        assert e.status_code == 200, e.text
        assert e.json()["ejecuciones_interrumpidas"] == 1 and e.json()["ejecucion_en_curso"] is None        # no apaga los botones
    assert estado_de(con, muerta) == "en_curso"                              # la cierra el automático, o el siguiente que actualice
    monkeypatch.setattr(main, "_conectar", conectar)
    monkeypatch.setattr(Pipeline, "_etapa_recalculo_modulos", lambda self, st: {})
    assert cli.post("/actualizar/recalcular").status_code == 202
    terminar("futbol")
    assert estado_de(con, muerta) == "error" and cli.get("/estado").json()["ejecuciones_interrumpidas"] == 0


# ------------------------------------------------------------------ el automático
def test_decidir_solo_espera_al_futbol(con):
    cfg, ahora = cargar(), datetime(2026, 11, 18, 13, 15, tzinfo=timezone.utc)            # 07:15 en la Ciudad de México
    for tipo in ("nfl", "nba", "tenis", "tenis_calendario", "parlays_registro"):
        con.execute("INSERT INTO ejecuciones (tipo, iniciada_en, disparada_por) VALUES (%s, %s, 'job')", (tipo, ahora - timedelta(minutes=5)))
    assert automatico.decidir(con, cfg, ahora) == "actualizar_todo"
    con.execute("INSERT INTO ejecuciones (tipo, iniciada_en, disparada_por) VALUES ('solo_cuotas', %s, 'job')", (ahora - timedelta(minutes=5),))
    assert automatico.decidir(con, cfg, ahora) is None


@pytest.fixture
def paso(s, monkeypatch):
    """`paso(tipo)` corre una vuelta del automático con ese tipo y devuelve lo que corrió, en orden: (qué, ¿con llave de paga?)."""
    hizo, fallan = [], set()
    monkeypatch.setenv("ODDS_API_KEY", "de-prueba")

    def deporte(nombre):
        def actualizar(conn, fuente, cfg, ahora, **kw):
            hizo.append((nombre, bool(getattr(fuente, "odds_key", None)), {k: "confirma" if v == conn.commit else v for k, v in kw.items()}))
            if nombre in fallan:
                raise RuntimeError("sin red")
            return {}
        return actualizar
    for nombre, modulo in DEPORTES.items():
        monkeypatch.setattr(modulo, "actualizar", deporte(nombre))
    monkeypatch.setattr(parlays_usuario, "registrar", lambda conn, cfg, dia, ahora, por: hizo.append(("parlays", False, {"por": por})) or 2)
    s.sincronizar_presupuestos = lambda conn: None
    s.pipeline = SimpleNamespace(costo_estimado=lambda t, etapas=None: {}, ejecutar=lambda t, **kw: hizo.append((t, True, {})))

    def correr(tipo, fallan_=()):
        hizo.clear()
        fallan.clear()
        fallan.update(fallan_)
        monkeypatch.setattr(automatico, "decidir", lambda *a: tipo)
        assert automatico.un_paso(s) == tipo
        return list(hizo)
    return correr


ETAPAS = {"al_terminar_etapa": "confirma"}                    # NFL y tenis se guardan por etapas; NBA, entera
SECUENCIA = {
    "actualizar_todo": [("nfl", True, ETAPAS), ("tenis", True, ETAPAS), ("parlays", False, {"por": "actualizar_todo"}), ("nba", False, {})],
    "solo_cuotas": [("nba", False, {}), ("tenis", False, {"momios": False, **ETAPAS})],
    "previa_partido": [("parlays", False, {"por": "previa_partido"})],
    "solo_alineaciones": [],
}


@pytest.mark.parametrize("tipo", SECUENCIA)
def test_el_automatico_corre_lo_mismo_que_antes(paso, con, tipo):
    assert paso(tipo) == [(tipo, True, {}), *SECUENCIA[tipo]]
    con.execute("DELETE FROM ejecuciones")                                                   # otro día
    assert paso(tipo, {"nfl", "nba", "tenis"}) == [(tipo, True, {}), *SECUENCIA[tipo]]       # uno que falla no detiene a los que siguen


def test_el_automatico_deja_fila_de_cada_trabajo(paso, con):
    paso("actualizar_todo", {"nfl"})
    paso("solo_cuotas")
    assert [(f["tipo"], f["estado"], f["por"]) for f in filas(con, *trabajos.CANDADOS)] == [
        ("nfl", "error", "job"), ("tenis", "ok", "job"), ("parlays_registro", "ok", "job"), ("nba", "ok", "job"), ("nba", "ok", "job"),
        ("tenis_calendario", "ok", "job")]
    assert filas(con, "parlays_registro")[0]["resumen"] == {"registrados": 2}


def test_el_automatico_se_salta_el_que_ya_corre(paso, base, con):
    with db.bloqueo(base, 727_110):                                          # alguien tocó el botón de la NFL
        assert [x[0] for x in paso("actualizar_todo")] == ["actualizar_todo", "tenis", "parlays", "nba"]
    assert filas(con, "nfl") == []


# ------------------------------------------------------------------ la completa del automático, con el pipeline de verdad
MURIO = "interrumpida"
COMPLETA = ["resultados_xg", "liquidacion_clv", "reajuste_modelo", "lesiones", "alineaciones", "cuotas", "recalculo_modulos"]


@pytest.fixture
def auto(s, monkeypatch):
    """Una vuelta del automático a mediodía, sin partidos: toca la completa. `hizo` es lo que corrió, en orden; en `falla` va lo que una etapa o un
    deporte hace en vez de terminar bien."""
    ahora = datetime.now(timezone.utc)
    s.cfg["zona_horaria"] = f"Etc/GMT{ahora.hour - 12:+d}"
    s.hizo, s.falla, s.sincronizar_presupuestos = [], {}, lambda conn: None

    def hace(nombre):
        def fn(*a, **k):
            s.hizo.append(nombre)
            return s.falla[nombre]() if nombre in s.falla else {}
        return fn
    for e in COMPLETA:
        monkeypatch.setattr(Pipeline, f"_etapa_{e}", hace(e))
    for nombre, modulo in DEPORTES.items():
        monkeypatch.setattr(modulo, "actualizar", hace(nombre))
    monkeypatch.setattr(parlays_usuario, "registrar", lambda *a: s.hizo.append("parlays") or 0)
    s.pipeline = Pipeline(s.cfg, {}, dsn=s.dsn)

    def vuelta(**falla):
        s.hizo.clear()
        s.falla = falla
        return automatico.un_paso(s), list(s.hizo)
    s.vuelta = vuelta
    return s


def _revienta(*a, **k):
    raise ValueError("no se pudo")


def pasan(con, minutos: int) -> None:
    con.execute("""UPDATE ejecuciones SET iniciada_en = iniciada_en - make_interval(mins => %(m)s), terminada_en = terminada_en - make_interval(mins => %(m)s)""",
                {"m": minutos})
    con.execute("UPDATE ejecucion_etapas SET iniciada_en = iniciada_en - make_interval(mins => %s)", (minutos,))


DESPUES = ["nfl", "tenis", "parlays", "nba"]


def test_huerfana_solo_se_cierra_si_su_candado_esta_libre(auto, base, con):
    de_nba, de_nfl = abandonada(con, "nba", "job"), abandonada(con, "nfl", "job")
    reciente = abandonada(con, "tenis", "job", minutos=1)
    with db.bloqueo(base, 727_110), db.bloqueo(base):                        # la NFL y el fútbol viven
        assert auto.vuelta() == (None, [])                                   # con el candado del fútbol ocupado no corre nada…
        assert [estado_de(con, x) for x in (de_nba, de_nfl, reciente)] == ["error", "en_curso", "en_curso"]    # …pero sí revisa
    assert filas(con, "actualizar_todo") == []


def test_un_paso_limpia_huerfana_y_corre_la_completa(auto, con):
    muerta = abandonada(con, "actualizar_todo", "job", minutos=1)
    assert auto.vuelta() == (None, [])                                       # recién creada: puede ser de alguien que va a tomar el candado
    pasan(con, 2)
    assert auto.vuelta() == ("actualizar_todo", COMPLETA + DESPUES)          # en la misma vuelta que la cierra
    assert estado_de(con, muerta) == "error"
    assert [f["estado"] for f in con.execute("SELECT estado FROM ejecuciones WHERE tipo = 'actualizar_todo' ORDER BY id")] == ["error", "ok"]
    assert auto.vuelta() == (None, [])


PROCESO = """
import sys, threading
from golmodel.config import cargar
from golmodel.ingesta.pipeline import ETAPAS, Pipeline
from golmodel.jobs import trabajos
from types import SimpleNamespace
def se_queda(self, st):
    print("dentro", flush=True)
    threading.Event().wait()
for e in ETAPAS["actualizar_todo"]:
    setattr(Pipeline, f"_etapa_{e}", se_queda if e == sys.argv[2] else lambda self, st: {})
cfg = cargar()
trabajos.correr_futbol(SimpleNamespace(dsn=sys.argv[1], cfg=cfg, pipeline=Pipeline(cfg, {}, dsn=sys.argv[1])), "actualizar_todo")
"""


def test_si_matan_el_proceso_la_completa_sigue_donde_iba(auto, con):
    p = subprocess.Popen([sys.executable, "-c", PROCESO, auto.dsn, "lesiones"], stdout=subprocess.PIPE, text=True,
                         env={**os.environ, "PYTHONPATH": str(RAIZ / "src")})
    try:
        assert p.stdout.readline() == "dentro\n"
        pasan(con, 60)
        assert auto.vuelta() == (None, [])                                   # tarda, pero vive
    finally:
        p.kill()
        p.communicate()
    hasta(lambda: libre(auto.dsn, 727_100), "la base suelta el candado del proceso muerto")
    assert auto.vuelta() == ("actualizar_todo", ["lesiones", "alineaciones", "cuotas", "recalculo_modulos", *DESPUES])
    assert auto.vuelta() == (None, [])


def test_pasos_posteriores_no_corren_si_fallo_el_pipeline(auto, base, con, monkeypatch):
    assert auto.vuelta(**dict.fromkeys(COMPLETA, _revienta)) == ("actualizar_todo", COMPLETA)               # terminó en error
    con.execute("DELETE FROM ejecuciones")
    assert auto.vuelta(lesiones=_revienta) == ("actualizar_todo", COMPLETA + DESPUES)                       # a medias: lo demás sí se hizo
    con.execute("DELETE FROM ejecuciones")
    monkeypatch.setattr("golmodel.ingesta.pipeline.ResolverEquipos", _revienta)
    assert auto.vuelta() == ("actualizar_todo", [])                          # ni empezó
    assert estado_de(con, filas(con, "actualizar_todo")[0]["id"]) == "error" and libre(base, 727_100)


def test_la_completa_reintenta_solo_lo_que_falto(auto, con):
    assert auto.vuelta(resultados_xg=_revienta, cuotas=_revienta) == ("actualizar_todo", COMPLETA + DESPUES)
    assert auto.vuelta() == (None, [])
    pasan(con, 16)
    # Con los resultados se vuelve a liquidar. Las cuotas, la NFL y el tenis gastan créditos: no se repiten.
    assert auto.vuelta() == ("actualizar_todo", ["resultados_xg", "liquidacion_clv", "parlays", "nba"])
    pasan(con, 16)
    assert auto.vuelta() == (None, [])
    assert [(f["etapa"], f["por"]) for f in filas(con, "actualizar_todo")][len(COMPLETA):] == [("ok", "job")] * 2


def test_el_deporte_de_paga_que_no_corrio_si_corre_con_el_reintento(auto, base, con):
    with db.bloqueo(base, 727_110):                                          # la NFL estaba ocupada
        auto.vuelta(lesiones=_revienta)
    con.execute("UPDATE ejecuciones SET estado = 'en_curso' WHERE tipo = 'tenis'")      # y el tenis murió a la mitad
    con.execute("UPDATE ejecucion_etapas SET estado = 'en_curso' WHERE ejecucion_id IN (SELECT id FROM ejecuciones WHERE tipo = 'tenis')")
    pasan(con, 16)
    assert auto.vuelta() == ("actualizar_todo", ["lesiones", *DESPUES])


def test_dos_contenedores_una_sola_completa(auto, con):
    """El otro contenedor hizo la completa entre que este decidió y tomó el candado."""
    otro = []

    def sincronizar(conn):
        auto.sincronizar_presupuestos = lambda conn: None
        otro.append(automatico.un_paso(auto))
    auto.sincronizar_presupuestos = sincronizar
    assert auto.vuelta() == (None, COMPLETA + DESPUES) and otro == ["actualizar_todo"]
    assert len({f["id"] for f in filas(con, "actualizar_todo")}) == 1 and len(filas(con, "nfl")) == len(filas(con, "tenis")) == 1


def test_con_el_contenedor_anterior_no_se_repite_lo_de_paga(auto, con):
    """El de antes crea su fila, encuentra ocupado el candado y aun así corre la NFL y el tenis."""
    def mientras():
        eid = repo.nueva_ejecucion(con, "actualizar_todo", COMPLETA, {}, "job")
        con.execute("UPDATE ejecuciones SET estado = 'error', terminada_en = now() WHERE id = %s", (eid,))
        for tipo in ("nfl", "tenis"):
            trabajos.correr(auto, tipo, lambda conn: {})
        return {}
    assert auto.vuelta(lesiones=mientras) == ("actualizar_todo", [*COMPLETA, "parlays", "nba"])
    assert len(filas(con, "nfl")) == len(filas(con, "tenis")) == 1


def test_la_fila_que_cerro_el_contenedor_anterior_termina_bien(auto, con):
    """El trabajo vivo fija su estado: no le queda el error que otro le puso mientras corría."""
    def cierra():
        assert repo.cerrar_interrumpidas(con, ["actualizar_todo"]) == 1
        return {}
    auto.vuelta(lesiones=cierra)
    assert {(f["estado"], f["etapa"], f["error"]) for f in filas(con, "actualizar_todo")} == {("ok", "ok", None)}


def test_la_semanal_va_sola_de_madrugada(auto, con, monkeypatch):
    pidio = []
    monkeypatch.setattr(Pipeline, "_etapa_reajuste_modelo", lambda self, st: pidio.append(st.semanal) or {})
    monkeypatch.setattr(automatico, "decidir", lambda *a: "calibracion_semanal")
    assert auto.vuelta() == ("calibracion_semanal", []) and pidio == [True]
    assert [(f["tipo"], f["estado"]) for f in filas(con, "actualizar_todo")] == [("actualizar_todo", "ok")]
    pasan(con, 600)
    monkeypatch.setattr(automatico, "decidir", lambda *a: "actualizar_todo")
    auto.vuelta()
    assert pidio == [True, False]                                            # la completa no se queda una hora con el candado


def test_la_ultima_actualizacion_no_se_confunde_con_la_semanal_ni_con_un_reintento(auto, cli, con, base, monkeypatch):
    """Una corrida de una sola etapa no borra de la pantalla lo que dejaron las demás: cada una sale como quedó la última vez que le tocó."""
    monkeypatch.setenv("DATABASE_URL", base)
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)

    def ultima():
        e = cli.get("/estado").json()["ultima_ejecucion"]
        d = TestClient(diag.app).get("/diag/etapas", headers={"Authorization": "Bearer " + "x" * 24}).json()
        assert d["ejecucion"] == e["id"] and [(x["etapa"], x["estado"]) for x in d["etapas"]] == [(x["etapa"], x["estado"]) for x in e["etapas"]]
        return e["id"], e["estado"], {x["etapa"]: x["estado"] for x in e["etapas"]}, {x["etapa"]: x["ejecucion_id"] for x in d["etapas"]}
    auto.vuelta(lesiones=_revienta, cuotas=_revienta)
    completa, estado, etapas, de = ultima()
    assert estado == "parcial" and list(etapas) == COMPLETA and set(de.values()) == {completa}
    pasan(con, 16)
    assert auto.vuelta()[1][0] == "lesiones"                                 # el reintento sale bien; las cuotas no se repiten
    reintento, estado, etapas, de = ultima()
    assert estado == "parcial" and list(etapas) == COMPLETA                  # su fila dice «ok», pero a la completa todavía le falta
    assert [e for e, x in etapas.items() if x == "error"] == ["cuotas"] and [e for e, x in de.items() if x == reintento] == ["lesiones"]
    with monkeypatch.context() as m:
        m.setattr(automatico, "decidir", lambda *a: automatico.SEMANAL)
        auto.vuelta(reajuste_modelo=_revienta)
    semanal, estado, etapas, de = ultima()
    assert semanal > reintento and list(etapas) == COMPLETA and [e for e, x in etapas.items() if x == "error"] == ["reajuste_modelo", "cuotas"]
    monkeypatch.setattr(automatico, "decidir", lambda *a: "actualizar_todo")
    con.execute("DELETE FROM ejecuciones")
    auto.vuelta()
    assert ultima()[1:3] == ("ok", dict.fromkeys(COMPLETA, "ok"))
    con.execute("DELETE FROM ejecuciones")
    with monkeypatch.context() as m:
        m.setattr("golmodel.ingesta.pipeline.ResolverEquipos", _revienta)
        auto.vuelta()
    assert ultima()[1] == "error"                                            # una entera que ni empezó dice lo suyo
    monkeypatch.setattr(automatico, "decidir", lambda *a: "solo_cuotas")
    auto.vuelta()
    e = cli.get("/estado").json()["ultima_ejecucion"]                        # la de cuotas sigue diciendo lo suyo
    assert e["tipo"] == "solo_cuotas" and [x["etapa"] for x in e["etapas"]] == ["cuotas", "recalculo_modulos"]


# ------------------------------------------------------------------ se corta la base a media corrida
def _corta(con):
    def fn(*a, **k):
        con.execute("""SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND objid = 727100
                       AND database = (SELECT oid FROM pg_database WHERE datname = current_database())""")
        return {}
    return fn


def test_sin_candado_la_corrida_se_detiene_y_sigue_en_la_otra_vuelta(auto, con):
    assert auto.vuelta(reajuste_modelo=_corta(con)) == ("actualizar_todo", COMPLETA[:3])        # otro podría empezar: no sigue sin candado
    f = filas(con, "actualizar_todo")
    assert {x["estado"] for x in f} == {"error"} and [x["etapa"] for x in f] == ["ok"] * 2 + ["error"] * 5
    assert all(x["error"].startswith(MURIO) for x in f[2:])
    assert auto.vuelta() == ("actualizar_todo", [*COMPLETA[2:], *DESPUES])                      # un corte no es una falla: no espera


@pytest.mark.parametrize("quien", ["automatico", "boton"])
def test_si_la_base_se_cae_la_corrida_no_estorba_mas_de_dos_minutos(auto, cli, con, admin_dsn, quien):
    nombre = con.execute("SELECT current_database() AS b").fetchone()["b"]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        def cae():
            admin.execute(f"ALTER DATABASE {nombre} ALLOW_CONNECTIONS false")
            return _corta(con)()
        try:
            assert auto.vuelta(cuotas=cae) == ("actualizar_todo", COMPLETA[:6])
        finally:
            admin.execute(f"ALTER DATABASE {nombre} ALLOW_CONNECTIONS true")
    muerta = filas(con, "actualizar_todo")[0]["id"]
    assert estado_de(con, muerta) == "en_curso"                              # sin base no se pudo cerrar
    con.execute("UPDATE ejecuciones SET iniciada_en = now() - interval '121 seconds' WHERE id = %s", (muerta,))
    if quien == "automatico":
        assert auto.vuelta()[0] == "actualizar_todo"
    else:
        assert cli.post("/actualizar/recalcular").status_code == 202
        terminar("futbol")
    assert estado_de(con, muerta) == "error"


@pytest.mark.parametrize("como", ["bien", "falla", "revienta"])
def test_el_pipeline_suelta_su_corrida_al_terminar(s, con, monkeypatch, como):
    monkeypatch.setattr(Pipeline, "_etapa_alineaciones", _revienta if como == "falla" else lambda self, st: {})
    if como == "revienta":
        monkeypatch.setattr("golmodel.ingesta.pipeline.ResolverEquipos", _revienta)
    with contextlib.suppress(ValueError):
        Pipeline(s.cfg, {}, dsn=s.dsn).ejecutar("solo_alineaciones")
    assert repo.EJECUCION_ACTUAL.get() is None
    assert [f["estado"] for f in filas(con, "solo_alineaciones")] == ["ok" if como == "bien" else "error"]
