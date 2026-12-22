"""Reparte la suite en partes que corren por separado: `pytest --parte=2/6` corre la segunda de seis.

No hay lista que mantener. pytest encuentra todas las pruebas, como siempre, y cada archivo va entero a la parte que sale
de su nombre: un archivo nuevo entra solo y no mueve a los demás. Se parte por archivo porque dentro de uno puede haber
pruebas que comparten base o dependen del orden. Un archivo largo cuyas pruebas no dependen entre sí lo dice con
`pytestmark = pytest.mark.repartible`, y entonces se reparte prueba por prueba (las variantes de una parametrizada, juntas).

Con `--acta=ARCHIVO` deja escrito qué conjunto encontró y qué corrió. `.github/suma_partes.py` suma las actas y comprueba
que entre todas corrieron el conjunto completo.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


def _numero(texto: str) -> int:
    return int.from_bytes(hashlib.sha256(texto.encode()).digest(), "big")


def parte_de(unidad: str, de: int) -> int:
    return _numero(unidad) % de + 1


def huella(ids) -> str:
    """Resumen de un conjunto de pruebas, sin importar el orden. Se puede sumar: las huellas de las partes dan la del total."""
    return f"{sum(map(_numero, ids)) % 2**256:064x}"


def leer_parte(texto: str) -> tuple[int, int]:
    parte, de = (int(x) for x in texto.split("/"))
    if not 1 <= parte <= de:
        raise ValueError(texto)
    return parte, de


class Reparto:
    def __init__(self, parte: int, de: int, acta: str | None):
        self.parte, self.de, self.acta = parte, de, acta
        self.todas: list[str] = []
        self.corridas: list[str] = []
        self.saltadas = 0

    def _es_mia(self, item) -> bool:
        archivo = item.nodeid.split("::")[0]
        return parte_de(item.nodeid.split("[")[0] if item.get_closest_marker("repartible") else archivo, self.de) == self.parte

    @pytest.hookimpl(trylast=True)                    # después de `--deselect`: las excluidas no son de ninguna parte
    def pytest_collection_modifyitems(self, config, items):
        self.todas = [i.nodeid for i in items]
        mias, ajenas = [], []
        for i in items:
            (mias if self._es_mia(i) else ajenas).append(i)
        if ajenas:
            config.hook.pytest_deselected(items=ajenas)
        items[:] = mias

    def pytest_runtest_logreport(self, report):
        self.saltadas += report.skipped
        if report.when == "teardown":
            self.corridas.append(report.nodeid)

    def pytest_sessionfinish(self):
        if self.acta:
            Path(self.acta).write_text(json.dumps({
                "parte": self.parte, "de": self.de, "total": len(self.todas), "huella_total": huella(self.todas),
                "corridas": len(self.corridas), "huella": huella(self.corridas), "saltadas": self.saltadas}), encoding="utf-8")


def opciones(parser) -> None:
    parser.addoption("--parte", metavar="K/N", help="corre solo la parte K de N (tests/partes.py)")
    parser.addoption("--acta", metavar="ARCHIVO", help="con --parte: dónde escribir qué se encontró y qué corrió")


def configurar(config) -> None:
    config.addinivalue_line("markers", "repartible: las pruebas del archivo no dependen entre sí; `--parte` puede separarlas")
    texto = config.getoption("--parte")
    if texto is None:
        return
    try:
        parte, de = leer_parte(texto)
    except ValueError:
        raise pytest.UsageError(f"--parte={texto}: se espera K/N, con K entre 1 y N") from None
    config.pluginmanager.register(Reparto(parte, de, config.getoption("--acta")), "reparto-en-partes")
