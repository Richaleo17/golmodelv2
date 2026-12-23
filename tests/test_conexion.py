"""`db.conectar`: cuánto espera a la base y qué dice cuando no se puede conectar."""
from __future__ import annotations

import logging
import socket
import time
import traceback

import psycopg
import pytest

from golmodel import db, repositorio as repo

CLAVE = "Inventada9"                                         # nada de esto existe
BIEN = f"postgresql://usuario_x:{CLAVE}@127.0.0.1:1/base_x"
MAL_ESCRITAS = {
    "sin_forma": f"usuario_x {CLAVE}",
    "otro_esquema": f"postgre://usuario_x:{CLAVE}@servidor-x/base_x",
    "signo_sin_codificar": f"postgresql://usuario_x:{CLAVE}%z@servidor-x/base_x",
    "corchete_abierto": f"postgresql://usuario_x:{CLAVE}@[::1/base_x",
    "comilla_abierta": f"host=servidor-x password='{CLAVE}",
    "opcion_desconocida": f"postgresql://usuario_x@127.0.0.1:1/base_x?{CLAVE}=1",
    "puerto": f"postgresql://usuario_x:{CLAVE}@127.0.0.1:99999/base_x",
    "sslmode": f"postgresql://usuario_x@127.0.0.1:1/base_x?sslmode={CLAVE}",
    "espera": f"postgresql://usuario_x@127.0.0.1:1/base_x?connect_timeout={CLAVE}",
    "servidor_largo": f"postgresql://usuario_x:x@{CLAVE * 10}.test:1/base_x",
    "caracter_suelto": f"postgresql://usuario_x:{CLAVE}\ud800@127.0.0.1:1/base_x",
}
NO_RESPONDE = {
    "nadie_contesta": (BIEN, "refused"),
    "no_se_encuentra": (f"postgresql://usuario_x:x@{CLAVE}.invalid:1/base_x", "failed to resolve host"),
    "clave_con_arroba": (f"postgresql://usuario_x:x@{CLAVE}@127.0.0.1:1/base_x", "failed to resolve host"),
}


def _falla(hacer) -> psycopg.Error:
    with pytest.raises(psycopg.Error) as e:
        hacer()
    return e.value


def _neutro(e: BaseException) -> bool:
    dicho = "".join(traceback.format_exception(e)) + repr(e)
    return e.__cause__ is None and e.__context__ is None and "revisa DATABASE_URL" in str(e) and not any(
        x.lower() in dicho.lower() for x in (CLAVE, "usuario_x", "servidor-x", "base_x", "127.0.0.1"))


@pytest.mark.parametrize("dsn", MAL_ESCRITAS.values(), ids=MAL_ESCRITAS)
def test_una_direccion_mal_escrita_se_dice_sin_repetirla(dsn):
    e = _falla(lambda: db.conectar(dsn))
    assert _neutro(e) and isinstance(e, psycopg.ProgrammingError) and "mal escrita" in str(e)


@pytest.mark.parametrize("dsn,clave", NO_RESPONDE.values(), ids=NO_RESPONDE)
def test_una_base_que_no_responde_no_se_confunde_con_una_direccion_mal_escrita(dsn, clave):
    e = _falla(lambda: db.conectar(dsn))
    assert _neutro(e) and isinstance(e, psycopg.OperationalError) and "mal escrita" not in str(e)
    assert clave in str(e) and dict(db.MOTIVOS)[clave] in str(e)


def test_el_registrador_tampoco_repite_la_direccion():
    assert _neutro(_falla(lambda: repo.RegistradorApi(MAL_ESCRITAS["signo_sin_codificar"])))
    assert _neutro(_falla(lambda: repo.RegistradorApi(BIEN)))


def test_el_registro_del_error_tampoco(caplog):
    try:
        db.conectar(MAL_ESCRITAS["otro_esquema"])
    except psycopg.Error:
        logging.getLogger("x").warning("no se pudo", exc_info=True)
    assert "mal escrita" in caplog.text and CLAVE not in caplog.text and "servidor-x" not in caplog.text


@pytest.fixture
def muda():
    """Acepta conexiones y nunca contesta."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        yield f"postgresql://usuario_x:x@127.0.0.1:{s.getsockname()[1]}/base_x"


def test_conectar_no_espera_sin_tope(muda, monkeypatch):
    monkeypatch.setattr(db, "CONEXION_S", 2)
    t = time.monotonic()
    e = _falla(lambda: db.conectar(muda))
    assert time.monotonic() - t < 10 and isinstance(e, psycopg.errors.ConnectionTimeout) and "no contestó a tiempo" in str(e)


def test_la_direccion_puede_pedir_otra_espera(muda):
    t = time.monotonic()
    _falla(lambda: db.conectar(muda + "?connect_timeout=2"))
    assert time.monotonic() - t < db.CONEXION_S - 1


def test_sin_pedirlo_son_diez_segundos(monkeypatch):
    vistos = {}
    monkeypatch.setattr(psycopg.Connection, "connect", classmethod(lambda cls, *a, **kw: vistos.update(kw) or (_ for _ in ()).throw(psycopg.OperationalError("x"))))
    _falla(lambda: db.conectar(BIEN))
    assert vistos["connect_timeout"] == 10
