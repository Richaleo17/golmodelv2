"""El reparto de la suite en partes (tests/partes.py) y el job que las suma (.github/suma_partes.py): ninguna prueba se pierde."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from tests.partes import huella, leer_parte, parte_de

RAIZ = Path(__file__).resolve().parents[1]
FLUJO = yaml.safe_load((RAIZ / ".github/workflows/pruebas.yml").read_text(encoding="utf-8"))
PARTES, PRUEBAS = FLUJO["jobs"]["partes"], FLUJO["jobs"]["pruebas"]
N = len(PARTES["strategy"]["matrix"]["parte"])


# ------------------------------------------------------------------ el reparto
def _pytest(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    entorno = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")} | {"PYTHONPATH": str(RAIZ)}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=cwd, env=entorno,
                          capture_output=True, text=True, timeout=600)


def _ids(salida: str) -> list[str]:
    return [l for l in salida.splitlines() if "::" in l]


@pytest.fixture(scope="module")
def suite() -> list[str]:
    r = _pytest(RAIZ, "--collect-only")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    return _ids(r.stdout)


def test_las_partes_del_ci_suman_la_suite_completa(suite):
    """Con la suite de hoy, sin lista: lo que pytest encuentra (también un archivo recién creado) cae en una parte y solo en una."""
    archivos = {i.split("::")[0] for i in suite}
    assert {p.relative_to(RAIZ).as_posix() for p in (RAIZ / "tests").rglob("test_*.py")} == archivos
    with ThreadPoolExecutor(3) as hilos:
        por_parte = list(hilos.map(lambda k: _ids(_pytest(RAIZ, "--collect-only", f"--parte={k}/{N}").stdout), range(1, N + 1)))
    assert all(por_parte)
    assert sorted(i for p in por_parte for i in p) == sorted(suite)


@pytest.fixture
def mini(tmp_path) -> Path:
    """Una suite chica con el conftest real: doce archivos, uno de ellos repartible, y pruebas que dependen de la anterior."""
    shutil.copy(RAIZ / "tests/conftest.py", tmp_path)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    for i in range(12):
        (tmp_path / f"test_{i}.py").write_text("v = []\ndef test_a(): v.append(1)\ndef test_b(): assert v == [1]\n")
    (tmp_path / "test_suelto.py").write_text(
        "import pytest\npytestmark = pytest.mark.repartible\n"
        + "".join(f"@pytest.mark.parametrize('x', [1, 2])\ndef test_{i}(x): pass\n" for i in range(12)))
    return tmp_path


def _actas(mini: Path, n: int, *args: str) -> list[dict]:
    actas = []
    for k in range(1, n + 1):
        r = _pytest(mini, f"--parte={k}/{n}", f"--acta={mini / 'acta.json'}", *args)
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
        actas.append(json.loads((mini / "acta.json").read_text()))
    return actas


def test_un_archivo_nuevo_entra_solo_y_no_mueve_a_los_demas(mini):
    antes = [_ids(_pytest(mini, "--collect-only", f"--parte={k}/3").stdout) for k in (1, 2, 3)]
    (mini / "test_recien_creado.py").write_text("def test_x(): pass\n")
    despues = [_ids(_pytest(mini, "--collect-only", f"--parte={k}/3").stdout) for k in (1, 2, 3)]
    assert sum(map(len, antes)) == 12 * 2 + 12 * 2
    nuevas = [set(d) - set(a) for a, d in zip(antes, despues)]
    assert sorted(i for s in nuevas for i in s) == ["test_recien_creado.py::test_x"]
    assert all(set(a) <= set(d) for a, d in zip(antes, despues))


def test_un_archivo_no_se_parte_salvo_si_dice_que_es_repartible(mini):
    donde: dict[str, set[int]] = {}
    for k in (1, 2, 3):
        for i in _ids(_pytest(mini, "--collect-only", f"--parte={k}/3").stdout):
            donde.setdefault(i.split("[")[0] if "suelto" in i else i.split("::")[0], set()).add(k)
    assert all(len(partes) == 1 for partes in donde.values())                          # ni un archivo ni una prueba parametrizada se parten
    assert len({k for i, partes in donde.items() if "suelto" in i for k in partes}) > 1


def test_el_acta_dice_lo_que_corrio_y_las_excluidas_no_cuentan(mini):
    actas = _actas(mini, 3, "--deselect=test_0.py::test_b")
    assert {(a["de"], a["total"]) for a in actas} == {(3, 47)} and [a["parte"] for a in actas] == [1, 2, 3]
    assert sum(a["corridas"] for a in actas) == 47
    assert len({a["huella_total"] for a in actas}) == 1
    assert _suma(*actas).returncode == 0


def test_sin_pedir_parte_corre_todo(mini):
    assert _pytest(mini).stdout.strip().splitlines()[-1].startswith("48 passed")


@pytest.mark.parametrize("texto", ["0/3", "4/3", "1", "a/3", "1/0", "", "-1/3"])
def test_una_parte_imposible_es_un_error_y_no_una_corrida_vacia(mini, texto):
    with pytest.raises(ValueError):
        leer_parte(texto)
    assert _pytest(mini, f"--parte={texto}").returncode == 4                           # error de uso


def test_el_reparto_no_depende_del_proceso_ni_del_orden():
    """Valores fijos: si cambian, cambió el reparto de todos."""
    assert [parte_de(x, 6) for x in ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py")] == [2, 6, 2]
    assert huella(["a", "b"]) == huella(["b", "a"]) != huella(["a"])


# ------------------------------------------------------------------ el check obligatorio
IDS = [f"tests/test_{i}.py::test_x" for i in range(40)]


def _acta(k: int, n: int = N, ids: list[str] = IDS, **cambios) -> dict:
    mias = [i for i in ids if parte_de(i.split("::")[0], n) == k]
    return {"parte": k, "de": n, "total": len(ids), "huella_total": huella(ids), "corridas": len(mias), "huella": huella(mias),
            "saltadas": 0} | cambios


def _suma(*actas: dict | str, resultado: str = "success") -> subprocess.CompletedProcess:
    """Corre el paso del YAML tal cual, con el `needs` que daría GitHub."""
    salidas = {f"parte_{i}": a if isinstance(a, str) else json.dumps(a) for i, a in enumerate(actas, 1)}
    (paso,) = [p for p in PRUEBAS["steps"] if "run" in p]
    assert paso["env"] == {"NEEDS": "${{ toJSON(needs) }}"}
    entorno = {"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
               "NEEDS": json.dumps({"partes": {"result": resultado, "outputs": salidas}})}
    return subprocess.run(["bash", "-e", "-c", paso["run"]], cwd=RAIZ, env=entorno, capture_output=True, text=True, timeout=60)


def _todas() -> list[dict]:
    return [_acta(k) for k in range(1, N + 1)]


def test_verde_solo_si_todas_las_partes_corrieron_y_suman():
    r = _suma(*_todas())
    assert r.returncode == 0, r.stdout + r.stderr
    assert "40 pruebas" in r.stdout


@pytest.mark.parametrize("resultado", ["failure", "cancelled", "skipped", ""])
def test_rojo_si_una_parte_fallo_se_cancelo_o_se_salto(resultado):
    assert _suma(*_todas(), resultado=resultado).returncode == 1


def _sin_la_segunda(a):
    del a[1]


def _segunda_vacia(a):
    a[1] = ""


def _segunda_ilegible(a):
    a[1] = "{"


def _segunda_repetida(a):
    a[1] = a[0]


def _todas_vacias(a):
    a[:] = [""] * len(a)


def _ninguna(a):
    a.clear()


def _una_prueba_menos(a):
    a[1]["corridas"] -= 1


def _una_prueba_por_otra(a):
    a[1]["huella"] = huella(["tests/test_otro.py::test_x"] * a[1]["corridas"])


def _otro_conjunto(a):
    a[1] = _acta(2, ids=IDS + ["tests/test_otro.py::test_x"])


def _otro_numero_de_partes(a):
    a[1]["de"] = N + 1


def _sobra_una(a):
    a.append(_acta(1))


def _suite_vacia(a):
    a[:] = [_acta(k, ids=[]) for k in range(1, N + 1)]


@pytest.mark.parametrize("dano", [_sin_la_segunda, _segunda_vacia, _segunda_ilegible, _segunda_repetida, _todas_vacias, _ninguna, _una_prueba_menos,
                                  _una_prueba_por_otra, _otro_conjunto, _otro_numero_de_partes, _sobra_una, _suite_vacia])
def test_rojo_si_las_partes_no_suman_el_conjunto(dano):
    actas = _todas()
    dano(actas)
    r = _suma(*actas)
    assert r.returncode == 1, r.stdout
    assert "::error" in r.stdout and "Traceback" not in r.stderr


def test_rojo_si_no_llega_nada_de_github():
    (paso,) = [p for p in PRUEBAS["steps"] if "run" in p]
    for needs in ("", "{}", "null"):
        r = subprocess.run(["bash", "-e", "-c", paso["run"]], cwd=RAIZ, capture_output=True, text=True, timeout=60,
                           env={"PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}", "NEEDS": needs})
        assert r.returncode == 1 and "::error" in r.stdout


def test_el_check_obligatorio_espera_a_todas_las_partes_y_nunca_se_salta():
    """GitHub da por bueno un check obligatorio que se saltó: por eso `always()`, y ningún «continue-on-error»."""
    assert PRUEBAS["needs"] == "partes" and PRUEBAS["if"] == "${{ always() }}"
    assert PRUEBAS.get("name", "pruebas") == "pruebas"
    assert "if" not in PARTES
    for job in (PRUEBAS, PARTES):
        assert "continue-on-error" not in job and not any({"if", "continue-on-error"} & set(p) for p in job["steps"])
    assert "||" not in "".join(p.get("run", "") for p in PRUEBAS["steps"] + PARTES["steps"])


def test_la_matriz_y_las_salidas_coinciden():
    numeros = list(range(1, N + 1))
    assert PARTES["strategy"]["matrix"] == {"parte": numeros} and PARTES["strategy"]["fail-fast"] is False
    assert PARTES["outputs"] == {f"parte_{k}": f"${{{{ steps.acta.outputs.parte_{k} }}}}" for k in numeros}
    corre = " ".join(p["run"] for p in PARTES["steps"] if "pytest" in p.get("run", ""))
    assert "--parte=${{ matrix.parte }}/${{ strategy.job-total }}" in corre
    assert not re.search(r"\s(-k|-m|-x|--maxfail)\b|\stests/test_", corre)      # toda la suite: nada la recorta fuera de las exclusiones
