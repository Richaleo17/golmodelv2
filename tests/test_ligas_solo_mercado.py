"""Ligas nacionales que entran solo con el mercado: Arabia Saudí, Championship, Turquía y Argentina (decisión del 2026-12-23)."""
from __future__ import annotations

import sys
import uuid
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta import competiciones
from golmodel.ingesta.normalizacion import ResolverEquipos, clave, semillas
from golmodel.ingesta.pipeline import Pipeline, _por_pedir, cargar_historico
from golmodel.ingesta.proveedores import espn, fotmob
from golmodel.ingesta.proveedores.espn import EventoESPN
from golmodel.ingesta.tipos import CuotaExterna, PartidoExterno
from golmodel.integracion import benchmark
from golmodel.servicios import boleto, calendario_espn, parlays_usuario, sugerencias, vistas
from tests.mundo_multiliga import LIGAS, Mundo, cadenas, configuracion
from tests.test_boleto import _cfg
from tests.test_duplicados_equipos import _duplicado_mercado, _equipo_liga
from tests.test_fase_partidos_bd import base, bd  # noqa: F401 (fixtures)
from tests.test_resultados_solo_mercado import AHORA, DIA, H, UCL, _ESPN, _etapa, _guardado, _guion, _Odds, _partido

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import corregir_catalogo  # noqa: E402

RAIZ = Path(__file__).resolve().parents[1]
CFG = cargar()
ARABIA, CHAMPIONSHIP = "soccer_saudi_arabia_pro_league", "soccer_efl_champ"
TURQUIA, ARGENTINA = "soccer_turkey_super_league", "soccer_argentina_primera_division"
# clave en The Odds API: (ESPN, FotMob, país). El país «Inglaterra» es el de `ligas.pais` de la Premier.
LIGAS_NUEVAS = {CHAMPIONSHIP: ("eng.2", 48, "Inglaterra"), ARABIA: ("ksa.1", 536, "Arabia Saudí"),
                TURQUIA: ("tur.1", 71, "Turquía"), ARGENTINA: ("arg.1", 112, "Argentina")}
# Fútbol de la lista pública de The Odds API (https://the-odds-api.com/sports-odds-data/sports-apis.html, 23-dic-2026), sin las ligas con modelo.
OFRECIDAS = """africa_cup_of_nations argentina_primera_division australia_aleague austria_bundesliga brazil_serie_b chile_campeonato china_superleague
    concacaf_gold_cup concacaf_leagues_cup conmebol_copa_america conmebol_copa_libertadores conmebol_copa_sudamericana denmark_superliga efl_champ
    england_efl_cup england_efl_trophy england_league1 england_league2 fa_cup fifa_club_world_cup fifa_world_cup fifa_world_cup_qualifiers_europe
    fifa_world_cup_qualifiers_south_america fifa_world_cup_winner fifa_world_cup_womens finland_veikkausliiga france_coupe_de_france france_ligue_two
    germany_bundesliga2 germany_bundesliga_women germany_dfb_pokal germany_liga3 greece_super_league italy_coppa_italia italy_serie_b japan_j_league
    korea_kleague1 league_of_ireland norway_eliteserien poland_ekstraklasa russia_premier_league saudi_arabia_pro_league spain_copa_del_rey
    spain_segunda_division spl sweden_allsvenskan sweden_superettan switzerland_superleague turkey_super_league uefa_champs_league
    uefa_champs_league_qualification uefa_champs_league_women uefa_euro_qualification uefa_europa_conference_league uefa_europa_league
    uefa_european_championship uefa_nations_league""".split()
# Los clubes de la temporada 2026-27 como los nombra ESPN (scoreboard de cada liga, agosto-diciembre de 2026).
CLUBES = {
    ARABIA: "Abha|Al Ahli|Al Diriyah|Al Ettifaq|Al Faisaly|Al Fateh|Al Fayha|Al Hazem|Al Hilal|Al Ittihad|Al Khaleej|Al Kholood|Al Nassr|Al Qadsiah|"
            "Al Riyadh|Al Shabab|Al Taawoun|Neom SC",
    CHAMPIONSHIP: "Birmingham City|Blackburn Rovers|Bolton Wanderers|Bristol City|Burnley|Cardiff City|Charlton Athletic|Derby County|Lincoln City|"
                  "Middlesbrough|Millwall|Norwich City|Portsmouth|Preston North End|Queens Park Rangers|Sheffield United|Southampton|Stoke City|"
                  "Swansea City|Watford|West Bromwich Albion|West Ham United|Wolverhampton Wanderers|Wrexham",
    TURQUIA: "Alanyaspor|Amed SFK|Besiktas|Caykur Rizespor|Erzurum BB|Eyupspor|Fenerbahce|Galatasaray|Gaziantep FK|Genclerbirligi|Goztepe|"
             "Istanbul Basaksehir|Kasimpasa|Kocaelispor|Konyaspor|Samsunspor|Trabzonspor|Çorum FK",
    ARGENTINA: "Aldosivi|Argentinos Juniors|Atlético Tucumán|Banfield|Barracas Central|Belgrano (Córdoba)|Boca Juniors|"
               "Central Córdoba (Santiago del Estero)|Defensa y Justicia|Deportivo Madryn|Deportivo Riestra|Estudiantes de La Plata|"
               "Estudiantes de Río Cuarto|Gimnasia (Mendoza)|Gimnasia La Plata|Godoy Cruz Antonio Tomba|Huracán|Independiente|Independiente Rivadavia|"
               "Instituto (Córdoba)|Lanús|Newell's Old Boys|Platense|Racing Club|River Plate|Rosario Central|San Lorenzo|Sarmiento (Junín)|"
               "Talleres (Córdoba)|Tigre|Unión (Santa Fe)|Vélez Sarsfield"}
CLUBES = {k: v.split("|") for k, v in CLUBES.items()}
REPETIDOS = {"Norwich City": "Norwich", "West Ham United": "West Ham", "Wolverhampton Wanderers": "Wolves"}


@pytest.fixture(autouse=True)
def _sin_memoria():
    calendario_espn._ULTIMA.clear()
    yield
    calendario_espn._ULTIMA.clear()


def _elegidas(claves, cm=None):
    return [d["key"] for d in competiciones.elegir_competiciones([{"key": k} for k in claves], set(), cm or CFG["competiciones_mercado"])]


# ------------------------------------------------------------------ qué entra
def test_de_todo_lo_que_ofrece_the_odds_api_solo_entran_esas_cuatro_ligas():
    ofrecidas = [f"soccer_{k}" for k in OFRECIDAS]
    copas = {k for k in ofrecidas if any(x in k for x in ("uefa_", "world_cup", "concacaf_", "conmebol_", "copa_del_rey"))}
    copas -= {"soccer_fifa_world_cup_winner", "soccer_fifa_world_cup_womens"}
    assert set(_elegidas(ofrecidas)) == copas | set(LIGAS_NUEVAS)
    assert set(_elegidas(ofrecidas)[-4:]) == set(LIGAS_NUEVAS)                  # las últimas: si se llega al tope de créditos, ceden ellas y no una copa


@pytest.mark.parametrize("otra", [
    "saudi_arabia_first_division", "saudi_arabia_kings_cup", "saudi_arabia_super_cup", "saudi_arabia_pro_league_winner", "saudi_arabia_pro_league_women",
    "efl_champ_winner", "england_efl_cup", "england_league1", "efl_trophy", "turkey_1_lig", "turkey_cup", "turkey_super_cup",
    "turkey_super_league_winner", "turkey_super_league_women", "argentina_primera_nacional", "argentina_primera_division_women",
    "argentina_primera_division_winner", "argentina_copa_argentina", "copa_argentina", "argentina_supercopa", "argentina_copa_de_la_liga"])
def test_no_se_cuela_otra_competicion_del_mismo_pais(otra):
    assert _elegidas([f"soccer_{otra}"]) == []


def test_las_guardadas_en_noviembre_se_reactivan_y_las_demas_siguen_fuera(bd):  # noqa: F811
    siguen_fuera = ["soccer_germany_bundesliga2", "soccer_france_ligue_two", "soccer_italy_serie_b", "soccer_brazil_serie_b",
                    "soccer_spain_segunda_division", "soccer_spl", "soccer_japan_j_league"]
    for k in [*LIGAS_NUEVAS, *siguen_fuera]:
        repo.asegurar_liga_mercado(bd, k, k)
    bd.execute("UPDATE ligas SET activa = false WHERE solo_mercado")
    repo.sincronizar_ligas(bd, CFG)
    activas = {r["clave"] for r in bd.execute("SELECT odds_api_sport_key AS clave FROM ligas WHERE solo_mercado AND activa")}
    assert activas >= set(LIGAS_NUEVAS) and not activas & set(siguen_fuera)
    assert "BEL" not in repo.ligas(bd)


@pytest.mark.parametrize("k", LIGAS_NUEVAS)
def test_cada_liga_tiene_espn_fotmob_y_pais(bd, k):  # noqa: F811
    slug, numero, pais = LIGAS_NUEVAS[k]
    assert espn.liga_espn(f"MK:{k}") == slug and fotmob.liga_fotmob(f"MK:{k}") == numero
    assert competiciones.paises_de(f"MK:{k}") == {pais}
    assert not competiciones.es_femenil(k)


# ------------------------------------------------------------------ clubes
def test_ningun_club_se_confunde_con_otro_de_su_liga_ni_de_una_con_modelo():
    de_liga = {k for sem in (s for liga, s in semillas().items() if not liga.startswith("MK:")) for k in (*sem, *sem.values())}
    for liga, clubes in CLUBES.items():
        assert len({clave(c) for c in clubes}) == len(clubes)
        assert liga == CHAMPIONSHIP or not {clave(c) for c in clubes} & de_liga, liga


HOMONIMOS = [("LL", "Barcelona", ARGENTINA, "Barcelona"), ("LL", "Racing", ARGENTINA, "Racing Club"), ("POR", "Nacional", ARGENTINA, "Nacional"),
             ("MX1", "Santos", ARGENTINA, "Santos"), ("LL", "Ath Madrid", ARABIA, "Ath Madrid"), ("EPL", "Everton", TURQUIA, "Everton")]


@pytest.mark.parametrize("liga, club, competicion, externo", HOMONIMOS)
def test_un_homonimo_de_otro_pais_es_otro_club(bd, liga, club, competicion, externo):  # noqa: F811
    pais = repo.ligas(bd)[liga]["pais"]
    propio = _equipo_liga(bd, liga, club, pais, [("odds_api", externo)])
    mk = repo.asegurar_liga_mercado(bd, competicion, competicion)["id"]
    otro = repo.equipo_mercado(bd, mk, externo, {})
    assert otro != propio and bd.execute("SELECT pais FROM equipos WHERE id = %s", (otro,)).fetchone()["pais"] == ""
    assert repo.equipo_mercado(bd, mk, externo, {}) == otro == ResolverEquipos(bd).resolver("espn", externo, mk)
    assert repo.reparar_duplicados_mercado(bd) == []
    assert ResolverEquipos(bd).resolver("odds_api", externo, repo.ligas(bd)[liga]["id"]) == propio


def test_dos_clubes_que_se_llaman_parecido_no_se_unen_y_quedan_por_revisar(bd):  # noqa: F811
    mk = repo.asegurar_liga_mercado(bd, ARGENTINA, "x")["id"]
    parecidos = ["Estudiantes de La Plata", "Estudiantes de Río Cuarto", "Gimnasia La Plata", "Gimnasia (Mendoza)", "Independiente",
                 "Independiente Rivadavia", "Central Córdoba (Santiago del Estero)", "Rosario Central"]
    ids = {n: repo.equipo_mercado(bd, mk, n, {}) for n in parecidos}
    r = ResolverEquipos(bd)
    assert len(set(ids.values())) == len(parecidos) and {n: r.resolver("espn", n, mk) for n in parecidos} == ids
    assert [r.resolver("espn", n, mk) for n in ("Estudiantes", "Gimnasia", "Central Córdoba (Rosario)")] == [None] * 3
    assert {p["nombre_externo"] for p in bd.execute("SELECT nombre_externo FROM alias_pendientes WHERE liga_id = %s", (mk,))} == {
        "Estudiantes", "Gimnasia", "Central Córdoba (Rosario)"}


# Los que The Odds API y ESPN escriben distinto. Emparejados por fecha y hora de los partidos del 8 al 23 de noviembre de 2026.
ESCRITOS_DISTINTO = {
    TURQUIA: {"Amed SK": "Amed SFK", "Basaksehir": "Istanbul Basaksehir", "Besiktas JK": "Besiktas", "Gazişehir Gaziantep": "Gaziantep FK",
              "Genclerbirligi SK": "Genclerbirligi", "Kasimpasa SK": "Kasimpasa", "Torku Konyaspor": "Konyaspor"},
    ARGENTINA: {"Atlético Huracán": "Huracán", "Central Córdoba": "Central Córdoba (Santiago del Estero)", "Newells Old Boys": "Newell's Old Boys",
                "Velez Sarsfield BA": "Vélez Sarsfield"}}
# Los demás que ya se guardaron: aquí también cambia algún acento o una sigla.
ESCRITOS_IGUAL = {
    TURQUIA: {"Çaykur Rizespor": "Caykur Rizespor", "Eyüpspor": "Eyupspor"},
    ARGENTINA: {"Belgrano de Cordoba": "Belgrano (Córdoba)", "Gimnasia Mendoza": "Gimnasia (Mendoza)", "Instituto de Córdoba": "Instituto (Córdoba)",
                "Lanus": "Lanús", "Estudiantes La Plata": "Estudiantes de La Plata"},
    ARABIA: {"Al-Ahli": "Al Ahli", "Al-Nassr": "Al Nassr"}, CHAMPIONSHIP: {"Wrexham AFC": "Wrexham"}}


@pytest.mark.parametrize("k", LIGAS_NUEVAS)
def test_cada_club_es_el_mismo_en_the_odds_api_y_en_espn(bd, k):  # noqa: F811
    """Con la liga completa guardada, cada nombre de ESPN llega a su club y a ningún otro."""
    casas = {espn_: odds for odds, espn_ in (ESCRITOS_DISTINTO.get(k, {}) | ESCRITOS_IGUAL.get(k, {})).items()}
    assert set(casas) <= set(CLUBES[k])
    mk = repo.asegurar_liga_mercado(bd, k, "x")["id"]
    ids = {n: repo.equipo_mercado(bd, mk, casas.get(n, n), {}) for n in CLUBES[k]}
    r = ResolverEquipos(bd)
    assert len(set(ids.values())) == len(CLUBES[k]) and {n: r.resolver("espn", n, mk) for n in CLUBES[k]} == ids
    assert bd.execute("SELECT count(*) AS n FROM alias_pendientes").fetchone()["n"] == 0


PARECIDOS = [(ARGENTINA, "Independiente", "Independiente Rivadavia"), (ARGENTINA, "Independiente Rivadavia", "Independiente"),
             (ARGENTINA, "Argentinos Juniors", "Boca Juniors"), (ARGENTINA, "Boca Juniors", "Argentinos Juniors"),
             (ARGENTINA, "Central Córdoba", "Rosario Central"), (ARGENTINA, "Rosario Central", "Central Córdoba (Santiago del Estero)"),
             (ARGENTINA, "Central Córdoba", "Central Córdoba (Rosario)"), (ARGENTINA, "Central Córdoba", "Barracas Central"),
             (ARGENTINA, "Atlético Huracán", "Atlético Tucumán"), (ARGENTINA, "Atlético Huracán", "Huracán Las Heras"),
             (ARGENTINA, "Central Córdoba", "Talleres (Córdoba)"), (TURQUIA, "Gazişehir Gaziantep", "Gaziantepspor"),
             (TURQUIA, "Genclerbirligi SK", "Hacettepe SK"), (TURQUIA, "Basaksehir", "Istanbulspor"), (TURQUIA, "Torku Konyaspor", "Kocaelispor"),
             (TURQUIA, "Amed SK", "Kasimpasa"), (TURQUIA, "Besiktas JK", "Istanbul Basaksehir")]


@pytest.mark.parametrize("k, guardado, otro", PARECIDOS)
def test_un_club_parecido_no_toma_el_lugar_del_guardado(bd, k, guardado, otro):  # noqa: F811
    """Aunque el suyo todavía no esté en la base: queda por revisar."""
    mk = repo.asegurar_liga_mercado(bd, k, "x")["id"]
    repo.equipo_mercado(bd, mk, guardado, {})
    assert ResolverEquipos(bd).resolver("espn", otro, mk) is None


@pytest.mark.parametrize("k", ESCRITOS_DISTINTO)
def test_los_nombres_valen_solo_en_su_liga(bd, k):  # noqa: F811
    """Ni otra competición varonil, ni la femenil del mismo país, ni un club de una liga con modelo que se llame igual."""
    tabla = semillas()[f"MK:{k}"]
    assert {(clave(e), clave(o)) for o, e in ESCRITOS_DISTINTO[k].items()} == {(v, c) for v, c in tabla.items() if v != c}
    propios = {n: _equipo_liga(bd, "MX1", n, repo.ligas(bd)["MX1"]["pais"]) for n in ESCRITOS_DISTINTO[k]}
    otras = [repo.asegurar_liga_mercado(bd, x, "x")["id"] for x in ("soccer_conmebol_copa_libertadores", f"{k}_women")]
    for odds, en_espn in ESCRITOS_DISTINTO[k].items():
        for otra in otras:
            repo.equipo_mercado(bd, otra, odds, {})
            assert ResolverEquipos(bd).resolver("espn", en_espn, otra) is None
    mk = repo.asegurar_liga_mercado(bd, k, "x")["id"]
    for odds, en_espn in ESCRITOS_DISTINTO[k].items():
        eid = repo.equipo_mercado(bd, mk, odds, {})
        assert ResolverEquipos(bd).resolver("espn", en_espn, mk) == eid != propios[odds]


def _premier(bd):  # noqa: F811
    """Los que bajaron, con su nombre de football-data."""
    return {n: _equipo_liga(bd, "EPL", n, "Inglaterra", [("football_data_csv", n)])
            for n in (*REPETIDOS.values(), "Burnley", "Southampton", "Sheffield United", "Watford", "Man United", "Newcastle")}


def _repetidos(bd):  # noqa: F811
    """Los que dejó la Championship en noviembre, cada uno con un partido."""
    ids = {n: _duplicado_mercado(bd, n) for n in REPETIDOS}
    liga = repo.asegurar_liga_mercado(bd, CHAMPIONSHIP, "Championship")["id"]
    for k, eid in enumerate(ids.values()):
        rival = repo.equipo_mercado(bd, liga, f"Rival {k}", {})
        bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'mercado', %s, %s, %s)""",
                   (liga, AHORA - 32 * DIA, eid, rival))
        for e in (eid, rival):
            bd.execute("INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, 'mercado') ON CONFLICT DO NOTHING", (e, liga))
    return ids


def _jornada_championship(bd):  # noqa: F811
    """Los 24 clubes por The Odds API y por ESPN: {nombre: equipo}. Los dos tienen que dar el mismo."""
    liga, cache = repo.asegurar_liga_mercado(bd, CHAMPIONSHIP, "Championship")["id"], {}
    casa = {n: repo.equipo_mercado(bd, liga, n, cache) for n in CLUBES[CHAMPIONSHIP]}
    r = ResolverEquipos(bd)
    assert {n: r.resolver("espn", n, liga) for n in casa} == casa and len(set(casa.values())) == 24
    return casa


@pytest.mark.parametrize("estado", ["sin repetidos", "con repetidos", "ya corregido", "arreglado al arrancar", "arrancar y después corregir"])
def test_la_championship_usa_a_los_clubes_de_la_premier_antes_y_despues_de_corregir(bd, estado):  # noqa: F811
    premier = _premier(bd)
    repetidos = _repetidos(bd) if estado != "sin repetidos" else {}
    if estado.startswith("arre") or estado.startswith("arrancar"):
        assert {(n, eid) for n, _, eid in repo.reparar_duplicados_mercado(bd)} == {(n, premier[queda]) for n, queda in REPETIDOS.items()}
    if estado == "ya corregido" or estado == "arrancar y después corregir":
        lista = corregir_catalogo.corregir(bd)
        assert lista.sin_tocar == [] and len(lista.cambios) == (3 if estado == "ya corregido" else 0)
    antes = bd.execute("SELECT count(*) AS n FROM equipos WHERE pais = ''").fetchone()["n"]
    casa = _jornada_championship(bd)
    esperado = repetidos if estado == "con repetidos" else {n: premier[queda] for n, queda in REPETIDOS.items()}
    assert {n: casa[n] for n in REPETIDOS} == esperado
    assert {n: casa[n] for n in ("Burnley", "Southampton", "Sheffield United", "Watford")} == {
        n: premier[n] for n in ("Burnley", "Southampton", "Sheffield United", "Watford")}
    assert not {premier["Man United"], premier["Newcastle"]} & set(casa.values())
    assert bd.execute("SELECT count(*) AS n FROM equipos WHERE pais = ''").fetchone()["n"] == antes + 24 - 7      # ningún repetido nuevo
    assert _jornada_championship(bd) == casa


# ------------------------------------------------------------------ resultados y partidos viejos
@pytest.mark.parametrize("k", LIGAS_NUEVAS)
def test_espn_cierra_un_partido_recien_jugado(bd, k):  # noqa: F811
    liga, cache = repo.asegurar_liga_mercado(bd, k, k), {}
    local, visita = CLUBES[k][0], CLUBES[k][-1]
    ids = [repo.equipo_mercado(bd, liga["id"], n, cache) for n in (local, visita)]
    pid = bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'mercado', %s, %s, %s) RETURNING id""",
                     (liga["id"], AHORA - 20 * H, *ids)).fetchone()["id"]
    f = _ESPN({LIGAS_NUEVAS[k][0]: [EventoESPN("1", AHORA - 20 * H, "finalizado", "1", local, "2", visita, 2, 2)]})
    calendario_espn.conciliar(bd, f, CFG, AHORA)
    assert _guardado(bd, pid) == ("finalizado", 2, 2, "espn")


def test_los_partidos_de_noviembre_no_gastan_creditos_ni_llenan_la_pantalla(bd):  # noqa: F811
    """Al reactivar vuelven los del 20-23 de noviembre. No se pagan, ESPN no se consulta por ellos y ocupan una línea de aviso hasta que se corre
    el guion que ya existe, que les pone su marcador."""
    pares = [(k, _partido(bd, k, 31 * DIA, k=i)) for k in LIGAS_NUEVAS for i in range(2)]
    repo.sincronizar_ligas(bd, CFG)
    alertas = lambda: [a for a in vistas.estado(bd, CFG, AHORA)["alertas"] if "sin resultado" in a]               # noqa: E731
    f = _ESPN({LIGAS_NUEVAS[k][0]: [EventoESPN(f"e{i}", AHORA - 31 * DIA, "finalizado", "1", f"Casa {k[7:]} {i}", "2", f"Fuera {k[7:]} {i}", 1, 0)
                                   for i in range(2)] for k in LIGAS_NUEVAS})
    for _ in range(3):
        prov = _Odds(LIGAS_NUEVAS)
        r = _etapa(bd, prov)["mercado"]
        assert prov.pedidas == [] and r["creditos"] == 0 and r["resultados"]["pendientes"] == 8 and r["avisos"] == []
        calendario_espn.conciliar(bd, f, CFG, AHORA, forzar=True)
        assert f.dias == [] and alertas() == ["8 partidos jugados sin resultado."]
    assert vistas.dia(bd, CFG, AHORA.date(), AHORA) == []
    cerrados, quedan = _guion().cerrar(bd, f, CFG, AHORA)
    assert {p["id"] for p in cerrados} == {pid for _, pid in pares} and quedan == [] and alertas() == []
    assert all(_guardado(bd, pid) == ("finalizado", 1, 0, "espn") for _, pid in pares)


# ------------------------------------------------------------------ gasto
class _TodasConPartidos(_Odds):
    def __init__(self, activas):
        super().__init__(activas)
        self.cobradas = []

    def eventos_deporte(self, clave, hasta):
        return [PartidoExterno("odds_api", clave, AHORA + DIA, "A", "B", "programado", id_externo="1")]

    def cuotas_deporte(self, clave, hasta):
        self.cobradas.append(clave)
        return []


def test_una_actualizacion_con_todo_lo_que_se_sigue_cabe_en_los_topes(bd):  # noqa: F811
    todas = _elegidas([f"soccer_{k}" for k in OFRECIDAS])
    prov = _TodasConPartidos(todas)
    r = _etapa(bd, prov)["mercado"]
    assert set(prov.cobradas) == set(todas) and r["creditos"] == 2 * len(todas) <= CFG["competiciones_mercado"]["max_creditos_por_actualizacion"]
    assert r["avisos"] == []
    prov = _TodasConPartidos([*LIGAS_NUEVAS, UCL])                             # con poco margen, primero la copa
    _etapa(bd, prov, max_creditos_por_actualizacion=4)
    assert prov.cobradas[0] == UCL and len(prov.cobradas) == 2


def test_no_piden_nada_a_api_football(bd):  # noqa: F811
    """Sus alineaciones salen de ESPN: sus partidos nunca tienen número de API-Football."""
    for k in LIGAS_NUEVAS:
        _partido(bd, k, -5 * H)
    partidos = repo.partidos_de_dias(bd, [AHORA.date()])
    assert len(partidos) == 4 and list(_por_pedir({"hechas": []}, partidos)) == []


# ------------------------------------------------------------------ pantallas: el mismo día con y sin las ligas nuevas
def _instalar(odds, mundo, claves):
    inicio = mundo.jornada.to_pydatetime() + timedelta(hours=2)
    cruces = {UCL: ("Barcelona FC", "Aston Villa")} | {k: (CLUBES[k][0], CLUBES[k][-1]) for k in LIGAS_NUEVAS}
    odds.regiones, odds.mercados, odds.ligas_claves = ["eu"], ["h2h", "totals"], {}
    odds.deportes_futbol = lambda: [{"key": k, "title": k, "active": True} for k in claves]
    odds.eventos_deporte = lambda k, hasta: [PartidoExterno("odds_api", k, inicio, *cruces[k], "programado", id_externo=k)]
    odds.cuotas_deporte = lambda k, hasta: [
        CuotaExterna("odds_api", casa, sel, round(1 / (p * 1.04), 3), "actual", mundo.ahora, *cruces[k], inicio, k)
        for casa in ("pinnacle", "bet365", "williamhill") for sel, p in
        (("1X2:1", 0.78), ("1X2:X", 0.14), ("1X2:2", 0.08), ("OU:2.5:over", 0.6), ("OU:2.5:under", 0.4))]


@pytest.fixture(scope="module")
def dias(admin_dsn):
    """{False: el día sin las cuatro ligas, True: con ellas}: (mundo, cfg, conexión)."""
    admin = psycopg.connect(admin_dsn, autocommit=True)
    salida, nombres = {}, []
    for con in (False, True):
        nombres.append(f"golmodel_lsm_{uuid.uuid4().hex[:8]}")
        admin.execute(f"CREATE DATABASE {nombres[-1]}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombres[-1]}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute("SET search_path TO golmodel, public")
            c.execute((RAIZ / "db/seed.sql").read_text())
            migraciones.aplicar(c)
        mundo, cfg = Mundo(), configuracion(cargar())
        c = db.conectar(dsn)
        for liga in LIGAS:
            cargar_historico(c, liga, mundo.hist[liga], mundo.cuotas_prepartido(liga))
        c.commit()
        c.close()
        prov = cadenas(mundo)
        _instalar(next(e.proveedor for e in next(iter(prov.values())).eslabones), mundo, [UCL, *(LIGAS_NUEVAS if con else ())])
        Pipeline(cfg, prov, dsn=dsn, reloj=lambda m=mundo: m.ahora).ejecutar("actualizar_todo")
        salida[con] = mundo, cfg, db.conectar(dsn)
    yield salida
    for _, _, c in salida.values():
        c.close()
    for n in nombres:
        admin.execute(f"DROP DATABASE {n} WITH (FORCE)")
    admin.close()


NUEVAS_MK = [f"MK:{k}" for k in LIGAS_NUEVAS]


def _guardado_de_las_demas(c):
    """Lo que se guardó de los partidos que no son de las cuatro, sin ids ni horas de escritura."""
    de = """JOIN partidos p ON p.id = x.partido_id JOIN ligas l ON l.id = p.liga_id JOIN equipos a ON a.id = p.local_id JOIN equipos b ON b.id = p.visitante_id
            WHERE l.codigo <> ALL(%(n)s)"""
    quien = "l.codigo, a.nombre AS local, b.nombre AS visitante, p.inicio"
    return {
        "partidos": c.execute(f"SELECT {quien}, p.estado FROM partidos x JOIN partidos p ON p.id = x.id {de.split('p.id = x.partido_id', 1)[1]} ORDER BY 1, 2, 3, 4",
                              {"n": NUEVAS_MK}).fetchall(),
        "predicciones": c.execute(f"""SELECT {quien}, x.lambda_local, x.lambda_visitante, x.lambda_mercado_local, x.rho, x.crs_total, x.crs_alerta, x.crs_completo,
                                      (SELECT jsonb_agg(jsonb_build_array(s.seleccion, s.p_modelo, s.p_mercado, s.p_adj, s.alpha) ORDER BY s.seleccion)
                                       FROM predicciones_seleccion s WHERE s.prediccion_id = x.id) AS selecciones
                                      FROM predicciones x {de} ORDER BY 1, 2, 3, 4""", {"n": NUEVAS_MK}).fetchall(),
        "picks": c.execute(f"SELECT {quien}, x.seleccion, x.cuota_sugerida, x.ev, x.stake_u FROM picks x {de} ORDER BY 1, 2, 3, 4, x.seleccion",
                           {"n": NUEVAS_MK}).fetchall()}


def _ticket_v3(mundo, cfg, c):
    """La decisión del Ticket V3 de ese día: sus candidatas y lo que sale (piernas, probabilidad, monto), con el nombre del local en vez del id.
    El mundo simulado no tiene CRS y así nunca hay ticket: se le pone uno bajo a cada candidata y se pide menos probabilidad por pierna."""
    v3 = _cfg()
    d = benchmark.generar_decision_v3(c, _dia(mundo), mundo.ahora, cfg, v3)
    v3["umbrales_provisionales"]["umbral_ev_cons_ticket"] = -1.0
    v3["tickets"] |= {"p_min_pierna": 0.6, "ev_cons_pierna_min": -1.0}
    piernas = [replace(k, crs_total=10, crs_veto=False) for k in d.candidatas.candidatas]
    armada, _, error = benchmark.decidir(piernas, {}, benchmark.version_provisional(v3, mundo.ahora), v3, semilla=7, ahora=mundo.ahora)
    nombre = {p["id"]: p["nombre"] for p in c.execute("SELECT p.id, e.nombre FROM partidos p JOIN equipos e ON e.id = p.local_id")}
    assert d.error is None and error is None and piernas

    def con_nombres(x):
        if isinstance(x, dict):
            return {k: nombre[v] if k == "partido_id" else [nombre[i] for i in v] if k == "partidos" else con_nombres(v) for k, v in x.items()}
        return [con_nombres(v) for v in x] if isinstance(x, (list, tuple)) else x
    hoy, armado = ({k: x.a_json()[k] for k in ("estado", "ticket", "por_tamano")} for x in (d.salida, armada))
    return [con_nombres(asdict(k)) for k in d.candidatas.candidatas], con_nombres(hoy), con_nombres(armado)


def _dia(mundo):
    return mundo.jornada.tz_convert("America/Mexico_City").date()


def test_las_demas_ligas_quedan_identicas(dias):
    sin, con = (_guardado_de_las_demas(dias[x][2]) for x in (False, True))
    assert sin["picks"] and sin["predicciones"] and sin == con
    sin_v3, con_v3 = (_ticket_v3(*dias[x]) for x in (False, True))
    assert sin_v3 == con_v3 and sin_v3[2]["ticket"]["stake_u"] > 0
    c = dias[True][2]
    nuevos = c.execute("SELECT count(*) AS n FROM predicciones x JOIN partidos p ON p.id = x.partido_id JOIN ligas l ON l.id = p.liga_id WHERE l.codigo = ANY(%s)",
                       (NUEVAS_MK,)).fetchone()["n"]
    assert nuevos == 4
    for tabla in ("picks", "parlay_bloques"):
        assert c.execute(f"SELECT count(*) AS n FROM {tabla} x JOIN partidos p ON p.id = x.partido_id JOIN ligas l ON l.id = p.liga_id WHERE l.codigo = ANY(%s)",
                         (NUEVAS_MK,)).fetchone()["n"] == 0


def test_el_diario_las_marca_como_solo_mercado_y_no_cambia_el_resto(dias):
    paneles = {x: sugerencias.panel(d[2], d[1], _dia(d[0]), d[0].ahora) for x, d in dias.items()}
    nuevas = [p for p in paneles[True]["partidos"] if p["liga"] in NUEVAS_MK]
    assert {p["liga"] for p in nuevas} == set(NUEVAS_MK)
    for p in nuevas:
        assert p["solo_mercado"] and p["fuente"] == "solo mercado" and p["prediccion"] and "rompe" not in p
        assert any("sin dato de historial" in r for r in p["razones"])

    def resto(pan):
        return {(p["liga"], p["local"], p["visitante"]): (p["fuente"], p["confianza"], p["gana"]["p"], [(j["jugada"], j["p"]) for j in p["jugadas"]])
                for p in pan["partidos"] if p["liga"] not in NUEVAS_MK and p["prediccion"]}
    assert resto(paneles[False]) and resto(paneles[False]) == resto(paneles[True])


def test_en_los_parlays_salen_con_su_etiqueta_y_las_demas_piernas_no_cambian(dias):
    cands = {x: parlays_usuario.candidatos_de_panel(sugerencias.panel(d[2], d[1], _dia(d[0]), d[0].ahora), _dia(d[0]), d[0].ahora, d[1], perfil=boleto.perfil_activo())
             for x, d in dias.items()}
    nuevas = [c for c in cands[True] if c["liga"] in LIGAS_NUEVAS]
    assert {c["liga"] for c in nuevas} == set(LIGAS_NUEVAS) and {c["fuente"] for c in nuevas} == {"solo mercado"}

    def resto(cs):
        return sorted((c["liga"], c["partido"], c["jugada"], c["p"], c["cuota_min"]) for c in cs if c["liga"] not in LIGAS_NUEVAS)
    assert resto(cands[False]) and resto(cands[False]) == resto(cands[True])
    mundo, cfg, c = dias[True]
    armado = parlays_usuario.armar(c, cfg, _dia(mundo), mundo.ahora)
    piernas = [p for x in (*armado["que_meter"], *armado["sonadoras"]) for p in x["piernas"] if p["liga"] in LIGAS_NUEVAS]
    assert piernas and all(p["fuente"] == "solo mercado" for p in piernas)


def test_un_boleto_con_ellas_dice_que_son_solo_mercado(dias):
    mundo, cfg, c = dias[True]
    ids = [r["id"] for r in c.execute("SELECT p.id FROM partidos p JOIN ligas l ON l.id = p.liga_id WHERE l.codigo = ANY(%s) ORDER BY p.id", (NUEVAS_MK,))]
    r = boleto.analizar(c, cfg, _cfg(), mundo.ahora, [{"partido_id": i, "seleccion": "1X2:1", "cuota": 1.25} for i in ids])
    assert len(r["piernas"]) == 4
    for f in r["piernas"]:
        assert f["estado"] == "ok" and f["p_modelo"] is None and f["p_mostrar"] == pytest.approx(0.78, abs=0.02)
    lectura = {"partidos": [{"local": "Aldosivi", "visita": "Vélez Sarsfield", "selecciones": [
        {"mercado_texto": "Resultado final", "seleccion_texto": "Aldosivi", "linea": None, "cuota": 1.25}]}], "monto": 50, "cuota_total": 1.25}
    leido = boleto.resolver(c, mundo.ahora, ZoneInfo(cfg["zona_horaria"]), lectura)
    assert [(g["partido_id"] in ids, g["seleccion"]) for g in leido["legs"]] == [(True, "1X2:1")]
