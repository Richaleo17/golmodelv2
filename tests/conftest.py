"""Lo común a todas las pruebas: la conexión a la base y qué pasa cuando no hay.

Toda prueba con base pide `admin_dsn`, directo o por otra fixture. Cada archivo sigue creando la suya y decide qué lleva
(esquema y semilla, con o sin migraciones); aquí solo se decide a qué servidor se conecta y si sin él se omite o falla.
"""
from __future__ import annotations

import os

import psycopg
import pytest

from tests import partes

DSN_POR_DEFECTO = "postgresql://postgres@/postgres?host=/var/tmp&port=54329"


@pytest.fixture(scope="session")
def admin_dsn() -> str:
    """DSN de administrador del PostgreSQL de pruebas (GOLMODEL_TEST_ADMIN_DSN), ya comprobado.

    Sin servidor la prueba se omite, salvo con GOLMODEL_REQUIRE_DB=1 (así corre en GitHub): entonces falla."""
    dsn = os.environ.get("GOLMODEL_TEST_ADMIN_DSN", DSN_POR_DEFECTO)
    try:
        psycopg.connect(dsn, autocommit=True).close()
    except psycopg.OperationalError:
        motivo = "PostgreSQL de pruebas no disponible (define GOLMODEL_TEST_ADMIN_DSN)"
        if os.environ.get("GOLMODEL_REQUIRE_DB", "") not in ("", "0"):
            pytest.fail(motivo + " y GOLMODEL_REQUIRE_DB lo exige", pytrace=False)
        pytest.skip(motivo)
    return dsn


def pytest_addoption(parser):
    partes.opciones(parser)


def pytest_configure(config):
    partes.configurar(config)
    config.addinivalue_line("markers", "base: usa PostgreSQL (se pone sola a lo que depende de `admin_dsn`)")


@pytest.hookimpl(tryfirst=True)                       # antes de que pytest aplique `-m`
def pytest_collection_modifyitems(items):
    for item in items:
        if "admin_dsn" in getattr(item, "fixturenames", ()):
            item.add_marker("base")
