"""Unir nombres de equipo: solo la tabla explícita o el nombre idéntico. Lo demás lo decide una persona.

Una unión equivocada mezcla dos clubes y no se puede deshacer; un pendiente de más se resuelve con un toque.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone

import psycopg
import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta import competiciones, normalizacion
from golmodel.ingesta.normalizacion import ResolverEquipos, fusionar_equipo
from golmodel.ingesta.tipos import PartidoExterno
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


# ------------------------------------------------------------------ el mismo nombre en dos ligas
def _santos(c):
    return _equipo_liga(c, "BR1", "Santos", "Brasil"), _equipo_liga(c, "MX1", "Santos Laguna", "México")


def _filas(c, tabla="equipo_alias"):
    return c.execute(f"SELECT * FROM {tabla} t ORDER BY t::text").fetchall()


@pytest.mark.parametrize("orden", [("BR1", "MX1"), ("MX1", "BR1")])
def test_alias_de_otra_liga_no_se_aplica(bd, orden):  # noqa: F811
    """ESPN llama «Santos» a los dos clubes. Cada liga tiene el suyo, llegue antes la que llegue, y ninguna cambia el de la otra."""
    esperado = dict(zip(("BR1", "MX1"), _santos(bd)))
    fotos = []
    for _ in range(3):
        r = ResolverEquipos(bd)
        for liga in (*orden, *orden):
            assert r.resolver("espn", "Santos", _liga(bd, liga)) == esperado[liga], liga
        fotos.append(_filas(bd))
    assert fotos[0] == fotos[1] == fotos[2]                                                # antes, cada liga reescribía el alias en su turno
    dos = bd.execute("SELECT equipo_id, liga_id FROM equipo_alias WHERE nombre_externo = 'Santos'").fetchall()
    assert {d["equipo_id"] for d in dos} == set(esperado.values()) and len({d["liga_id"] for d in dos}) == len(dos) == 2


def test_un_alias_de_otra_liga_no_esconde_el_pendiente(bd):  # noqa: F811
    """Si en la liga nadie se llama así, el nombre espera a una persona aunque otra liga ya lo tenga resuelto."""
    brasil = _equipo_liga(bd, "BR1", "Internacional", "Brasil")
    mexico = _equipo_liga(bd, "MX1", "Toluca", "México")
    mx, br = _liga(bd, "MX1"), _liga(bd, "BR1")
    r = ResolverEquipos(bd)
    assert r.resolver("espn", "Internacional", mx) is None
    assert r.resolver("espn", "Internacional", br) == brasil                               # resolverlo aquí no lo cierra allá
    assert [p["liga_id"] for p in _pendientes(bd)] == [mx]
    r = ResolverEquipos(bd)                                                                # ni crear otro resolvedor
    assert [p["liga_id"] for p in _pendientes(bd)] == [mx] and r.resolver("espn", "Internacional", mx) is None

    aid = bd.execute("SELECT id FROM alias_pendientes WHERE NOT resuelto").fetchone()["id"]
    d = catalogo.resolver_alias(bd, aid, mexico, False)
    assert (d["antes"]["equipo_id"], d["despues"]["solo_en_liga"]) == (None, "MX1")
    for _ in range(2):
        r = ResolverEquipos(bd)
        assert r.resolver("espn", "Internacional", mx) == mexico and r.resolver("espn", "Internacional", br) == brasil
    assert _pendientes(bd) == [] and _alias(bd, "Internacional", "espn") == brasil
    assert next(e for e in catalogo.listar(bd, q="Toluca"))["alias"]["MX1"] == ["Internacional"]           # se ve en el catálogo


def test_el_nombre_que_vale_en_una_competicion_manda_sobre_el_de_la_fuente(bd):  # noqa: F811
    """Los dos equipos pueden jugarla: decide el nombre guardado para ella. En las demás sigue el de la fuente, y no se crea ninguno."""
    de_la_fuente, de_aqui = _duplicado_mercado(bd, "Nacional"), _duplicado_mercado(bd, "Nacional de aquí")
    aqui, otra = (repo.asegurar_liga_mercado(bd, k, k)["id"] for k in (LIBERTADORES, "soccer_conmebol_copa_sudamericana"))
    bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, 'espn', 'Nacional')", (de_la_fuente,))
    bd.execute("INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo) VALUES (%s, %s, 'Nacional')", (de_aqui, aqui))
    n = len(_filas(bd, "equipos"))
    for _ in range(2):
        r = ResolverEquipos(bd)
        for fuente in ("espn", "odds_api"):
            assert r.resolver(fuente, "Nacional", aqui) == de_aqui and r.resolver(fuente, "Nacional", otra) == de_la_fuente
        assert repo.equipo_mercado(bd, aqui, "Nacional", {}) == de_aqui and repo.equipo_mercado(bd, otra, "Nacional", {}) == de_la_fuente
    assert len(_filas(bd, "equipos")) == n and _pendientes(bd) == []


def test_una_copa_no_toma_al_homonimo_ni_lo_duplica(bd):  # noqa: F811
    """«Santos» ya es Santos Laguna para The Odds API: en la Libertadores es el de Brasil, que ya existe."""
    brasil, laguna = _santos(bd)
    assert ResolverEquipos(bd).resolver("odds_api", "Santos", _liga(bd, "MX1")) == laguna
    lib, leagues = (repo.asegurar_liga_mercado(bd, k, k)["id"] for k in (LIBERTADORES, "soccer_concacaf_leagues_cup"))
    n = len(_filas(bd, "equipos"))
    for _ in range(2):
        assert repo.equipo_mercado(bd, lib, "Santos", {}) == brasil and repo.equipo_mercado(bd, leagues, "Santos", {}) == laguna
        assert ResolverEquipos(bd).resolver("odds_api", "Santos", _liga(bd, "BR1")) == brasil
    assert len(_filas(bd, "equipos")) == n and _alias(bd, "Santos") == laguna


@pytest.mark.parametrize("primero", ["LL", "copa"])
def test_athletic_de_bilbao_y_el_de_brasil(bd, primero):  # noqa: F811
    bilbao, serie_b = _equipo_liga(bd, "LL", "Ath Bilbao", "España"), repo.asegurar_liga_mercado(bd, "soccer_brazil_serie_b", "Série B")["id"]
    mineiro = None if primero == "LL" else repo.equipo_mercado(bd, serie_b, "Athletic Club", {})
    for _ in range(2):
        r = ResolverEquipos(bd)
        assert r.resolver("odds_api", "Athletic Club", _liga(bd, "LL")) == r.resolver("espn", "Athletic Club", _liga(bd, "LL")) == bilbao
        eid = repo.equipo_mercado(bd, serie_b, "Athletic Club", {})
        assert eid != bilbao and mineiro in (None, eid) and _equipo(bd, eid) == {"nombre": "Athletic Club", "pais": ""}
        assert r.resolver("espn", "Athletic Club", serie_b) == eid
        mineiro = eid
    assert repo.reparar_duplicados_mercado(bd) == []


def test_un_nombre_de_otro_pais_en_una_copa_espera_a_una_persona(bd):  # noqa: F811
    """ESPN dice «Athletic Club» en Brasil, donde el equipo se guardó como «Athletic Club (MG)»: no es el de Bilbao."""
    bilbao = _equipo_liga(bd, "LL", "Ath Bilbao", "España", [("espn", "Athletic Club")])
    serie_b = repo.asegurar_liga_mercado(bd, "soccer_brazil_serie_b", "Série B")["id"]
    mineiro = repo.equipo_mercado(bd, serie_b, "Athletic Club (MG)", {})
    for _ in range(2):
        assert ResolverEquipos(bd).resolver("espn", "Athletic Club", serie_b) is None
        assert [p["nombre_externo"] for p in _pendientes(bd)] == ["Athletic Club"]
    catalogo.resolver_alias(bd, bd.execute("SELECT id FROM alias_pendientes").fetchone()["id"], mineiro, False)
    r = ResolverEquipos(bd)
    assert r.resolver("espn", "Athletic Club", serie_b) == mineiro and r.resolver("espn", "Athletic Club", _liga(bd, "LL")) == bilbao


def test_los_partidos_de_copa_ya_guardados_conservan_su_equipo(bd):  # noqa: F811
    """No se sabe quién juega la competición, pero su partido ya está con el club de la liga: ESPN lo sigue encontrando."""
    madrid = _equipo_liga(bd, "LL", "Real Madrid", "España", [("espn", "Real Madrid")])
    copa = _juega(bd, "soccer_competicion_nueva", madrid, _duplicado_mercado(bd, "Rival"))
    foto = _filas(bd)
    assert ResolverEquipos(bd).resolver("espn", "Real Madrid", copa) == madrid and _pendientes(bd) == [] and _filas(bd) == foto
    otro = repo.equipo_mercado(bd, copa, "Real Madrid", {})                                # si la competición tiene el suyo, es ese
    assert otro != madrid and ResolverEquipos(bd).resolver("espn", "Real Madrid", copa) == otro


def test_la_tabla_explicita_corrige_tambien_el_alias_de_la_liga(bd):  # noqa: F811
    _, laguna = _santos(bd)
    otro, mx = _equipo_liga(bd, "MX1", "Atlas", "México"), _liga(bd, "MX1")
    bd.execute("INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo) VALUES (%s, %s, 'Santos')", (otro, mx))
    assert ResolverEquipos(bd).resolver("espn", "Santos", mx) == laguna
    assert bd.execute("SELECT equipo_id FROM equipo_alias WHERE liga_id = %s", (mx,)).fetchall() == [{"equipo_id": laguna}]


def test_mundial_de_clubes_une_con_los_clubes_de_las_ligas(bd):  # noqa: F811
    clubes = [_equipo_liga(bd, *x) for x in (("LL", "Real Madrid", "España"), ("MX1", "Pachuca", "México"), ("BR1", "Palmeiras", "Brasil"))]
    mundial = repo.asegurar_liga_mercado(bd, "soccer_fifa_club_world_cup", "Mundial de Clubes")["id"]
    assert [repo.equipo_mercado(bd, mundial, n, {}) for n in ("Real Madrid", "Pachuca", "Palmeiras")] == clubes


def test_alias_global_no_se_duplica(bd):  # noqa: F811
    """Un nombre es de un solo equipo por fuente y, aparte, de uno solo por liga. Cada fila dice una cosa o la otra."""
    uno, dos = _santos(bd)
    br, mx = _liga(bd, "BR1"), _liga(bd, "MX1")

    def alta(equipo, fuente, liga, nombre="Santos"):
        with bd.transaction():
            bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, liga_id, nombre_externo) VALUES (%s, %s, %s, %s)", (equipo, fuente, liga, nombre))
    alta(uno, "espn", None)
    alta(uno, "fotmob", None)                                              # otra fuente, el mismo nombre
    alta(uno, None, br)
    alta(dos, None, mx)                                                    # otra liga, el mismo nombre
    for repetido in ((dos, "espn", None), (uno, "espn", None), (uno, None, mx), (dos, None, mx)):
        with pytest.raises(psycopg.errors.UniqueViolation):
            alta(*repetido)
    for sin_alcance in ((uno, None, None), (uno, "espn", br)):
        with pytest.raises(psycopg.errors.CheckViolation):
            alta(*sin_alcance, nombre="Otro")


# ------------------------------------------------------------------ fundir dos equipos
def _con_filas(c, equipo, rival, *, jugador="7", dia=9):
    """Una fila del equipo en cada tabla de contexto. Devuelve su partido de copa."""
    copa = repo.asegurar_liga_mercado(c, "soccer_spain_copa_del_rey", "Copa del Rey")["id"]
    cuando = datetime(2026, 12, dia, 20, tzinfo=timezone.utc)
    pid = c.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'mercado', %s, %s, %s) RETURNING id",
                    (copa, cuando, equipo, rival)).fetchone()["id"]
    jid = c.execute("INSERT INTO jugadores (nombre, equipo_id) VALUES (%s, %s) RETURNING id", (jugador, equipo)).fetchone()["id"]
    for sql, datos in (
            ("alineaciones (partido_id, equipo_id, jugador_nombre, titular, confirmada, fuente, capturada_en) VALUES (%s, %s, %s, true, true, 'espn', %s)",
             (pid, equipo, jugador, cuando)),
            ("contexto_lesiones (partido_id, equipo_id, jugador_nombre, tipo, fuente, capturado_en) VALUES (%s, %s, %s, 'lesion', 'manual', %s)",
             (pid, equipo, jugador, cuando)),
            ("calendario_equipos (equipo_id, inicio, competicion, es_liga, es_local, fuente) VALUES (%s, %s, 'copa', false, true, 'manual')", (equipo, cuando)),
            ("jugador_produccion (jugador_id, equipo_id, temporada, fuente, minutos) VALUES (%s, %s, '2026', 'understat', 90)", (jid, equipo)),
            ("plantilla_jugadores (equipo_id, jugador_externo, nombre, apariciones) VALUES (%s, %s, %s, 5)", (equipo, jugador, jugador)),
            ("equipos_espn (equipo_id, espn_id, liga) VALUES (%s, '86', 'esp.copa_del_rey') ON CONFLICT DO NOTHING", (equipo,)),
            ("alias_pendientes (fuente, nombre_externo, liga_id, sugerencia_id) VALUES ('espn', %s, %s, %s)", (f"{equipo}-{jugador}", copa, equipo))):
        c.execute(f"INSERT INTO {sql}", datos)
    return pid


def _de(c, equipo):
    """{tabla.columna: filas que apuntan al equipo}, según el catálogo de la base."""
    return {f"{t}.{col}": n for t, col in _llaves(c) if (n := c.execute(f"SELECT count(*) AS n FROM {t} WHERE {col} = %s", (equipo,)).fetchone()["n"])}


def _llaves(c):
    return [(r["tabla"], r["columna"]) for r in c.execute("""
        SELECT k.conrelid::regclass::text AS tabla, a.attname AS columna FROM pg_constraint k
        JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = ANY (k.conkey)
        WHERE k.contype = 'f' AND k.confrelid = 'equipos'::regclass ORDER BY 1, 2""")]


def test_fusionar_mueve_alineaciones_y_bajas(bd):  # noqa: F811
    """Todo lo que era del duplicado sigue existiendo, con el equipo de la liga. Lo de ESPN se borraba con él."""
    dup, rival = _duplicado_mercado(bd, "Villarreal"), _duplicado_mercado(bd, "Rival")
    _con_filas(bd, dup, rival)
    bd.execute("UPDATE partidos SET local_id = %s, visitante_id = %s", (rival, dup))
    _con_filas(bd, dup, rival, jugador="8", dia=16)
    antes = _de(bd, dup)
    assert set(antes) == {f"{t}.{c}" for t, c in _llaves(bd)} - {"parametros_equipo.equipo_id", "equipo_temporada.equipo_id"}
    destino = bd.execute("INSERT INTO equipos (nombre, pais) VALUES ('Villarreal', 'España') RETURNING id").fetchone()["id"]
    r = fusionar_equipo(bd, dup, destino)
    assert r["borrado"] is True and r["quedan"] == {} and _de(bd, destino) == antes and _de(bd, dup) == {}
    assert _equipo(bd, dup) is None and fusionar_equipo(bd, dup, destino) == {}             # ya no hay nada que fundir


def test_al_fundir_no_se_pierde_lo_que_ya_tenia_el_otro(bd):  # noqa: F811
    """Lo que el destino ya tiene no se puede mover: esa fila se queda en el duplicado, que por eso no se borra. Las demás sí pasan."""
    dup, rival = _duplicado_mercado(bd, "Villarreal"), _duplicado_mercado(bd, "Rival")
    destino = _equipo_liga(bd, "LL", "Villarreal", "España")
    repetido = _con_filas(bd, dup, rival)
    suyo = _con_filas(bd, destino, rival)
    nuevo = _con_filas(bd, dup, rival, jugador="8", dia=16)
    tablas = sorted({t for t, _ in _llaves(bd)} | {"equipos"})
    n = {t: len(_filas(bd, t)) for t in tablas}
    r = fusionar_equipo(bd, dup, destino)
    assert {t: len(_filas(bd, t)) for t in tablas} == n                                     # ni una fila menos
    assert r["borrado"] is False and r["quedan"] == _de(bd, dup) == dict.fromkeys(
        ("partidos.local_id", "plantilla_jugadores.equipo_id", "equipos_espn.equipo_id", "calendario_equipos.equipo_id"), 1)
    assert {p["id"]: p["local_id"] for p in _filas(bd, "partidos")} == {repetido: dup, suyo: destino, nuevo: destino}


def test_toda_tabla_que_apunta_a_un_equipo_esta_contemplada(bd):  # noqa: F811
    """Si agregas una tabla con llave hacia `equipos`, ponla en TABLAS_EQUIPO o, si es inmutable, en NO_SE_MUEVEN."""
    assert sorted((*normalizacion.TABLAS_EQUIPO, *normalizacion.NO_SE_MUEVEN)) == sorted(_llaves(bd))
    inmutables = {r["t"] for r in bd.execute("""SELECT DISTINCT tgrelid::regclass::text AS t FROM pg_trigger JOIN pg_proc p ON p.oid = tgfoid
                                                WHERE p.proname IN ('bloquear_mutacion', 'bloquear_mutacion_hijo')""")}
    assert {t for t, _ in normalizacion.NO_SE_MUEVEN} <= inmutables and not {t for t, _ in normalizacion.TABLAS_EQUIPO} & inmutables


# ------------------------------------------------------------------ resolver a mano un nombre que ya tenía equipo en una copa
def _copa(c, nombre, clave="soccer_fa_cup"):
    """El nombre llega primero por una competición solo-mercado, con su partido, y queda pendiente en la liga."""
    copa = repo.asegurar_liga_mercado(c, clave, clave)
    ext = PartidoExterno("odds_api", copa["codigo"], datetime(2027, 1, 9, 15, tzinfo=timezone.utc), nombre, "Rival", "programado", id_externo="ev1")

    def corrida():
        cache: dict = {}
        ids = [repo.equipo_mercado(c, copa["id"], n, cache) for n in (ext.local, ext.visitante)]
        return repo.upsert_partido(c, copa, ext, *ids)[0], ids[0]
    return corrida


def _pendiente_de(c, nombre, liga):
    assert ResolverEquipos(c).resolver("odds_api", nombre, liga) is None
    return c.execute("SELECT id FROM alias_pendientes WHERE nombre_externo = %s AND NOT resuelto", (nombre,)).fetchone()["id"]


def test_resolver_a_mano_se_lleva_el_partido_de_la_copa(bd):  # noqa: F811
    corrida = _copa(bd, "Norwich City")
    partido, dup = corrida()
    norwich = _equipo_liga(bd, "EPL", "Norwich", "Inglaterra")
    d = catalogo.resolver_alias(bd, _pendiente_de(bd, "Norwich City", _liga(bd, "EPL")), norwich, False)
    assert (d["antes"]["equipo_id"], d["despues"]["equipo_fundido"]) == (dup, dup) and "solo_en_liga" not in d["despues"]
    assert corrida() == (partido, norwich) and len(_filas(bd, "partidos")) == 1             # antes: un segundo partido con el equipo de la liga
    assert _equipo(bd, dup) is None


@pytest.mark.parametrize("clave", [LIBERTADORES, "soccer_competicion_nueva"])
def test_resolver_a_mano_no_funde_a_un_homonimo(bd, clave):  # noqa: F811
    """El nombre es de los dos: solo se funde el que consta que es el mismo club."""
    corrida = _copa(bd, "Nacional", clave)
    partido, dup = corrida()
    madeira = _equipo_liga(bd, "POR", "CD Nacional Madeira", "Portugal")
    d = catalogo.resolver_alias(bd, _pendiente_de(bd, "Nacional", _liga(bd, "POR")), madeira, False)
    assert "equipo_fundido" not in d["despues"] and _equipo(bd, dup) == {"nombre": "Nacional", "pais": ""}
    assert bd.execute("SELECT local_id FROM partidos WHERE id = %s", (partido,)).fetchone()["local_id"] == dup
    for _ in range(2):
        assert corrida() == (partido, dup)                                                 # la copa sigue con el suyo, sin partido de más
        assert ResolverEquipos(bd).resolver("odds_api", "Nacional", _liga(bd, "POR")) == madeira


def test_a_mano_no_se_funde_mientras_hay_una_actualizacion(bd):  # noqa: F811
    """La corrida ya leyó los equipos: borrarle uno a la mitad la haría fallar. Se le dice a la persona que espere y no cambia nada."""
    _copa(bd, "Norwich City")()
    norwich = _equipo_liga(bd, "EPL", "Norwich", "Inglaterra")
    aid = _pendiente_de(bd, "Norwich City", _liga(bd, "EPL"))
    bd.commit()
    tablas = ("equipos", "equipo_alias", "partidos", "alias_pendientes")
    antes = [_filas(bd, t) for t in tablas]
    with db.bloqueo(_dsn(bd)):
        with pytest.raises(catalogo.ErrorCatalogo, match="actualización") as e:
            catalogo.resolver_alias(bd, aid, norwich, False)
        assert e.value.codigo == 409 and [_filas(bd, t) for t in tablas] == antes
    assert catalogo.resolver_alias(bd, aid, norwich, False)["despues"]["equipo_fundido"]


def _dsn(c):
    i = c.info
    return f"postgresql://{i.user}@/{i.dbname}?host={i.host}&port={i.port}"


# ------------------------------------------------------------------ dos a la vez
def _a_la_vez(dsn, *trabajos):
    """Cada trabajo en su conexión y su hilo. Lo que devuelve cada uno, o su error."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    salida = Barrier(len(trabajos), timeout=20)

    def uno(f):
        with contextlib.closing(db.conectar(dsn)) as c:
            c.execute("SET lock_timeout = '15s'")
            c.commit()
            salida.wait()
            try:
                r = f(c)
                c.commit()
                return r
            except Exception as e:                                          # noqa: BLE001 — se compara en la prueba
                c.rollback()
                return e
    with ThreadPoolExecutor(len(trabajos)) as ex:
        return list(ex.map(uno, trabajos))


def test_dos_corridas_a_la_vez_no_repiten_alias_ni_equipos(bd):  # noqa: F811
    brasil, laguna = _santos(bd)
    lib, serie_b = (repo.asegurar_liga_mercado(bd, k, k)["id"] for k in (LIBERTADORES, "soccer_brazil_serie_b"))
    _equipo_liga(bd, "LL", "Ath Bilbao", "España", [("odds_api", "Athletic Club")])
    br, mx = _liga(bd, "BR1"), _liga(bd, "MX1")
    bd.commit()

    def corrida(c):
        r = ResolverEquipos(c)
        return ([r.resolver("espn", "Santos", l) for l in (br, mx)],
                [repo.equipo_mercado(c, l, n, {}) for l, n in ((lib, "Nacional"), (serie_b, "Athletic Club"), (lib, "Santos"))])
    salidas = _a_la_vez(_dsn(bd), *[corrida] * 4)
    assert salidas[0][0] == [brasil, laguna] and salidas == [salidas[0]] * 4
    for tabla, llave in (("equipos", "nombre || '/' || pais"), ("equipo_alias", "nombre_externo || '/' || coalesce(fuente, '') || '/' || coalesce(liga_id, 0)")):
        assert bd.execute(f"SELECT {llave} AS k FROM {tabla} GROUP BY 1 HAVING count(*) > 1").fetchall() == []
    assert ResolverEquipos(bd).resolver("espn", "Santos", mx) == laguna


def test_dos_personas_a_la_vez_dejan_un_solo_equipo(bd):  # noqa: F811
    """El mismo nombre pendiente en dos fuentes, y las dos personas eligen «equipo nuevo»: el segundo recibe un 409."""
    _con_historico = _equipo_liga(bd, "EPL", "Uno", "Inglaterra"), _equipo_liga(bd, "EPL", "Dos", "Inglaterra")
    epl = _liga(bd, "EPL")
    bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                  VALUES (%s, '2026-2027', now() - interval '9 days', %s, %s, 'finalizado', 1, 0)""", (epl, *_con_historico))
    r = ResolverEquipos(bd)
    assert r.resolver("espn", "Millwall", epl) is r.resolver("fotmob", "Millwall", epl) is None
    ids = [p["id"] for p in _filas(bd, "alias_pendientes")]
    bd.commit()
    salidas = _a_la_vez(_dsn(bd), *[lambda c, i=i: catalogo.resolver_alias(c, i, None, True) for i in ids])
    assert sorted(getattr(s, "codigo", 200) for s in salidas) == [200, 409]
    assert bd.execute("SELECT count(*) AS n FROM equipos WHERE nombre = 'Millwall'").fetchone()["n"] == 1 == len(_pendientes(bd))


def test_fundir_a_la_vez_que_otro_guarda_no_pierde_filas(bd):  # noqa: F811
    """Mientras se funde, nadie agrega filas al duplicado: o entran antes y se mueven, o esperan y se enteran de que ya no existe."""
    dup, destino = _duplicado_mercado(bd, "Villarreal"), _equipo_liga(bd, "LL", "Villarreal", "España")
    bd.commit()
    guardar = "INSERT INTO plantilla_jugadores (equipo_id, jugador_externo, nombre) VALUES (%s, %s, 'x')"
    with contextlib.closing(db.conectar(_dsn(bd))) as otra:
        otra.execute(guardar, (dup, "1"))                                                  # todavía sin confirmar
        with contextlib.closing(db.conectar(_dsn(bd))) as c:
            c.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):                           # espera su turno en vez de llevársela por delante
                fusionar_equipo(c, dup, destino)
            c.rollback()
        otra.commit()
        assert fusionar_equipo(bd, dup, destino)["borrado"]
        otra.execute("SET lock_timeout = '300ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            otra.execute(guardar, (dup, "2"))
        otra.rollback()
        bd.commit()
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            otra.execute(guardar, (dup, "2"))
        otra.rollback()
    assert [f["equipo_id"] for f in _filas(bd, "plantilla_jugadores")] == [destino]


def test_dos_fusiones_a_la_vez_dan_lo_mismo_que_una(bd):  # noqa: F811
    dup, destino = _duplicado_mercado(bd, "Villarreal"), _equipo_liga(bd, "LL", "Villarreal", "España")
    _con_filas(bd, dup, _duplicado_mercado(bd, "Rival"))
    bd.commit()
    salidas = _a_la_vez(_dsn(bd), *[lambda c: fusionar_equipo(c, dup, destino)] * 2)
    assert sorted(bool(s) for s in salidas) == [False, True] and next(filter(None, salidas))["borrado"]
    assert _equipo(bd, dup) is None and len(_filas(bd, "plantilla_jugadores")) == len(_filas(bd, "partidos")) == 1
