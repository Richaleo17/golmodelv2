"""`scripts/arranque_nube.sh` con programas de mentira: quién lanza a quién, qué pasa si uno termina y cómo se apagan. No usa la base ni la red.

Las pausas son de una décima: el guion las pide con `sleep` y la hora con `date`, y los dos también son de mentira. Corre con `sh` y, si está, con
`dash`, que es el `sh` de la imagen; los programas de mentira, con el mismo."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

GUION = Path(__file__).resolve().parents[1] / "scripts/arranque_nube.sh"
TOPE_S = 30                                                  # solo se agota si algo se atoró
# Como el de verdad, se despide una sola vez aunque el aviso se repita. No va dentro del `trap`: dash lo volvería a empezar con cada aviso.
VIVE = """avisos=0; trap 'avisos=$((avisos + 1))' TERM
echo "$yo arranca $$"; while [ -n "$MUDO" ] || [ "$avisos" -le "${SORDO:-0}" ]; do /bin/sleep 0.05; done; /bin/sleep "${TARDA:-0}"; echo "$yo fin"; exit 0"""
# En Python, como la de verdad: el guion la lanza con el aviso apagado y un programa de shell ya no podría atenderlo.
APP = """import os, signal, sys, time
def avisado(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(float(os.environ.get('TARDA', 0)))
    sys.exit(print('app fin'))
signal.signal(signal.SIGTERM, avisado)
print('app arranca', os.getpid())
while True:
    time.sleep(0.05)"""
PROGRAMAS = {
    "python": f"""case "$1" in scripts/iniciar_nube.py) echo "base"; exit "${{BASE:-0}}";; esac
[ "$*" = "-m golmodel.jobs.cierre" ] || exit 99
yo=cierre
if [ -n "$CIERRE_FALLA" ]; then
    vuelta=$(($(cat "$HORA.n" 2>/dev/null || echo 0) + 1)); echo "$vuelta" > "$HORA.n"
    [ "$vuelta" -ne 7 ] || echo 1060 > "$HORA"
    exit 3
fi
{VIVE}""",
    "uvicorn": f"""[ "$1 $2 $3 $5" = "golmodel.api.main:app --host 0.0.0.0 8123" ] || exit 99
[ -z "$APP_FALLA" ] || exit 7
exec "{sys.executable}" -u -c "{APP}"
""",
    "sleep": '[ "$1" -ge 10 ] || exec /bin/sleep 0.05\necho "pausa $1"; exec /bin/sleep "${PAUSA:-0.1}"',
    "date": 'cat "$HORA"',
}


@pytest.fixture(params=[s for s in ("sh", "dash") if shutil.which(s)])
def arrancar(request, tmp_path):
    for nombre, cuerpo in PROGRAMAS.items():
        (tmp_path / nombre).write_text(f"#!{shutil.which(request.param)}\n{cuerpo}\n")
        (tmp_path / nombre).chmod(0o755)
    (tmp_path / "hora").write_text("1000\n")
    abiertos = []

    def nuevo(**entorno: str) -> Guion:
        g = Guion(request.param, tmp_path, entorno)
        abiertos.append(g)
        return g
    yield nuevo
    for g in abiertos:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(g.p.pid, signal.SIGKILL)
        g.p.wait()


class Guion:
    def __init__(self, shell: str, carpeta: Path, entorno: dict[str, str]):
        self.salida = carpeta / "salida.txt"
        env = {"PATH": f"{carpeta}:/usr/bin:/bin", "PORT": "8123", "HORA": str(carpeta / "hora"), **entorno}
        with self.salida.open("w") as f:
            self.p = subprocess.Popen([shell, str(GUION)], stdout=f, stderr=subprocess.STDOUT, start_new_session=True, env=env)

    def lineas(self) -> list[str]:
        return self.salida.read_text().splitlines()

    def espera(self, patron: str, veces: int = 1) -> list[str]:
        """Lo que captura `patron` en cada línea que lo cumple, cuando ya van `veces`."""
        limite = time.monotonic() + TOPE_S
        while len(v := re.findall(f"(?m)^{patron}$", self.salida.read_text())) < veces:
            assert time.monotonic() < limite, self.salida.read_text()
            time.sleep(0.02)
        return v

    def vivos(self) -> list[str]:
        """Los procesos del guion que siguen corriendo."""
        r = subprocess.run(["ps", "-axo", "pgid=,stat=,command="], capture_output=True, text=True, check=True).stdout.splitlines()
        return [f for f in r if f.split()[0] == str(self.p.pid) and not f.split()[1].startswith("Z")]


def test_si_el_cierre_muere_dice_como_y_lanza_otro(arrancar):
    g = arrancar()
    [primero], [app] = g.espera(r"cierre arranca (\d+)"), g.espera(r"app arranca (\d+)")
    os.kill(int(primero), signal.SIGKILL)
    segundo = g.espera(r"cierre arranca (\d+)", 2)[1]
    assert segundo != primero and g.espera("pausa 10") and "cierre: el proceso terminó con código 137 a los 0 s; se lanza otro en 10 s" in g.lineas()
    os.kill(int(app), 0)                                     # la app ni se entera
    assert g.p.poll() is None


def test_si_falla_siempre_cada_vez_espera_mas(arrancar):
    """La séptima vez duró un minuto: vuelve a empezar en 10 s."""
    g = arrancar(CIERRE_FALLA="1", PAUSA="0.02")
    assert g.espera(r"pausa (\d+)", 9)[:9] == ["10", "20", "40", "80", "160", "160", "10", "20", "40"]
    assert g.espera("cierre: el proceso terminó con código 3 a los 60 s; se lanza otro en 10 s")


@pytest.mark.parametrize("cuando,entorno", [("corriendo", {}), ("no_oye_el_primero", {"SORDO": "1"}), ("en_pausa", {"CIERRE_FALLA": "1", "PAUSA": "60"})])
def test_al_apagarse_avisa_a_todos_y_los_espera(arrancar, cuando, entorno):
    g = arrancar(TARDA="0.5", **entorno)
    g.espera(r"app arranca \d+")
    g.espera("pausa 10" if cuando == "en_pausa" else r"cierre arranca \d+")
    g.p.send_signal(signal.SIGTERM)
    assert g.p.wait(TOPE_S) == 0
    assert g.vivos() == [] and "app fin" in g.lineas()
    if cuando != "en_pausa":
        assert "cierre fin" in g.lineas() and sum("arranca" in f for f in g.lineas()) == 2       # y no lanza otro


@pytest.mark.parametrize("muere", ["la_app", "nadie"])
def test_un_cierre_que_no_atiende_el_aviso_se_termina_a_la_fuerza(arrancar, muere):
    """Si no, con la app muerta el contenedor se quedaría encendido sin servir a nadie."""
    g = arrancar(MUDO="1")
    [cierre], [app] = g.espera(r"cierre arranca (\d+)"), g.espera(r"app arranca (\d+)")
    os.kill(int(app), signal.SIGKILL) if muere == "la_app" else g.p.send_signal(signal.SIGTERM)
    assert g.p.wait(TOPE_S) == (137 if muere == "la_app" else 0) and g.vivos() == []
    assert f"No atendió el aviso en 25 s y se termina a la fuerza: {cierre}" in g.lineas() and "cierre fin" not in g.lineas()
    assert sum("arranca" in f for f in g.lineas()) == 2


def test_la_app_termina_en_orden(arrancar, tmp_path):
    """Con el uvicorn de verdad: lo que un programa hace al terminar (ahí se guardan las llamadas en espera) se hace también al apagarse."""
    (tmp_path / "uvicorn").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m uvicorn "$@"\n')
    (tmp_path / "golmodel/api").mkdir(parents=True)
    for paquete in ("golmodel", "golmodel/api"):             # sin esto ganaría el golmodel de verdad, que en el CI está instalado
        (tmp_path / paquete / "__init__.py").touch()
    (tmp_path / "golmodel/api/main.py").write_text("import atexit\natexit.register(print, 'app en orden')\nasync def app(scope, receive, send): pass\n")
    g = arrancar(PYTHONPATH=f"{tmp_path}:{GUION.parents[1] / 'src'}", PORT="0")
    g.espera(".*Uvicorn running.*")
    g.p.send_signal(signal.SIGTERM)
    assert g.p.wait(TOPE_S) == 0 and g.vivos() == [] and "app en orden" in g.lineas()


def test_si_la_app_termina_sola_sale_con_su_codigo(arrancar):
    for _ in range(5):                                       # el cierre apenas nace: el aviso le llega en momentos distintos
        g = arrancar(APP_FALLA="1")
        assert g.p.wait(TOPE_S) == 7 and g.vivos() == [] and "app: el proceso terminó con código 7" in g.lineas()


def test_si_la_base_no_queda_lista_no_arranca_nada(arrancar):
    g = arrancar(BASE="1")
    assert g.p.wait(TOPE_S) == 1 and g.lineas() == ["base"]
