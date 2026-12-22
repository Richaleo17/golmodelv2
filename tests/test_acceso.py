"""Acceso con contraseña: roles, modo seguro por defecto, tokens y freno de intentos."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from golmodel import acceso as a

SRC = Path(__file__).resolve().parents[1] / "src"


def test_modo_de_acceso_es_seguro_por_defecto():
    assert a.modo_acceso("", "", "127.0.0.1") == "abierto"          # solo en tu computadora
    assert a.modo_acceso("", "", "0.0.0.0") == "sin_clave"          # abierta a la red: no muestra nada
    assert a.modo_acceso("", "", "192.168.1.5") == "sin_clave"
    assert a.modo_acceso("abc", "", "0.0.0.0") == "login"
    assert a.modo_acceso("abc", "xyz", "0.0.0.0") == "login"
    assert a.modo_acceso("", "xyz", "0.0.0.0") == "config_invalida"  # lector sin administrador


def test_verificar_roles_y_claves_vacias():
    assert a.verificar("admin1", "admin1", "lector1") == a.ADMIN
    assert a.verificar("lector1", "admin1", "lector1") == a.LECTOR
    assert a.verificar("otra", "admin1", "lector1") is None
    assert a.verificar("", "admin1", "") is None                     # una clave vacía nunca entra
    assert a.verificar("", "", "") is None


def test_token_ida_y_vuelta_expira_y_no_se_falsifica():
    sec = a.secreto("admin1", "lector1", {})
    t = a.crear_token(a.LECTOR, sec, ahora=1000.0, dias=30)
    assert a.validar_token(t, sec, ahora=1000.0 + 86400) == a.LECTOR
    assert a.validar_token(t, sec, ahora=1000.0 + 31 * 86400) is None          # vencido
    rol, exp, firma = t.split(".")
    assert a.validar_token(f"{a.ADMIN}.{exp}.{firma}", sec, ahora=1001.0) is None  # subir de rol no funciona
    assert a.validar_token(f"{rol}.{int(exp) + 999999}.{firma}", sec, ahora=1001.0) is None
    assert a.validar_token("basura", sec) is None and a.validar_token(None, sec) is None
    otro = a.secreto("admin1", "cambiada", {})                                  # cambiar una clave invalida tokens
    assert a.validar_token(t, otro, ahora=1001.0) is None
    assert a.secreto("x", "y", {"APP_SECRET": "fija"}) != a.secreto("z", "w", {"APP_SECRET": "fija"})


@pytest.mark.parametrize("entorno", [{}, {"APP_SECRET": "fija"}])
def test_la_llave_depende_de_las_dos_claves_y_es_estable(entorno):
    base = a.secreto("admin1", "lector1", entorno)
    assert a.secreto("admin1", "lector1", dict(entorno)) == base                 # mismas claves, misma llave: la sesión sigue
    for otras in (("nueva", "lector1"), ("admin1", "nueva"), ("admin1", ""), ("lector1", "admin1"), ("admin1|lector1", ""), ("", "admin1|lector1")):
        assert a.secreto(*otras, entorno) != base


def test_la_llave_depende_de_app_secret():
    con = [a.secreto("admin1", "lector1", {"APP_SECRET": s}) for s in ("uno", "dos")]
    assert con[0] != con[1]
    assert a.secreto("admin1", "lector1", {"APP_SECRET": "   "}) == a.secreto("admin1", "lector1", {})      # en blanco cuenta como ausente
    assert a.secreto("admin1", "lector1", {"APP_SECRET": " uno "}) == con[0]


def _llave_en_otro_proceso(**entorno) -> str:
    codigo = "import os; from golmodel import acceso; print(acceso.secreto('admin1', 'lector1', os.environ).hex())"
    env = {k: v for k, v in os.environ.items() if k != "APP_SECRET"} | {"PYTHONPATH": str(SRC)} | entorno
    return subprocess.run([sys.executable, "-c", codigo], env=env, capture_output=True, text=True, check=True, timeout=60).stdout.strip()


def test_sin_app_secret_la_llave_no_sale_solo_de_las_claves():
    assert _llave_en_otro_proceso() != _llave_en_otro_proceso()                  # cada proceso tiene la suya
    assert _llave_en_otro_proceso(APP_SECRET="fija") == _llave_en_otro_proceso(APP_SECRET="fija")      # con APP_SECRET, la API y la pantalla comparten llave


@pytest.mark.parametrize("firma", ["ñ", "é" * 32, "0" * 31 + "ñ", "\ud800", "", "🔐"])
def test_una_firma_que_no_es_ascii_es_un_token_invalido(firma):
    sec = a.secreto("admin1", "lector1", {})
    assert a.leer_token(f"admin.9999999999.{firma}", sec, ahora=1.0) is None
    assert a.leer_token(f"lector.9999999999.7.{firma}", sec, ahora=1.0) is None


def test_limitador_bloquea_tras_5_fallos_y_se_libera():
    lim = a.Limitador()
    for k in range(4):
        lim.fallo(ahora=100.0 + k)
    assert lim.bloqueado(ahora=105.0) == 0
    lim.fallo(ahora=104.0)                                   # quinto fallo
    assert 290 < lim.bloqueado(ahora=105.0) <= 300
    assert lim.bloqueado(ahora=104.0 + 301) == 0
    lim2 = a.Limitador()
    lim2.fallo(ahora=0.0)
    lim2.fallo(ahora=700.0)                                  # el primero ya salió de la ventana de 10 min
    assert len(lim2._fallos) == 1
    lim2.exito()
    assert lim2._fallos == []
