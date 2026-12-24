"""Jugadores que entran a las props de un equipo (con PostgreSQL)."""
from __future__ import annotations

import contextlib
import itertools
import uuid
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.proveedores.base import ErrorTransitorio
from golmodel.ingesta.tipos import Capacidad, XgJugador
from golmodel.integracion import mercados_extendidos as mx
from golmodel.servicios import prediccion
from tests.test_ingesta_parcial import AHORA, Fuente, _af, _cadena, _correr, base, cfg, con_id, otra  # noqa: F401 — son fixtures


@pytest.fixture()
def bd(admin_dsn):
    import psycopg
    from psycopg.rows import dict_row
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_props_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    raiz = Path(__file__).resolve().parents[1]
    c = psycopg.connect(admin_dsn.replace("/postgres?", f"/{nombre}?"), row_factory=dict_row)
    c.execute((raiz / "db/schema.sql").read_text())
    c.execute("SET search_path TO golmodel, public")
    c.execute((raiz / "db/seed.sql").read_text())
    from golmodel import migraciones
    migraciones.aplicar(c)
    yield c
    c.close()
    admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
    admin.close()


def test_jugador_que_se_fue_no_aparece(bd):
    """Lo que produjo con su equipo anterior se queda guardado, pero ya no juega ahí."""
    viejo, nuevo = (bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id", (n,)).fetchone()["id"] for n in ("Viejo", "Nuevo"))
    for nombre, actual in (("Se queda", viejo), ("Se fue", nuevo)):
        j = bd.execute("INSERT INTO jugadores (nombre, equipo_id) VALUES (%s, %s) RETURNING id", (nombre, actual)).fetchone()["id"]
        bd.execute("INSERT INTO jugador_produccion (jugador_id, equipo_id, temporada, fuente, minutos, partidos, xg, tiros) "
                   "VALUES (%s, %s, '2026-27', 'understat', 1500, 18, 6.0, 40)", (j, viejo))
    assert [x.nombre for x in mx._jugadores(bd, viejo, cargar())] == ["Se queda"]


# ------------------------------------------------------------------ club actual, con la ingesta de verdad
CLUBES = ["EPL Uno", "EPL Dos", "SA Uno", "SA Dos"]
RECHAZADO = 1e9                                   # un xG que la base no acepta: la liga entera se deshace


def _jugador(s, equipo, minutos, xg=5.0, idj="77", nombre="Juan"):
    return XgJugador("understat", "understat", s.liga, s.temporada, nombre, equipo, minutos, xg, 1.0, idj, 12, 30)


def _ingerir(base, cfg, listas, caidas=(), rechazadas=(), vacias=()):  # noqa: F811
    """`listas`: {liga: [(equipo, minutos), ...]}, como las publica Understat ese día: el total de la temporada en cada liga. En la que no viene, él
    no está. Siempre hay otro jugador, con tan pocos minutos que no sale, salvo en las `vacias`, que contestan sin ninguno."""
    cfg["contexto"]["ligas_con_ajuste"] = cargar()["contexto"]["ligas_con_ajuste"]

    def responder(s):
        if s.liga in caidas:
            raise ErrorTransitorio("understat", "timeout")
        if s.liga in vacias:
            return []
        otro = _jugador(s, f"{s.liga} Uno", 10, RECHAZADO if s.liga in rechazadas else 0.1, s.liga, "Otro")
        return [_jugador(s, *fila) for fila in listas.get(s.liga, [])] + [otro]
    cadenas = {Capacidad.LESIONES: _cadena(Capacidad.LESIONES, _af()),
               Capacidad.XG_JUGADORES: _cadena(Capacidad.XG_JUGADORES, Fuente(responder, "understat", "understat"))}
    et = _correr(base, cfg, cadenas, ["lesiones"])["lesiones"]
    assert et["estado"] == "ok", et
    return et["resumen"]


def _donde(base):  # noqa: F811
    with contextlib.closing(db.conectar(base)) as c:
        ids = {n: c.execute("SELECT id FROM equipos WHERE nombre = %s", (n,)).fetchone()["id"] for n in CLUBES}
        return [n for n in CLUBES if mx._jugadores(c, ids[n], cargar())]


SIN_EL = {"SA": []}                                # la Serie A contesta y él no está


def _epl(minutos, equipo="EPL Uno"):
    return {"EPL": [(equipo, minutos)]}


def _sa(minutos, equipo="SA Uno"):
    return {"SA": [(equipo, minutos)]}


@pytest.mark.parametrize("dias, club", [
    ([_epl(900)], ["EPL Uno"]),
    ([_epl(900), _epl(1000, "EPL Uno,EPL Dos")], ["EPL Dos"]),
    ([_epl(900), _epl(1000, "EPL Uno,EPL Dos"), _epl(1100, "EPL Dos,EPL Uno")], ["EPL Uno"]),
    ([_epl(900), _epl(900) | _sa(500)], ["SA Uno"]),
    ([_sa(900), _sa(900) | _epl(500)], ["EPL Uno"]),
    ([_epl(600), _epl(600) | _sa(500), _epl(1200) | _sa(500)], ["EPL Uno"]),
    ([_sa(600), _sa(600) | _epl(500), _sa(1200) | _epl(500)], ["SA Uno"]),
    ([_sa(900), _sa(900) | _epl(500), _sa(900) | _epl(590)], ["EPL Uno"]),
    ([_epl(900), _epl(900) | _sa(500), _epl(990, "EPL Uno,EPL Dos") | _sa(500)], ["EPL Dos"]),
    ([_epl(900), _epl(900) | _sa(90)], []),
    ([_epl(900), _epl(900) | _sa(500), {"EPL": []} | _sa(500), _epl(900) | _sa(500)], ["SA Uno"]),
], ids=["un_club", "misma_liga", "misma_liga_y_vuelve", "a_italia", "a_inglaterra", "a_italia_y_vuelve", "a_inglaterra_y_vuelve",
        "sigue_en_el_nuevo", "vuelve_a_otro_club", "pocos_minutos_en_el_nuevo", "un_dia_no_viene_en_la_que_dejo"])
def test_el_club_actual_es_donde_suma_minutos(base, cfg, con_id, dias, club):  # noqa: F811
    for dia in dias:
        _ingerir(base, cfg, dia)
    assert _donde(base) == club
    _ingerir(base, cfg, dias[-1])                                 # la misma lectura otra vez no cambia nada
    assert _donde(base) == club


@pytest.mark.parametrize("dias, luego, club", [
    ([_epl(900) | _sa(500)], _epl(900) | _sa(590), ["SA Uno"]),
    ([_epl(900) | _sa(500)], _epl(990) | _sa(500), ["EPL Uno"]),
    ([_epl(900), _epl(900) | _sa(500), _epl(990) | _sa(590)], _epl(990) | _sa(680), ["SA Uno"]),
], ids=["primera_carga_y_sigue_en_italia", "primera_carga_y_sigue_en_inglaterra", "crecen_los_dos"])
def test_sin_saber_su_club_no_sale_en_ninguno(base, cfg, con_id, dias, luego, club):  # noqa: F811
    for dia in [*dias, dias[-1]]:
        _ingerir(base, cfg, dia)
    assert _donde(base) == []
    _ingerir(base, cfg, luego)
    assert _donde(base) == club


@pytest.mark.parametrize("como", ["caidas", "rechazadas", "vacias"])
@pytest.mark.parametrize("dias, malo, ese_dia, luego, club", [
    ([_epl(900), _epl(900) | _sa(500)], (_epl(900), "SA"), ["SA Uno"], _epl(900) | _sa(500), ["SA Uno"]),
    ([_sa(900), _sa(900) | _epl(500)], (_sa(900), "EPL"), ["EPL Uno"], _sa(900) | _epl(500), ["EPL Uno"]),
    ([_sa(900)], (_epl(500), "SA"), ["SA Uno"], _sa(900) | _epl(500), ["EPL Uno"]),
    ([_epl(900)], (_sa(500), "EPL"), ["EPL Uno"], _epl(900) | _sa(500), ["SA Uno"]),
    ([_epl(900)], (_epl(990), "SA"), ["EPL Uno"], _epl(990) | _sa(500), ["SA Uno"]),
    ([_sa(900)], (_epl(500), "SA"), ["SA Uno"], _sa(990) | _epl(500), []),
    ([_epl(900) | SIN_EL], (_epl(990), "SA"), ["EPL Uno"], _epl(990) | _sa(500), ["SA Uno"]),
    ([_epl(900)], (_epl(990, "EPL Uno,EPL Dos"), "SA"), ["EPL Dos"], _epl(990, "EPL Uno,EPL Dos"), ["EPL Dos"]),
    ([], (_epl(500), "SA"), ["EPL Uno"], _epl(500) | _sa(900), []),
], ids=["falla_la_actual", "falla_la_actual_al_reves", "aparece_en_la_otra", "aparece_en_la_otra_al_reves", "crecieron_los_dos_en_el_hueco",
        "aparece_y_al_volver_crecio_la_que_dejo", "aparece_al_volver", "cambio_dentro_de_la_que_si_se_leyo", "nunca_se_habia_leido"])
def test_una_liga_que_falla_no_cambia_el_club(base, cfg, con_id, como, dias, malo, ese_dia, luego, club):  # noqa: F811
    """Ni ese día ni al volver: lo que creció se mide desde la última vez que se leyeron las dos."""
    for dia in dias:
        _ingerir(base, cfg, dia)
    lista, liga = malo
    avisos = _ingerir(base, cfg, lista, **{como: [liga]})["avisos"]
    assert [a for a in avisos if liga in a] and _donde(base) == ese_dia
    _ingerir(base, cfg, luego)
    assert _donde(base) == club


SIN_REGISTRAR = "Nombre Sin Registrar"


@pytest.mark.parametrize("como", ["caidas", "vacias"])
@pytest.mark.parametrize("dias, luego, club", [
    ([(_epl(500), "SA"), _epl(500) | _sa(900)], _epl(590) | _sa(900), ["EPL Uno"]),
    ([(_sa(500), "EPL"), _epl(900) | _sa(500)], _epl(900) | _sa(590), ["SA Uno"]),
    ([(_epl(500), "SA"), (_sa(900), "EPL"), _epl(500) | _sa(900)], _epl(590) | _sa(900), ["EPL Uno"]),
    ([(_sa(500), "EPL"), (_epl(900), "SA"), _epl(900) | _sa(500)], _epl(900) | _sa(590), ["SA Uno"]),
    ([(_sa(500), "EPL"), (_sa(590), "EPL"), (_epl(900), "SA"), _epl(900) | _sa(590)], _epl(900) | _sa(680), ["SA Uno"]),
    ([_epl(500) | _sa(900, SIN_REGISTRAR), _epl(500) | _sa(900)], _epl(590) | _sa(900), ["EPL Uno"]),
    ([_epl(900, SIN_REGISTRAR) | _sa(500), _epl(900) | _sa(500)], _epl(900) | _sa(590), ["SA Uno"]),
    ([_epl(900) | SIN_EL, (_epl(900), "SA"), (_epl(990), "SA"), _epl(990) | _sa(500)], _epl(1080) | _sa(500), ["EPL Uno"]),
], ids=["falla_la_primera", "falla_la_primera_al_reves", "fallan_alternadas", "fallan_alternadas_al_reves", "la_primera_falla_dura", "se_corrige_el_nombre", "se_corrige_el_nombre_al_reves",
        "no_se_sabe_que_fue_primero"])
def test_ver_algo_por_primera_vez_no_es_un_traspaso(base, cfg, con_id, como, dias, luego, club):  # noqa: F811
    """Con minutos en las dos ligas y nada que diga cuáles son los nuevos, no sale en ninguna hasta que juegue. Una lista vacía no es una lectura."""
    for dia in dias:
        lista, *malas = dia if isinstance(dia, tuple) else (dia,)
        _ingerir(base, cfg, lista, **{como: malas})
    assert _donde(base) == []
    _ingerir(base, cfg, luego)
    assert _donde(base) == club


def test_se_fue_a_un_club_que_no_se_reconoce(base, cfg, con_id):  # noqa: F811
    """No sale en el que dejó, y aparece en el nuevo en cuanto se corrige el nombre, aunque no haya vuelto a jugar."""
    for equipo, club in (("SA Uno", ["EPL Uno"]), (SIN_REGISTRAR, []), ("SA Uno", ["SA Uno"])):
        _ingerir(base, cfg, _epl(900) if club == ["EPL Uno"] else _epl(900) | _sa(500, equipo))
        assert _donde(base) == club


@pytest.mark.parametrize("dejo, nuevo, sigue, caida", [(_sa(900), _epl(500), _epl(590), "EPL"), (_epl(900), _sa(500), _sa(590), "SA")],
                         ids=["a_inglaterra", "a_italia"])
def test_sin_memoria_es_como_la_primera_carga(base, cfg, con_id, dejo, nuevo, sigue, caida):  # noqa: F811
    """Si se pierde lo recordado, o lo que hay lo escribió una versión que no recordaba, el club guardado no cuenta: ni el día que falla una liga."""
    _ingerir(base, cfg, dejo | nuevo)
    (((viejo, _),),), (((actual, _),),) = dejo.values(), nuevo.values()
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        c.execute("DELETE FROM ejecuciones")
        c.execute("UPDATE jugadores SET equipo_id = (SELECT id FROM equipos WHERE nombre = %s)", (viejo,))
    assert _donde(base) == [viejo]
    _ingerir(base, cfg, dejo, caidas=[caida])
    assert _donde(base) == []
    _ingerir(base, cfg, dejo | nuevo)
    assert _donde(base) == []
    _ingerir(base, cfg, dejo | sigue)
    assert _donde(base) == [actual]


def test_una_corrida_que_se_cayo_tambien_cuenta(base, cfg, con_id):  # noqa: F811
    """No guardó lo que leyó, y en ese hueco pudo cambiar de liga y volver: no se sabe cuál fue la última."""
    _ingerir(base, cfg, _epl(900) | SIN_EL)
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        repo.marcar_error(c, repo.nueva_ejecucion(c, "actualizar_todo", ["lesiones"], {}))
    _ingerir(base, cfg, _epl(990), caidas=["SA"])
    _ingerir(base, cfg, _epl(990) | _sa(500))
    assert _donde(base) == []


def test_su_produccion_se_guarda_el_dia_que_se_lee(base, cfg, con_id):  # noqa: F811
    """También la del club nuevo cuando la liga que dejó no se pudo leer: el ajuste por bajas de ese club la usa."""
    _ingerir(base, cfg, _epl(900))
    _ingerir(base, cfg, _sa(500), caidas=["EPL"])
    with contextlib.closing(db.conectar(base)) as c:
        assert {f["nombre"]: f["minutos"] for f in c.execute("""
            SELECT e.nombre, p.minutos FROM jugador_produccion p JOIN jugadores j ON j.id = p.jugador_id JOIN equipos e ON e.id = p.equipo_id
            WHERE j.nombre = 'Juan'""")} == {"EPL Uno": 900, "SA Uno": 500}


@pytest.mark.parametrize("dias, malas, comprobaciones", [(4, ["falla"], 108 * 64), (3, ["falla", "vacia"], 36 * 51)], ids=["fallas", "fallas_y_vacias"])
def test_ningun_orden_de_lecturas_lo_deja_en_el_club_que_dejo(base, cfg, dias, malas, comprobaciones):  # noqa: F811
    """Todos los caminos (cada día no juega, juega o cambia de liga) con todos los órdenes de ligas que fallan o vienen vacías. El día que se leen las
    dos sale en su club o en ninguno, y en el suyo si nunca faltó nada y empezó en una sola."""
    cfg["contexto"]["ligas_con_ajuste"] = ["EPL", "SA"]
    caminos = []
    for inicio, *hechos in itertools.product(({"EPL": 500}, {"SA": 500}, {"SA": 90, "EPL": 500}, {"EPL": 90, "SA": 500}), *[("nada", "juega", "cambia")] * (dias - 1)):
        minutos, liga = dict(inicio), list(inicio)[-1]
        fotos = [(dict(minutos), liga)]
        for hecho in hechos:
            if hecho == "cambia":
                liga = {"EPL": "SA", "SA": "EPL"}[liga]
            if hecho != "nada":
                minutos[liga] = minutos.get(liga, 0) + 90
            fotos.append((dict(minutos), liga))
        caminos.append((len(inicio) == 1, fotos))
    mal, revisados = [], 0

    def leer(c, dia, como):
        def responder(s):
            if como[s.liga] == "falla":
                raise ErrorTransitorio("understat", "timeout")
            return [] if como[s.liga] == "vacia" else [_jugador(s, f"{s.liga} Uno", fotos[dia][0][s.liga], idj=str(k)) for k, (_, fotos) in enumerate(caminos) if s.liga in fotos[dia][0]]
        eid = repo.nueva_ejecucion(c, "actualizar_todo", ["lesiones"], {})
        cadenas = {Capacidad.XG_JUGADORES: _cadena(Capacidad.XG_JUGADORES, Fuente(responder, "understat", "understat"))}
        res = Pipeline(cfg, cadenas, dsn=base, reloj=lambda: AHORA)._etapa_lesiones(Estado(c, cfg, AHORA, ResolverEquipos(c), repo.ligas(c)))
        repo.etapa(c, eid, "lesiones", "ok", resumen=res)
        repo.cerrar_ejecucion(c, eid)
        return {int(f["understat_id"]): f["nombre"] for f in c.execute("SELECT j.understat_id, e.nombre FROM jugadores j LEFT JOIN equipos e ON e.id = j.equipo_id")}

    def seguir(c, antes):
        nonlocal revisados
        dia = len(antes)
        for como in itertools.product(["bien", *malas], repeat=2):
            bien = como.count("bien")
            if bien < 2 and dia == dias - 1 or bien == 0 and dia == 0:
                continue                                          # el último día se leen las dos, que es cuando se comprueba
            with c.transaction():
                clubes = leer(c, dia, dict(zip(("EPL", "SA"), como)))
                for k, (en_una, fotos) in enumerate(caminos if bien == 2 else ()):
                    revisados += 1
                    if clubes[k] != f"{fotos[dia][1]} Uno" and (clubes[k] is not None or en_una and set(antes) <= {("bien", "bien")}):
                        mal.append((antes, fotos[:dia + 1], clubes[k]))
                if dia < dias - 1:
                    seguir(c, (*antes, como))
                raise psycopg.Rollback
    with contextlib.closing(db.conectar(base)) as c:
        seguir(c, ())
    assert revisados == comprobaciones and mal == []


def test_sin_equipo_no_sale_y_lo_de_otra_fuente_no_cuenta(base, cfg, con_id):  # noqa: F811
    _ingerir(base, cfg, _epl(900))
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        c.execute("INSERT INTO jugador_produccion (jugador_id, equipo_id, temporada, fuente, minutos, partidos, xg, tiros) "
                  "SELECT id, (SELECT id FROM equipos WHERE nombre = 'EPL Dos'), '2026-2027', 'api_football', 2000, 25, 9, 50 FROM jugadores")
        assert _donde(base) == ["EPL Uno"]
        c.execute("UPDATE jugadores SET equipo_id = NULL")
    assert _donde(base) == []


def _ajustes(base):  # noqa: F811
    """Lo que las bajas de cada partido restan a su equipo, y el peso de cada baja."""
    with contextlib.closing(db.conectar(base)) as c:
        partidos = c.execute("SELECT p.*, l.codigo AS liga FROM partidos p JOIN ligas l ON l.id = p.liga_id ORDER BY l.codigo").fetchall()
        pesos = c.execute("SELECT equipo_id, jugador_nombre, participacion FROM contexto_lesiones WHERE vigente ORDER BY 1, 2").fetchall()
        return [prediccion._ajuste_bajas(c, p, p["local_id"], cargar()) for p in partidos], pesos


def test_las_bajas_de_quien_no_cambio_de_club_siguen_igual(base, cfg, con_id):  # noqa: F811
    """Otro jugador que se va a la otra liga no mueve ni el peso de una baja ni lo que resta."""
    cfg["contexto"]["ligas_con_ajuste"] = ["EPL", "SA"]

    def lee(minuto, *mas):
        def responder(s):
            fijos = [_jugador(s, f"{s.liga} Uno", 900, 3.0, f"{s.liga}-1", f"Jugador {s.liga}"), _jugador(s, f"{s.liga} Uno", 800, 1.0, f"{s.liga}-2", "Otro")]
            return fijos + [_jugador(s, equipo, minutos) for liga, equipo, minutos in mas if liga == s.liga]
        cadenas = {Capacidad.LESIONES: _cadena(Capacidad.LESIONES, _af()),
                   Capacidad.XG_JUGADORES: _cadena(Capacidad.XG_JUGADORES, Fuente(responder, "understat", "understat"))}
        assert _correr(base, cfg, cadenas, ["lesiones"], reloj=lambda: AHORA + timedelta(minutes=minuto))["lesiones"]["estado"] == "ok"
        return _ajustes(base)
    antes = lee(0, ("EPL", "EPL Dos", 900))
    assert [a for a, _ in antes[0]] == [-0.15, 0.0, -0.15]
    assert {p["jugador_nombre"]: float(p["participacion"]) for p in antes[1] if p["participacion"]} == {"Jugador EPL": 0.6667, "Jugador SA": 0.6667}
    assert lee(1, ("EPL", "EPL Dos", 900), ("SA", "SA Dos", 500)) == antes
    assert _donde(base) == ["EPL Uno", "SA Uno", "SA Dos"]
