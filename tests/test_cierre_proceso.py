"""El proceso de cierre: dos a la vez, uno que muere a la mitad, la base o el proveedor caídos y el apagado. El guion que lo relanza: test_arranque_nube.py.

Nada espera un tiempo fijo: lo que pasa «mientras contesta el proveedor» ocurre dentro del proveedor falso. Requiere PostgreSQL."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from golmodel import db, migraciones, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.proveedores.base import ErrorTransitorio
from golmodel.ingesta.proveedores.cadena import Eslabon
from golmodel.ingesta.tipos import Capacidad
from golmodel.jobs import cierre as job
from golmodel.servicios import cierre
from tests.test_cierre_job import AHORA, INICIO, _cadenas, _con_cuota_de_cierre, _cuota, _estado, _programar, conn  # noqa: F401
from tests.test_integracion import Falso, dsn  # noqa: F401

RAIZ = Path(__file__).resolve().parents[1]
TOPE_S = 60                                                  # solo se agota si algo se atoró


class Muere(BaseException):
    """El proceso se acaba ahí mismo: nadie la atrapa."""


@pytest.fixture
def proceso(dsn, conn):  # noqa: F811
    """Un proceso de cierre: su cadena usa `responder` y su reloj marca `reloj()`."""
    def nuevo(responder, reloj=lambda: AHORA) -> job.Proceso:
        return job.Proceso(cargar(), _cadenas(responder), SimpleNamespace(vaciar=lambda: None), dsn, reloj)
    return nuevo


def _sellos(dsn, partidos) -> list[list]:  # noqa: F811
    with db.conectar(dsn) as c:
        return [[f["capturada_en"] for f in c.execute("SELECT DISTINCT capturada_en FROM cuotas WHERE partido_id = %s AND tipo = 'cierre'",
                                                      (p["id"],))] for p in partidos]


def _pasa_el_reclamo(dsn) -> None:  # noqa: F811
    """Como si hubiera pasado más de `RECLAMO_S` desde el último cambio de cada fila."""
    with db.conectar(dsn) as c:
        c.execute("SET lock_timeout = '5s'")                                  # falla en vez de esperar para siempre
        c.execute("ALTER TABLE cierres_programados DISABLE TRIGGER trg_cierres_touch")
        c.execute("UPDATE cierres_programados SET actualizado_en = actualizado_en - make_interval(secs => %s)", (cierre.RECLAMO_S + 1,))
        c.execute("ALTER TABLE cierres_programados ENABLE TRIGGER trg_cierres_touch")


def _candado_libre(dsn) -> bool:  # noqa: F811
    with db.conectar(dsn) as c:
        return db.CLAVE_CIERRE not in db.candados_tomados(c)


def _a_la_vez(*tareas) -> None:
    hilos = [threading.Thread(target=t) for t in tareas]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(TOPE_S)
        assert not h.is_alive()


# ------------------------------------------------------------------ dos a la vez
def test_el_candado_del_cierre_es_solo_suyo():
    assert db.CLAVE_CIERRE == 727_120
    assert db.CLAVE_CIERRE not in {*db.CANDADOS.values(), db.CLAVE_BLOQUEO, migraciones.CANDADO}


def test_dos_workers_no_consultan_dos_veces(dsn, conn, proceso):  # noqa: F811
    partidos, consultas, vueltas, juntos = _programar(conn, 10), [], [], threading.Barrier(2)

    def responder(ext):
        consultas.append(ext)
        if len(consultas) == 1:
            juntos.wait(TOPE_S)                                              # el otro empieza su vuelta con esta a la mitad…
            juntos.wait(TOPE_S)                                              # …y la termina
        return [_cuota(ext)]

    def el_otro():
        juntos.wait(TOPE_S)
        vueltas.append(job.un_ciclo(proceso(responder)))
        juntos.wait(TOPE_S)

    _a_la_vez(lambda: vueltas.append(job.un_ciclo(proceso(responder))), el_otro)
    assert vueltas == [None, {"ok": 10, "fallido": 0, "reintentar": 0}]
    assert len(consultas) == 10 and _estado(dsn, partidos) == [("ok", 1)] * 10
    assert [len(s) for s in _sellos(dsn, partidos)] == [1] * 10
    assert job.un_ciclo(proceso(responder)) == {"ok": 0, "fallido": 0, "reintentar": 0} and len(consultas) == 10


def test_sin_el_candado_el_reclamo_basta(dsn, conn, proceso):  # noqa: F811
    """Si se corta la sesión que tenía el candado, otro proceso lo toma mientras el primero sigue a la mitad."""
    partidos, consultas, juntos = _programar(conn, 10), [], threading.Barrier(2)

    def vuelta(k):
        s = proceso(lambda ext: consultas.append(ext) or [_cuota(ext)], lambda: AHORA + timedelta(seconds=k))
        with contextlib.closing(db.conectar(dsn)) as c:
            juntos.wait(TOPE_S)
            cierre.procesar_pendientes(c, s.cfg, s.cadenas, s.reloj, al_terminar_etapa=c.commit)

    _a_la_vez(lambda: vuelta(0), lambda: vuelta(1))
    assert len(consultas) == 10 and _estado(dsn, partidos) == [("ok", 1)] * 10
    assert [len(s) for s in _sellos(dsn, partidos)] == [1] * 10


def test_si_muere_la_sesion_del_candado_otro_lo_toma(dsn, conn, proceso):  # noqa: F811
    _programar(conn, 1)
    s = proceso(lambda ext: [_cuota(ext)])
    with pytest.raises(psycopg.OperationalError), db.bloqueo(dsn, db.CLAVE_CIERRE) as otro:         # al soltarlo descubre que ya no lo tenía
        assert job.un_ciclo(s) is None
        conn.execute("SELECT pg_terminate_backend(%s, 5000)", (otro.info.backend_pid,))
        assert job.un_ciclo(s)["ok"] == 1


@pytest.mark.parametrize("la_otra,la_lenta,estado,sello", [
    ("cuota", "cuota", ("ok", 2), "otra"), ("vacia", "cuota", ("ok", 2), "lenta"), ("vacia", "vacia", ("pendiente", 2), None)])
def test_si_otra_vuelta_retoma_el_cierre_queda_un_solo_sello(dsn, conn, proceso, la_otra, la_lenta, estado, sello):  # noqa: F811
    """La que tardó de más contesta cuando la otra ya terminó. Una cuota ya pagada no se tira si es la única."""
    partidos, horas = _programar(conn, 1), {"lenta": AHORA, "otra": AHORA + timedelta(minutes=2)}
    datos = {"cuota": lambda ext: [_cuota(ext)], "vacia": lambda ext: []}

    def lenta(ext):
        _pasa_el_reclamo(dsn)
        with contextlib.closing(db.conectar(dsn)) as c:
            s = proceso(datos[la_otra], lambda: horas["otra"])
            cierre.procesar_pendientes(c, s.cfg, s.cadenas, s.reloj, al_terminar_etapa=c.commit)
        return datos[la_lenta](ext)

    assert job.un_ciclo(proceso(lenta, lambda: horas["lenta"])) == {"ok": int(sello == "lenta"), "fallido": 0, "reintentar": 0}
    assert _estado(dsn, partidos) == [estado] and _sellos(dsn, partidos) == [[horas[sello]] if sello else []]


# ------------------------------------------------------------------ la base
def test_ciclo_sobrevive_a_fallo_de_conexion(dsn, conn, proceso, monkeypatch, caplog):  # noqa: F811
    partidos, real, veces = _programar(conn, 1), db.conectar, []

    def conectar(*a, **k):
        veces.append(1)
        if len(veces) <= 2:                                                  # la del candado en una vuelta y…
            raise psycopg.OperationalError("la base no contesta")
        if len(veces) == 4:                                                  # …la de trabajo en la siguiente
            raise psycopg.OperationalError("la base no contesta")
        return real(*a, **k)

    s = proceso(lambda ext: [_cuota(ext)])
    monkeypatch.setattr(db, "conectar", conectar)
    assert [job.un_ciclo(s) for _ in range(3)] == [None] * 3 and "la base no contesta" in caplog.text
    assert job.un_ciclo(s)["ok"] == 1 and _estado(dsn, partidos) == [("ok", 1)]


def test_no_bloquea_filas_mientras_consulta_al_proveedor(dsn, conn, proceso):  # noqa: F811
    """Mientras contesta, el recálculo puede mover cualquier cierre, y los que ya terminaron están guardados."""
    partidos, guardados = _programar(conn, 3), []

    def responder(ext):
        with db.conectar(dsn) as c:
            c.execute("SET lock_timeout = '1s'")
            assert c.execute("UPDATE cierres_programados SET programado_para = programado_para").rowcount == 3
            c.execute("UPDATE alias_pendientes SET resuelto = resuelto")
        guardados.append(sum(_con_cuota_de_cierre(dsn, partidos)))
        return [_cuota(ext)]

    assert job.un_ciclo(proceso(responder))["ok"] == 3 and guardados == [0, 1, 2]


def test_un_cierre_que_usa_el_recalculo_no_detiene_a_los_demas(dsn, conn, proceso):  # noqa: F811
    partidos = _programar(conn, 3)
    s = replace(proceso(lambda ext: [_cuota(ext)]), dsn=make_conninfo(dsn, options="-c lock_timeout=5s"))      # si la esperara, la vuelta fallaría
    conn.execute("UPDATE cierres_programados SET programado_para = programado_para WHERE partido_id = %s", (partidos[0]["id"],))
    assert job.un_ciclo(s)["ok"] == 2 and _estado(dsn, partidos) == [("pendiente", 0), ("ok", 1), ("ok", 1)]
    conn.commit()
    assert job.un_ciclo(s)["ok"] == 1


# ------------------------------------------------------------------ la hora del sello
def test_el_sello_es_la_hora_de_su_respuesta(dsn, conn, proceso):  # noqa: F811
    partidos, hora = _programar(conn, 3), [AHORA]

    def responder(ext):
        hora[0] += timedelta(seconds=40)
        return [_cuota(ext)]

    assert job.un_ciclo(proceso(responder, lambda: hora[0]))["ok"] == 3
    assert _sellos(dsn, partidos) == [[AHORA + timedelta(seconds=40 * k)] for k in (1, 2, 3)]


def test_una_respuesta_que_llega_con_el_partido_empezado_no_se_guarda(dsn, conn, proceso):  # noqa: F811
    """Se pierde esa; la anterior queda y la siguiente ni se consulta: su partido también empezó."""
    partidos, hora, consultas = _programar(conn, 3), [AHORA], []

    def responder(ext):
        consultas.append(ext)
        if len(consultas) == 2:
            hora[0] = INICIO + timedelta(seconds=61)
        return [_cuota(ext)]

    s = proceso(responder, lambda: hora[0])
    assert job.un_ciclo(s) == {"ok": 1, "fallido": 0, "reintentar": 1}
    assert len(consultas) == 2 and _con_cuota_de_cierre(dsn, partidos) == [1, 0, 0]
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 1), ("pendiente", 0)]


# ------------------------------------------------------------------ el proceso muere entre reclamar y guardar
def test_si_muere_a_la_mitad_otra_vuelta_lo_retoma(dsn, conn, proceso):  # noqa: F811
    partidos, consultas = _programar(conn, 3), []

    def muere_en_el_segundo(ext):
        consultas.append(ext)
        if ext == partidos[1]["odds_api_id"]:
            raise Muere
        return [_cuota(ext)]

    with pytest.raises(Muere):
        job.un_ciclo(proceso(muere_en_el_segundo))
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 1), ("pendiente", 0)]                # lo ya tomado queda y el intento cuenta
    assert _candado_libre(dsn)
    s = proceso(lambda ext: consultas.append(ext) or [_cuota(ext)])
    assert job.un_ciclo(s)["ok"] == 1 and _estado(dsn, partidos)[1:] == [("pendiente", 1), ("ok", 1)]        # el reclamado todavía se respeta
    _pasa_el_reclamo(dsn)
    assert job.un_ciclo(s)["ok"] == 1 and _estado(dsn, partidos) == [("ok", 1), ("ok", 2), ("ok", 1)]
    assert len(consultas) == 4
    assert {f["ultimo_error"] for f in conn.execute("SELECT ultimo_error FROM cierres_programados")} == {None}


def test_uno_que_siempre_mata_al_proceso_no_gasta_mas_que_sus_intentos(dsn, conn, proceso):  # noqa: F811
    partidos, consultas, tope = _programar(conn, 1), [], cargar()["cierre"]["reintentos"]

    def muere(ext):
        consultas.append(ext)
        raise Muere

    for _ in range(tope):
        with pytest.raises(Muere):
            job.un_ciclo(proceso(muere))
        _pasa_el_reclamo(dsn)
    assert job.un_ciclo(proceso(muere)) == {"ok": 0, "fallido": 0, "reintentar": 0}
    assert len(consultas) == tope and _estado(dsn, partidos) == [("pendiente", tope)]


# ------------------------------------------------------------------ el proveedor
def test_una_falla_breve_del_proveedor_no_se_lleva_los_cierres_de_la_hora(dsn, conn, proceso):  # noqa: F811
    """La tercera falla seguida lo pausa 15 minutos: en una misma vuelta no se llega a ella."""
    partidos, minuto, consultas = _programar(conn, 10), [0], []

    def responder(ext):
        consultas.append(ext)
        if minuto[0] == 0:
            raise ErrorTransitorio("odds_api", "HTTP 503")
        return [_cuota(ext)]

    s = proceso(responder, lambda: AHORA + timedelta(minutes=minuto[0]))
    interruptor = s.cadenas[Capacidad.CUOTAS_CIERRE].interruptor
    interruptor.reloj = s.reloj
    assert job.un_ciclo(s) == {"ok": 0, "fallido": 0, "reintentar": 2} and len(consultas) == 2
    assert interruptor.estado() == {} and _estado(dsn, partidos) == [("pendiente", 1)] * 2 + [("pendiente", 0)] * 8
    minuto[0] = 1
    assert job.un_ciclo(s)["ok"] == 10 and _estado(dsn, partidos) == [("ok", 2)] * 2 + [("ok", 1)] * 8


def test_los_partidos_que_dan_error_no_les_quitan_el_turno_a_los_demas(dsn, conn, proceso):  # noqa: F811
    partidos = _programar(conn, 6)
    malos = {p["odds_api_id"] for p in partidos[:2]}

    def responder(ext):
        if ext in malos:
            raise ErrorTransitorio("odds_api", "HTTP 500")
        return [_cuota(ext)]

    s = proceso(responder)
    assert job.un_ciclo(s) == {"ok": 0, "fallido": 0, "reintentar": 2}
    assert job.un_ciclo(s) == {"ok": 4, "fallido": 0, "reintentar": 2}


def test_si_el_respaldo_da_la_cuota_no_cuenta_como_falla(dsn, conn, proceso):  # noqa: F811
    """El primero de la cadena está caído y el segundo contesta: la vuelta no se corta. Cuando tampoco contesta el segundo, sí."""
    partidos, consultas = _programar(conn, 8), []
    sin_respaldo = {p["odds_api_id"] for p in partidos[5:]}

    def respaldo(ext):
        consultas.append(ext)
        if ext in sin_respaldo:
            raise ErrorTransitorio("api_football", "HTTP 503")
        return [_cuota(ext)]

    def caido(ext):
        raise ErrorTransitorio("odds_api", "HTTP 503")

    s = proceso(caido)
    segundo = Falso("api_football", {Capacidad.CUOTAS_CIERRE}, lambda sol: respaldo(sol.ids_partido["odds_api"]))
    s.cadenas[Capacidad.CUOTAS_CIERRE].eslabones.append(Eslabon(segundo))
    assert job.un_ciclo(s) == {"ok": 5, "fallido": 0, "reintentar": 2} and len(consultas) == 7
    assert _estado(dsn, partidos) == [("ok", 1)] * 5 + [("pendiente", 1)] * 2 + [("pendiente", 0)]


# ------------------------------------------------------------------ apagarse
GUION = """
import sys, threading
from types import SimpleNamespace
from golmodel import repositorio as repo
from golmodel.config import cargar
from golmodel.jobs import cierre as job
from tests.test_cierre_job import AHORA, _cadenas, _cuota
dsn, forma = sys.argv[1:]
reg = repo.registrador_api(dsn)
def responder(ext):
    reg._no_antes_de = float("inf")                     # un corte: las llamadas se quedan en la cola
    reg("odds_api", "/x", 2, 200, 90)
    print("dentro", flush=True)
    if forma == "mudo":
        threading.Event().wait()
    sys.stdin.readline()
    if forma == "vuelve":
        reg._no_antes_de = 0.0
    return [_cuota(ext)]
job.PLAZO_APAGADO_S = 1 if forma == "mudo" else 20
job.preparar = lambda: job.Proceso(cargar(), _cadenas(responder), reg, dsn, lambda: AHORA)
job.main()
"""


@contextlib.contextmanager
def otro_proceso(dsn, forma):  # noqa: F811
    """El proceso de verdad, detenido a la mitad de su primera consulta y ya avisado de que se apague."""
    p = subprocess.Popen([sys.executable, "-c", GUION, dsn, forma], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         cwd=RAIZ, env={**os.environ, "PYTHONPATH": f"{RAIZ / 'src'}:{RAIZ}"})
    try:
        assert p.stdout.readline() == "dentro\n", p.stderr.read()
        p.send_signal(signal.SIGTERM)
        yield p
    finally:
        p.kill()
        p.communicate()


@pytest.mark.parametrize("forma", ["vuelve", "caida"])
def test_al_apagarse_guarda_el_que_va_a_la_mitad_y_no_pierde_la_cola(dsn, conn, forma):  # noqa: F811
    partidos = _programar(conn, 2)
    conn.execute("DELETE FROM llamadas_api")
    conn.commit()
    with otro_proceso(dsn, forma) as p:
        _, registro = p.communicate("\n", timeout=TOPE_S)
        assert p.returncode == 0, registro
    assert _estado(dsn, partidos) == [("ok", 1), ("pendiente", 0)] and _candado_libre(dsn)          # el otro queda libre para el contenedor nuevo
    en_base = [f["costo"] for f in conn.execute("SELECT costo FROM llamadas_api")]
    assert en_base == ([2] if forma == "vuelve" else [])
    assert ("sin anotar en la base esta llamada: odds_api /x, costo 2" in registro) == (forma == "caida")


def test_al_apagarse_no_espera_para_siempre_al_proveedor(dsn, conn):  # noqa: F811
    """El guion repite el aviso cada segundo: el plazo se cuenta desde el primero."""
    partidos, limite = _programar(conn, 2), time.monotonic() + TOPE_S
    with otro_proceso(dsn, "mudo") as p:
        while p.poll() is None and time.monotonic() < limite:
            p.send_signal(signal.SIGTERM)
            time.sleep(0.1)
        assert p.poll() is not None                                          # terminó con los avisos todavía llegando
        _, registro = p.communicate(timeout=TOPE_S)
        assert p.returncode in (1, -signal.SIGTERM), registro               # el segundo: un aviso llegó cuando ya había terminado su trabajo
        assert "sin esperar a que conteste el proveedor" in registro and "/x, costo 2" in registro
    assert _estado(dsn, partidos) == [("pendiente", 1), ("pendiente", 0)] and _candado_libre(dsn)


# ------------------------------------------------------------------ memoria
_AL_ARRANCAR = """
import os, sys
from datetime import datetime
from golmodel import db, repositorio as repo
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.tipos import CuotaExterna
from golmodel.jobs import cierre as job

dsn, ahora = sys.argv[1], datetime.fromisoformat(sys.argv[2])
pesados = lambda: sorted({"pandas", "numpy", "scipy"} & sys.modules.keys())
"""


def _en_otro_proceso(dsn, codigo: str) -> list[str]:  # noqa: F811
    """Corre `codigo` en un Python recién abierto: en este ya está todo cargado. Devuelve lo que imprimió."""
    r = subprocess.run([sys.executable, "-c", _AL_ARRANCAR + codigo, dsn, AHORA.isoformat()], cwd=RAIZ, capture_output=True, text=True,
                       timeout=TOPE_S, env=os.environ | {"PYTHONPATH": str(RAIZ / "src"), "DATABASE_URL": dsn, "ODDS_API_KEY": "x"})
    assert r.returncode == 0, r.stderr[-3000:]
    return r.stdout.splitlines()


def test_las_vueltas_de_cierre_no_cargan_pandas(dsn, conn):  # noqa: F811
    """Con las cadenas de verdad y cuotas guardadas, no solo al importar."""
    partidos = _programar(conn, 2)
    assert _en_otro_proceso(dsn, """
OddsApi.obtener = lambda self, s: [CuotaExterna("odds_api", "pinnacle", "1X2:1", 2.1, "cierre", ahora, "Local", "Visita", ahora,
                                                id_partido_externo=s.ids_partido["odds_api"])]
p = job.preparar()
p = job.Proceso(p.cfg, p.cadenas, p.registrador, dsn, lambda: ahora)
print([job.un_ciclo(p)["ok"] for _ in range(3)], pesados())
job._despedirse(p.registrador)
""") == ["[2, 0, 0] []"]
    assert _con_cuota_de_cierre(dsn, partidos) == [1, 1]


@pytest.mark.parametrize("llamada,sale", [
    ("repo.historial(c)[['goles_local', 'inicio']].dtypes.astype(str).tolist()", "['float64', 'datetime64[us, UTC]']"),
    ("repo.historial(c, ahora.replace(year=1990)).shape", "(0, 12)"),
    ("repo.cuotas_vigentes(c, pid)['cuota'].tolist()", "[2.0]"), ("repo.cuotas_vigentes(c, 0).empty", "True"),
    ("repo.cuotas_cierre(c, pid)['cuota'].tolist()", "[1.9]"), ("repo.cuotas_cierre(c, 0).empty", "True")])
def test_las_consultas_que_dan_una_tabla_cargan_lo_suyo(dsn, conn, llamada, sale):  # noqa: F811
    """Cada una es la primera en usarlo dentro de su proceso."""
    [p] = _programar(conn, 1)
    for cuota, tipo in ((2.0, "actual"), (1.9, "cierre")):
        repo.insertar_cuotas(conn, p["id"], repo.casa_id(conn, "pinnacle"), [("1X2:1", cuota)], tipo, "odds_api", AHORA)
    conn.commit()
    assert _en_otro_proceso(dsn, f"""
pid = {p["id"]}
print(pesados())
with db.conectar(dsn) as c:
    print({llamada})
""") == ["[]", sale]
