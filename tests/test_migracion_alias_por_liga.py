"""Migración 028: un alias de equipo puede valer solo en una liga.

Las bases «de antes» llevan las migraciones anteriores, y encima se aplica la 028 como en un despliegue."""
from __future__ import annotations

import contextlib
import shutil
import threading
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from golmodel import db, migraciones

RAIZ = Path(__file__).resolve().parents[1]
ARCHIVO = "028_alias_por_liga.sql"
# Tal cual las escribe la versión anterior de la app (normalizacion.py y repositorio.py en 1979fd3).
DE_ANTES = (
    "INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico) VALUES (%(e)s, 'espn', %(n)s, true) "
    "ON CONFLICT (fuente, nombre_externo) DO NOTHING",
    "INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%(e)s, 'espn', %(n)s) "
    "ON CONFLICT (fuente, nombre_externo) DO UPDATE SET equipo_id = EXCLUDED.equipo_id, automatico = false",
    "INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%(e)s, 'espn', %(n)s) ON CONFLICT DO NOTHING",
)


@pytest.fixture
def antes(admin_dsn, tmp_path):
    """Una base con todo lo anterior a la 028, dos equipos y un alias."""
    viejas = tmp_path / "anteriores"
    viejas.mkdir()
    for f in migraciones.DIRECTORIO.glob("*.sql"):
        if f.name < "028":
            shutil.copy(f, viejas)
    nombre = f"golmodel_alias_{uuid.uuid4().hex[:8]}"
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute((RAIZ / "db/seed.sql").read_text())
        with contextlib.closing(db.conectar(dsn)) as c:
            migraciones.aplicar(c, viejas)
            c.execute("INSERT INTO equipos (id, nombre, pais) VALUES (1, 'Santos', 'Brasil'), (2, 'Santos Laguna', 'México')")
            c.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (1, 'espn', 'Santos'), (1, 'odds_api', 'Santos')")
            c.commit()
        yield dsn
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.fixture
def con(antes):
    with contextlib.closing(db.conectar(antes, autocommit=True)) as c:
        yield c


def _migrar(dsn: str) -> list[str]:
    """Aplica las que falten, como un despliegue. Devuelve cuáles, sin las posteriores a la 028."""
    with contextlib.closing(db.conectar(dsn)) as c:
        return [m for m in migraciones.aplicar(c) if m < "029"]


def _tabla(c) -> tuple:
    return (c.execute("SELECT * FROM equipo_alias ORDER BY id").fetchall(),
            c.execute("SELECT conname, pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conrelid = 'equipo_alias'::regclass ORDER BY 1").fetchall(),
            c.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'equipo_alias' ORDER BY 1").fetchall())


def test_los_alias_de_antes_quedan_igual_y_valen_en_todas_las_ligas(antes, con):
    filas = _tabla(con)[0]
    assert _migrar(antes) == [ARCHIVO] and _tabla(con)[0] == [{**f, "liga_id": None} for f in filas]
    con.execute((migraciones.DIRECTORIO / ARCHIVO).read_text())                    # repetirla no cambia nada
    assert _tabla(con)[0] == [{**f, "liga_id": None} for f in filas] and _migrar(antes) == []


@pytest.mark.parametrize("sql", DE_ANTES)
def test_la_version_anterior_sigue_guardando_alias(antes, con, sql):
    """En un despliegue atienden las dos a la vez, y se puede volver a la anterior con la migración puesta y alias por liga ya guardados."""
    _migrar(antes)
    mx = con.execute("SELECT id FROM ligas WHERE codigo = 'MX1'").fetchone()["id"]
    con.execute("INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo) VALUES (2, %s, 'Santos'), (2, %s, 'Nuevo')", (mx, mx))
    for nombre in ("Santos", "Nuevo"):
        con.execute(sql, {"e": 1, "n": nombre})
    filas = con.execute("SELECT nombre_externo, equipo_id FROM equipo_alias WHERE fuente = 'espn' ORDER BY 1").fetchall()
    assert filas == [{"nombre_externo": "Nuevo", "equipo_id": 1}, {"nombre_externo": "Santos", "equipo_id": 1}]
    assert con.execute("SELECT count(*) AS n FROM equipo_alias WHERE liga_id = %s AND equipo_id = 2", (mx,)).fetchone()["n"] == 2


def test_con_alias_repetidos_dice_cuales_y_no_cambia_nada(antes, con):
    """Solo puede pasar en una base que perdió su llave."""
    con.execute("ALTER TABLE equipo_alias DROP CONSTRAINT equipo_alias_fuente_nombre_externo_key")
    con.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (2, 'espn', 'Santos'), (2, 'odds_api', 'Peixe'), (1, 'odds_api', 'Peixe')")
    foto = _tabla(con)
    with pytest.raises(migraciones.Fallo) as e:
        _migrar(antes)
    assert all(x in str(e.value) for x in (ARCHIVO, "«Santos» (espn)", "«Peixe» (odds_api)")) and "«Santos» (odds_api)" not in str(e.value)
    assert not e.value.pasajero and _tabla(con) == foto
    con.execute("DELETE FROM equipo_alias WHERE equipo_id = 2")
    assert _migrar(antes) == [ARCHIVO]
    con.execute(DE_ANTES[0], {"e": 1, "n": "Santos"})                             # y la llave vuelve a estar


@pytest.mark.parametrize("orden", [("equipo_alias", "ligas"), ("ligas", "equipo_alias")])
def test_no_tumba_a_la_corrida_que_ya_estaba_escribiendo(antes, orden):
    """El otro contenedor está a media transacción y le falta escribir. La migración se rinde y se reintenta; la corrida termina."""
    escribe = {"ligas": "UPDATE ligas SET activa = activa WHERE codigo = 'MX1'",
               "equipo_alias": "INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (2, 'fotmob', 'Santos')"}
    fallos: list = []

    def migrar():
        while True:
            try:
                fallos.append(_migrar(antes))
                return
            except migraciones.Fallo as e:
                fallos.append(e)
                if not e.pasajero or len(fallos) > 20:
                    return
                time.sleep(0.2)
    with contextlib.closing(db.conectar(antes)) as corrida:
        corrida.execute(escribe[orden[0]])
        h = threading.Thread(target=migrar)
        h.start()
        time.sleep(1.5)                                                           # más que el deadlock_timeout (1 s)
        corrida.execute(escribe[orden[1]])                                        # antes de confirmar: aquí caería por abrazo mortal
        corrida.commit()
        h.join(30)
    assert not h.is_alive() and fallos[-1] == [ARCHIVO], fallos
