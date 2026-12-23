"""Señal de vida de los procesos, cierres atrasados, memoria y tamaño de la base (`servicios/salud.py`, `repositorio.py::latido`).

Los avisos se piden a `vistas.estado`, que es de donde los toma la pantalla."""
from __future__ import annotations

import contextlib
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.api import lector
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline
from golmodel.jobs import automatico, cierre as job
from golmodel.servicios import salud, vistas
from tests.test_cierre_job import AHORA, _cadenas, _cuota, _programar, conn  # noqa: F401
from tests.test_integracion import dsn  # noqa: F401
from tests.test_trabajos import COMPLETA, DESPUES, auto, base, cli, con, s, terminar  # noqa: F401
from tests.test_usuarios_acceso import LECTOR, _h, api_bd  # noqa: F401


def _hace(c, proceso: str, minutos: float, detalle: dict | None = None) -> None:
    c.execute("UPDATE latidos SET ultimo = now() - make_interval(secs => %s), detalle = %s WHERE proceso = %s",
              (minutos * 60, None if detalle is None else psycopg.types.json.Jsonb(detalle), proceso))


def _edad(c, proceso: str) -> float:
    return c.execute("SELECT extract(epoch FROM clock_timestamp() - ultimo)::float8 AS s FROM latidos WHERE proceso = %s", (proceso,)).fetchone()["s"]


def _senal(c, cfg=None, **kw) -> list[str]:
    """Los avisos de procesos sin señal."""
    return [a for a in vistas.estado(c, cfg or cargar(), datetime.now(timezone.utc), **kw)["alertas"] if "señal de vida" in a]


@pytest.fixture
def quieto(con):  # noqa: F811
    """Los dos procesos llevan una hora sin latir."""
    for p in repo.PROCESOS:
        _hace(con, p, 60)
    yield con
    for p in repo.PROCESOS:
        _hace(con, p, 0)


# ------------------------------------------------------------------ quién late
def _proceso(dsn, responder) -> job.Proceso:  # noqa: F811
    return job.Proceso(cargar(), _cadenas(responder), SimpleNamespace(vaciar=lambda: None), dsn, lambda: AHORA)


def test_cierre_y_auto_dejan_latido(dsn, conn, auto, con, monkeypatch):  # noqa: F811
    """El de cierre, en cada vuelta y con cada cierre. El automático, en cada vuelta y al empezar y terminar cada etapa y cada deporte."""
    _programar(conn, 2)
    durante = []

    def responder(ext):
        with db.conectar(dsn) as c:
            durante.append(_edad(c, "cierre"))                               # ya confirmado: lo ve otra conexión
            _hace(c, "cierre", 60)
        return [_cuota(ext)]
    _hace(conn, "cierre", 60)
    conn.commit()
    assert job.un_ciclo(_proceso(dsn, responder))["ok"] == 2
    assert len(durante) == 2 and max(durante) < 5 and _edad(conn, "cierre") < 5

    latidos, real = [], repo.latido
    monkeypatch.setattr(repo, "latido", lambda c, p, detalle=None: latidos.append((p, bool(detalle))) or real(c, p, detalle))
    adentro = []

    def mira():
        with contextlib.closing(db.conectar(auto.dsn)) as c:
            adentro.append((_edad(c, "auto"), repo.latidos(c)["auto"]["detalle"]))
        return {}
    _hace(con, "auto", 60)
    assert auto.vuelta(lesiones=mira) == ("actualizar_todo", COMPLETA + DESPUES)
    assert latidos == [("auto", False)] + [("auto", True), ("auto", False)] * len(COMPLETA + DESPUES)
    [(edad, detalle)] = adentro
    assert edad < 5 and detalle["ejecucion"] and _edad(con, "auto") < 5 and repo.latidos(con)["auto"]["detalle"] is None


def test_la_vuelta_sin_nada_que_hacer_tambien_late(quieto, s, dsn, conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(automatico, "decidir", lambda *a: None)
    s.registrador = None
    assert automatico.un_paso(s) is None and _edad(quieto, "auto") < 5
    _hace(conn, "cierre", 60)
    conn.commit()
    assert job.un_ciclo(_proceso(dsn, lambda ext: [])) == {"ok": 0, "fallido": 0, "reintentar": 0} and _edad(conn, "cierre") < 5


def test_el_que_espera_el_candado_del_cierre_esta_vivo(dsn, conn):  # noqa: F811
    _hace(conn, "cierre", 60)
    conn.commit()
    with db.bloqueo(dsn, db.CLAVE_CIERRE):
        assert job.un_ciclo(_proceso(dsn, lambda ext: [])) is None
    assert _edad(conn, "cierre") < 5


def test_el_boton_no_late_por_el_automatico(cli, quieto, monkeypatch):  # noqa: F811
    monkeypatch.setattr(Pipeline, "_etapa_recalculo_modulos", lambda self, st: {})
    assert cli.post("/actualizar/recalcular").status_code == 202
    terminar("futbol")
    assert _edad(quieto, "auto") > 3000


# ------------------------------------------------------------------ un latido no estorba
def test_un_latido_no_frena_ni_tumba_a_quien_late(base, con, caplog):  # noqa: F811
    """Con la fila ocupada se rinde en un segundo y lo que hacía quien late se guarda igual; sin conexión, solo queda en el registro."""
    with contextlib.closing(db.conectar(base)) as otro, contextlib.closing(db.conectar(base)) as c:
        _hace(otro, "auto", 60)                                              # la tiene sin confirmar
        eid = repo.nueva_ejecucion(c, "recalcular", ["cierre"], {})
        antes = time.monotonic()
        repo.latido(c, "auto")
        assert time.monotonic() - antes < 5 and "latido" in caplog.text
        c.commit()
        assert repo.estado_de(con, eid) == "en_curso"
        assert c.execute("SELECT current_setting('lock_timeout') AS v").fetchone()["v"] == "0"
        otro.rollback()
        c.close()
        caplog.clear()
        repo.latido(c, "auto")
        assert "latido" in caplog.text


def test_los_latidos_no_agrandan_la_base(base):  # noqa: F811
    """Se escribe siempre la misma fila: unos 3,500 al día."""
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        for k in range(600):
            repo.latido(c, "auto", {"ejecucion": k})
        r = c.execute("SELECT (SELECT count(*) FROM latidos) AS filas, pg_total_relation_size('latidos') AS bytes").fetchone()
        repo.latido(c, "auto")
    assert r["filas"] == 2 and r["bytes"] <= 128 * 1024


# ------------------------------------------------------------------ los avisos
def test_alerta_distingue_corrida_larga_de_proceso_muerto(quieto):
    """Una corrida de una hora con su latido reciente, o la calibración semanal, que pasa una hora en la misma etapa, no son una alarma."""
    umbral = cargar()["salud"]["umbral_min"]
    eid = repo.nueva_ejecucion(quieto, "actualizar_todo", COMPLETA, {}, "job")
    quieto.execute("UPDATE ejecuciones SET iniciada_en = now() - interval '60 minutes' WHERE id = %s", (eid,))
    _hace(quieto, "cierre", 1)
    for minutos, detalle in ((1, None), (1, {"ejecucion": eid}), (70, {"ejecucion": eid})):
        _hace(quieto, "auto", minutos, detalle)
        assert _senal(quieto) == []
    for minutos, detalle in ((umbral["auto"] + 1, None), (umbral["auto_en_etapa"] + 1, {"ejecucion": eid})):
        _hace(quieto, "auto", minutos, detalle)
        assert _senal(quieto) == [f"El hilo de actualizaciones automáticas no da señal de vida desde hace {minutos} min."]
        assert _senal(quieto, procesos=[repo.CIERRE]) == []                  # en local ese hilo no corre: no se le espera
    _hace(quieto, "auto", umbral["auto"] - 1)
    assert _senal(quieto) == []
    _hace(quieto, "cierre", umbral["cierre"] + 1)
    e = vistas.estado(quieto, cargar(), datetime.now(timezone.utc))
    assert [(t["proceso"], t["minutos"]) for t in e["trabajos_atrasados"]] == [("cierre", umbral["cierre"] + 1)] and len(_senal(quieto)) == 1
    quieto.execute("DELETE FROM latidos WHERE proceso = 'cierre'")
    assert _senal(quieto) == ["El proceso de cuotas de cierre no ha dado señal de vida."]
    repo.latido(quieto, repo.CIERRE)
    assert _senal(quieto) == []


def test_al_desplegar_no_hay_alarma(base, con):  # noqa: F811
    """La migración deja la primera señal: el contenedor anterior sigue vivo y no late, y el nuevo tarda en empezar."""
    con.execute("DROP TABLE latidos")
    sql = next(migraciones.DIRECTORIO.glob("030_*.sql")).read_text()
    con.execute(sql)
    assert {p: f["detalle"] for p, f in repo.latidos(con).items()} == {"cierre": None, "auto": None} and _senal(con) == []
    _hace(con, "auto", 60)
    con.execute(sql)                                                         # repetirla no borra lo que ya se sabía
    assert _edad(con, "auto") > 3000
    _hace(con, "auto", 0)


def test_solo_se_espera_al_automatico_donde_corre(monkeypatch):
    for v in ("RENDER", "GOLMODEL_AUTO"):
        monkeypatch.delenv(v, raising=False)
    assert automatico.vigilados() == ("cierre",)
    for env, esperado in (({"RENDER": "true"}, True), ({"GOLMODEL_AUTO": "1"}, True), ({"RENDER": "true", "GOLMODEL_AUTO": "0"}, False)):
        with monkeypatch.context() as m:
            for k, v in env.items():
                m.setenv(k, v)
            assert ("auto" in automatico.vigilados()) is esperado


def test_cierres_atrasados_se_cuentan(dsn, conn):  # noqa: F811
    """Los que siguen pendientes pasado el margen. No cuentan el que apenas toca, el ya tomado, el agotado, el de un partido que no se juega ni el viejo."""
    cfg, ahora = cargar(), datetime.now(timezone.utc)
    margen = cfg["salud"]["umbral_min"]["cierre"]
    ids = [p["id"] for p in _programar(conn, 8)]
    casos = [(margen + 1, 0, "pendiente", "programado"), (600, -595, "pendiente", "finalizado"), (margen - 1, 1, "pendiente", "programado"),
             (margen + 1, 0, "ok", "programado"), (margen + 1, 0, "fallido", "programado"), (margen + 1, 0, "pendiente", "pospuesto"),
             (margen + 1, 0, "pendiente", "cancelado"), (26 * 60, -26 * 60 + 5, "pendiente", "programado")]
    for pid, (hace, inicia, estado, partido) in zip(ids, casos):
        conn.execute("UPDATE partidos SET inicio = %s, estado = %s, goles_local = %s, goles_visitante = %s WHERE id = %s",
                     (ahora + timedelta(minutes=inicia), partido, *((1, 0) if partido == "finalizado" else (None, None)), pid))
        conn.execute("UPDATE cierres_programados SET programado_para = %s, estado = %s WHERE partido_id = %s", (ahora - timedelta(minutes=hace), estado, pid))
    e = vistas.estado(conn, cfg, ahora)
    avisos = [a for a in e["alertas"] if "cierre sin tomar" in a]
    assert e["cierres_atrasados"] == 2 and avisos == ["2 cuotas de cierre sin tomar a su hora en el último día."]
    conn.execute("UPDATE cierres_programados SET estado = 'ok' WHERE partido_id = %s", (ids[0],))
    [aviso] = [a for a in vistas.estado(conn, cfg, ahora)["alertas"] if "cierre sin tomar" in a]
    assert aviso.startswith("1 cuota de cierre") and lector.frase(aviso) == aviso


# ------------------------------------------------------------------ memoria y tamaño
def test_estado_reporta_memoria_y_bd(con):  # noqa: F811
    cfg = cargar()

    def estado():
        e = vistas.estado(con, cfg, datetime.now(timezone.utc))
        return e, [a for a in e["alertas"] if "memoria al" in a]
    e, avisos = estado()
    assert e["memoria"]["usada_mb"] > 0 and e["bd_mb"] > 0 and avisos == []
    cfg["salud"]["memoria_mb"] = 1
    e, avisos = estado()
    assert e["memoria"]["limite_mb"] == 1 and e["memoria"]["pct"] > 100
    assert len(avisos) == 1 and lector.frase(avisos[0]) == avisos[0]
    cfg["salud"]["memoria_mb"] = 10**6
    assert estado()[1] == []


MB = 2**20
CGROUP = {
    "v2": {"memory.current": f"{430 * MB}\n", "memory.max": f"{512 * MB}\n", "memory.stat": f"anon 1\ninactive_file {30 * MB}\nactive_file 2\n"},
    "v1": {"memory/memory.usage_in_bytes": f"{430 * MB}\n", "memory/memory.limit_in_bytes": f"{512 * MB}\n",
           "memory/memory.stat": f"inactive_file 5\ntotal_inactive_file {30 * MB}\n"},
}
SIN_TOPE = {"v2": ("memory.max", "max\n"), "v1": ("memory/memory.limit_in_bytes", "9223372036854771712\n")}


@pytest.mark.parametrize("version", CGROUP)
def test_la_memoria_es_la_del_contenedor(tmp_path, version):
    """La que cuenta contra su límite: sin lo que el sistema guarda de archivos leídos, que se suelta solo."""
    for nombre, texto in CGROUP[version].items():
        (tmp_path / nombre).parent.mkdir(exist_ok=True)
        (tmp_path / nombre).write_text(texto)
    cfg = cargar()
    assert salud.memoria(cfg, tmp_path) == {"usada_mb": 400, "limite_mb": 512, "pct": 78, "de": "contenedor"}
    cfg["salud"]["memoria_mb"] = 420                                         # la configuración manda
    assert salud.memoria(cfg, tmp_path)["pct"] == 95
    archivo, texto = SIN_TOPE[version]
    (tmp_path / archivo).write_text(texto)
    assert salud.memoria(cargar(), tmp_path) == {"usada_mb": 400, "limite_mb": None, "pct": None, "de": "contenedor"}


def test_sin_contenedor_la_memoria_es_la_del_proceso(tmp_path):
    (tmp_path / "status").write_text("Name:\tuvicorn\nVmHWM:\t  999999 kB\nVmRSS:\t  204800 kB\n")
    assert salud.memoria(cargar(), tmp_path, tmp_path / "status") == {"usada_mb": 200, "limite_mb": None, "pct": None, "de": "proceso"}
    m = salud.memoria(cargar(), tmp_path, tmp_path / "no-existe")
    assert m["usada_mb"] > 0 and m["de"] == "proceso"


# ------------------------------------------------------------------ la API
def test_salud_trabajos_pide_sesion_y_la_sonda_no_se_entera(api_bd):  # noqa: F811
    cli, c = api_bd
    assert cli.get("/salud/trabajos").status_code == 401
    ses = _h(cli.post("/auth/login", json={"clave": LECTOR}).json()["token"])
    r = cli.get("/salud/trabajos", headers=ses).json()
    assert r["ok"] is True and [(t["proceso"], t["atrasado"]) for t in r["trabajos"]] == [("cierre", False)] and r["cierres_atrasados"] == 0
    _hace(c, "cierre", 60)
    c.commit()
    r = cli.get("/salud/trabajos", headers=ses)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["trabajos"][0]["minutos"] == 60
    c.execute("DROP TABLE latidos")
    c.commit()
    assert (cli.get("/salud").json(), cli.get("/_stcore/health").json()) == ({"ok": True}, "ok")


def test_el_lector_ve_los_avisos_de_salud(api_bd):  # noqa: F811
    cli, c = api_bd
    _hace(c, "cierre", 60)
    c.commit()
    e = cli.get("/estado", headers=_h(cli.post("/auth/login", json={"clave": LECTOR}).json()["token"])).json()
    assert "El proceso de cuotas de cierre no da señal de vida desde hace 60 min." in e["alertas"]
    assert e["trabajos_atrasados"][0]["proceso"] == "cierre" and set(e["memoria"]) == {"usada_mb", "limite_mb", "pct", "de"} and e["bd_mb"] > 0
    nunca = "El hilo de actualizaciones automáticas no ha dado señal de vida."
    assert lector.frase(nunca) == nunca
