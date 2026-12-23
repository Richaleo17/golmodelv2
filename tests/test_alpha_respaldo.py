"""α de respaldo: sin una calibración con muestra suficiente manda el mercado, la versión guarda el motivo y la pantalla lo avisa."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from golmodel.config import cargar
from golmodel.modelos import elo_clubes
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import probabilidad
from golmodel.servicios import modelo, sugerencias, vistas
from golmodel.servicios.modelo import MIN_PARTIDOS_CALIBRAR, alpha_para, calibrar, calibrar_alpha
from tests.impuestos import MX
from tests.test_versiones_modelo import bd  # noqa: F401

AVISO = "α sin muestra: se usa el mercado"
AHORA = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
CUOTAS = {"1X2:1": 2.10, "1X2:X": 3.40, "1X2:2": 3.60, "OU:2.5:over": 1.90, "OU:2.5:under": 1.95}
SIN_CUOTAS = pd.DataFrame(columns=["partido_id", "seleccion", "cuota"])


def _pred(n: int, liga: str = "EPL") -> pd.DataFrame:
    return pd.DataFrame({"partido_id": range(n), "liga": liga, "1X2:1": 0.45, "1X2:X": 0.28, "1X2:2": 0.27,
                         "OU:2.5:over": 0.52, "y_1x2": np.arange(n) % 3, "y_over25": np.arange(n) % 2})


def _cuotas(n: int, selecciones=tuple(CUOTAS)) -> pd.DataFrame:
    return pd.DataFrame([(i, s, CUOTAS[s]) for i in range(n) for s in selecciones],
                        columns=["partido_id", "seleccion", "cuota"])


def _falta(n: int) -> dict:
    return {"motivo": "muestra_insuficiente", "n": n}


# ------------------------------------------------------------------ el respaldo es el mercado

def test_alpha_sin_calibrar_es_mercado():
    assert alpha_para({}, cargar(), "EPL", "1X2") == (0.0, False)


def test_config_real_no_trae_alpha_positivo_sin_licencia():
    assert cargar()["mercado"]["alpha_por_defecto"] == 0.0


def test_panel_sin_alpha_no_mezcla_modelo():
    m_modelo, m_mercado = matriz_marcadores(2.2, 0.7, 0.0), matriz_marcadores(1.2, 1.3, 0.0)
    f = {"partido_id": 1, "liga": "EPL", "liga_nombre": "Premier League", "inicio": AHORA, "estado": "programado",
         "local": "A", "visitante": "B", "local_id": 1, "visitante_id": 2, "goles_local": None, "goles_visitante": None,
         "matriz": m_modelo.p.ravel().tolist(), "lambda_local": 2.2, "lambda_visitante": 0.7, "rho": 0.0,
         "lambda_mercado_local": 1.2, "lambda_mercado_visitante": 1.3, "ajuste_local": 0.0, "ajuste_visitante": 0.0,
         "solo_mercado": False, "cr_scores": {}, "crs_total": 20.0, "crs_alerta": "BAJA", "crs_veto": False,
         "crs_selecciones_vetadas": []}
    info = sugerencias.analizar_partido(f, {}, {1: 30.0, 2: 30.0}, {}, {}, cargar(), ZoneInfo("America/Mexico_City"), perfil=MX)
    assert info["over25"] == probabilidad(m_mercado, "OU:2.5:over")
    assert info["btts"] == probabilidad(m_mercado, "BTTS:si")
    assert info["_piernas"] and all(x.p == probabilidad(m_mercado, x.seleccion) for x in info["_piernas"])


# ------------------------------------------------------------------ la calibración guarda por qué no hay α

@pytest.mark.parametrize("n_pred, cuotas, n_1x2, n_ou", [
    (400, SIN_CUOTAS, 0, 0),
    (400, _cuotas(400, ("1X2:1", "1X2:2")), 0, 0),
    (400, _cuotas(MIN_PARTIDOS_CALIBRAR - 1), MIN_PARTIDOS_CALIBRAR - 1, MIN_PARTIDOS_CALIBRAR - 1),
], ids=["sin_cuotas", "faltan_selecciones", "pocos_cruces"])
def test_sin_muestra_no_hay_alpha_y_queda_el_motivo(n_pred, cuotas, n_1x2, n_ou):
    alpha, motivo = calibrar_alpha(_pred(n_pred), cuotas, "shin")
    assert alpha == {}
    assert motivo == {"1X2": _falta(n_1x2), "OU:2.5": _falta(n_ou)}


def test_con_muestra_justa_hay_alpha_y_no_hay_motivo():
    alpha, motivo = calibrar_alpha(_pred(MIN_PARTIDOS_CALIBRAR), _cuotas(MIN_PARTIDOS_CALIBRAR), "shin")
    assert set(alpha) == {"EPL", "_global"} and set(alpha["_global"]) == {"1X2", "OU:2.5"}
    assert motivo == {}


def test_el_motivo_es_por_mercado():
    alpha, motivo = calibrar_alpha(_pred(400), _cuotas(400, ("1X2:1", "1X2:X", "1X2:2")), "shin")
    assert set(alpha["_global"]) == {"1X2"} and motivo == {"OU:2.5": _falta(0)}


def test_calibrar_con_poco_historico_deja_el_motivo():
    df = pd.DataFrame({"inicio": pd.date_range(end=AHORA, periods=20, freq="D"), "goles_local": 1.0})
    hp = calibrar(df, cargar(), AHORA, _cuotas(400))
    assert hp["calibrado"] is False and hp["alpha"] == {}
    assert hp["alpha_motivo"] == {"1X2": _falta(20), "OU:2.5": _falta(20)}


def test_calibrar_guarda_el_motivo_fuera_de_alpha(monkeypatch):
    n = 400
    df = pd.DataFrame({"partido_id": range(n), "inicio": pd.date_range(end=AHORA, periods=n, freq="h"),
                       "local": [f"L{i}" for i in range(n)], "visitante": [f"V{i}" for i in range(n)],
                       "goles_local": 1.0, "xg_local": np.nan})
    pred = _pred(n).drop(columns="partido_id").assign(omitido=None, **{c: df[c] for c in ("inicio", "local", "visitante")})
    monkeypatch.setattr(modelo, "buscar", lambda *a, **k: pd.DataFrame(
        [{"xi": 0.002, "w_xg": 0.0, "log_loss_1x2": 1.0, "n": n}]))
    monkeypatch.setattr(modelo, "walkforward", lambda *a, **k: pred)
    monkeypatch.setattr(elo_clubes, "calibrar_ensamble", lambda *a, **k: {"activo": False})
    hp = calibrar(df, cargar(), AHORA, _cuotas(120))
    assert hp["calibrado"] is True and hp["alpha"] == {}
    assert hp["alpha_motivo"] == {"1X2": _falta(120), "OU:2.5": _falta(120)}
    assert calibrar(df, cargar(), AHORA, _cuotas(n))["alpha_motivo"] == {}


# ------------------------------------------------------------------ la pantalla lo avisa

def _version(c, dias: int, hp: dict, tipo: str = "semanal") -> None:
    cuando = AHORA - timedelta(days=dias)
    c.execute("""INSERT INTO versiones_modelo (creado_en, origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config,
                                               config_hash, codigo_version)
                 VALUES (%s, 'produccion', %s, %s, 1000, %s::jsonb, '{}'::jsonb, 'h', 'v')""",
              (cuando, tipo, cuando, json.dumps(hp)))


def _avisos(c) -> list[str]:
    return [a for a in vistas.estado(c, cargar(), AHORA)["alertas"] if AVISO in a]


SIN_ALPHA = {"calibrado": True, "alpha": {}, "alpha_motivo": {"1X2": _falta(120), "OU:2.5": _falta(80)}}
CELDA = {"valor": 0.0, "n": 500, "log_loss_adj": 0.96, "log_loss_modelo": 0.97, "log_loss_mercado": 0.96}


def test_estado_avisa_que_no_hay_muestra(bd):  # noqa: F811
    assert _avisos(bd) == []                                     # sin versiones todavía no hay nada que decir de α
    _version(bd, 3, SIN_ALPHA)
    (aviso,) = _avisos(bd)
    assert "1X2: 120 de 300" in aviso and "OU:2.5: 80 de 300" in aviso


def test_estado_lee_el_motivo_de_la_ultima_semanal(bd):  # noqa: F811
    _version(bd, 5, {**SIN_ALPHA, "calibrado": False})
    _version(bd, 1, {"calibrado": False, "alpha": {}}, tipo="diario")      # la diaria no hereda el motivo
    assert len(_avisos(bd)) == 1
    _version(bd, 0, {"calibrado": True, "alpha": {"_global": {"1X2": CELDA, "OU:2.5": CELDA}}, "alpha_motivo": {}})
    assert _avisos(bd) == []


def test_estado_no_avisa_si_el_respaldo_no_se_usa(bd):  # noqa: F811
    """Con α de 1X2, a un mercado sin muestra le toca una fracción de ese α: no es «se usa el mercado»."""
    _version(bd, 1, {"calibrado": True, "alpha": {"_global": {"1X2": CELDA}}, "alpha_motivo": {"OU:2.5": _falta(80)}})
    assert _avisos(bd) == []


def test_calibracion_se_puede_leer_con_el_motivo_guardado(bd):  # noqa: F811
    _version(bd, 2, SIN_ALPHA)
    cal = vistas.calibracion(bd)
    assert cal["calibrado"] is True and cal["filas"] == []
    _version(bd, 1, {"calibrado": True, "alpha": {"_global": {"1X2": CELDA}}, "alpha_motivo": {"OU:2.5": _falta(80)}})
    assert [(f["liga"], f["mercado"], f["partidos"]) for f in vistas.calibracion(bd)["filas"]] == [("Todas (agrupado)", "1X2", 500)]
