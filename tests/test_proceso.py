"""Proceso de pruebas: la suite rápida no toca la base, las comprobaciones de GitHub la exigen y las exclusiones no crecen."""
from __future__ import annotations

import functools
import os
import subprocess
import sys
from pathlib import Path

import yaml

RAIZ = Path(__file__).resolve().parents[1]
VARIABLE = "GOLMODEL_TEST_ADMIN_DSN"
SIN_BASE = "postgresql://postgres@127.0.0.1:1/postgres?connect_timeout=2"       # puerto 1: nadie escucha
# La única que queda. La lista solo se encoge: al corregir una prueba se borra de aquí y de tests/exclusiones_ci.txt.
EXCLUSIONES_CONOCIDAS = {
    "tests/test_dependencia.py::test_presupuesto_tiempo",
}


def _lineas(archivo: str) -> list[str]:
    return [l.strip() for l in (RAIZ / archivo).read_text(encoding="utf-8").splitlines()]


def _entradas(archivo: str) -> list[str]:
    return [l for l in _lineas(archivo) if l and not l.startswith("#")]


def _pytest(*args: str, **env: str) -> subprocess.CompletedProcess:
    entorno = {k: v for k, v in os.environ.items() if k != "GOLMODEL_REQUIRE_DB" and not k.startswith("PYTEST_")} | env
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=RAIZ, env=entorno,
                          capture_output=True, text=True, timeout=600)


@functools.cache
def _archivos_con_base() -> frozenset[str]:
    """Archivos con alguna prueba que llega a la base por cualquier cadena de fixtures (propias o importadas de otro archivo)."""
    r = _pytest("--collect-only", "-m", "base", "tests")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    return frozenset(l.split("::")[0] for l in r.stdout.splitlines() if "::" in l)


def test_suite_rapida_existe_y_no_usa_base():
    archivos = _entradas("tests/suite_rapida.txt")
    assert archivos and len(archivos) == len(set(archivos))
    assert [a for a in archivos if not (RAIZ / a).is_file()] == []
    assert [a for a in archivos if VARIABLE in (RAIZ / a).read_text(encoding="utf-8")] == []
    assert sorted(set(archivos) & _archivos_con_base()) == []


def test_se_detecta_la_base_importada_o_por_fixture():
    """Archivos que usan la base sin nombrar la variable: importan `dsn`, o solo fixtures que dependen de ella."""
    indirectos = {"tests/test_ui_smoke.py", "tests/test_migracion_005.py", "tests/test_football_data_casas_bd.py", "tests/test_pwa.py"}
    assert [a for a in indirectos if VARIABLE in (RAIZ / a).read_text(encoding="utf-8")] == []
    assert indirectos <= _archivos_con_base()


CON_BASE = ("tests/test_diag.py", "tests/test_alias_semillas.py", "tests/test_duplicados_equipos.py", "tests/test_football_data_casas_bd.py")


def test_sin_bd_y_con_require_db_la_suite_falla():
    r = _pytest("--tb=line", *CON_BASE, **{VARIABLE: SIN_BASE, "GOLMODEL_REQUIRE_DB": "1"})
    resumen = r.stdout.strip().splitlines()[-1]
    assert r.returncode == 1, r.stdout[-3000:]
    assert "error" in resumen and "skipped" not in resumen, resumen


def test_sin_bd_y_sin_require_db_se_omite_con_motivo():
    r = _pytest("-rs", *CON_BASE, **{VARIABLE: SIN_BASE})
    assert r.returncode == 0, r.stdout[-3000:]
    assert "PostgreSQL de pruebas no disponible" in r.stdout and "skipped" in r.stdout.strip().splitlines()[-1]


def test_cada_exclusion_tiene_motivo_y_la_lista_no_crece():
    lineas = _lineas("tests/exclusiones_ci.txt")
    assert set(_entradas("tests/exclusiones_ci.txt")) <= EXCLUSIONES_CONOCIDAS
    for i, l in enumerate(lineas):
        if l and not l.startswith("#"):
            assert i and lineas[i - 1].startswith("# Motivo:"), f"falta el motivo de {l}"


def _flujo(nombre: str) -> dict:
    return yaml.safe_load((RAIZ / ".github/workflows" / nombre).read_text(encoding="utf-8"))


def test_las_comprobaciones_exigen_la_base():
    """Las partes que suma el job obligatorio «pruebas», la suite rápida y la nocturna fallan, no se saltan, si no hay base."""
    pruebas, nocturna = _flujo("pruebas.yml")["jobs"], _flujo("nocturna.yml")["jobs"]
    for job in (pruebas["partes"], pruebas["rapida"], nocturna["nocturna"]):
        assert job["env"]["GOLMODEL_REQUIRE_DB"] == "1"
    assert "services" not in pruebas["rapida"]                         # sin base: si un archivo de la lista la usa, sale rojo
    assert "exclusiones_ci" not in (RAIZ / ".github/workflows/nocturna.yml").read_text(encoding="utf-8").split("\njobs:")[1]


def test_el_job_arquitectura_bloquea_y_las_citas_solo_avisan():
    flujo = _flujo("pruebas.yml")
    job = flujo["jobs"]["arquitectura"]
    assert "services" not in job and job["env"]["GOLMODEL_REQUIRE_DB"] == "1"                      # sin base, y si algo la usa sale rojo
    assert job.get("permissions", flujo["permissions"]) == {"contents": "read"}
    assert "if" not in job and "continue-on-error" not in job
    corre = {p["run"]: p.get("continue-on-error", False) for p in job["steps"] if "pytest" in p.get("run", "")}
    assert corre == {"pytest -q tests/test_arquitectura.py": False, "pytest -q tests/test_citas_norma.py": True}
    pytest_completo = next(p["run"] for p in flujo["jobs"]["partes"]["steps"] if p.get("name") == "pytest")
    assert "--ignore=tests/test_citas_norma.py" in pytest_completo and "--ignore=tests/test_arquitectura.py" not in pytest_completo


def test_lo_que_decide_la_arquitectura_lo_revisa_el_dueno():
    con_dueno = {l.split()[0] for l in _entradas(".github/CODEOWNERS")}
    assert {"/tests/test_arquitectura.py", "/tests/arquitectura_linea_base.json", "/docs/arquitectura/", "/.github/"} <= con_dueno


def test_worker_de_cierre_no_carga_pandas():
    """El proceso de cierre vive encendido junto a la app: lo que carga ocupa memoria del mismo contenedor."""
    codigo = "import sys, golmodel.jobs.cierre; print(sorted({'pandas', 'numpy', 'scipy'} & sys.modules.keys()))"
    r = subprocess.run([sys.executable, "-c", codigo], cwd=RAIZ, env=os.environ | {"PYTHONPATH": str(RAIZ / "src")}, capture_output=True,
                       text=True, timeout=120)
    assert (r.returncode, r.stdout.strip()) == (0, "[]"), r.stderr[-3000:]
