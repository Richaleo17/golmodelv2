"""Unir nombres de equipo: solo la tabla explícita o el nombre idéntico. Lo demás lo decide una persona.

Una unión equivocada mezcla dos clubes y no se puede deshacer; un pendiente de más se resuelve con un toque.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from golmodel import repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta import competiciones
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.servicios import catalogo
from tests.test_api_limites import adm, datos  # noqa: F401
from tests.test_duplicados_equipos import _duplicado_mercado, _equipo_liga, _liga, bd  # noqa: F401
from tests.test_usuarios_acceso import api_bd  # noqa: F401

CHAMPIONS_FEMENIL = "soccer_uefa_champs_league_women"
LIBERTADORES = "soccer_conmebol_copa_libertadores"


def _alias(c, nombre, fuente="odds_api"):
    f = c.execute("SELECT equipo_id FROM equipo_alias WHERE fuente = %s AND nombre_externo = %s", (fuente, nombre)).fetchone()
    return f and f["equipo_id"]


def _equipo(c, eid):
    return c.execute("SELECT nombre, pais FROM equipos WHERE id = %s", (eid,)).fetchone()


def _pendientes(c):
    return c.execute("SELECT nombre_externo, liga_id, sugerencia_id, veces FROM alias_pendientes WHERE NOT resuelto ORDER BY nombre_externo").fetchall()


def _juega(c, clave, *equipos):
    """Pone a los equipos en un partido de esa competición solo-mercado."""
    lid = repo.asegurar_liga_mercado(c, clave, clave)["id"]
    c.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'mercado', %s, %s, %s)",
              (lid, datetime(2026, 12, 9, 20, tzinfo=timezone.utc), *equipos))
    return lid


# ------------------------------------------------------------------ lo parecido no se une
@pytest.mark.parametrize("liga, equipos, externo", [
    ("L1", {"Paris FC": []}, "Paris SG"),
    ("BR1", {"Atletico-GO": ["Atlético"]}, "Atlético Mineiro"),
    ("BR1", {"Atletico-MG": ["CA Mineiro"], "America MG": []}, "América Mineiro"),
    ("BR1", {"Atletico-MG": [], "Athletico-PR": []}, "Athletic Club (MG)"),
    ("BR1", {"Botafogo RJ": ["Botafogo"]}, "Botafogo-SP"),
    ("BR1", {"Gremio": []}, "Grêmio Novorizontino"),
    ("LL", {"Celta": []}, "Celta Fortuna"),
    ("LL", {"Sociedad": ["Real Sociedad"]}, "Real Sociedad B"),
    ("EPL", {"Norwich": [], "Man City": []}, "Norwich City"),                      # es el mismo, pero lo dice una persona
])
def test_contenido_o_difuso_no_fusiona(bd, liga, equipos, externo):  # noqa: F811
    lid = _liga(bd, liga)
    for n, alias in equipos.items():
        _equipo_liga(bd, liga, n, "X", [("football_data_org", a) for a in alias])
    propio = _duplicado_mercado(bd, externo)
    r = ResolverEquipos(bd)
    assert r.resolver("odds_api", externo, lid) is None and r.resolver("espn", externo, lid) is None
    assert _alias(bd, externo) == propio and _equipo(bd, propio)["nombre"] == externo and _alias(bd, externo, "espn") is None
    assert [(p["nombre_externo"], p["liga_id"]) for p in _pendientes(bd)] == [(externo, lid)] * 2                 # uno por fuente


@pytest.mark.parametrize("guardado, externo", [("Villanueva", "Villanueva Atletico"), ("Villanueva Atletico", "Villanueva")])
def test_un_nombre_contenido_en_otro_no_guarda_alias(bd, guardado, externo):  # noqa: F811
    """Ni en la liga ni en una copa: el alias se quedaría y más tarde juntaría a los dos."""
    de_liga = _equipo_liga(bd, "LL", guardado, "España")
    copa = repo.asegurar_liga_mercado(bd, "soccer_spain_copa_del_rey", "Copa del Rey")["id"]
    assert repo.equipo_mercado(bd, copa, guardado, {}) == de_liga
    for _ in range(2):                                                                     # tampoco en la corrida siguiente
        r = ResolverEquipos(bd)
        assert [r.resolver(f, externo, l) for f in ("espn", "odds_api") for l in (_liga(bd, "LL"), copa)] == [None] * 4
    assert _alias(bd, externo, "espn") is None and _alias(bd, externo) is None and len(_pendientes(bd)) == 4
    otro = repo.equipo_mercado(bd, copa, externo, {})
    assert otro != de_liga and repo.reparar_duplicados_mercado(bd) == []
    assert ResolverEquipos(bd).resolver("espn", externo, copa) == otro and _equipo(bd, de_liga)["nombre"] == guardado


@pytest.mark.parametrize("externo", ["Barcelona B", "Barcelona II", "Barcelona Atlètic", "Barcelona Sub-20", "Barcelona U19", "Barcelona Juvenil",
                                     "Barcelona Femenil", "Barcelona Women", "Barcelona W", "Barcelona (F)"])
def test_filiales_juveniles_y_femenil_no_son_el_primer_equipo(bd, externo):  # noqa: F811
    _equipo_liga(bd, "LL", "Barcelona", "España", [("football_data_org", "FC Barcelona")])
    copa = repo.asegurar_liga_mercado(bd, "soccer_spain_copa_del_rey", "Copa del Rey")
    assert ResolverEquipos(bd).resolver("odds_api", externo, _liga(bd, "LL")) is None
    assert _equipo(bd, repo.equipo_mercado(bd, copa["id"], externo, {})) == {"nombre": externo, "pais": ""}


@pytest.mark.parametrize("equipos, externo, sugerencia", [
    ({"Norwich": [], "Man City": [], "Leicester": []}, "Norwich City", "Norwich"),
    ({"Atletico-MG": ["CA Mineiro"], "America MG": []}, "América Mineiro", None),
    ({"Reims": [], "Rennes": ["Stade Rennais"]}, "Stade de Reims", None),
])
def test_sin_sugerencia_si_las_palabras_dicen_un_equipo_y_el_parecido_otro(bd, equipos, externo, sugerencia):  # noqa: F811
    ids = {n: _equipo_liga(bd, "BR1", n, "X", [("football_data_org", a) for a in alias]) for n, alias in equipos.items()}
    assert ResolverEquipos(bd).resolver("odds_api", externo, _liga(bd, "BR1")) is None
    assert [p["sugerencia_id"] for p in _pendientes(bd)] == [ids.get(sugerencia)]


# ------------------------------------------------------------------ varonil y femenil
def test_femenil_se_prefija_antes_de_buscar_alias(bd):  # noqa: F811
    varonil = _equipo_liga(bd, "EPL", "Arsenal", "Inglaterra", [("odds_api", "Arsenal"), ("espn", "Arsenal")])
    wcl, ucl = (repo.asegurar_liga_mercado(bd, k, k)["id"] for k in (CHAMPIONS_FEMENIL, "soccer_uefa_champs_league"))
    femenil = repo.equipo_mercado(bd, wcl, "Arsenal", {})
    assert _equipo(bd, femenil) == {"nombre": "Arsenal Femenil", "pais": ""}
    assert repo.equipo_mercado(bd, wcl, "Arsenal Women", {}) == femenil                    # como lo escriba la fuente, es el mismo
    assert repo.equipo_mercado(bd, ucl, "Arsenal", {}) == varonil and _alias(bd, "Arsenal") == varonil
    r = ResolverEquipos(bd)
    assert r.resolver("espn", "Arsenal", wcl) == femenil and r.resolver("espn", "Arsenal WFC (W)", wcl) != varonil
    assert r.resolver("espn", "Arsenal", _liga(bd, "EPL")) == r.resolver("espn", "Arsenal", ucl) == varonil
    assert _alias(bd, "Arsenal", "espn") == varonil                                        # el alias del varonil no cambia


def test_un_club_femenil_solo_se_une_al_femenil_de_su_liga(bd):  # noqa: F811
    varonil = _equipo_liga(bd, "MX1", "Club America", "México", [("odds_api", "Club América")])
    femenil = _equipo_liga(bd, "MXF", "Club America Femenil", "México")
    concacaf = repo.asegurar_liga_mercado(bd, "soccer_concacaf_champions_cup_women", "Concacaf W")["id"]
    assert repo.equipo_mercado(bd, concacaf, "Club América", {}) == femenil != varonil


# ------------------------------------------------------------------ homónimos de otro país
@pytest.mark.parametrize("liga, pais, club, alias, clave, externo", [
    ("LL", "España", "Barcelona", ["FC Barcelona"], LIBERTADORES, "Barcelona SC"),
    ("LL", "España", "Ath Bilbao", ["Athletic Club"], "soccer_brazil_serie_b", "Athletic Club"),
    ("EPL", "Inglaterra", "Everton", [], "soccer_conmebol_copa_sudamericana", "Everton CD"),
    ("POR", "Portugal", "Nacional", ["CD Nacional"], LIBERTADORES, "Nacional"),
    ("MX1", "México", "Guadalajara Chivas", [], "soccer_spain_copa_del_rey", "Guadalajara"),
    ("LL", "España", "Barcelona", [], "soccer_competicion_nueva", "Barcelona"),            # no se sabe quién la juega
])
@pytest.mark.parametrize("con_alias", [False, True])
def test_homonimo_de_otro_pais_no_se_une(bd, liga, pais, club, alias, clave, externo, con_alias):  # noqa: F811
    de_liga = _equipo_liga(bd, liga, club, pais, [("football_data_org", a) for a in alias] + ([("odds_api", externo)] if con_alias else []))
    lid = repo.asegurar_liga_mercado(bd, clave, clave)["id"]
    otro = repo.equipo_mercado(bd, lid, externo, {})
    assert otro != de_liga and _equipo(bd, otro) == {"nombre": externo, "pais": ""}
    assert repo.equipo_mercado(bd, lid, externo, {}) == otro                               # la siguiente corrida da el mismo equipo
    assert _alias(bd, externo) == (de_liga if con_alias else otro)                          # un alias guardado no cambia
    assert repo.reparar_duplicados_mercado(bd) == [] and _equipo(bd, otro)                  # y al arrancar no se funden


def test_la_liga_recupera_su_nombre_sin_tragarse_al_homonimo(bd):  # noqa: F811
    """The Odds API ya había dado «Nacional» en la Libertadores; el de Portugal llega después a su liga."""
    uruguayo, rival = _duplicado_mercado(bd, "Nacional"), _duplicado_mercado(bd, "Peñarol")
    lib = _juega(bd, LIBERTADORES, uruguayo, rival)
    portugues = _equipo_liga(bd, "POR", "Nacional", "Portugal")
    r = ResolverEquipos(bd)
    assert r.resolver("odds_api", "Nacional", _liga(bd, "POR")) == portugues
    assert r.resolver("odds_api", "Nacional", lib) == uruguayo and _alias(bd, "Nacional") == portugues      # cada competición, el suyo
    assert _equipo(bd, uruguayo) == {"nombre": "Nacional", "pais": ""}
    assert bd.execute("SELECT local_id FROM partidos").fetchall() == [{"local_id": uruguayo}]
    assert repo.equipo_mercado(bd, lib, "Nacional", {}) == uruguayo


def test_al_fundir_los_otros_nombres_del_duplicado_pasan_al_de_la_liga(bd):  # noqa: F811
    duplicado = _duplicado_mercado(bd, "Villarreal")
    bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, 'espn', 'Submarino')", (duplicado,))
    de_liga = _equipo_liga(bd, "LL", "Villarreal", "España")
    copa = repo.asegurar_liga_mercado(bd, "soccer_spain_copa_del_rey", "Copa del Rey")["id"]
    r = ResolverEquipos(bd)
    assert r.resolver("odds_api", "Villarreal", _liga(bd, "LL")) == de_liga and _equipo(bd, duplicado) is None
    assert r.resolver("espn", "Submarino", copa) == r.resolver("espn", "Submarino", _liga(bd, "LL")) == de_liga


def test_no_se_funde_un_equipo_que_jugo_en_la_otra_rama(bd):  # noqa: F811
    chelsea, rival = _duplicado_mercado(bd, "Chelsea"), _duplicado_mercado(bd, "Vålerenga")
    _juega(bd, "soccer_uefa_champs_league", chelsea, rival)
    _juega(bd, CHAMPIONS_FEMENIL, chelsea, rival)
    varonil = _equipo_liga(bd, "EPL", "Chelsea", "Inglaterra")
    assert repo.reparar_duplicados_mercado(bd) == []
    assert ResolverEquipos(bd).resolver("odds_api", "Chelsea", _liga(bd, "EPL")) == varonil
    assert _equipo(bd, chelsea) and bd.execute("SELECT count(*) AS n FROM partidos WHERE local_id = %s", (chelsea,)).fetchone()["n"] == 2


def test_cada_copa_de_la_configuracion_tiene_el_pais_de_sus_ligas(bd):  # noqa: F811
    ligas = repo.ligas(bd)
    for codigo, copas in cargar()["crs"]["copas"]["ligas"].items():
        for clave in [c["clave"] for c in copas if "clave" in c] + [ligas[codigo]["odds_api_sport_key"] or ""]:
            assert not clave or ligas[codigo]["pais"] in competiciones.paises_de(clave), (codigo, clave)
    assert all(ligas[l]["pais"] in competiciones.paises_de("MK:soccer_uefa_champs_league") for l in ("BUN", "ERE", "BEL"))
    assert competiciones.paises_de("soccer_uefa_nations_league") == competiciones.paises_de("soccer_fifa_world_cup") == frozenset()


# ------------------------------------------------------------------ los pendientes se ven
def test_pendiente_cuenta_veces_por_corrida_y_se_ve(api_bd, adm, datos):  # noqa: F811
    _, c = api_bd
    lid = _liga(c, "EPL")
    propio = c.execute("INSERT INTO equipos (nombre, pais) VALUES ('Uno City', '') RETURNING id").fetchone()["id"]
    c.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico) VALUES (%s, 'odds_api', 'Uno City', true)", (propio,))

    def corrida():
        r = ResolverEquipos(c)
        for _ in range(3):
            assert r.resolver("odds_api", "Uno City", lid) is None
        assert r.pendientes == [("odds_api", "Uno City", lid)]
        c.commit()
        return next(a for a in adm.get("/alias/pendientes").json() if a["nombre_externo"] == "Uno City")
    assert corrida()["veces"] == 1
    assert corrida()["veces"] == 2                                       # que ya tenga equipo en una copa no lo resuelve para la liga
    c.execute("UPDATE alias_pendientes SET resuelto = true WHERE nombre_externo = 'Uno City'")
    visto = corrida()                                                    # si se vuelve a ver sin resolver, vuelve a la lista
    assert (visto["veces"], visto["liga"]) == (3, "EPL")

    assert adm.post(f"/alias/pendientes/{visto['id']}", json={"equipo_id": datos["equipo"]}).status_code == 200
    assert ResolverEquipos(c).resolver("odds_api", "Uno City", lid) == datos["equipo"]
    c.commit()
    assert "Uno City" not in {a["nombre_externo"] for a in adm.get("/alias/pendientes").json()}


def test_crear_otro_resolvedor_no_esconde_un_pendiente(bd):  # noqa: F811
    """Tener equipo en una copa resuelve el nombre para la copa, no para la liga: ahí sigue en la lista aunque nadie lo vuelva a ver."""
    epl, copa = _liga(bd, "EPL"), repo.asegurar_liga_mercado(bd, "soccer_fa_cup", "FA Cup")["id"]
    _duplicado_mercado(bd, "Uno City")
    assert ResolverEquipos(bd).resolver("odds_api", "Uno City", epl) is None
    bd.execute("INSERT INTO alias_pendientes (fuente, nombre_externo, liga_id) VALUES ('odds_api', 'Uno City', %s)", (copa,))
    ResolverEquipos(bd)
    assert [(p["nombre_externo"], p["liga_id"]) for p in _pendientes(bd)] == [("Uno City", epl)]
    de_liga = _equipo_liga(bd, "EPL", "Uno", "Inglaterra")
    bd.execute("UPDATE equipo_alias SET equipo_id = %s WHERE fuente = 'odds_api' AND nombre_externo = 'Uno City'", (de_liga,))
    ResolverEquipos(bd)
    assert _pendientes(bd) == []                                         # con un equipo de liga sí está resuelto


# ------------------------------------------------------------------ altas a mano
def test_alta_manual_un_alias_un_equipo(bd):  # noqa: F811
    uno = _equipo_liga(bd, "EPL", "Brighton", "Inglaterra", [("odds_api", "Brighton and Hove Albion")])
    dos = _equipo_liga(bd, "EPL", "Tigres UANL", "Inglaterra")
    femenil = _equipo_liga(bd, "MXF", "Tigres UANL Femenil", "México")
    assert catalogo.agregar_alias(bd, dos, "TIG")["nuevo"]
    for equipo, alias, dueno in ((uno, "tig", "Tigres UANL"), (uno, "Tíg.", "Tigres UANL"), (uno, "TIGRES UANL", "Tigres UANL"),
                                 (dos, "brighton & hove albion", "Brighton"), (femenil, "Tigres UANL", "Tigres UANL")):
        with pytest.raises(catalogo.ErrorCatalogo, match=f"«{dueno}»") as e:
            catalogo.agregar_alias(bd, equipo, alias)
        assert e.value.codigo == 409
    with pytest.raises(catalogo.ErrorCatalogo, match="femenil") as e:
        catalogo.agregar_alias(bd, dos, "Tigres Femenil")
    assert e.value.codigo == 422
    assert catalogo.agregar_alias(bd, dos, "TIG")["nuevo"] is False and catalogo.agregar_alias(bd, uno, "BHA")["nuevo"]
    assert catalogo.agregar_alias(bd, femenil, "TIGF")["nuevo"]
    assert bd.execute("SELECT count(*) AS n FROM equipo_alias WHERE fuente = 'manual'").fetchone()["n"] == 3


def test_un_nombre_que_ya_comparten_dos_equipos_no_bloquea_al_suyo(bd):  # noqa: F811
    """«Real Madrid» existe en LaLiga y como duplicado de una copa: su propia grafía se puede seguir agregando."""
    madrid = _equipo_liga(bd, "LL", "Real Madrid", "España")
    _duplicado_mercado(bd, "Real Madrid")
    assert catalogo.agregar_alias(bd, madrid, "Real Madrid CF")["nuevo"]


def test_a_mano_tampoco_se_une_la_otra_rama(api_bd, adm, datos):  # noqa: F811
    _, c = api_bd
    femenil = c.execute("INSERT INTO equipos (nombre, pais) VALUES ('Equipo Uno Femenil', 'México') RETURNING id").fetchone()["id"]
    aid = c.execute("INSERT INTO alias_pendientes (fuente, nombre_externo, liga_id) VALUES ('espn', 'Uno Femenil', %s) RETURNING id",
                    (_liga(c, "MXF"),)).fetchone()["id"]
    c.commit()
    r = adm.post(f"/alias/pendientes/{aid}", json={"equipo_id": datos["equipo"]})
    assert r.status_code == 422 and "rama" in r.json()["detail"]
    assert adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"equipo_id": femenil}).status_code == 422
    assert not c.execute("SELECT 1 FROM alias_pendientes WHERE resuelto").fetchall() and _alias(c, "Uno Femenil", "espn") is None
    assert adm.post(f"/alias/pendientes/{aid}", json={"equipo_id": femenil}).status_code == 200
