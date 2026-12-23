"""Migración 026: tipos de ejecución de los demás trabajos y un botón en curso por grupo.

Las bases «de antes» llevan las migraciones hasta la 025, y encima se aplica la 026 como en un despliegue."""
from __future__ import annotations

import contextlib
import shutil
import uuid
from pathlib import Path

import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.ingesta.pipeline import ETAPAS

RAIZ = Path(__file__).resolve().parents[1]
FUTBOL = ["actualizar_todo", "solo_cuotas", "solo_alineaciones", "recalcular", "snapshot_cierre", "backtest", "previa_partido"]
NUEVOS = ["nfl", "nba", "tenis", "tenis_calendario", "parlays_registro"]


@pytest.fixture
def antes(admin_dsn, tmp_path):
    """Una base con todo hasta la 025."""
    viejas = tmp_path / "hasta_025"
    viejas.mkdir()
    for f in migraciones.DIRECTORIO.glob("*.sql"):
        if f.name < "026":
            shutil.copy(f, viejas)
    nombre = f"golmodel_tipos_{uuid.uuid4().hex[:8]}"
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute((RAIZ / "db/seed.sql").read_text())
        with contextlib.closing(db.conectar(dsn)) as c:
            migraciones.aplicar(c, viejas)
        yield dsn
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.fixture
def con(antes):
    with contextlib.closing(db.conectar(antes, autocommit=True)) as c:
        yield c


def _migrar(dsn: str) -> list[str]:
    """Aplica las que falten, como un despliegue. Devuelve cuáles, sin las posteriores a la 026."""
    with contextlib.closing(db.conectar(dsn)) as c:
        return [m for m in migraciones.aplicar(c) if m < "027"]


def _abrir(c, tipo: str, *, por: str = "usuario", hace: str = "0 minutes", etapas: bool = False) -> int:
    eid = repo.nueva_ejecucion(c, tipo, ETAPAS[tipo] if etapas else [], {}, disparada_por=por)
    c.execute("UPDATE ejecuciones SET iniciada_en = now() - %s::interval WHERE id = %s", (hace, eid))
    return eid


def _estados(c) -> dict[int, str]:
    return {r["id"]: r["estado"] for r in c.execute("SELECT id, estado FROM ejecuciones")}


def test_tipos_nuevos_y_viejos(antes, con):
    _migrar(antes)
    for tipo in FUTBOL + NUEVOS:
        for por in ("job", "usuario"):
            eid = _abrir(con, tipo, por=por)
            con.execute("UPDATE ejecuciones SET estado = 'ok', terminada_en = now() WHERE id = %s", (eid,))
    with pytest.raises(psycopg.errors.CheckViolation):
        _abrir(con, "inventado")


def test_boton_de_nfl_no_bloquea_el_de_futbol(antes, con):
    _migrar(antes)
    nfl = _abrir(con, "nfl")
    for tipo in ("solo_cuotas", "nba", "tenis", "parlays_registro"):
        _abrir(con, tipo)
    # Dentro de un grupo sigue habiendo uno: el fútbol es un solo grupo, y el calendario va con el tenis
    for tipo in FUTBOL + NUEVOS:
        with pytest.raises(psycopg.errors.UniqueViolation):
            _abrir(con, tipo)
    _abrir(con, "nfl", por="job")                         # los del automático no cuentan, como antes
    con.execute("UPDATE ejecuciones SET estado = 'ok' WHERE id = %s", (nfl,))
    _abrir(con, "nfl")


def test_cierra_las_abandonadas_y_deja_lo_demas_igual(antes, con):
    vieja = _abrir(con, "actualizar_todo", hace="7 hours", etapas=True)
    del_job = _abrir(con, "solo_cuotas", por="job", hace="3 days")
    reciente = _abrir(con, "recalcular", por="job", hace="5 hours", etapas=True)
    terminadas = []
    for estado in ("ok", "parcial", "error"):
        terminadas.append(_abrir(con, "solo_cuotas", por="job", hace="9 hours", etapas=True))
        con.execute("UPDATE ejecuciones SET estado = %s, terminada_en = iniciada_en WHERE id = %s", (estado, terminadas[-1]))
    con.execute("UPDATE ejecucion_etapas SET estado = 'ok' WHERE ejecucion_id = %s AND orden = 0", (vieja,))
    quietas = """SELECT to_jsonb(e) AS e, (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM ejecucion_etapas t WHERE t.ejecucion_id = e.id) AS t
                 FROM ejecuciones e WHERE id = ANY(%s) ORDER BY id"""
    igual = con.execute(quietas, ([reciente, *terminadas],)).fetchall()

    assert _migrar(antes) == ["026_ejecuciones_trabajos.sql"]

    assert con.execute(quietas, ([reciente, *terminadas],)).fetchall() == igual
    for eid in (vieja, del_job):
        assert con.execute("SELECT estado, terminada_en IS NOT NULL AS fin FROM ejecuciones WHERE id = %s", (eid,)).fetchone() == {"estado": "error", "fin": True}
    etapas = con.execute("SELECT estado, error FROM ejecucion_etapas WHERE ejecucion_id = %s ORDER BY orden", (vieja,)).fetchall()
    assert etapas[0] == {"estado": "ok", "error": None}
    assert len(etapas) > 1 and all(e["estado"] == "error" and "interrumpida" in e["error"] for e in etapas[1:])


def test_no_cierra_una_corrida_viva(antes, con):
    viva = _abrir(con, "actualizar_todo", hace="8 hours", etapas=True)
    with db.bloqueo(antes):                               # el contenedor anterior sigue trabajando
        assert _migrar(antes) == ["026_ejecuciones_trabajos.sql"]
        assert _estados(con) == {viva: "en_curso"}
        with pytest.raises(psycopg.errors.UniqueViolation):
            _abrir(con, "solo_cuotas")                    # y su botón sigue ocupado


def test_la_migracion_no_toma_el_candado_de_la_app(antes, con):
    """Si lo tomara, la corrida que empieza en ese momento en el otro contenedor se daría por ocupada."""
    with con.transaction():
        con.execute((migraciones.DIRECTORIO / "026_ejecuciones_trabajos.sql").read_text())
        with db.bloqueo(antes):
            pass


@pytest.fixture
def duplicadas(con) -> list[int]:
    """Dos botones en curso: solo puede pasar si a la base le falta el índice."""
    con.execute("DROP INDEX ux_una_ejecucion_manual")
    return [_abrir(con, "solo_cuotas", hace="50 minutes"), _abrir(con, "recalcular", hace="40 minutes")]


def test_duplicadas_sin_corrida_viva_queda_la_ultima(antes, con, duplicadas):
    del_job = _abrir(con, "actualizar_todo", por="job", hace="30 minutes")
    _migrar(antes)
    assert _estados(con) == {duplicadas[0]: "error", duplicadas[1]: "en_curso", del_job: "en_curso"}


def test_duplicadas_con_corrida_viva_espera_a_que_termine(antes, con, duplicadas):
    with db.bloqueo(antes):
        with pytest.raises(migraciones.Fallo) as e:
            _migrar(antes)
        assert e.value.pasajero                           # el arranque lo reintenta
        assert set(_estados(con).values()) == {"en_curso"}
    assert _migrar(antes) == ["026_ejecuciones_trabajos.sql"]


def test_repetirla_no_cambia_nada(antes, con):
    _migrar(antes)
    nfl, futbol = _abrir(con, "nfl", hace="7 hours"), _abrir(con, "solo_cuotas", hace="1 hour")
    con.execute((migraciones.DIRECTORIO / "026_ejecuciones_trabajos.sql").read_text())
    assert _estados(con) == {nfl: "en_curso", futbol: "en_curso"}
