"""El guion que corrige una sola vez los catálogos ya guardados: solo hace lo que muestra, todo o nada, y repetirlo no cambia nada."""
from __future__ import annotations

import shlex
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from golmodel import db, migraciones, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.normalizacion import NO_SE_MUEVEN, TABLAS_EQUIPO, ResolverEquipos, clave
from golmodel.ingesta.proveedores.espn import EventoESPN
from golmodel.ingesta.tipos import es_nombre_femenil
from golmodel.servicios import calendario_espn, catalogo
from tests.test_duplicados_equipos import _duplicado_mercado, _equipo_liga, _liga, bd  # noqa: F401
from tests.test_resultados_solo_mercado import _ESPN

RAIZ = Path(__file__).resolve().parents[1]
sys.path.append(str(RAIZ / "scripts"))
import cerrar_pendientes_solo_mercado  # noqa: E402
import corregir_catalogo as guion  # noqa: E402

CHAMPIONS, CHAMPIONS_FEMENIL = "soccer_uefa_champs_league", "soccer_uefa_champs_league_women"
MK_FEMENIL = f"MK:{CHAMPIONS_FEMENIL}"
AHORA = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
FANTASMAS = {"C.F. Monterrey Femenil": "Monterrey Femenil", "C.F. Pachuca Femenil": "Pachuca Femenil", "C.D. Guadalajara Femenil": "Guadalajara Femenil",
             "Deportivo Toluca F.C. Femenil": "Toluca Femenil", "Club Universidad Nacional Femenil": "Pumas UNAM Femenil",
             "Pumas Femenil": "Pumas UNAM Femenil"}


@pytest.fixture(autouse=True)
def _sin_memoria():
    calendario_espn._ULTIMA.clear()
    yield
    calendario_espn._ULTIMA.clear()


# ------------------------------------------------------------------ lo que se siembra
def _hora(dia, hora=20, minuto=0, mes=12):
    return datetime(2026, mes, dia, hora, minuto, tzinfo=timezone.utc)


def _partido(c, liga, local, visitante, inicio, *, goles=None, odds=None, cuotas=0):
    """liga: código de una liga, o clave de una competición solo-mercado."""
    lid = repo.asegurar_liga_mercado(c, liga, liga)["id"] if liga.startswith("soccer_") else _liga(c, liga)
    pid = c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante, resultado_fuente,
                                             resultado_confirmado, odds_api_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (lid, "mercado" if liga.startswith("soccer_") else "2026-2027", inicio, local, visitante, "finalizado" if goles else "programado",
                     *(goles or (None, None)), goles and "odds_api", bool(goles), odds)).fetchone()["id"]
    for eid in (local, visitante):
        c.execute("INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                  (eid, lid, "mercado" if liga.startswith("soccer_") else "2026-2027"))
    if cuotas:
        casa = c.execute("SELECT id FROM casas_apuestas ORDER BY id LIMIT 1").fetchone()["id"]
        repo.insertar_cuotas(c, pid, casa, [(f"1X2:{k}", 2.5) for k in "1X2"[:cuotas]], "actual", "odds_api", inicio - timedelta(hours=5))
    return pid


def _parametros(c, *equipos, liga):
    """Una versión del modelo que usó a todos esos equipos."""
    v = c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version)
                     VALUES ('produccion', 'diario', now(), 1, '{}', '{}', 'x', 'x') RETURNING id""").fetchone()["id"]
    for e in equipos:
        c.execute("INSERT INTO parametros_equipo (version_id, equipo_id, liga_id, ataque, defensa, peso_efectivo) VALUES (%s, %s, %s, 0.3, 0.1, 5)",
                  (v, e, _liga(c, liga)))


def _boleto(c, *partidos):
    c.execute("""INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma)
                 VALUES ('2026-12-16', %s, 'prueba', 'boletos', 'x', %s, 0.5, %s::jsonb, %s)""",
              (_hora(16, 12), len(partidos), "[" + ", ".join(f'{{"partido_id": {p}}}' for p in partidos) + ', {"partido_id": "nfl-1"}]', str(partidos)))


def _mxf(c):
    """Cinco clubes repartidos en once equipos, como quedaron. Devuelve {nombre: id}."""
    eq = {n: _equipo_liga(c, "MXF", n, "México", [("api_football", n)]) for n in ("Atlas Femenil", *sorted(set(FANTASMAS.values())), *FANTASMAS)}
    for k, n in enumerate([*sorted(set(FANTASMAS.values())), *FANTASMAS]):
        _partido(c, "MXF", eq[n], eq["Atlas Femenil"], _hora(1 + 2 * k), goles=(1, 0))
    _parametros(c, *eq.values(), liga="MXF")
    return eq


def _femenil(c):
    """Partidos de la Champions femenil guardados con los clubes varoniles, junto a los que sí son de ellos. Devuelve {nombre: id}."""
    eq = {n: _equipo_liga(c, liga, n, pais, [("odds_api", odds), ("espn", espn)]) for n, liga, pais, odds, espn in (
        ("Barcelona", "LL", "España", "Barcelona", "Barcelona"), ("Real Madrid", "LL", "España", "Real Madrid", "Real Madrid"),
        ("Man City", "EPL", "Inglaterra", "Manchester City", "Manchester City"), ("Inter", "SA", "Italia", "Inter Milan", "Internazionale"))}
    eq["Austria Wien"] = _duplicado_mercado(c, "Austria Wien")
    eq["p1"] = _partido(c, CHAMPIONS_FEMENIL, eq["Barcelona"], eq["Man City"], _hora(16), odds="wcl1", cuotas=3)
    eq["p2"] = _partido(c, CHAMPIONS_FEMENIL, eq["Austria Wien"], eq["Barcelona"], _hora(9), odds="wcl2", cuotas=2)
    eq["p3"] = _partido(c, CHAMPIONS_FEMENIL, eq["Real Madrid"], eq["Inter"], _hora(16, 18), goles=(2, 0), odds="wcl3")
    eq["varonil"] = _partido(c, CHAMPIONS, eq["Barcelona"], eq["Man City"], _hora(10), odds="ucl1", cuotas=1)
    eq["liga"] = _partido(c, "LL", eq["Barcelona"], eq["Real Madrid"], _hora(20))
    _boleto(c, eq["p1"], eq["liga"])
    _boleto(c, eq["p1"], eq["p2"])
    return eq


def _repetidos_de_la_tabla():
    return [p for p in guion.MISMO_CLUB if p[0] != "MXF"]


def _repetidos(c):
    """El club de liga y el que creó una competición solo-mercado, para cada pareja de la tabla. Devuelve {(liga, se queda, se va): (id, id)}."""
    claves = {"EPL": "soccer_efl_champ", "SA": "soccer_italy_serie_b", "BUN": "soccer_germany_bundesliga2", "L1": "soccer_france_ligue_two",
              "LL": "soccer_spain_segunda_division", "BR1": "soccer_brazil_serie_b", "BEL": "soccer_belgium_first_div"}
    out = {}
    for k, (liga, queda, se_va) in enumerate(_repetidos_de_la_tabla()):
        pais = c.execute("SELECT pais FROM ligas WHERE codigo = %s", (liga,)).fetchone()["pais"]
        out[liga, queda, se_va] = ids = _equipo_liga(c, liga, queda, pais, [("football_data_csv", queda)]), _duplicado_mercado(c, se_va)
        _partido(c, claves[liga], ids[1], _duplicado_mercado(c, f"Rival {k}"), _hora(5), cuotas=1)
    return out


# ------------------------------------------------------------------ lo que se mira
def _filas(c):
    tablas = [r["tablename"] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'golmodel'").fetchall()]
    return {t: Counter(r["fila"] for r in c.execute(f"SELECT x::text AS fila FROM {t} x").fetchall()) for t in tablas}


def _id(c, nombre):
    r = c.execute("SELECT id FROM equipos WHERE nombre = %s", (nombre,)).fetchall()
    assert len(r) == 1, (nombre, r)
    return r[0]["id"]


def _clubes(c, pid):
    p = c.execute("""SELECT el.nombre AS l, ev.nombre AS v FROM partidos p JOIN equipos el ON el.id = local_id JOIN equipos ev ON ev.id = visitante_id
                     WHERE p.id = %s""", (pid,)).fetchone()
    return p["l"], p["v"]


def _de_la_competicion(c, codigo):
    return {r["nombre"] for r in c.execute("""SELECT DISTINCT e.nombre FROM partidos p JOIN ligas l ON l.id = p.liga_id
                                              JOIN equipos e ON e.id IN (p.local_id, p.visitante_id) WHERE l.codigo = %s""", (codigo,))}


def _que(lista):
    return sorted((x["liga"], x["queda"], x["se_va"], x["partidos"], x["cuotas"], x["boletos"]) for x in lista.cambios)


# ------------------------------------------------------------------ Liga MX Femenil
def test_mxf_cinco_clubes_un_id_cada_uno(bd):  # noqa: F811
    eq = _mxf(bd)
    assert len(_de_la_competicion(bd, "MXF")) == 12                                         # 5 clubes en 11 equipos, y Atlas
    parametros, n = _filas(bd)["parametros_equipo"], bd.execute("SELECT count(*) AS n FROM partidos").fetchone()["n"]
    lista = guion.corregir(bd)
    assert _de_la_competicion(bd, "MXF") == {"Atlas Femenil", *FANTASMAS.values()} and lista.sin_tocar == []
    assert {(x["se_va"], x["queda"]) for x in lista.cambios} == set(FANTASMAS.items())
    assert _filas(bd)["parametros_equipo"] == parametros and bd.execute("SELECT count(*) AS n FROM partidos").fetchone()["n"] == n
    r = ResolverEquipos(bd)
    for se_va, queda in FANTASMAS.items():                                                  # el nombre que lo creó ya lleva al club de siempre
        assert r.resolver("api_football", se_va, _liga(bd, "MXF")) == eq[queda]
        assert bd.execute("SELECT count(*) AS n FROM equipo_temporada WHERE equipo_id = %s", (eq[se_va],)).fetchone()["n"] == 0


# ------------------------------------------------------------------ Champions femenil
def test_champions_femenil_no_queda_bajo_club_varonil(bd):  # noqa: F811
    eq = _femenil(bd)
    fijo = "SELECT id, liga_id, inicio, estado, goles_local, goles_visitante, odds_api_id, resultado_fuente FROM partidos ORDER BY id"
    antes, tablas = bd.execute(fijo).fetchall(), _filas(bd)
    assert not any(es_nombre_femenil(n) for n in _de_la_competicion(bd, MK_FEMENIL))
    lista = guion.corregir(bd)
    assert all(es_nombre_femenil(n) for n in _de_la_competicion(bd, MK_FEMENIL))
    assert [_clubes(bd, eq[p]) for p in ("p1", "p2", "p3")] == [
        ("Barcelona Femenil", "Manchester City Femenil"), ("Austria Wien Femenil", "Barcelona Femenil"), ("Real Madrid Femenil", "Inter Milan Femenil")]
    assert [_clubes(bd, eq[p]) for p in ("varonil", "liga")] == [("Barcelona", "Man City"), ("Barcelona", "Real Madrid")]
    despues = _filas(bd)
    assert bd.execute(fijo).fetchall() == antes and {t for t in tablas if tablas[t] != despues[t]} <= {"partidos", "equipos", "equipo_alias",
                                                                                                      "equipo_temporada"}
    assert tablas["equipos"] <= despues["equipos"] and tablas["equipo_alias"] <= despues["equipo_alias"]         # los varoniles, como estaban
    juegan = {r["nombre"] for r in bd.execute("SELECT e.nombre FROM equipo_temporada t JOIN equipos e ON e.id = t.equipo_id JOIN ligas l "
                                              "ON l.id = t.liga_id WHERE l.codigo = %s", (MK_FEMENIL,))}
    assert juegan == _de_la_competicion(bd, MK_FEMENIL)
    assert _que(lista) == [(MK_FEMENIL, "Austria Wien Femenil", "Austria Wien", 1, 2, 1), (MK_FEMENIL, "Barcelona Femenil", "Barcelona", 2, 5, 2),
                           (MK_FEMENIL, "Inter Milan Femenil", "Inter", 1, 0, 0), (MK_FEMENIL, "Manchester City Femenil", "Man City", 1, 3, 2),
                           (MK_FEMENIL, "Real Madrid Femenil", "Real Madrid", 1, 0, 0)]


def test_usa_el_club_femenil_que_ya_existe(bd):  # noqa: F811
    """Un partido más nuevo ya entró con el club femenil: es ese, no otro con el mismo nombre. Y lo siguiente que llega también."""
    eq, wcl = _femenil(bd), repo.asegurar_liga_mercado(bd, CHAMPIONS_FEMENIL, "x")["id"]
    ya = repo.equipo_mercado(bd, wcl, "Inter Milan", {})
    guion.corregir(bd)
    assert bd.execute("SELECT visitante_id FROM partidos WHERE id = %s", (eq["p3"],)).fetchone()["visitante_id"] == ya
    n = _filas(bd)["equipos"]
    r = ResolverEquipos(bd)
    for odds, espn, nombre in (("Inter Milan", "Internazionale", "Inter Milan Femenil"), ("Manchester City", "Manchester City", "Manchester City Femenil")):
        assert repo.equipo_mercado(bd, wcl, odds, {}) == r.resolver("espn", espn, wcl) == _id(bd, nombre)
    assert _filas(bd)["equipos"] == n


def _evento(k, inicio, local, visitante, goles=(1, 0)):
    return EventoESPN(k, inicio, "finalizado", "1", local, "2", visitante, *goles)


@pytest.mark.parametrize("antes", [0, 1, 2])
def test_los_jugados_reciben_su_resultado_en_cualquier_orden(bd, antes):  # noqa: F811
    """Mirar ESPN antes del guion no cruza ni repite partidos. Después, el marcador entra en el mismo partido que tienen los boletos."""
    eq = _femenil(bd)
    espn = _ESPN({"uefa.wchampions": [_evento("w1", _hora(16), "Barcelona", "Manchester City", (3, 1)), _evento("w2", _hora(9), "Austria Wien", "Barcelona")],
                  "uefa.champions": [_evento("m1", _hora(10), "Barcelona", "Manchester City", (0, 2))]})
    mirar = ("partidos", "equipos", "equipo_alias", "equipo_temporada")

    def conciliar():
        return calendario_espn.conciliar(bd, espn, cargar(), AHORA, forzar=True)
    foto = _filas(bd)
    for _ in range(antes):
        r = conciliar()
        despues = _filas(bd)
        assert ("uefa.wchampions" in {s for s, _ in espn.dias}) and r["resultados"] <= 1                         # solo el de la varonil
        assert sum((foto["partidos"] - despues["partidos"]).values()) <= 1 and all(foto[t] == despues[t] for t in mirar[1:])
        assert [_clubes(bd, eq[p]) for p in ("p1", "p2")] == [("Barcelona", "Man City"), ("Austria Wien", "Barcelona")]
    guion.corregir(bd)
    conciliar()
    res = {r["id"]: (r["estado"], r["goles_local"], r["goles_visitante"], r["resultado_confirmado"]) for r in bd.execute("SELECT * FROM partidos")}
    assert [res[eq[p]] for p in ("p1", "p2", "p3", "varonil")] == [("finalizado", 3, 1, True), ("finalizado", 1, 0, True), ("finalizado", 2, 0, True),
                                                                   ("finalizado", 0, 2, True)]
    assert len(res) == len(foto["partidos"]) and guion.corregir(bd).cambios == []
    sin_marcador = bd.execute("""SELECT count(*) AS n FROM parlays_registro b, jsonb_array_elements(b.piernas) x JOIN partidos p
                                 ON to_jsonb(p.id) = x->'partido_id' JOIN ligas l ON l.id = p.liga_id
                                 WHERE l.codigo = %s AND NOT p.resultado_confirmado""", (MK_FEMENIL,)).fetchone()["n"]
    assert sin_marcador == 0
    assert bd.execute("SELECT count(*) AS n FROM alias_pendientes WHERE NOT resuelto").fetchone()["n"] == 0


def test_un_partido_que_ya_esta_con_los_clubes_femeniles_no_se_repite(bd):  # noqa: F811
    eq, wcl = _femenil(bd), repo.asegurar_liga_mercado(bd, CHAMPIONS_FEMENIL, "x")["id"]
    nuevos = [repo.equipo_mercado(bd, wcl, n, {}) for n in ("Barcelona", "Manchester City")]
    otro = _partido(bd, CHAMPIONS_FEMENIL, *nuevos, _hora(16, 21))
    lista = guion.corregir(bd)
    assert _clubes(bd, eq["p1"]) == ("Barcelona", "Man City") and _clubes(bd, otro) == ("Barcelona Femenil", "Manchester City Femenil")
    assert _clubes(bd, eq["p2"]) == ("Austria Wien Femenil", "Barcelona Femenil")
    assert len(lista.sin_tocar) == 1 and f"#{eq['p1']} " in lista.sin_tocar[0] and f"#{otro} " in lista.sin_tocar[0]
    assert "partido repetido" in lista.sin_tocar[0] and f"El #{eq['p1']} está en 2 boletos y se queda sin marcador." in lista.sin_tocar[0]
    assert guion.corregir(bd).cambios == []
    bd.execute("UPDATE partidos SET estado = 'finalizado', goles_local = 1, goles_visitante = 0, resultado_fuente = 'odds_api', resultado_confirmado = true "
               "WHERE id = %s", (eq["p1"],))
    assert "partido repetido" in guion.corregir(bd).sin_tocar[0] and "boleto" not in guion.corregir(bd).sin_tocar[0]       # ya tiene su marcador


def test_dos_clubes_femeniles_con_los_nombres_del_mismo_esperan(bd):  # noqa: F811
    eq = _femenil(bd)
    bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, 'odds_api', 'FC Barcelona')", (eq["Barcelona"],))
    for n in ("Barcelona Femenil", "FC Barcelona Femenil"):
        _duplicado_mercado(bd, n)
    lista = guion.corregir(bd)
    assert [_clubes(bd, eq[p]) for p in ("p1", "p2")] == [("Barcelona", "Man City"), ("Austria Wien", "Barcelona")]
    assert _clubes(bd, eq["p3"]) == ("Real Madrid Femenil", "Inter Milan Femenil") and len(lista.sin_tocar) == 2


@pytest.mark.parametrize("cuando", ["antes", "después"])
def test_avisa_de_un_club_femenil_repetido(bd, cuando):  # noqa: F811
    """Alguien creó a mano el que ESPN llama de otra manera. El guion no los une: lo dice, y lo sigue diciendo."""
    _femenil(bd)
    wcl = repo.asegurar_liga_mercado(bd, CHAMPIONS_FEMENIL, "x")["id"]
    if cuando == "después":
        lista = guion.corregir(bd)
        assert lista.repetidos == []
        bd.execute("DELETE FROM equipo_alias WHERE nombre_externo = 'Internazionale Femenil'")                  # como si ESPN no lo hubiera dicho aún
    aid = bd.execute("INSERT INTO alias_pendientes (fuente, nombre_externo, liga_id) VALUES ('espn', 'Internazionale Femenil', %s) RETURNING id",
                     (wcl,)).fetchone()["id"]
    catalogo.resolver_alias(bd, aid, None, True)
    for _ in range(2):
        lista = guion.corregir(bd)
        assert len(lista.repetidos) == 1 and lista.sin_tocar == [] and lista.repetidos[0] in lista.texto()
        assert all(n in lista.repetidos[0] for n in ("«Inter Milan Femenil»", "«Internazionale Femenil»"))


# ------------------------------------------------------------------ partidos de otro club
def test_partidos_de_liga_guardados_con_otro_club(bd):  # noqa: F811
    """Los cuatro de la 015, por su nombre y su día: en una base donde esa migración no los encontró."""
    l1 = {n: _equipo_liga(bd, "L1", n, "Francia") for n in ("Paris FC", "Paris SG", "Troyes", "Nice")}
    ll = {n: _equipo_liga(bd, "LL", n, "España") for n in ("Barcelona", "Espanol", "La Coruna", "Ath Bilbao")}
    mal = [_partido(bd, "L1", l1["Paris FC"], l1["Troyes"], _hora(7, mes=11)), _partido(bd, "L1", l1["Nice"], l1["Paris FC"], _hora(21, mes=11)),
           _partido(bd, "LL", ll["Barcelona"], ll["La Coruna"], _hora(7, mes=11)), _partido(bd, "LL", ll["Ath Bilbao"], ll["Barcelona"], _hora(20, mes=11))]
    bien = [_partido(bd, "L1", l1["Troyes"], l1["Paris FC"], _hora(14, mes=11)), _partido(bd, "LL", ll["Barcelona"], ll["La Coruna"], _hora(1, mes=11))]
    lista = guion.corregir(bd)
    assert [_clubes(bd, p) for p in mal] == [("Paris SG", "Troyes"), ("Nice", "Paris SG"), ("Espanol", "La Coruna"), ("Ath Bilbao", "Espanol")]
    assert [_clubes(bd, p) for p in bien] == [("Troyes", "Paris FC"), ("Barcelona", "La Coruna")] and len(lista.cambios) == 4
    assert guion.corregir(bd).cambios == []


def test_no_se_cambia_de_club_si_ese_club_ya_juega_a_esa_hora(bd):  # noqa: F811
    l1 = {n: _equipo_liga(bd, "L1", n, "Francia") for n in ("Paris FC", "Paris SG", "Troyes")}
    mal = _partido(bd, "L1", l1["Paris FC"], l1["Troyes"], _hora(7, mes=11))
    bien = _partido(bd, "L1", l1["Paris SG"], l1["Troyes"], _hora(7, 19, mes=11))
    lista = guion.corregir(bd)
    assert _clubes(bd, mal) == ("Paris FC", "Troyes") and lista.cambios == [] and f"#{mal} " in lista.sin_tocar[0] and f"#{bien} " in lista.sin_tocar[0]


def test_dos_partidos_seguidos_del_mismo_club_esperan_a_que_se_diga_cual_es_de_otro(bd):  # noqa: F811
    eq = _femenil(bd)
    paris, psg = (_equipo_liga(bd, "L1", n, "Francia", [("odds_api", odds)]) for n, odds in (("Paris FC", "Paris FC"), ("Paris SG", "Paris Saint Germain")))
    a = _partido(bd, CHAMPIONS_FEMENIL, eq["Real Madrid"], paris, _hora(10, 17, 45, mes=11))
    b = _partido(bd, CHAMPIONS_FEMENIL, paris, eq["Man City"], _hora(10, mes=11))
    _partido(bd, CHAMPIONS_FEMENIL, psg, eq["Austria Wien"], _hora(18, mes=11))
    cancelado = _partido(bd, CHAMPIONS_FEMENIL, eq["Inter"], eq["Barcelona"], _hora(15))    # la víspera de otro del Barcelona, pero no existió
    bd.execute("UPDATE partidos SET estado = 'cancelado' WHERE id = %s", (cancelado,))
    lista = guion.corregir(bd)
    assert _clubes(bd, a)[1] == _clubes(bd, b)[0] == "Paris FC Femenil" and len(lista.dudas) == 1
    assert f"#{a} " in lista.dudas[0] and f"#{b} " in lista.dudas[0] and f"--es-de '{MK_FEMENIL}|2026-11-10|Paris FC Femenil|Real Madrid Femenil|" in lista.dudas[0]
    es_de = [f"{MK_FEMENIL}|2026-11-10|Paris FC Femenil|Real Madrid Femenil|Paris Saint Germain Femenil"]
    lista = guion.corregir(bd, es_de)
    assert (_clubes(bd, a), _clubes(bd, b)) == (("Real Madrid Femenil", "Paris Saint Germain Femenil"), ("Paris FC Femenil", "Manchester City Femenil"))
    assert len(lista.cambios) == 1 and lista.dudas == [] and guion.corregir(bd, es_de).cambios == []


PARIS, PSG = "Paris FC Femenil", "Paris Saint Germain Femenil"


def _dos_de_paris(c, tiene_a="Paris FC", dia_b=10):
    """Dos partidos casi juntos guardados con un solo club, y otro que deja dado de alta al segundo. Devuelve sus ids."""
    eq = _femenil(c)
    paris, psg = (_equipo_liga(c, "L1", n, "Francia", [("odds_api", odds)]) for n, odds in (("Paris FC", "Paris FC"), ("Paris SG", "Paris Saint Germain")))
    a = _partido(c, CHAMPIONS_FEMENIL, eq["Real Madrid"], {"Paris FC": paris, "Paris SG": psg}[tiene_a], _hora(10, 17, 45, mes=11))
    b = _partido(c, CHAMPIONS_FEMENIL, paris, eq["Man City"], _hora(dia_b, mes=11))
    return a, b, _partido(c, CHAMPIONS_FEMENIL, psg, eq["Austria Wien"], _hora(18, mes=11))


def _es_de(tiene, rival, club, dia=10):
    return f"{MK_FEMENIL}|2026-11-{dia}|{tiene}|{rival}|{club}"


UNO, OTRO = [("Real Madrid Femenil", PSG), (PARIS, "Manchester City Femenil")], [("Real Madrid Femenil", PARIS), (PSG, "Manchester City Femenil")]
AL_REVES = [_es_de(PSG, "Real Madrid Femenil", PARIS), _es_de(PARIS, "Manchester City Femenil", PSG)]


@pytest.mark.parametrize("orden_de", [1, -1])
@pytest.mark.parametrize("cuando", ["antes de aplicar", "después de aplicar"])
def test_una_respuesta_equivocada_se_intercambia(bd, cuando, orden_de):  # noqa: F811
    a, b, _ = _dos_de_paris(bd)
    if cuando == "después de aplicar":
        guion.corregir(bd, [_es_de(PARIS, "Real Madrid Femenil", PSG)])
        assert [_clubes(bd, p) for p in (a, b)] == UNO
    lista = guion.corregir(bd, AL_REVES[::orden_de])
    assert [_clubes(bd, p) for p in (a, b)] == OTRO and (lista.sin_tocar, lista.dudas) == ([], [])
    foto = _filas(bd)
    otra = guion.corregir(bd, AL_REVES)
    assert (otra.cambios, otra.sin_tocar) == ([], []) and _filas(bd) == foto
    de_vuelta = guion.corregir(bd, [_es_de(PARIS, "Real Madrid Femenil", PSG), _es_de(PSG, "Manchester City Femenil", PARIS)])
    assert [_clubes(bd, p) for p in (a, b)] == UNO and len(de_vuelta.cambios) == 2


@pytest.mark.parametrize("caso", ["los dos al mismo", "regresa uno solo", "el otro no puede", "con su propio rival", "los dos lados"])
def test_mover_varios_no_deja_a_un_club_con_dos_partidos_a_la_vez(bd, caso):  # noqa: F811
    """Se mira cómo quedarían todos: si uno no se puede mover, el que dependía de él tampoco."""
    a, b, c = _dos_de_paris(bd, "Paris SG" if caso in ("regresa uno solo", "el otro no puede") else "Paris FC", 26 if caso == "los dos lados" else 10)
    if caso == "el otro no puede":
        bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (_hora(12, 2, mes=11), c))                  # a 32 h de b y a 34 h de a
    antes = guion.corregir(bd).cambios and [_clubes(bd, p) for p in (a, b, c)]
    es_de = {"los dos al mismo": [_es_de(PARIS, "Real Madrid Femenil", PSG), _es_de(PARIS, "Manchester City Femenil", PSG)],
             "regresa uno solo": AL_REVES[:1], "el otro no puede": AL_REVES,
             "con su propio rival": [_es_de(PARIS, "Real Madrid Femenil", "Real Madrid Femenil")],
             "los dos lados": [_es_de(PARIS, "Real Madrid Femenil", "Real Madrid Femenil"), _es_de("Real Madrid Femenil", PARIS, PARIS)]}[caso]
    lista = guion.corregir(bd, es_de)
    assert [_clubes(bd, p) for p in (a, b, c)] == antes and lista.cambios == [] and len(lista.sin_tocar) == len(es_de)
    assert all(f"] #{p} " in x for p, x in zip((a, a) if caso == "los dos lados" else (a, b), sorted(lista.sin_tocar)))


@pytest.mark.parametrize("aplicada", [False, True])
def test_dos_respuestas_distintas_para_un_partido_detienen_todo(bd, aplicada):  # noqa: F811
    a, _, _ = _dos_de_paris(bd)
    primera = _es_de(PARIS, "Real Madrid Femenil", PSG)
    if aplicada:
        guion.corregir(bd, [primera])
    for es_de in ([primera, *AL_REVES], [*AL_REVES, primera]):
        with pytest.raises(guion.Rechazo, match=f"#{a} "):
            guion.corregir(bd, es_de)
    assert len(guion.corregir(bd, [primera, primera]).cambios) == (0 if aplicada else 1)                        # repetir la misma no estorba


@pytest.mark.parametrize("texto", ["MXF|2026-11-10|A", f"{MK_FEMENIL}|2026-11-10|Barcelona Femenil|Nadie|Real Madrid Femenil",
                                   f"{MK_FEMENIL}|2026-12-16|Barcelona Femenil|Manchester City Femenil|Nadie"])
def test_una_correccion_a_mano_que_no_se_encuentra_detiene_todo(bd, texto):  # noqa: F811
    _femenil(bd)
    with pytest.raises(guion.Rechazo):
        guion.corregir(bd, [texto])


# ------------------------------------------------------------------ el mismo club en su liga y en una competición solo mercado
def test_cada_pareja_de_la_tabla_queda_en_un_solo_club(bd):  # noqa: F811
    ids = _repetidos(bd)
    lista = guion.corregir(bd)
    assert {(x["liga"], x["queda"], x["se_va"]) for x in lista.cambios} == set(ids) and lista.sin_tocar == []
    assert all((x["partidos"], x["cuotas"]) == (1, 1) for x in lista.cambios)
    for (_, _, se_va), (queda_id, va_id) in ids.items():
        assert bd.execute("SELECT count(*) AS n FROM equipos WHERE id = %s", (va_id,)).fetchone()["n"] == 0
        assert bd.execute("SELECT equipo_id FROM equipo_alias WHERE nombre_externo = %s", (se_va,)).fetchone()["equipo_id"] == queda_id


def test_leuven_deja_a_su_femenil_antes_de_unirse(bd):  # noqa: F811
    ohl = _equipo_liga(bd, "BEL", "Oud-Heverlee Leuven", "Bélgica")
    leuven, rival = _duplicado_mercado(bd, "Leuven"), _equipo_liga(bd, "BEL", "Anderlecht", "Bélgica")
    femenil = _partido(bd, CHAMPIONS_FEMENIL, leuven, _duplicado_mercado(bd, "HB Køge"), _hora(9))
    liga = _partido(bd, "BEL", rival, leuven, _hora(10))
    guion.corregir(bd)
    assert _clubes(bd, femenil) == ("Leuven Femenil", "HB Køge Femenil") and _clubes(bd, liga) == ("Anderlecht", "Oud-Heverlee Leuven")
    assert bd.execute("SELECT count(*) AS n FROM equipos WHERE id = %s", (leuven,)).fetchone()["n"] == 0
    assert repo.equipo_mercado(bd, repo.asegurar_liga_mercado(bd, CHAMPIONS, "x")["id"], "Leuven", {}) == ohl


def test_america_mineiro_es_america_mg_y_no_atletico_mg(bd):  # noqa: F811
    america, atletico = (_equipo_liga(bd, "BR1", n, "Brasil") for n in ("America MG", "Atletico-MG"))
    dup, rival = _duplicado_mercado(bd, "América Mineiro"), _duplicado_mercado(bd, "Vila Nova")
    p, otro = _partido(bd, "soccer_brazil_serie_b", rival, dup, _hora(5)), _partido(bd, "BR1", atletico, _equipo_liga(bd, "BR1", "Bahia", "Brasil"), _hora(5))
    lista = guion.corregir(bd)
    assert _clubes(bd, p) == ("Vila Nova", "America MG") and _clubes(bd, otro) == ("Atletico-MG", "Bahia") and lista.sin_tocar == []
    assert repo.equipo_mercado(bd, repo.asegurar_liga_mercado(bd, "soccer_brazil_serie_b", "x")["id"], "América Mineiro", {}) == america


def test_la_tabla_trae_todos_los_clubes_repetidos_que_se_conocen():
    """Los de la Liga MX Femenil, los que juegan una copa con otro nombre y los que bajaron de división."""
    assert {se_va: queda for liga, queda, se_va in guion.MISMO_CLUB if liga == "MXF"} == FANTASMAS
    assert {(liga, se_va): queda for liga, queda, se_va in guion.MISMO_CLUB if liga != "MXF"} == {
        ("BR1", "Palmeiras-SP"): "Palmeiras", ("BR1", "América Mineiro"): "America MG", ("BR1", "Atletico Goianiense"): "Atletico GO",
        ("BEL", "Leuven"): "Oud-Heverlee Leuven", ("LL", "Real Valladolid CF"): "Valladolid", ("SA", "Hellas Verona"): "Verona",
        ("EPL", "Norwich City"): "Norwich", ("EPL", "West Ham United"): "West Ham", ("EPL", "Wolverhampton Wanderers"): "Wolves",
        ("BUN", "Arminia Bielefeld"): "Bielefeld", ("BUN", "VfL Bochum"): "Bochum", ("BUN", "SV Darmstadt 98"): "Darmstadt",
        ("BUN", "1. FC Heidenheim"): "Heidenheim", ("BUN", "Hertha Berlin"): "Hertha", ("BUN", "VfL Wolfsburg"): "Wolfsburg",
        ("L1", "Stade de Reims"): "Reims", ("L1", "Saint Etienne"): "St Etienne"}


SEPARADOS = [("LL", "Ath Bilbao", "Athletic Club (MG)", "soccer_brazil_serie_b"), ("BR1", "Botafogo RJ", "Botafogo-SP", "soccer_brazil_serie_b"),
             ("BR1", "Gremio", "Grêmio Novorizontino", "soccer_brazil_serie_b"),
             ("LL", "Celta", "Celta Fortuna", "soccer_spain_segunda_division"), ("LL", "Sociedad", "Real Sociedad B", "soccer_spain_segunda_division"),
             ("LL", "Villarreal", "Villanueva Atletico", "soccer_spain_copa_del_rey"), ("BR1", "Athletico-PR", "Athletic Club", "soccer_brazil_serie_b")]


def test_los_clubes_distintos_siguen_separados(bd):  # noqa: F811
    for liga, club, otro, competicion in SEPARADOS:
        pais = bd.execute("SELECT pais FROM ligas WHERE codigo = %s", (liga,)).fetchone()["pais"]
        if not bd.execute("SELECT 1 FROM equipos WHERE nombre = %s", (club,)).fetchone():
            _equipo_liga(bd, liga, club, pais)
        _partido(bd, competicion, _duplicado_mercado(bd, otro), _duplicado_mercado(bd, f"Rival de {otro}"), _hora(5))
    antes = _filas(bd)
    lista = guion.corregir(bd)
    assert (lista.cambios, lista.sin_tocar, lista.dudas, lista.repetidos, lista.contestadas) == ([], [], [], [], []) and _filas(bd) == antes
    assert not {clave(otro) for _, _, otro, _ in SEPARADOS} & {clave(n) for _, *par in guion.MISMO_CLUB for n in par}


@pytest.mark.parametrize("caso", ["otro partido a la misma hora", "se enfrentan", "jugó en otro país"])
def test_lo_que_no_cuadra_no_se_une(bd, caso):  # noqa: F811
    norwich, dup, rival = _equipo_liga(bd, "EPL", "Norwich", "Inglaterra"), _duplicado_mercado(bd, "Norwich City"), _duplicado_mercado(bd, "Rival")
    if caso == "otro partido a la misma hora":
        _partido(bd, "EPL", norwich, _equipo_liga(bd, "EPL", "Fulham", "Inglaterra"), _hora(5, 15))
        _partido(bd, "soccer_efl_champ", dup, rival, _hora(5))
    elif caso == "se enfrentan":
        _partido(bd, "soccer_fa_cup", norwich, dup, _hora(5))
    else:
        _partido(bd, "soccer_usa_open", dup, rival, _hora(5))
    p = bd.execute("SELECT max(id) AS id FROM partidos").fetchone()["id"]
    _boleto(bd, p)
    antes = _filas(bd)
    lista = guion.corregir(bd)
    assert lista.cambios == [] and len(lista.sin_tocar) == 1 and "Norwich City" in lista.sin_tocar[0] and _filas(bd) == antes
    assert (f"El #{p} está en 1 boleto y puede quedarse sin marcador." in lista.sin_tocar[0]) == (caso != "jugó en otro país")


# ------------------------------------------------------------------ todo junto
def _todo(c):
    return _mxf(c), _femenil(c), _repetidos(c)


def _semilla_de_ids(c, desde):
    for s in ("equipos", "partidos"):
        c.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), %s)", (f"golmodel.{s}", desde))


def test_script_es_idempotente_y_por_llave_natural(bd):  # noqa: F811
    """La lista es la misma con otros ids en la base, y repetirlo no deja nada por hacer."""
    listas = []
    for desde in (1000, 700_000):
        with bd.transaction(force_rollback=True):
            _semilla_de_ids(bd, desde)
            _todo(bd)
            listas.append(guion.corregir(bd))
            foto = _filas(bd)
            otra = guion.corregir(bd)
            assert (otra.cambios, otra.sin_tocar, otra.repetidos) == ([], [], []) and _filas(bd) == foto
    assert _que(listas[0]) == _que(listas[1]) and len(listas[0].cambios) == len(FANTASMAS) + 5 + len(_repetidos_de_la_tabla())


def test_reparar_duplicados_no_deshace_la_correccion(bd):  # noqa: F811
    """Lo que hace la app al arrancar, y la corrida siguiente, sobre lo ya corregido."""
    _todo(bd)
    guion.corregir(bd)
    foto = _filas(bd)
    repo.sincronizar_ligas(bd, cargar())
    assert repo.reparar_duplicados_mercado(bd) == []
    ResolverEquipos(bd)
    assert {t for t, f in _filas(bd).items() if f != foto[t]} <= {"ligas"}


def test_cada_nombre_lleva_a_un_equipo_que_juega_algo(bd):  # noqa: F811
    """Todo alias es de un equipo dado de alta en alguna competición, y ninguno cruza de rama."""
    _todo(bd)
    huerfanos = """SELECT a.nombre_externo, e.nombre FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id
                   WHERE NOT EXISTS (SELECT 1 FROM equipo_temporada t WHERE t.equipo_id = e.id)"""
    assert bd.execute(huerfanos).fetchall() == []
    guion.corregir(bd)
    alias = bd.execute("SELECT a.nombre_externo AS alias, e.nombre AS equipo FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id").fetchall()
    assert [a for a in alias if es_nombre_femenil(a["alias"]) != es_nombre_femenil(a["equipo"])] == []
    solo_de_paso = {r["nombre"] for r in bd.execute(huerfanos)}
    assert solo_de_paso <= {"Austria Wien"}                                                 # solo jugaba la femenil: su nombre espera al varonil


def test_las_filas_del_equipo_en_un_partido_van_con_el(bd):  # noqa: F811
    """`DEL_PARTIDO` son las tablas de `TABLAS_EQUIPO` que además dicen de qué partido hablan."""
    con_partido = {r["table_name"] for r in bd.execute("SELECT table_name FROM information_schema.columns WHERE table_schema = 'golmodel' "
                                                       "AND column_name = 'partido_id'")}
    assert {t for t, _ in (*TABLAS_EQUIPO, *NO_SE_MUEVEN)} & con_partido == set(guion.DEL_PARTIDO)
    eq = _femenil(bd)
    for pid in (eq["p1"], eq["varonil"]):
        bd.execute("""INSERT INTO alineaciones (partido_id, equipo_id, jugador_nombre, titular, confirmada, fuente) VALUES (%s, %s, 'x', true, true, 'espn')""",
                   (pid, eq["Barcelona"]))
    guion.corregir(bd)
    de = {r["partido_id"]: r["equipo_id"] for r in bd.execute("SELECT partido_id, equipo_id FROM alineaciones")}
    assert de == {eq["p1"]: _id(bd, "Barcelona Femenil"), eq["varonil"]: eq["Barcelona"]}


# ------------------------------------------------------------------ la orden
@pytest.fixture()
def orden_vacia(bd, monkeypatch, capsys):  # noqa: F811
    """La orden de verdad, sobre lo que esté confirmado en la base. Devuelve sus renglones; si se niega, el motivo."""
    monkeypatch.setenv("DATABASE_URL", make_conninfo(bd.info.dsn, password=bd.info.password))

    def correr(*args):
        try:
            guion.main(list(args))
            motivo = None
        except SystemExit as e:
            motivo = str(e.code)
        bd.rollback()
        return capsys.readouterr().out.splitlines(), motivo
    return correr


@pytest.fixture()
def orden(bd, orden_vacia):  # noqa: F811
    """Sobre una base sembrada y confirmada."""
    _todo(bd)
    bd.commit()
    return orden_vacia


def _huella(renglones):
    return next(r.split()[-1] for r in renglones if r.startswith("Huella de esta lista"))


def test_simular_es_lo_normal_y_no_guarda_nada(bd, orden):  # noqa: F811
    foto = _filas(bd)
    sola, motivo = orden()
    assert motivo is None and orden("--simular") == (sola, None) and _filas(bd) == foto
    assert sola[0] == f"Base: {bd.info.dbname} en {bd.info.host}"
    texto = "\n".join(sola)
    assert "no se guardó nada" in texto and "«Monterrey Femenil» ← «C.F. Monterrey Femenil»" in texto and "1 partido · 0 cuotas · 0 picks" in texto
    n = len(_repetidos_de_la_tabla()) + len(FANTASMAS) + 3                                  # los de `_femenil` son tres, aunque cambien los dos clubes
    assert f"En total: {n} partidos · {len(_repetidos_de_la_tabla()) + 5} cuotas · 0 picks · 2 boletos." in texto


def test_aplicar_pide_la_huella_de_la_lista(bd, orden):  # noqa: F811
    foto = _filas(bd)
    for args in (("--aplicar",), ("--aplicar", "otra"), ("--simular", "--aplicar", "otra")):
        assert orden(*args)[1] and _filas(bd) == foto
    huella = _huella(orden()[0])
    fila = bd.execute("SELECT partido_id, casa_id, tipo, fuente FROM cuotas LIMIT 1").fetchone()
    bd.execute("INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote) VALUES (%s, %s, '1X2:X', 3, %s, %s, now(), "
               "gen_random_uuid())", tuple(fila.values()))
    bd.commit()                                                                             # algo cambió desde que se miró la lista
    foto = _filas(bd)
    _, motivo = orden("--aplicar", huella)
    assert huella in motivo and _filas(bd) == foto


def test_aplicar_guarda_lo_que_mostro_y_lo_anota_una_vez(bd, orden):  # noqa: F811
    foto = _filas(bd)
    simulado, _ = orden()
    aplicado, motivo = orden("--aplicar", _huella(simulado))
    assert motivo is None and [r for r in simulado if r.startswith(("  ", "1", "2"))] == [r for r in aplicado if r.startswith(("  ", "1", "2"))]
    despues = _filas(bd)
    assert {t for t in foto if foto[t] != despues[t]} == {"partidos", "equipos", "equipo_alias", "equipo_temporada", "acciones_admin"}
    a = bd.execute("SELECT * FROM acciones_admin").fetchall()
    assert len(a) == 1 and (a[0]["accion"], a[0]["actor"], a[0]["despues"]["huella"]) == ("corregir_catalogo", "corregir_catalogo.py", _huella(simulado))
    p1 = bd.execute("SELECT id, local_id, visitante_id FROM partidos WHERE odds_api_id = 'wcl1'").fetchone()
    assert a[0]["despues"]["partidos"][str(p1["id"])] == [p1["local_id"], p1["visitante_id"]] != a[0]["antes"]["partidos"][str(p1["id"])]
    assert len(a[0]["despues"]["cambios"]) == len(a[0]["antes"]["equipos"]) > 0
    for args in ((), ("--aplicar", _huella(simulado))):                                     # repetirlo
        renglones, motivo = orden(*args)
        assert motivo is None and "No hay nada que corregir." in renglones and _filas(bd) == despues


def _lineas_es_de(renglones):
    """Las líneas --es-de que da la salida, listas para volver a dárselas."""
    return [parte for r in renglones if r.strip().startswith("--es-de ") for parte in shlex.split(r.strip().removesuffix("\\"))]


def test_una_pregunta_contestada_se_puede_volver_a_ver_y_cambiar(bd, orden_vacia):  # noqa: F811
    """Al simular la respuesta, y cada vez que se corre después de guardarla: con los dos partidos y las líneas que los intercambian."""
    orden, (a, b, _) = orden_vacia, _dos_de_paris(bd)
    bd.commit()
    pregunta = _lineas_es_de(orden()[0])
    assert len(pregunta) == 4 and all(x == "--es-de" or x.endswith("|CLUB CORRECTO") for x in pregunta)
    primera = ("--es-de", pregunta[1].replace("CLUB CORRECTO", PSG))
    simulada, _ = orden(*primera)
    assert orden("--aplicar", _huella(simulada), *primera)[1] is None
    for esperado in (UNO, OTRO, UNO):                                                       # se cambia de opinión dos veces
        assert [_clubes(bd, p) for p in (a, b)] == esperado
        renglones, motivo = orden()
        assert motivo is None and "No hay nada que corregir." in renglones and all(any(f"#{p} " in r for r in renglones) for p in (a, b))
        al_reves = _lineas_es_de(renglones)
        assert len(al_reves) == 4 and "CLUB CORRECTO" not in "".join(al_reves)
        assert esperado is not UNO or sorted(al_reves[1::2]) == sorted(AL_REVES)
        assert orden("--aplicar", _huella(orden(*al_reves)[0]), *al_reves)[1] is None
    assert sorted(_lineas_es_de(simulada)[1::2]) == sorted(AL_REVES)                         # también antes de guardar, y sirven igual


def test_una_correccion_a_mano_sin_pareja_tambien_se_vuelve_a_ver(bd):  # noqa: F811
    a, b, c = _dos_de_paris(bd, dia_b=26)
    lista = guion.corregir(bd, [_es_de(PARIS, "Real Madrid Femenil", PSG)])
    assert _clubes(bd, a) == UNO[0] and lista.dudas == [] and len(lista.contestadas) == 1
    assert f"--es-de '{_es_de(PSG, 'Real Madrid Femenil', 'CLUB CORRECTO')}'" in lista.contestadas[0] and f"#{b} " not in lista.contestadas[0]


@pytest.mark.parametrize("hasta", ["027", "000"])
def test_en_una_base_sin_migrar_lo_dice_y_no_hace_nada(bd, orden_vacia, tmp_path, hasta):  # noqa: F811
    bd.execute("DROP SCHEMA golmodel CASCADE")
    bd.execute("DROP SCHEMA public CASCADE")
    bd.execute("CREATE SCHEMA public")
    bd.commit()
    if hasta != "000":
        for f in ("schema.sql", "seed.sql"):
            bd.execute((RAIZ / "db" / f).read_text(encoding="utf-8"))
        for f in migraciones.DIRECTORIO.glob("*.sql"):
            if f.name[:3] <= hasta:
                (tmp_path / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        migraciones.aplicar(bd, tmp_path)
        bd.commit()
    for args in ((), ("--aplicar", "x")):
        renglones, motivo = orden_vacia(*args)
        assert len(renglones) == 1 and renglones[0].startswith("Base: ") and "migraci" in motivo and ("028_alias_por_liga.sql" in motivo) == (hasta == "027")


def test_con_una_actualizacion_en_curso_no_hace_nada(bd, orden):  # noqa: F811
    huella, foto = _huella(orden()[0]), _filas(bd)
    with db.bloqueo():
        for args in ((), ("--aplicar", huella)):
            renglones, motivo = orden(*args)
            assert "en curso" in motivo and renglones[0].startswith("Base: ") and _filas(bd) == foto


def test_un_error_a_medias_no_deja_nada(bd, orden, monkeypatch):  # noqa: F811
    huella, foto = _huella(orden()[0]), _filas(bd)
    monkeypatch.setattr(guion.usuarios, "anotar_accion", lambda *a, **k: (_ for _ in ()).throw(psycopg.OperationalError("se cayó")))
    with pytest.raises(psycopg.OperationalError):
        orden("--aplicar", huella)
    bd.rollback()
    assert _filas(bd) == foto


def test_dice_la_base_sin_credenciales():
    assert guion.destino is cerrar_pendientes_solo_mercado.destino
