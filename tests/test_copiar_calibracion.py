"""scripts/copiar_calibracion_a_render.sh entre dos bases de prueba: qué versión lleva y qué carga el destino después."""
from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from golmodel import db
from golmodel.backtest.calibracion_tickets import METODO_ANCHO
from golmodel.integracion import almacen_calibradores as al
from tests.test_almacen_calibradores import _v
from tests.test_integracion import RAIZ, dsn  # noqa: F401
from tests.test_respaldo import _falta_cliente


@pytest.fixture
def bases(dsn, admin_dsn):  # noqa: F811
    """(local, destino): dos copias vacías de la base de prueba."""
    if shutil.which("psql") is None or shutil.which("bash") is None:
        _falta_cliente("falta psql o bash")
    nombres = [f"golmodel_copia_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    with psycopg.connect(admin_dsn, autocommit=True) as c:
        for n in nombres:
            c.execute(f"CREATE DATABASE {n} TEMPLATE {psycopg.conninfo.conninfo_to_dict(dsn)['dbname']}")
        yield [admin_dsn.replace("/postgres?", f"/{n}?") for n in nombres]
        for n in nombres:
            c.execute(f"DROP DATABASE {n} WITH (FORCE)")


def _copiar(bases, *args):
    return subprocess.run(["bash", str(RAIZ / "scripts/copiar_calibracion_a_render.sh"), *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "LOCAL_URL": bases[0], "RENDER_URL": bases[1]})


def _guardar(url, *versiones):
    with db.conectar(url) as c:
        for dia, v in enumerate(versiones, 1):
            al.guardar_version(c, v, gates_ok=True, resultado={"n": dia}, creado_en=datetime(2026, 12, dia, tzinfo=timezone.utc))


def _en(url):
    with db.conectar(url) as c:
        vigente, sombra = al.cargar_ultima_valida(c), al.cargar_ultima_en_sombra(c)
        return [None if x is None else x[1].c_global for x in (vigente, sombra)], c.execute("SELECT count(*) AS n FROM versiones_calibrador_tickets").fetchone()["n"]


VIGENTE, EN_SOMBRA = _v(c=2.016), dataclasses.replace(_v(c=0.9), metodo=METODO_ANCHO)


def test_sin_opcion_copia_la_vigente_aunque_haya_una_en_sombra_mas_nueva(bases):
    _guardar(bases[0], VIGENTE, EN_SOMBRA)
    r = _copiar(bases)
    assert r.returncode == 0 and "calibración validada (oos_real)" in r.stdout and "2.016" in r.stdout, r.stdout + r.stderr
    assert _en(bases[1]) == ([2.016, None], 1)
    assert _copiar(bases).returncode == 0 and _en(bases[1])[1] == 1                    # repetirlo no duplica


def test_si_solo_hay_una_en_sombra_no_copia_nada(bases):
    _guardar(bases[0], EN_SOMBRA)
    r = _copiar(bases)
    assert r.returncode == 1 and "No hay ninguna versión validada" in r.stderr and _en(bases[1]) == ([None, None], 0)


def test_con_la_opcion_lleva_la_de_sombra_y_la_vigente_del_destino_no_cambia(bases):
    _guardar(bases[0], VIGENTE, EN_SOMBRA)
    _guardar(bases[1], VIGENTE)
    r = _copiar(bases, "--sombra")
    assert r.returncode == 0 and "lo que muestra no cambia" in r.stdout and "validada" not in r.stdout, r.stdout + r.stderr
    assert _en(bases[1]) == ([2.016, 0.9], 2)


def test_una_opcion_desconocida_se_rechaza_antes_de_leer_nada(bases):
    r = _copiar(bases, "--sombras")
    assert r.returncode == 2 and "Opción desconocida" in r.stderr and not r.stdout
