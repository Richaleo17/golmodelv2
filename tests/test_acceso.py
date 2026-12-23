"""Acceso con contraseña: roles, modo seguro por defecto, tokens y freno de intentos (5 fallos en 10 min bloquean 5 min a esa conexión)."""
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from golmodel import acceso as a, usuarios
from golmodel.api import main, seguridad
from golmodel.config import cargar, config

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
    for _ in range(4):
        lim2.fallo(ahora=700.0)                              # el primero ya salió de la ventana de 10 min
    assert lim2.bloqueado(ahora=700.0) == 0
    lim2.exito(lim2.reservar(ahora=700.0))                   # entrar no cambia los fallos que ya había
    lim2.fallo(ahora=701.0)
    assert lim2.bloqueado(ahora=701.0) == 300


# ------------------------------------------------------------------ freno: un intento se reserva antes de revisar la clave
def test_entrar_devuelve_solo_su_propio_intento():
    lim = a.Limitador()
    for k in range(4):
        lim.fallo(lim.reservar("casa", ahora=100.0 + k), ahora=100.0 + k)
    dueno = lim.reservar("casa", ahora=105.0)
    assert dueno.espera == 0
    lim.exito(dueno)
    lim.exito(dueno)                                         # resolverlo dos veces no cambia nada
    lim.fallo(dueno, ahora=105.0)
    assert lim.bloqueado("casa", ahora=105.0) == 0
    quinto = lim.reservar("casa", ahora=106.0)
    lim.fallo(quinto, ahora=106.0)
    assert lim.reservar("casa", ahora=107.0).espera == 299


def test_entrar_muchas_veces_seguidas_no_bloquea():
    lim = a.Limitador()
    for k in range(50):
        i = lim.reservar("casa", ahora=100.0 + k)
        assert i.espera == 0
        lim.exito(i)


def test_los_intentos_en_curso_ocupan_lugar_hasta_resolverse():
    lim = a.Limitador()
    en_curso = [lim.reservar("casa", ahora=100.0) for _ in range(5)]
    sexto = lim.reservar("casa", ahora=100.0)
    assert [i.espera for i in en_curso] == [0] * 5 and 0 < sexto.espera <= 5      # espera corta: todavía no hay bloqueo
    lim.fallo(sexto, ahora=100.0)                                                 # no se admitió, así que no cuenta
    lim.exito(en_curso[0])
    assert lim.reservar("casa", ahora=100.0).espera == 0
    olvidados = a.Limitador()
    for _ in range(5):
        olvidados.reservar("casa", ahora=0.0)
    assert olvidados.reservar("casa", ahora=599.0).espera > 0 and olvidados.reservar("casa", ahora=601.0).espera == 0


def test_reservar_es_atomico_entre_hilos():
    for _ in range(20):
        lim, salida = a.Limitador(), threading.Barrier(16)

        def intentar(_):
            salida.wait(10)
            return lim.reservar("casa").espera == 0
        with ThreadPoolExecutor(16) as hilos:
            assert sum(hilos.map(intentar, range(16))) == 5


def test_cada_conexion_lleva_su_cuenta_y_el_total_solo_avisa(caplog):
    lim = a.Limitador()
    with caplog.at_level(logging.WARNING, logger="golmodel.acceso"):
        for k in range(59):
            lim.fallo(lim.reservar(f"red-{k // 4}", ahora=100.0), ahora=100.0)
        assert not caplog.records
        for k in range(200):
            lim.fallo(lim.reservar(f"otra-{k // 4}", ahora=101.0), ahora=101.0)
    assert len(caplog.records) == 1 and "red-" not in caplog.text and "otra-" not in caplog.text      # un aviso por ventana, sin direcciones
    assert lim.reservar("casa", ahora=101.0).espera == 0
    for _ in range(5):
        lim.fallo(lim.reservar("red-x", ahora=102.0), ahora=102.0)
    assert lim.reservar("red-x", ahora=102.0).espera == 300 and lim.reservar("casa", ahora=102.0).espera == 0


def test_la_memoria_del_freno_esta_acotada():
    lim = a.Limitador(max_sujetos=100)
    for k in range(5):
        lim.fallo(lim.reservar("bloqueada", ahora=0.0), ahora=0.0)
    for k in range(99):
        lim.reservar(f"n{k}", ahora=1.0)
    assert lim.bloqueado("bloqueada", ahora=1.0) > 0 and len(lim._cuentas) == 100
    for k in range(500):
        lim.reservar(f"m{k}", ahora=2.0)
    assert len(lim._cuentas) == 100
    lim.reservar("sola", ahora=2000.0)                       # lo vencido se retira solo
    assert list(lim._cuentas) == ["sola"]


def test_sujeto_del_freno():
    assert a.sujeto_freno("203.0.113.5", None) == a.sujeto_freno("198.51.100.7", None) == ""       # sin dato confiable: una cuenta para todos
    assert a.sujeto_freno("203.0.113.5", 1) == "203.0.113.5"
    assert a.sujeto_freno("2001:db8:1:2::a", 1) == a.sujeto_freno("2001:db8:1:2:ffff::b", 1) != a.sujeto_freno("2001:db8:1:3::a", 1)      # IPv6: por red /64
    assert a.sujeto_freno("equipo-local", 0) == "equipo-local"


# ------------------------------------------------------------------ dirección de quien entra
@pytest.mark.parametrize("reenviada,proxies,esperada", [
    ("203.0.113.5", 1, "203.0.113.5"),
    ("192.0.2.9, 203.0.113.5", 1, "203.0.113.5"),
    ("192.0.2.9, 203.0.113.5, 10.0.0.1", 2, "203.0.113.5"),
    ("203.0.113.5,10.0.0.1", 2, "203.0.113.5"),
    ("2001:db8::1, 10.0.0.1", 2, "2001:db8::1"),
    ("::ffff:203.0.113.5", 1, "203.0.113.5"),
    ("203.0.113.5", 2, "10.9.9.9"),                          # llegan menos valores que proxies: la dirección de la conexión
    ("", 1, "10.9.9.9"),
    ("no-es-ip", 1, "10.9.9.9"),
    ("192.0.2.9, <b>x</b>", 1, "10.9.9.9"),
    ("192.0.2.9", 0, "10.9.9.9"),                            # sin proxies delante, la cabecera no se usa
    ("192.0.2.9, 10.0.0.1", None, "192.0.2.9"),              # sin definir: como hasta ahora
    ("", None, "10.9.9.9"),
])
def test_ip_de_quien_entra(reenviada, proxies, esperada):
    assert usuarios.ip_cliente(reenviada, "10.9.9.9", proxies) == esperada


def test_proxies_confiables_es_opcional_y_solo_cuenta_en_render(monkeypatch, tmp_path):
    assert "proxies_confiables" in cargar()["acceso"]
    monkeypatch.setitem(config()["acceso"], "proxies_confiables", 2)
    assert seguridad.proxies_confiables({"RENDER": "true"}) == 2 and seguridad.proxies_confiables({}) is None
    texto = (SRC.parent / "config/config.yaml").read_text(encoding="utf-8")
    for valor, valido in (("null", True), ("0", True), ("3", True), ("-1", False), ("true", False), ("1.5", False), ("dos", False), ("11", False)):
        f = tmp_path / "c.yaml"
        f.write_text("\n".join(f"  proxies_confiables: {valor}" if x.strip().startswith("proxies_confiables:") else x for x in texto.splitlines()))
        if valido:
            cargar(f)
        else:
            with pytest.raises(ValueError, match="proxies_confiables"):
                cargar(f)


# ------------------------------------------------------------------ el freno en POST /auth/login
ADMIN, LECTOR = "clave-admin-1", "clave-lector-2"


class ControlMudo:
    """El registro de accesos escribe en la base; aquí no hace falta."""

    def __init__(self):
        self.filas = []

    def anotar(self, *args, **k):
        self.filas.append(args)


@pytest.fixture
def control_mudo():
    return ControlMudo()


@pytest.fixture
def entrar(monkeypatch, control_mudo):
    """entrar(clave, red) → respuesta de POST /auth/login con la app en Render, detrás de dos proxies, y sin base de datos."""
    for k, v in {"RENDER": "true", "APP_PASSWORD": ADMIN, "APP_VIEWER_PASSWORD": LECTOR, "APP_SECRET": "secreto-de-prueba-3"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(config()["acceso"], "proxies_confiables", 2)
    monkeypatch.setattr(seguridad, "limitador", a.Limitador())
    monkeypatch.setattr(main, "control", lambda: control_mudo)
    monkeypatch.setattr(main.db, "conectar", lambda *_, **__: (_ for _ in ()).throw(RuntimeError("sin base")))
    cli = TestClient(main.app)

    def _entrar(clave, red="203.0.113.5"):
        return cli.post("/auth/login", json={"clave": clave}, headers={"X-Forwarded-For": f"{red}, 10.0.0.1"} if red else {})
    return _entrar


def test_login_un_acceso_correcto_conserva_los_fallos_anteriores(entrar):
    assert [entrar("mala").status_code for _ in range(4)] == [401] * 4
    assert entrar(LECTOR).status_code == 200
    assert entrar("mala").status_code == 401                 # el quinto fallo en 10 min
    r = entrar("mala")
    assert r.status_code == 429 and 290 < int(r.headers["Retry-After"]) <= 300


def test_login_simultaneo_revisa_como_maximo_5_claves(entrar, monkeypatch):
    revisar, juntos = a.verificar, threading.Barrier(40)

    def despacio(*args):
        time.sleep(0.1)
        return revisar(*args)
    monkeypatch.setattr(a, "verificar", despacio)

    def uno(_):
        juntos.wait(30)
        return entrar("mala").status_code
    with ThreadPoolExecutor(40) as hilos:
        codigos = list(hilos.map(uno, range(40)))
    assert set(codigos) == {401, 429} and codigos.count(401) <= 5


def test_login_correcto_repetido_no_se_frena(entrar):
    assert [entrar(ADMIN).status_code for _ in range(12)] == [200] * 12


def test_login_el_freno_de_una_red_no_alcanza_a_otra(entrar):
    assert [entrar("mala", "198.51.100.7").status_code for _ in range(6)] == [401] * 5 + [429]
    assert entrar(ADMIN, "198.51.100.7").status_code == 429
    assert entrar(ADMIN, "203.0.113.5").status_code == 200


def test_login_con_la_cabecera_repetida_cuenta_por_la_red_de_confianza(entrar, control_mudo):
    cli = TestClient(main.app)
    codigos = [cli.post("/auth/login", json={"clave": "mala"},
                        headers=[("X-Forwarded-For", f"192.0.2.{k}"), ("X-Forwarded-For", "203.0.113.5, 10.0.0.1")]).status_code for k in range(6)]
    assert codigos == [401] * 5 + [429]
    assert {f[4] for f in control_mudo.filas} == {"203.0.113.5"}


def test_login_sin_proxies_definidos_hay_una_cuenta_para_todos(entrar, monkeypatch, caplog):
    monkeypatch.setitem(config()["acceso"], "proxies_confiables", None)
    with caplog.at_level(logging.WARNING):
        assert entrar(ADMIN).status_code == 200              # el aviso que permite medirlos: cuántas direcciones, nunca cuáles
    avisos = [r.getMessage() for r in caplog.records if "proxies_confiables" in r.getMessage()]
    assert len(avisos) == 1 and " 2 " in avisos[0] and "203.0.113" not in avisos[0] and "10.0.0.1" not in avisos[0]
    assert [entrar("mala", f"198.51.100.{k}").status_code for k in range(6)] == [401] * 5 + [429]
    assert entrar(ADMIN).status_code == 429


def test_login_que_termina_en_error_cuenta_como_fallo(entrar, monkeypatch):
    def falla(*_):
        raise RuntimeError("falla de prueba")
    monkeypatch.setattr(a, "verificar", falla)
    for _ in range(5):
        with pytest.raises(RuntimeError):
            entrar("mala")
    assert entrar("mala").status_code == 429


def test_login_de_una_persona_bloqueada_no_frena_a_los_demas(entrar, monkeypatch):
    class Conexion:
        def close(self):
            pass
    monkeypatch.setattr(main.db, "conectar", lambda *_, **__: Conexion())
    monkeypatch.setattr(usuarios, "entrar", lambda conn, clave: {"id": 7, "nombre": "Luis", "bloqueado": True} if clave == "codigo-de-luis" else None)
    assert [entrar("codigo-de-luis").status_code for _ in range(8)] == [403] * 8
    assert entrar(ADMIN).status_code == 200
