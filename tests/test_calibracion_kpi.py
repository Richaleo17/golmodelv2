"""Laboratorio por KPI: recalibración logística con corte temporal, prueba fuera de muestra, modo sombra y aplicación en el Diario."""
import copy
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from golmodel.config import cargar
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios import calibracion_kpi as ck
from golmodel.servicios import sugerencias
from tests.impuestos import MX, paga

CFG = cargar()


def _datos(n, sobreconfiada=True, semilla=1):
    rng = np.random.default_rng(semilla)
    filas = []
    for i in range(n):
        p = float(rng.uniform(0.55, 0.95))
        real = 0.5 + (p - 0.5) * 0.4 if sobreconfiada else p          # la app dice 90% y pasa ~66%
        filas.append((f"2026-11-{1 + i * 28 // n:02d}", p, bool(rng.random() < real)))
    return filas


def test_pocos_datos_no_ajusta():
    r = ck.ajustar_kpi("Ganador", _datos(30), CFG)
    assert r.estado == "insuficiente" and (r.a, r.b) == (0.0, 1.0) and r.sesgo > 0


def test_app_sobreconfiada_se_corrige_y_activa():
    r = ck.ajustar_kpi("Ganador", _datos(600), CFG)
    assert r.estado == "activa" and r.b < 0.8 and r.brier_despues < r.brier_antes
    assert ck.aplicar(0.9, r.a, r.b) < 0.85


def test_bien_calibrada_no_se_activa():
    r = ck.ajustar_kpi("Más de 1.5", _datos(600, sobreconfiada=False, semilla=3), CFG)
    assert r.estado == "sin_mejora" and abs(r.b - 1) < 0.35


@pytest.mark.parametrize("n", [90, 600])
def test_bien_calibrada_no_se_activa_en_19_de_20_semillas(n):
    estados = [ck.ajustar_kpi("Ganador", _datos(n, sobreconfiada=False, semilla=s), CFG).estado for s in range(20)]
    assert estados.count("sin_mejora") >= 19, estados


def test_mejora_que_no_pasa_la_prueba_unilateral_no_activa():
    """Mejora el Brier más que `mejora_min`, pero la diferencia por partido no llega a z: no basta."""
    exigente = copy.deepcopy(CFG)
    exigente["calibracion_kpi"]["z"] = 50.0
    r = ck.ajustar_kpi("Ganador", _datos(600), exigente)
    assert r.brier_antes - r.brier_despues >= CFG["calibracion_kpi"]["mejora_min"] and r.estado == "sin_mejora"


def test_tarjetas_del_diario_usan_la_subrama_activa():
    info = {"mercados": [{"clave": "ganador", "p": 0.9, "titulo": "Ganador"}, {"clave": "mas25", "p": 0.6, "titulo": "+2.5"}]}
    sugerencias._calibrar_tarjetas(info, {"Ganador": {"a": 0.0, "b": 0.5, "version": 3}}, CFG, perfil=MX)
    g, o = info["mercados"]
    assert g["p_original"] == 0.9 and g["p"] < 0.8 and g["calibrado"] == "v3" and g["nivel"] == "MEDIA"
    assert "calibrado" not in o and o["p"] == 0.6


# ------------------------------------------------------------------ modo sombra

SUBRAMA = {"version": 21, "n": 114, "a": 0.349, "b": 1.022, "estado": "activa"}


class _Conn:
    """Conexión mínima para `sugerencias.panel`: solo responde las selecciones de la predicción 7."""
    P = {"1X2:1": 0.571, "1X2:X": 0.240, "1X2:2": 0.189, "OU:2.5:over": 0.56}

    def execute(self, sql, params=None):
        filas = [{"prediccion_id": 7, "seleccion": s, "p_modelo": p, "p_mercado": p, "p_adj": p, "alpha": 0.0, "alpha_calibrado": True,
                  "p_mercado_consenso": False} for s, p in self.P.items()] if "FROM predicciones_seleccion" in sql else []

        class Cursor(list):
            fetchall = lambda self: list(self)                                    # noqa: E731
            fetchone = lambda self: self[0] if self else None                     # noqa: E731
        return Cursor(filas)


def _panel(monkeypatch, modo=None, **partido):
    fila = dict(partido_id=1, liga="EPL", liga_id=1, liga_nombre="Premier League", solo_mercado=False, local_id=10, visitante_id=20,
                local="Local FC", visitante="Visita FC", inicio=datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc), estado="programado",
                goles_local=None, goles_visitante=None, matriz=matriz_marcadores(1.6, 1.1, -0.05).aplanada(), lambda_local=1.6,
                lambda_visitante=1.1, rho=-0.05, lambda_mercado_local=None, lambda_mercado_visitante=None, ajuste_local=0.0,
                ajuste_visitante=0.0, crs_total=0, crs_alerta="BAJA", crs_veto=False, crs_selecciones_vetadas=[], cr_scores=None,
                arbitro=None, prediccion_id=7, version_id=3) | partido
    monkeypatch.setattr(sugerencias, "_cargar", lambda conn, d: [fila])
    monkeypatch.setattr(sugerencias, "panel_v3", lambda conn, d, zona: None)
    monkeypatch.setattr(sugerencias.repo, "tiene_tabla", lambda conn, nombre: False)
    monkeypatch.setattr(sugerencias.repo, "cuotas_vigentes", lambda conn, pid: pd.DataFrame())
    monkeypatch.setattr(ck, "vigentes", lambda *a, **k: {"Ganador": dict(SUBRAMA), "Más de 2.5": dict(SUBRAMA)})
    cfg = copy.deepcopy(CFG)
    if modo:
        cfg["calibracion_kpi"]["modo"] = modo
    p = sugerencias.panel(_Conn(), cfg, date(2026, 11, 8), datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc))["partidos"][0]
    return p, {m["clave"]: m for m in p["mercados"]}


def test_la_configuracion_del_repo_esta_en_sombra():
    assert CFG["calibracion_kpi"]["modo"] == "sombra" and ck.modo(CFG) == "sombra"


@pytest.mark.parametrize("valor", [None, "", "Activo", "activa", True, "otro"])
def test_solo_la_palabra_exacta_saca_del_modo_sombra(valor):
    assert ck.modo({"calibracion_kpi": {"modo": valor}}) == "sombra"
    assert ck.modo({}) == "sombra" and ck.modo({"calibracion_kpi": {"modo": "activo"}}) == "activo"


def test_sombra_no_toca_p_ni_cuota_min(monkeypatch):
    p, m = _panel(monkeypatch)
    g, u = p["gana"], CFG["valor"]["umbral_edge"]
    assert m["ganador"]["p"] + g["empate"] + g["p_rival"] == pytest.approx(1.0)
    assert m["ganador"]["p"] == g["p"] == pytest.approx(0.571)
    assert m["ganador"]["cuota_min"] == pytest.approx(paga((1 + u) / 0.571)) and m["ganador"]["cuota_min"] > 1 / 0.571
    jugada = {j["seleccion"]: j for j in p["jugadas"]}["OU:2.5:over"]
    assert m["mas25"]["p"] == jugada["p"] == 0.56 and m["mas25"]["cuota_min"] == pytest.approx(jugada["cuota_min"])
    assert not any("calibrado" in x or "p_original" in x for x in m.values())


def test_modo_activo_aplica_la_subrama_salvo_en_solo_mercado(monkeypatch):
    _, m = _panel(monkeypatch, "activo")
    assert m["ganador"]["calibrado"] == "v21" and m["ganador"]["p"] == pytest.approx(ck.aplicar(0.571, 0.349, 1.022))
    _, m = _panel(monkeypatch, "activo", solo_mercado=True)
    assert m["ganador"]["p"] == pytest.approx(0.571) and "calibrado" not in m["ganador"]
