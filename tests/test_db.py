"""db.bloqueo: un candado por clave, que dura lo que dura la sesión que lo tomó."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from golmodel import db

SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture(scope="module")
def dsn(admin_dsn):
    nombre = f"golmodel_db_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        yield admin_dsn.replace("/postgres?", f"/{nombre}?")
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


def _libre(dsn: str, *clave: int) -> bool:
    try:
        with db.bloqueo(dsn, *clave):
            return True
    except db.Ocupado:
        return False


def test_bloqueo_con_clave(dsn):
    with db.bloqueo(dsn, 727110):
        with db.bloqueo(dsn, 727100):                     # otro trabajo: no se estorban
            assert not _libre(dsn, 727110) and not _libre(dsn, 727100)
        assert _libre(dsn, 727100) and not _libre(dsn, 727110)
    assert _libre(dsn, 727110)


def test_sin_clave_es_el_del_futbol(dsn):
    with db.bloqueo(dsn):
        assert not _libre(dsn, 727100) and _libre(dsn, 727110)
    with db.bloqueo(dsn, 727100):
        assert not _libre(dsn)


def test_un_error_adentro_suelta_el_candado(dsn):
    with pytest.raises(ValueError):
        with db.bloqueo(dsn, 727110):
            raise ValueError
    assert _libre(dsn, 727110)


def test_si_se_pierde_la_red_la_base_suelta_el_candado_en_minutos(dsn):
    """Sin esto espera lo que diga el sistema del servidor, normalmente dos horas. Por socket local los valores no aplican y se leen como 0."""
    with db.bloqueo(dsn, 727110) as c:
        puestos = {f["name"]: (f["source"], int(f["setting"])) for f in
                   c.execute("SELECT name, source, setting FROM pg_settings WHERE name LIKE 'tcp_keepalives_%'")}
        local = c.info.host.startswith("/")
    assert {n: f for n, (f, _) in puestos.items()} == dict.fromkeys(db.SIGUE_AHI, "session")
    if not local:
        assert {n: v for n, (_, v) in puestos.items()} == db.SIGUE_AHI
    idle, cada, veces = (db.SIGUE_AHI[f"tcp_keepalives_{k}"] for k in ("idle", "interval", "count"))
    assert idle + cada * veces <= 180


def test_si_el_proceso_muere_el_candado_se_suelta(dsn):
    guion = "import sys, time\nfrom golmodel import db\nwith db.bloqueo(sys.argv[1], 727110):\n    print('listo', flush=True)\n    time.sleep(60)\n"
    p = subprocess.Popen([sys.executable, "-c", guion, dsn], stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": SRC})
    try:
        assert p.stdout.readline().strip() == "listo"
        assert not _libre(dsn, 727110)                    # el de otro proceso también cuenta
    finally:
        p.kill()
        p.wait()
        p.stdout.close()
    limite = time.monotonic() + 10
    while not _libre(dsn, 727110):
        assert time.monotonic() < limite, "el candado sigue tomado por un proceso que ya no existe"
        time.sleep(0.05)
