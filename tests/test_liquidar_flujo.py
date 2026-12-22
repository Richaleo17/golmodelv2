"""Flujo de `servicios/liquidacion.liquidar` con una conexión falsa: qué se paga, qué se devuelve y qué espera.

La conexión contesta las consultas con filas a mano y guarda cada INSERT como {columna: valor}, así que las pruebas miran
lo que se guardaría y no el texto del SQL.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone

import pytest

from golmodel.config import cargar
from golmodel.servicios.liquidacion import liquidar, resultado_seleccion

CFG = cargar()
INICIO = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)
AHORA = INICIO + timedelta(hours=4)
LITERALES = {"true": True, "false": False, "null": None}


class _Filas(list):
    def fetchall(self):
        return list(self)


class _Conn:
    def __init__(self, picks=(), cierre=(), parlays=(), bloques=None):
        self._picks, self._cierre, self._parlays, self._bloques = list(picks), list(cierre), list(parlays), bloques or {}
        self.guardado: dict[str, list[dict]] = {"pick_liquidaciones": [], "parlay_liquidaciones": []}

    def execute(self, sql, params=()):
        if m := re.search(r"INSERT INTO (\w+)\s*\(([^)]*)\)\s*VALUES\s*\(([^)]*)\)", sql):
            self.guardado[m[1]].append(self._fila(m[2], m[3], params))
            return _Filas()
        if "FROM parlays_sugeridos" in sql:
            return _Filas(self._parlays)
        if "FROM parlay_bloques" in sql:
            return _Filas(self._bloques[params[0]])
        if "FROM picks" in sql:
            return _Filas(self._picks)
        if "FROM cuotas" in sql:
            return _Filas(self._cierre)
        raise AssertionError(f"consulta inesperada: {sql}")

    @staticmethod
    def _fila(columnas: str, valores: str, params) -> dict:
        cols, vals, resto = [c.strip() for c in columnas.split(",")], [v.strip() for v in valores.split(",")], iter(params)
        fila = {}
        for c, v in zip(cols, vals, strict=True):
            if v == "%s":
                fila[c] = next(resto)
            elif v.lower() in LITERALES:
                fila[c] = LITERALES[v.lower()]
            else:
                fila[c] = v[1:-1] if v.startswith("'") else float(v)
        assert next(resto, None) is None, "sobran parámetros"
        return fila


def _pick(seleccion="1X2:1", gl=2, gv=0, **kw) -> dict:
    return dict(id=1, partido_id=100, seleccion=seleccion, stake_u=1.5, cuota_sugerida=2.10, casa="bet365", inicio=INICIO,
                estado="finalizado", goles_local=gl, goles_visitante=gv, resultado_confirmado=True, conflicto=False) | kw


def _cuota(casa, seleccion, cuota, id_=1) -> dict:
    return {"id": id_, "casa": casa, "seleccion": seleccion, "cuota": cuota, "fuente": "odds_api"}


# Pinnacle 1.90 / 3.80 / 3.80 con 5.26% de margen; bet365 cerró en 2.00
CIERRE = [_cuota("pinnacle", "1X2:1", 1.90, 11), _cuota("pinnacle", "1X2:X", 3.80, 12), _cuota("pinnacle", "1X2:2", 3.80, 13),
          _cuota("bet365", "1X2:1", 2.00, 21), _cuota("bet365", "AH:local:-1.0", 2.00, 22)]


def _liquidar_pick(pk, cierre=CIERRE, ahora=AHORA) -> tuple[list[dict], dict]:
    conn = _Conn(picks=[pk], cierre=cierre)
    res = liquidar(conn, CFG, ahora)
    return conn.guardado["pick_liquidaciones"], res


# ------------------------------------------------------------------ resultado de una selección

@pytest.mark.parametrize("s, gl, gv, esperado", [
    ("AH:local:-1.0", 2, 0, "gana"), ("AH:local:-1.0", 2, 1, "nulo"), ("AH:local:-1.0", 1, 1, "pierde"),
    ("AH:visitante:+1.0", 1, 1, "gana"), ("AH:visitante:+1.0", 2, 1, "nulo"), ("AH:visitante:+1.0", 2, 0, "pierde"),
    ("AH:local:-1.5", 2, 1, "pierde"), ("OU:2.5:over", 2, 1, "gana"), ("OU:2.5:over", 1, 1, "pierde"),
    ("1X2:X", 0, 0, "gana"), ("DC:1X", 0, 1, "pierde"),
])
def test_resultado_seleccion(s, gl, gv, esperado):
    assert resultado_seleccion(s, gl, gv) == esperado


# ------------------------------------------------------------------ picks

def test_ganada_paga_stake_por_cuota_menos_uno_y_mide_clv():
    (fila,), res = _liquidar_pick(_pick())
    assert (fila["pick_id"], fila["resultado"], fila["sin_clv"]) == (1, "gana", False)
    assert fila["ganancia_u"] == pytest.approx(1.65)                         # 1.5 · (2.10 − 1)
    assert fila["cuota_cierre"] == 2.00 and fila["cuota_cierre_id"] == 21    # cierre de la misma casa
    assert fila["clv_log"] == pytest.approx(math.log(1.05))                  # positivo: se tomó mejor cuota que la de cierre
    assert 0.49 < fila["p_cierre_justa"] < 1 / 1.90                          # Pinnacle ya sin margen
    assert fila["clv_ev"] == pytest.approx(fila["p_cierre_justa"] * 2.10 - 1)
    assert res["picks"] == 1 and res["bloqueados_por_conflicto"] == 0


def test_perdida_cuesta_el_stake():
    (fila,), _ = _liquidar_pick(_pick(gl=0, gv=1))
    assert fila["resultado"] == "pierde" and fila["ganancia_u"] == -1.5


def test_push_devuelve_el_stake():
    (fila,), res = _liquidar_pick(_pick("AH:local:-1.0", 2, 1))
    assert fila["resultado"] == "nulo" and fila["ganancia_u"] == 0
    assert res["picks"] == 1


@pytest.mark.parametrize("estado", ["cancelado", "abandonado"])
def test_anulada_devuelve_el_stake_sin_clv(estado):
    """Fija cuánto se devuelve, no cuándo: se liquida 8 días después del inicio, pasada cualquier espera."""
    (fila,), res = _liquidar_pick(_pick(gl=None, gv=None, estado=estado, resultado_confirmado=False), ahora=INICIO + timedelta(days=8))
    assert (fila["resultado"], fila["ganancia_u"], fila["sin_clv"]) == ("nulo", 0, True)
    assert res["picks"] == 1


@pytest.mark.parametrize("kw", [{"resultado_confirmado": False}, {"conflicto": True}, {"resultado_confirmado": False, "conflicto": True}])
def test_sin_confirmar_o_en_conflicto_no_liquida(kw):
    filas, res = _liquidar_pick(_pick(**kw))
    assert filas == [] and res["picks"] == 0 and res["bloqueados_por_conflicto"] == 1


def test_captura_manual_se_compara_con_el_cierre_de_la_referencia():
    (fila,), _ = _liquidar_pick(_pick(casa="manual"))
    assert fila["cuota_cierre"] == 1.90 and fila["cuota_cierre_id"] == 11
    assert fila["clv_log"] == pytest.approx(math.log(2.10 / 1.90))


def test_sin_cierre_a_los_7_dias_liquida_sin_clv():
    (fila,), res = _liquidar_pick(_pick(), cierre=[], ahora=INICIO + timedelta(days=7))
    assert (fila["resultado"], fila["sin_clv"]) == ("gana", True) and fila["ganancia_u"] == pytest.approx(1.65)
    assert res["sin_clv"] == 1 and res["picks"] == 1


# ------------------------------------------------------------------ parlays

def _pierna(cuota, gana=True, **kw) -> dict:
    return dict(seleccion_a="1X2:1", seleccion_b=None, cuota=cuota, estado="finalizado", goles_local=1 if gana else 0,
                goles_visitante=0, resultado_confirmado=True, conflicto=False) | kw


ANULADA = {"estado": "cancelado", "goles_local": None, "goles_visitante": None, "resultado_confirmado": False}


def _liquidar_parlay(*piernas) -> tuple[list[dict], dict]:
    conn = _Conn(parlays=[{"id": 5, "stake_u": 0.5}], bloques={5: list(piernas)})
    res = liquidar(conn, CFG, AHORA)
    return conn.guardado["parlay_liquidaciones"], res


def test_parlay_ganado_paga_el_producto_de_las_cuotas():
    (fila,), res = _liquidar_parlay(_pierna(2.0), _pierna(1.5), _pierna(1.8))
    assert fila["resultado"] == "gana" and fila["cuota_final"] == pytest.approx(5.4)
    assert fila["ganancia_u"] == pytest.approx(2.2)                          # 0.5 · (5.4 − 1)
    assert res["parlays"] == 1


def test_parlay_perdido_cuesta_el_stake():
    (fila,), _ = _liquidar_parlay(_pierna(2.0), _pierna(1.5, gana=False), _pierna(1.8))
    assert fila["resultado"] == "pierde" and fila["ganancia_u"] == -0.5


def test_parlay_con_pierna_anulada_se_paga_sin_ella():
    (fila,), _ = _liquidar_parlay(_pierna(2.0), _pierna(1.5), _pierna(1.8, **ANULADA))
    assert fila["resultado"] == "reducido" and fila["cuota_final"] == pytest.approx(3.0)
    assert fila["ganancia_u"] == pytest.approx(1.0)                          # 0.5 · (3.0 − 1)


def test_parlay_con_una_anulada_y_una_fallada_pierde():
    (fila,), _ = _liquidar_parlay(_pierna(2.0), _pierna(1.5, gana=False), _pierna(1.8, **ANULADA))
    assert fila["resultado"] == "pierde" and fila["ganancia_u"] == -0.5


def test_parlay_con_todas_anuladas_devuelve_el_stake():
    (fila,), _ = _liquidar_parlay(*[_pierna(c, **ANULADA) for c in (2.0, 1.5, 1.8)])
    assert fila["resultado"] == "nulo" and fila["ganancia_u"] == 0


@pytest.mark.parametrize("kw, bloqueados", [
    ({"resultado_confirmado": False}, 1), ({"conflicto": True}, 1),
    ({"estado": "programado", "goles_local": None, "goles_visitante": None, "resultado_confirmado": False}, 0),
])
def test_parlay_espera_a_que_todas_las_piernas_esten_resueltas(kw, bloqueados):
    filas, res = _liquidar_parlay(_pierna(2.0), _pierna(1.5), _pierna(1.8, **kw))
    assert filas == [] and res["parlays"] == 0 and res["bloqueados_por_conflicto"] == bloqueados
