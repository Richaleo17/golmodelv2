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

from golmodel import db, migraciones, repositorio as repo
from golmodel.api import main
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.jobs import automatico, trabajos
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import parlays_usuario, vistas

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
        assert vistas.limpiar_huerfanas(con) == 2
        assert [estado_de(con, x) for x in (futbol, de_nfl, de_tenis)] == ["error", "en_curso", "error"]
    otra = abandonada(con, "previa_partido", "job")
    with db.bloqueo(base):                                                   # y al revés: el fútbol vive
        assert vistas.limpiar_huerfanas(con) == 1
        assert [estado_de(con, x) for x in (otra, de_nfl)] == ["en_curso", "error"]
    assert vistas.limpiar_huerfanas(con) == 1


def test_la_recien_creada_tiene_su_margen(con):
    abandonada(con, "nba", minutos=1)
    assert vistas.limpiar_huerfanas(con) == 0


def test_revisar_no_estorba_a_quien_va_a_empezar(base, con):
    """Mirar los candados no los toma: si los tomara, el trabajo que empieza en ese momento se daría por repetido."""
    with contextlib.closing(db.conectar(base)) as c:
        vistas.limpiar_huerfanas(c)                                          # sin terminar su transacción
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


def test_boton_de_futbol_con_el_candado_ocupado_cierra_su_fila(cli, con, base):
    with db.bloqueo(base):
        eid = cli.post("/actualizar/recalcular").json()["ejecucion_id"]
        terminar("futbol")
    assert estado_de(con, eid) == "error"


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
    s.pipeline = SimpleNamespace(costo_estimado=lambda t: {}, ejecutar=lambda t, ejecucion_id: hizo.append((t, True, {})))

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
def test_el_automatico_corre_lo_mismo_que_antes(paso, tipo):
    assert paso(tipo) == [(tipo, True, {}), *SECUENCIA[tipo]]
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
