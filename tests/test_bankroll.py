"""Banca: Kelly con cuota distinta de 2.0, entradas no válidas y límite diario agotado. Valores a mano, sin base de datos."""
from __future__ import annotations

import random

import pytest

from golmodel.motor import bankroll as bk


def test_kelly_divide_entre_la_ganancia_neta():
    # f* = (b·p − q) / b
    assert bk.kelly(0.40, 3.0) == pytest.approx(0.10)          # (2 · 0.40 − 0.60) / 2
    assert bk.kelly(0.70, 1.5) == pytest.approx(0.10)          # (0.5 · 0.70 − 0.30) / 0.5


def test_sexta_apuesta_en_otro_partido_respeta_5u():
    apuestas = [bk.Apuesta(f"a{k}", "simple", frozenset({k}), 1.0, 0.0010 - 0.0001 * k) for k in range(1, 7)]
    r = bk.asignar_exposicion(apuestas, max_diaria_u=5.0)
    assert {a.id: a.stake_final_u for a in r.apuestas} == {f"a{k}": 1.0 for k in range(1, 6)}
    assert r.exposicion_u == 5.0
    (sexta,) = r.excluidas
    assert sexta.id == "a6" and sexta.stake_final_u == 0.0 and sexta.nota == "límite diario alcanzado"


def test_sexta_apuesta_tras_un_recorte_tambien_queda_fuera():
    # 2 + 2 + (2 recortada a 1) = 5u; la siguiente, en otro partido, ya no cabe
    apuestas = [bk.Apuesta(f"a{k}", "simple", frozenset({k}), 2.0, 0.0010 - 0.0001 * k) for k in range(1, 5)]
    r = bk.asignar_exposicion(apuestas, max_diaria_u=5.0)
    assert [a.stake_final_u for a in r.apuestas] == [2.0, 2.0, 1.0]
    assert r.exposicion_u == 5.0 and [a.id for a in r.excluidas] == ["a4"]


# ------------------------------------------------------------------ el límite diario, en milésimas

RESIDUO = [0.548, 0.646, 0.8, 0.062, 0.267, 1.72, 1.087, 1.456, 2.0]      # la séptima se recorta y restar en coma flotante deja un residuo


def _en_orden(stakes) -> list[bk.Apuesta]:
    """Una apuesta por partido, en ese orden de crecimiento."""
    return [bk.Apuesta(f"a{k}", "simple", frozenset({k}), s, 0.01 - 0.0001 * k) for k, s in enumerate(stakes, start=1)]


def test_residuo_flotante_no_da_stake_cero():
    r = bk.asignar_exposicion(_en_orden(RESIDUO), max_diaria_u=5.0)
    assert [a.stake_final_u for a in r.apuestas] == [0.548, 0.646, 0.8, 0.062, 0.267, 1.72, 0.957]
    assert r.exposicion_u == 5.0
    assert {a.id: a.nota for a in r.excluidas} == {"a8": "límite diario alcanzado", "a9": "límite diario alcanzado"}


def test_un_dia_lleno_con_residuo_no_da_stake_cero():
    r = bk.asignar_exposicion(_en_orden([2.0, 0.5]), max_diaria_u=5.0 - 4.999999999999998)       # falta menos de una milésima
    assert r.apuestas == [] and r.exposicion_u == 0.0 and [a.stake_final_u for a in r.excluidas] == [0.0, 0.0]


def test_ningun_dia_pasa_del_limite_ni_acepta_stake_cero():
    azar = random.Random(19)
    for _ in range(2000):
        ap = _en_orden([round(azar.uniform(0.001, 2.0), 3) for _ in range(12)])
        tope = round(azar.uniform(0.0, 5.0), 3)
        r = bk.asignar_exposicion(ap, max_diaria_u=tope)
        suma = round(sum(a.stake_final_u for a in r.apuestas), 3)
        assert all(a.stake_final_u > 0 for a in r.apuestas) and suma == r.exposicion_u <= tope
        assert suma == min(tope, round(sum(a.stake_u for a in ap), 3))     # y aprovecha todo lo que cabe


# ------------------------------------------------------------------ entradas que no son números válidos

NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize("p,cuota", [(0.5, c) for c in (1.0, 0.5, 0.0, -2.0, NAN, INF, -INF)]
                         + [(p, 2.0) for p in (0.0, 1.0, -0.1, 1.1, NAN, INF, -INF)])
def test_kelly_rechaza_cuota_menor_o_igual_a_1_y_p_fuera_de_rango(p, cuota):
    with pytest.raises(ValueError):
        bk.kelly(p, cuota)
    with pytest.raises(ValueError):
        bk.kelly_push(p, 0.3, cuota)


@pytest.mark.parametrize("pierde", [0.0, -0.1, 1.0, 0.6, NAN, INF])        # 0.5 + 0.6 pasa de 1
def test_kelly_con_devolucion_rechaza_una_p_de_perder_no_valida(pierde):
    with pytest.raises(ValueError):
        bk.kelly_push(0.5, pierde, 2.0)


def test_sin_valor_no_es_un_error():
    assert bk.kelly(0.40, 2.0) == pytest.approx(-0.20) and bk.kelly_push(0.30, 0.50, 2.0) == pytest.approx(-0.25)
    assert bk.kelly(0.001, 1.001) < 0 and 0 < bk.kelly(0.999, 1.01) < 1
    assert bk.stake_u(bk.kelly(0.40, 2.0), fraccion=0.25, max_u=2.0, unidad_pct=0.01) == 0.0


@pytest.mark.parametrize("f", [NAN, INF, -INF])
def test_stake_rechaza_un_kelly_que_no_es_un_numero(f):
    with pytest.raises(ValueError):
        bk.stake_u(f, fraccion=0.25, max_u=2.0, unidad_pct=0.01)


@pytest.mark.parametrize("malo", [{"stake_u": NAN}, {"stake_u": INF}, {"log_crec": NAN}])
@pytest.mark.parametrize("lugar", [0, 2, 4])
def test_stake_nan_no_anula_el_tope(malo, lugar):
    buenas = _en_orden([2.0, 2.0, 2.0, 2.0])
    mala = bk.Apuesta(**{"id": "x", "tipo": "simple", "partidos": frozenset({99}), "stake_u": 2.0, "log_crec": 0.5, **malo})
    r = bk.asignar_exposicion([*buenas[:lugar], mala, *buenas[lugar:]], max_diaria_u=5.0)
    assert [(a.id, a.stake_final_u) for a in r.apuestas] == [("a1", 2.0), ("a2", 2.0), ("a3", 1.0)]
    assert r.exposicion_u == 5.0 and mala.stake_final_u == 0.0 and mala.nota == "stake no válido"


@pytest.mark.parametrize("limite", [NAN, INF, -INF, -1.0, 0.0])
def test_sin_un_limite_valido_no_se_asigna_nada(limite):
    r = bk.asignar_exposicion(_en_orden([2.0, 1.0]), max_diaria_u=limite)
    assert r.apuestas == [] and len(r.excluidas) == 2 and all(a.stake_final_u == 0.0 for a in r.excluidas)


# ------------------------------------------------------------------ una apuesta que no se recorta

@pytest.mark.parametrize("lugar,final,nota", [
    (0.5, 0.5, ""), (0.499, 0.0, "no cabe en el límite diario (0.5 > 0.499)"), (0.0, 0.0, "límite diario alcanzado")])
def test_una_apuesta_entera_cabe_completa_o_queda_sin_stake(lugar, final, nota):
    a = bk.Apuesta("v3", "parlay", frozenset({1, 2}), 0.5, 0.1, entera=True)
    r = bk.asignar_exposicion([a], max_diaria_u=lugar)
    assert (a.stake_final_u, a.nota, r.exposicion_u) == (final, nota, final)


def test_el_lugar_que_no_usa_una_apuesta_entera_es_para_la_siguiente():
    a, b = bk.Apuesta("v3", "parlay", frozenset({1, 2}), 0.5, 0.2, entera=True), bk.Apuesta("s", "simple", frozenset({3}), 2.0, 0.1)
    r = bk.asignar_exposicion([a, b], max_diaria_u=0.3)
    assert r.excluidas == [a] and r.apuestas == [b] and b.stake_final_u == r.exposicion_u == 0.3
