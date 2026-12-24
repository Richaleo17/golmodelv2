"""Qué copas juegan los clubes de cada liga y cuáles sigue el sistema (config: crs.copas)."""
from __future__ import annotations

from copy import deepcopy
from datetime import date

import pytest

from golmodel.config import cargar
from golmodel.ingesta.competiciones import compiten, copas_sin_seguir, es_copa_de

CFG = cargar()
NOVIEMBRE = [date(2026, 11, 11), date(2026, 11, 13)]


def _completas(dias, cfg=CFG):
    return {l for l in cfg["ligas_activas"] if not copas_sin_seguir(l, cfg, dias)}


def test_en_que_ligas_se_siguen_todas_las_copas():
    assert set(CFG["ligas_activas"]) <= set(CFG["crs"]["copas"]["ligas"])
    assert _completas(NOVIEMBRE) == {"LL", "MX1"}
    assert _completas([date(2027, 2, 4), date(2027, 2, 6)]) == set()                # Supercopa de España y Concacaf Champions Cup
    assert _completas([date(2027, 1, 30), date(2027, 2, 1)]) == set()               # el plazo toca febrero
    assert _completas([date(2027, 4, 6), date(2027, 4, 8)]) == {"LL"}
    assert copas_sin_seguir("BR1", CFG, NOVIEMBRE) == ["Copa do Brasil", "campeonatos estatales"]


def test_la_lista_de_copas_vale_solo_para_su_temporada():
    hasta = date.fromisoformat(CFG["crs"]["copas"]["vigente_hasta"])
    assert _completas([date(2027, 6, 28), hasta]) == {"LL"}
    assert _completas([hasta, date(2027, 7, 1)]) == set()
    assert "vigente_hasta" in copas_sin_seguir("LL", CFG, [date(2027, 7, 1)])[0]


def test_una_copa_se_sigue_si_la_configuracion_la_consulta():
    """Al agregar una copa a `competiciones_mercado` la liga queda cubierta sin tocar nada más; al apagarla, deja de estarlo."""
    cfg = deepcopy(CFG)
    cfg["competiciones_mercado"]["patrones"] += ["fa_cup", "efl_cup"]
    assert _completas(NOVIEMBRE, cfg) == {"LL", "MX1", "EPL"}
    cfg["competiciones_mercado"]["excluir"].append("copa_del_rey")
    assert copas_sin_seguir("LL", cfg, NOVIEMBRE) == ["Copa del Rey"]
    cfg["competiciones_mercado"]["activo"] = False
    assert _completas(NOVIEMBRE, cfg) == set()
    assert copas_sin_seguir("LL", CFG, NOVIEMBRE, {"soccer_spain_copa_del_rey"}) == ["Copa del Rey"]
    assert copas_sin_seguir("BEL", CFG, NOVIEMBRE)                                  # sin lista no se puede afirmar nada


@pytest.mark.parametrize("clave, si, no", [
    ("soccer_uefa_champs_league", {"EPL", "LL", "SA", "L1", "POR"}, {"BR1", "MX1", "MLS", "MXF"}),
    ("soccer_uefa_champs_league_qualification", {"LL", "POR"}, {"BR1", "MXF"}),
    ("soccer_uefa_champs_league_women", set(), set(CFG["ligas_activas"])),
    ("soccer_spain_copa_del_rey", {"LL"}, {"EPL", "MX1", "BR1"}),
    ("soccer_conmebol_copa_libertadores", {"BR1"}, {"LL", "EPL", "POR", "MX1"}),
    ("soccer_concacaf_leagues_cup", {"MX1", "MLS"}, {"LL", "BR1", "MXF"}),
    ("soccer_copa_nueva", {"EPL", "LL", "BR1", "MX1", "BUN"}, {"MXF"}),
    ("soccer_copa_nueva_women", {"MXF"}, {"EPL", "MX1", "BUN"}),
])
def test_que_ligas_juegan_cada_competicion(clave, si, no):
    copas = CFG["crs"]["copas"]["ligas"]
    assert {l for l in si | no if compiten(clave, l, copas)} == si


@pytest.mark.parametrize("clave, si", [
    ("soccer_uefa_champs_league", {"EPL", "LL", "SA", "L1", "POR", "BUN", "ERE"}), ("soccer_uefa_champs_league_qualification", {"EPL", "LL", "SA", "L1", "POR", "BUN", "ERE"}),
    ("soccer_uefa_champs_league_women", set()), ("soccer_spain_copa_del_rey", {"LL"}), ("soccer_germany_dfb_pokal", {"BUN"}),
    ("soccer_conmebol_copa_libertadores", {"BR1"}), ("soccer_concacaf_leagues_cup", {"MX1", "MLS"}), ("soccer_efl_champ", set()),
    ("soccer_turkey_super_league", set()), ("soccer_copa_nueva", set())])
def test_de_que_ligas_es_cada_copa(clave, si):
    """Solo las de su lista: que falle otra competición no quita lo que se sabe de sus clubes."""
    assert {l for l in CFG["ligas_activas"] if es_copa_de(clave, l, CFG["crs"]["copas"]["ligas"])} == si
