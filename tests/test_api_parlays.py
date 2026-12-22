"""`/parlays_usuario/{fecha}` y `/pago_boleto`: los números de dinero de cada boleto llegan hechos y después de impuestos. Sin base de datos."""
from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from golmodel.api import main
from golmodel.config import cargar
from golmodel.servicios import parlays_usuario, sugerencias
from tests.impuestos import despliegue_sin_impuestos

BASE = cargar()
SECCIONES = ("que_meter", "sonadoras", "boletos")


def _partido(k: int) -> dict:
    """Un partido por jugar cuya pierna cae en las tres bandas de los boletos según `k`."""
    p = (0.80, 0.70, 0.66)[k % 3]
    return {"partido_id": k, "liga": "EPL", "liga_nombre": "Premier", "local": f"L{k}", "visitante": f"V{k}", "hora": "15:00", "estado": "programado",
            "prediccion": True, "confianza": 8.0, "fuente": "mercado", "gana": {"favorito": f"L{k}", "p": p}, "primer_gol": {"equipo": f"L{k}", "p": 0.40}}


@pytest.fixture
def cliente(monkeypatch):
    class _S:
        cfg = {**BASE, "parlays_usuario": {**BASE["parlays_usuario"], "incluir_nfl": False, "incluir_tenis": False, "incluir_nba": False}}
        reloj = staticmethod(lambda: datetime(2026, 11, 14, 12, tzinfo=timezone.utc))
    monkeypatch.setitem(main.app.dependency_overrides, main.servicio, lambda: _S())
    monkeypatch.setitem(main.app.dependency_overrides, main.conexion, lambda: None)
    monkeypatch.setattr(sugerencias, "panel", lambda conn, cfg, d, ahora: {"partidos": [_partido(k + 100 * d.day) for k in range(12)]})
    monkeypatch.setattr(parlays_usuario, "auditar", lambda *a: {"activo": False})
    return TestClient(main.app)


def _boletos(r: dict) -> list[dict]:
    return [x for s in SECCIONES for x in r[s]]


def test_respuesta_trae_los_numeros_de_dinero(cliente):
    r = cliente.get("/parlays_usuario/2026-11-14").json()
    assert all(r[s] for s in SECCIONES)
    for x in _boletos(r):
        p = math.prod(pi["p"] for pi in x["piernas"])
        assert x["p"] == pytest.approx(p)
        assert x["momio_justo"] == pytest.approx(1 / p)
        assert x["pago_por_unidad_justo"] == pytest.approx(0.93 / p)                 # el impuesto va una vez, sobre el boleto: no 0.93 por pierna
        assert x["cuota_equilibrio_neta"] == pytest.approx(1 / (0.93 * p))
        assert 0 <= x["cuota_min_mostrar"] - x["cuota_equilibrio_neta"] < 0.01 + 1e-9 and x["momio_min"]           # hacia arriba
        assert x["casa"] == BASE["mercado"]["casa_manual_nombre"]
        assert x["cuota_justa"] == x["momio_justo"]                                  # el campo de antes sigue, con el mismo número
    assert "momio justo" in r["aviso_pago"]


def test_sin_impuestos_el_neto_y_el_bruto_coinciden(cliente, monkeypatch, tmp_path):
    despliegue_sin_impuestos(monkeypatch, tmp_path)
    r = cliente.get("/parlays_usuario/2026-11-14").json()
    assert _boletos(r) and all(x["pago_por_unidad_justo"] == x["momio_justo"] == x["cuota_equilibrio_neta"] for x in _boletos(r))
    assert r["aviso_pago"] is None                                                    # a momio justo ya se recupera lo apostado
    assert cliente.get("/pago_boleto", params={"momio": "4.00", "p": 0.25}).json() == {
        "momio": 4.0, "pago_por_unidad": 4.0, "ganancia_por_unidad": 3.0, "ev_neto": 0.0, "llega_al_equilibrio": True}


def test_sin_boletos_no_hay_aviso(cliente, monkeypatch):
    monkeypatch.setattr(sugerencias, "panel", lambda *a: {"partidos": []})
    r = cliente.get("/parlays_usuario/2026-11-14").json()
    assert not _boletos(r) and r["aviso_pago"] is None


@pytest.mark.parametrize("momio, decimal", [("4.00", 4.0), ("4", 4.0), ("+300", 4.0), ("-200", 1.5), ("−200", 1.5), (" 4,00 ", 4.0), ("4.00x", 4.0)])
def test_el_momio_se_escribe_como_lo_muestra_la_casa(cliente, momio, decimal):
    r = cliente.get("/pago_boleto", params={"momio": momio, "p": 0.5})
    assert r.status_code == 200 and r.json()["momio"] == decimal
    assert r.json()["pago_por_unidad"] == pytest.approx(0.93 * decimal)
    assert r.json()["ganancia_por_unidad"] == pytest.approx(0.93 * decimal - 1)
    assert r.json()["ev_neto"] == pytest.approx(0.5 * 0.93 * decimal - 1)


@pytest.mark.parametrize("momio", ["", "300", "1", "1.00", "0.5", "+50", "abc", "nan", "inf", "1,250", "1e3", "9999.0"])
def test_un_momio_que_no_se_entiende_no_da_numeros(cliente, momio):
    """«300» puede ser +300 (paga 4.00) o 300.00: se pregunta, no se adivina."""
    r = cliente.get("/pago_boleto", params={"momio": momio, "p": 0.5})
    assert r.status_code == 422 and "+300" in r.json()["detail"]


@pytest.mark.parametrize("p", ["0", "-0.1", "1.1", "nan"])
def test_la_probabilidad_del_boleto_se_valida(cliente, p):
    assert cliente.get("/pago_boleto", params={"momio": "4.00", "p": p}).status_code == 422


def test_el_minimo_que_se_muestra_llega_al_equilibrio_y_un_centavo_menos_no(cliente):
    for x in _boletos(cliente.get("/parlays_usuario/2026-11-14").json()):
        llega = [cliente.get("/pago_boleto", params={"momio": f"{m:.2f}", "p": x["p"]}).json()["llega_al_equilibrio"]
                 for m in (x["cuota_min_mostrar"], x["cuota_min_mostrar"] - 0.01)]
        assert llega == [True, False]
