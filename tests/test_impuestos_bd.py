"""El impuesto en los picks guardados, con PostgreSQL real y el mundo simulado de `test_integracion` (ADR 0016).

Un pick guarda la cuota que publica la casa y su valor neto, y se sigue revaluando con la cuenta con la que se registró: los de antes de
descontar impuestos, en bruto. Un despliegue sin impuestos hace de «versión anterior».

Las cuentas de `cotizar`: a `de_mas = 1.07` la casa paga 7 % sobre la probabilidad de decisión; sin impuestos deja +7 % y con el perfil del
repo, 1.07 · 0.93 = 0.9951, −0.49 %.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from golmodel import repositorio as repo
from golmodel.casas import hash_reglas
from golmodel.config import hash_config
from golmodel.servicios import prediccion, sugerencias, vistas
from tests.impuestos import MX, despliegue_sin_impuestos, paga
from tests.test_exposicion_diaria import HOY, Dia, dia  # noqa: F401
from tests.test_integracion import cargado, cfg, dsn, mundo  # noqa: F401


@pytest.fixture
def vacio(dia) -> Dia:  # noqa: F811
    """El mismo día sin nada comprometido: la persona descartó los picks que había."""
    for pk in dia.picks:
        dia.evento(pk, "descartado_usuario")
    assert dia.usado() == 0.0
    return dia


def _cotiza(d: Dia, de_mas: float) -> None:
    """Cinco minutos después, la casa paga lo mismo de más en las dos selecciones que ofrece en cada partido."""
    d.ahora += timedelta(minutes=5)
    for s in ("1X2:1", "OU:2.5:over"):
        d.cotizar(de_mas=de_mas, s=s)


def _corre(d: Dia, de_mas: float) -> list[dict]:
    _cotiza(d, de_mas)
    return d.recalcular()[0]


@pytest.fixture
def anterior(monkeypatch, tmp_path):
    """La corrida `f` como la hace la versión sin impuestos."""
    def correr(f):
        with monkeypatch.context() as m:
            despliegue_sin_impuestos(m, tmp_path)
            return f()
    return correr


def _filas(d: Dia, picks: list[dict]) -> list[dict]:
    return d.conn.execute("SELECT * FROM picks WHERE id = ANY(%s) ORDER BY id", ([pk["id"] for pk in picks],)).fetchall()


def _eventos(d: Dia, picks: list[dict]) -> list[dict]:
    return d.conn.execute("SELECT pick_id, tipo, detalle FROM pick_eventos WHERE pick_id = ANY(%s) ORDER BY id", ([pk["id"] for pk in picks],)).fetchall()


# ------------------------------------------------------------------ lo que se guarda

def test_el_pick_guarda_la_cuota_de_la_casa_el_valor_neto_y_la_huella_de_las_reglas(vacio):
    nuevos = _filas(vacio, _corre(vacio, 1.2))
    assert nuevos
    for p in nuevos:
        neta = float(p["cuota_sugerida"]) * 0.93
        assert p["ev"] == pytest.approx(p["p_adj"] * neta - 1, abs=1e-3) and p["ev"] == pytest.approx(0.116, abs=2e-3)       # 1.2 · 0.93 − 1
        assert p["kelly_completo"] == pytest.approx(p["ev"] / (neta - 1), abs=2e-3) and p["ev"] >= p["umbral_edge"]
        assert p["config_hash"] == hash_reglas(vacio.cfg, MX)
    version = vacio.conn.execute("SELECT config_hash FROM versiones_modelo WHERE id = %s", (vacio.vid,)).fetchone()["config_hash"]
    assert version == hash_config(vacio.cfg) != nuevos[0]["config_hash"]                     # el impuesto no cambia el modelo


def test_un_valor_que_solo_existe_antes_de_impuestos_no_da_picks(vacio, anterior):
    assert _corre(vacio, 1.07) == []
    assert anterior(lambda: vacio.recalcular()[0])                                           # sin impuestos sí los daba


def test_sin_impuestos_se_guarda_la_cuenta_de_siempre(vacio, anterior):
    nuevos = _filas(vacio, anterior(lambda: _corre(vacio, 1.07)))
    assert nuevos
    for p in nuevos:
        q = vacio.conn.execute("SELECT cuota FROM cuotas WHERE id = %s", (p["cuota_id"],)).fetchone()
        cuota = float(q["cuota"])
        assert p["ev"] == p["p_adj"] * cuota - 1.0
        assert p["kelly_completo"] == ((cuota - 1.0) * p["p_adj"] - (1.0 - p["p_adj"])) / (cuota - 1.0)
        assert p["config_hash"] == hash_config(vacio.cfg)


# ------------------------------------------------------------------ los picks que ya estaban abiertos

def test_la_primera_corrida_no_toca_los_picks_registrados_sin_impuestos(vacio, anterior):
    viejos = anterior(lambda: _corre(vacio, 1.07))
    antes, usado = _filas(vacio, viejos), vacio.usado()
    assert usado > 0 and all(prediccion._cuenta_del_pick(p | {"p_push": 0.0}, MX) is prediccion.EN_BRUTO for p in antes)
    for _ in range(3):
        assert not {pk["partido_id"] for pk in _corre(vacio, 1.07)} & {pk["partido_id"] for pk in viejos}
    assert _eventos(vacio, viejos) == [] and _filas(vacio, viejos) == antes and vacio.usado() == usado


def test_un_pick_registrado_sin_impuestos_pierde_valor_cuando_baja_su_cuota(vacio, anterior):
    viejos = anterior(lambda: _corre(vacio, 1.07))
    _corre(vacio, 1.02)                                                                      # +2 %, menos que cualquier umbral
    eventos = _eventos(vacio, viejos)
    assert [(e["pick_id"], e["tipo"]) for e in eventos] == [(pk["id"], "valor_perdido") for pk in viejos]
    assert all(e["detalle"]["ev_nuevo"] == pytest.approx(0.02, abs=2e-3) for e in eventos)


def test_un_pick_neto_se_revalua_en_neto(vacio):
    nuevos = _corre(vacio, paga(1.10))
    assert nuevos and _corre(vacio, paga(1.09)) == [] and _eventos(vacio, nuevos) == []
    _corre(vacio, 1.07)
    eventos = _eventos(vacio, nuevos)
    assert [(e["pick_id"], e["tipo"]) for e in eventos] == [(pk["id"], "valor_perdido") for pk in nuevos]
    assert all(e["detalle"]["ev_nuevo"] == pytest.approx(-0.0049, abs=2e-3) for e in eventos)


def test_la_version_anterior_no_cierra_ni_repite_un_pick_neto(vacio, anterior):
    """Dos versiones vivas a la vez, o una vuelta atrás: la anterior mide en bruto, que es más holgado."""
    nuevos = _corre(vacio, paga(1.10))
    con_pick, usado = {pk["partido_id"] for pk in nuevos}, vacio.usado()
    assert not {pk["partido_id"] for pk in anterior(lambda: _corre(vacio, paga(1.10)))} & con_pick
    assert _eventos(vacio, nuevos) == [] and usado <= vacio.usado() <= 5.0


# ------------------------------------------------------------------ lo que muestran las vistas

def test_ninguna_vista_ofrece_como_valor_lo_que_no_llega_a_su_umbral_neto(vacio):
    _cotiza(vacio, 1.07)
    pan, det = sugerencias.panel(vacio.conn, vacio.cfg, HOY, vacio.ahora), vistas.dia(vacio.conn, vacio.cfg, HOY, vacio.ahora)
    jugadas = [j for p in pan["partidos"] for j in p["jugadas"] if j["seleccion"] in ("1X2:1", "OU:2.5:over")]
    mercados = [m for p in det for m in p["mercados"] if m["seleccion"] in ("1X2:1", "OU:2.5:over")]
    assert jugadas and mercados and pan["valor"] == []
    for x in (*jugadas, *mercados):
        assert x["ev"] == pytest.approx(-0.0049, abs=2e-3) and x["cuota_casa"] < x["cuota_min"]
    assert not any(j["valor"] for j in jugadas) and {m["clasificacion"] for m in mercados} == {"sin_valor"}


def test_una_cuota_no_valida_no_tumba_las_vistas_del_dia(vacio):
    pid = vacio.libres()[0]
    vacio.conn.execute("""INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                          VALUES (%s, %s, '1X2:1', 'NaN', 'actual', 'odds_api', %s, gen_random_uuid())""",
                       (pid, repo.casa_id(vacio.conn, "bet365"), vacio.ahora + timedelta(seconds=1)))
    vacio.ahora += timedelta(minutes=1)
    det = next(p for p in vistas.dia(vacio.conn, vacio.cfg, HOY, vacio.ahora) if p["partido_id"] == pid)
    fila = next(m for m in det["mercados"] if m["seleccion"] == "1X2:1")
    assert "cuota_casa" not in fila and "ev" not in fila and fila["cuota_min"] > 1
    pan = next(p for p in sugerencias.panel(vacio.conn, vacio.cfg, HOY, vacio.ahora)["partidos"] if p["partido_id"] == pid)
    assert all(j["cuota_casa"] is None for j in pan["jugadas"] if j["seleccion"] == "1X2:1")
