"""Bundesliga y Eredivisie, con modelo propio: se ajustan aparte, sin mover a las demás ligas, y no se predicen mientras les falten resultados."""
from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta import pipeline as pl
from golmodel.ingesta.normalizacion import clave, semillas
from golmodel.ingesta.proveedores import espn, fotmob
from golmodel.ingesta.proveedores.base import ErrorTransitorio
from golmodel.ingesta.proveedores.football_data_csv import FootballDataCsv
from golmodel.ingesta.tipos import Capacidad
from golmodel.modelos.dixon_coles import ajustar
from golmodel.servicios import modelo as svc
from golmodel.servicios import calendario_espn, catalogo, prediccion, vistas
from tests.test_base_suficiente import _ligas_del_modelo, _vueltas
from tests.test_ingesta_parcial import _cadena, _correr_job, _sin_intentos, base  # noqa: F401
from tests.test_ligas_excluidas import bd  # noqa: F401

CFG = cargar()
AHORA = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
APARTE = ["BUN", "ERE"]


# ------------------------------------------------------------------ configuración
@pytest.mark.parametrize("codigo, liga_espn, liga_fotmob", [("BUN", "ger.1", 54), ("ERE", "ned.1", 57)])
def test_estan_activas_y_con_todas_sus_fuentes(codigo, liga_espn, liga_fotmob):
    assert codigo in CFG["ligas_activas"] and codigo not in CFG["ligas_excluidas"] and codigo in CFG["modelo"]["ligas_aparte"]
    assert espn.liga_espn(codigo) == liga_espn and fotmob.liga_fotmob(codigo) == liga_fotmob
    assert codigo in CFG["crs"]["copas"]["ligas"] and CFG["crs"]["jornadas"][codigo] == 34
    assert codigo in CFG["corners"]["ligas"] and codigo in CFG["tarjetas"]["ligas"]                # sin ellas no llegan sus tiros, que son su xG
    assert "BEL" in CFG["ligas_excluidas"] and CFG["mercado"]["alpha_por_defecto"] == 0.0


# Como los escribe ESPN en la temporada 2026/27 (consultado el 24-dic-2026).
NOMBRES_ESPN = {
    "BUN": ["1. FC Union Berlin", "Bayer Leverkusen", "Bayern Munich", "Borussia Dortmund", "Borussia Mönchengladbach", "Eintracht Frankfurt", "FC Augsburg",
            "FC Cologne", "Hamburg SV", "Mainz", "RB Leipzig", "SC Freiburg", "SC Paderborn 07", "SV Elversberg", "Schalke 04", "TSG Hoffenheim",
            "VfB Stuttgart", "Werder Bremen"],
    "ERE": ["ADO Den Haag", "AZ Alkmaar", "Ajax Amsterdam", "Excelsior", "FC Groningen", "FC Twente", "FC Utrecht", "Feyenoord Rotterdam",
            "Fortuna Sittard", "Go Ahead Eagles", "Heerenveen", "NEC Nijmegen", "PEC Zwolle", "PSV Eindhoven", "SC Cambuur", "Sparta Rotterdam",
            "Telstar", "Willem II"]}


@pytest.mark.parametrize("codigo", APARTE)
def test_cada_club_de_espn_tiene_su_nombre(codigo):
    tabla = semillas()[codigo]
    assert len({tabla.get(clave(n)) for n in NOMBRES_ESPN[codigo]} - {None}) == 18


# ------------------------------------------------------------------ ajuste aparte
@pytest.fixture()
def con(bd):  # noqa: F811
    """LL y POR con historia de sobra; BUN y ERE también, con más goles y otra ventaja de local."""
    cfg = {**CFG, "ligas_excluidas": []}
    repo.sincronizar_ligas(bd, cfg)
    ligas = repo.ligas(bd)
    for k, codigo in enumerate(["LL", "POR", *APARTE]):
        filas = _vueltas(codigo, AHORA - timedelta(days=7 * 63), 9, k)
        ids = {e: bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, %s) RETURNING id", (e, ligas[codigo]["pais"])).fetchone()["id"]
               for e in sorted({f[2] for f in filas})}
        extra = 2 if codigo in APARTE else 0
        for _, ini, loc, vis, gl, gv in filas:
            bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                          VALUES (%s, 't', %s, %s, %s, 'finalizado', %s, %s)""", (ligas[codigo]["id"], ini, ids[loc], ids[vis], gl + extra, gv))
        bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, 't', %s, %s, %s, 'programado')",
                   (ligas[codigo]["id"], AHORA + timedelta(days=1), ids[f"{codigo}-0"], ids[f"{codigo}-1"]))
    return bd


def _solo(conn, codigos):
    conn.execute("UPDATE ligas SET activa = (codigo = ANY(%s))", (codigos,))


def _recalcular(conn, vid, modelo, hp):
    return prediccion.recalcular(conn, CFG, modelo, vid, hp, [(AHORA + timedelta(days=1)).date()], AHORA)


def _parametros(conn, vid):
    """Lo guardado de LL y POR."""
    filas = (conn.execute("""SELECT l.codigo, p.mu, p.ventaja_local FROM parametros_liga p JOIN ligas l ON l.id = p.liga_id
                            WHERE p.version_id = %s AND l.codigo IN ('LL', 'POR') ORDER BY 1""", (vid,)).fetchall(),
            conn.execute("""SELECT p.equipo_id, p.ataque, p.defensa, p.peso_efectivo, p.usa_prior_ascendido FROM parametros_equipo p
                            JOIN ligas l ON l.id = p.liga_id WHERE p.version_id = %s AND l.codigo IN ('LL', 'POR') ORDER BY 1""", (vid,)).fetchall())
    return [v for tabla in filas for f in tabla for v in f.values()]


@pytest.mark.parametrize("prior", ["ninguno", "promedio_historico"])
def test_las_demas_ligas_no_cambian(con, prior):
    cfg = copy.deepcopy(CFG)
    cfg["modelo"]["prior_ascendidos"] = prior
    con.execute("""INSERT INTO equipo_temporada (equipo_id, liga_id, temporada, ascendido)
                   SELECT DISTINCT local_id, liga_id, 't', local_id %% 3 = 0 FROM partidos""", ())
    _solo(con, ["LL", "POR"])
    v0, m0, hp0 = svc.reajustar(con, cfg, AHORA, semanal=False)
    _solo(con, ["LL", "POR", *APARTE])
    v1, m1, hp1 = svc.reajustar(con, cfg, AHORA, semanal=False)
    igual = lambda x: x if isinstance(x, str) else pytest.approx(x, abs=1e-8)     # noqa: E731 — la suma no sigue siempre el mismo orden entre empates de hora
    assert _parametros(con, v1) == [igual(x) for x in _parametros(con, v0)] and hp1["globales"] == igual(hp0["globales"])
    pares = [(a, b) for a in m0.equipos for b in m0.equipos if a != b and m0.liga_de_equipo[a] == m0.liga_de_equipo[b]]
    assert [m1.lambdas(*x) for x in pares] == [igual(m0.lambdas(*x)) for x in pares]
    assert _ligas_del_modelo(con, v1) == {"LL", "POR", *APARTE} and m1.n_partidos == 2 * m0.n_partidos


def test_las_ligas_aparte_tienen_sus_propios_parametros(con):
    vid, m, hp = svc.reajustar(con, CFG, AHORA, semanal=False)
    k = {l: i for i, l in enumerate(m.ligas)}
    assert m.ventaja_local[k["BUN"]] > m.ventaja_local[k["LL"]] + 0.2
    r = _recalcular(con, vid, m, hp)
    assert r["predicciones"] == 4 and not r["omitidos"]
    _, leido, _ = svc.cargar_modelo(con, vid)                               # lo guardado da lo mismo que lo ajustado
    for e in ("BUN-0", "LL-0"):
        a, b = (str(con.execute("SELECT id FROM equipos WHERE nombre = %s", (x,)).fetchone()["id"]) for x in (e, e[:-1] + "1"))
        assert leido.lambdas(a, b) == pytest.approx(m.lambdas(a, b)) and leido.rho == m.rho


def test_la_calibracion_semanal_no_las_ve(con, monkeypatch):
    vistas_ = []
    def calibrar(df, cfg, ahora, cuotas_pre):
        vistas_.append(set(df["liga"]))
        return {"xi": 0.002, "w_xg": 0.3, "l2": 1.0, "alpha": {}, "calibrado": True}
    monkeypatch.setattr(svc, "calibrar", calibrar)
    vid, _, _ = svc.reajustar(con, CFG, AHORA, semanal=True)
    assert vistas_ == [{"LL", "POR"}] and _ligas_del_modelo(con, vid) == {"LL", "POR", *APARTE}


def test_un_ajuste_anclado_respeta_los_globales(con):
    df = repo.historial(con, hasta=AHORA)
    kw = dict(fecha_corte=AHORA, xi=0.002, w_xg=0.3, rho_prior=(-0.06, 0.05))
    a = ajustar(df[df["liga"] == "LL"], **kw)
    b = ajustar(df[df["liga"] == "BUN"], globales=a, **kw)
    assert (b.rho, b.mu_global, b.ventaja_global) == (a.rho, a.mu_global, a.ventaja_global)
    assert b.ligas == ["BUN"] and b.convergencia["gradiente_proyectado"] <= 1e-3
    assert np.isfinite(b.ataque).all() and abs(b.mu[0] - a.mu_global) > 0


# ------------------------------------------------------------------ resultados que faltan
def _sin_marcador(conn, codigo, n, hace_dias, estado="programado"):
    liga = repo.ligas(conn)[codigo]
    eq = [r["id"] for r in conn.execute("SELECT DISTINCT p.local_id AS id FROM partidos p WHERE p.liga_id = %s ORDER BY 1", (liga["id"],))]
    salto = 2 if estado == "pospuesto" else 3                                # otros rivales: no hay dos partidos iguales el mismo día
    for k in range(n):
        conn.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, 't', %s, %s, %s, %s)",
                     (liga["id"], AHORA - timedelta(days=hace_dias, minutes=k), eq[k % 8], eq[(k + salto) % 8], estado))


def test_sin_los_resultados_que_faltan_no_hay_prediccion_ni_picks(con):
    tope = CFG["modelo"]["hueco"]["partidos"]
    _sin_marcador(con, "BUN", tope + 1, 27)
    _sin_marcador(con, "LL", tope + 1, 27)                                  # las demás ligas siguen como siempre
    vid, m, hp = svc.reajustar(con, CFG, AHORA, semanal=False)
    assert hp["con_hueco"] == {"BUN": tope + 1} and _ligas_del_modelo(con, vid) == {"LL", "POR", "ERE"}
    r = _recalcular(con, vid, m, hp)
    assert r["predicciones"] == 3 and len(r["omitidos"]) == 1
    assert con.execute("""SELECT count(*) AS n FROM predicciones x JOIN partidos p ON p.id = x.partido_id JOIN ligas l ON l.id = p.liga_id
                          WHERE l.codigo = 'BUN'""").fetchone()["n"] == con.execute("SELECT count(*) AS n FROM picks").fetchone()["n"] == 0
    cov = {c["codigo"]: c["problema"] for c in vistas.cobertura_ligas(con, {**CFG, "ligas_activas": ["LL", "BUN", "ERE"]}, AHORA)}
    assert cov["LL"] is None and cov["ERE"] is None and cov["BUN"].startswith(f"Faltan {tope + 1} resultados")


def test_unos_cuantos_aplazados_o_recientes_no_sacan_a_la_liga(con):
    tope, dias = CFG["modelo"]["hueco"]["partidos"], CFG["modelo"]["hueco"]["dias"]
    _sin_marcador(con, "BUN", tope, 27)
    _sin_marcador(con, "BUN", 8, dias - 1)
    _sin_marcador(con, "BUN", 8, 27, "pospuesto")
    _, m, hp = svc.reajustar(con, CFG, AHORA, semanal=False)
    assert hp["con_hueco"] == {} and "BUN" in m.ligas


# ------------------------------------------------------------------ relleno con el archivo de la temporada
CABEZA = "Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,HS,AS,HST,AST,HC,AC,HY,AY,HR,AR\n"
JUGADOS = [(f"{21 + k % 2}/11/2026", f"Club {k}", f"Club {k + 9}") for k in range(9)] + [("19/12/2026", f"Club {k + 9}", f"Club {k}") for k in range(9)]


class _Csv(FootballDataCsv):
    def __init__(self, falla=None, jugados=JUGADOS):
        self.rutas = []
        def get(ruta, costo=0):
            self.rutas.append(ruta)
            if falla:
                raise falla
            return SimpleNamespace(text=CABEZA + "".join(f"D1,{d},14:30,{a},{b},2,1,12,8,5,3,6,4,1,2,0,0\n" for d, a, b in jugados))
        self.http = SimpleNamespace(get=get)


@pytest.fixture()
def pausada(base):  # noqa: F811
    """La Bundesliga como quedó: su última jornada guardada, la del 21 de noviembre, está sin marcador y no sabe de las siguientes."""
    with contextlib.closing(db.conectar(base)) as c:
        repo.sincronizar_ligas(c, CFG)
        liga = repo.ligas(c)["BUN"]
        for k in range(18):
            repo.equipo_canonico(c, f"Club {k}", liga["pais"], liga["id"], "2026-2027")
        for d, a, b in JUGADOS[:9]:
            ini = datetime.strptime(d + " 14:30 +0000", "%d/%m/%Y %H:%M %z")
            c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) SELECT %s, '2026-2027', %s, a.id, b.id
                         FROM equipos a, equipos b WHERE a.nombre = %s AND b.nombre = %s""", (liga["id"], ini, a, b))
        c.commit()
    return base


def _resultados(dsn, csv, espn=None):
    cfg = copy.deepcopy(CFG)
    cfg["ligas_activas"], cfg["competiciones_mercado"]["activo"] = ["BUN"], False
    et = _correr_job(dsn, cfg, {Capacidad.RESULTADOS: _cadena(Capacidad.RESULTADOS, csv)}, ["resultados_xg"], AHORA, espn=espn)["resultados_xg"]
    with contextlib.closing(db.conectar(dsn)) as c:
        return et, c.execute("""SELECT count(*) AS n, count(goles_local) AS jugados, count(e.partido_id) AS con_tiros FROM partidos p
                                LEFT JOIN estadisticas_partido e ON e.partido_id = p.id""").fetchone(), repo.huecos(c, cfg, AHORA)


def test_el_hueco_se_llena_solo(pausada):
    csv = _Csv()
    et, n, faltan = _resultados(pausada, csv)
    assert et["estado"] == "ok" and et["resumen"]["huecos"] == {"BUN": 18} and faltan == {}
    assert n == {"n": 18, "jugados": 18, "con_tiros": 18}                     # sin repetir los que ya estaban, y con lo de las semanas que faltaban
    assert "huecos" not in _resultados(pausada, csv)[0]["resumen"]            # ya no falta nada


def test_si_el_archivo_no_contesta_sigue_pendiente_y_se_reintenta(pausada):
    et, n, faltan = _resultados(pausada, _Csv(ErrorTransitorio("football_data_csv", "timeout")))
    assert et["estado"] == "error" and "resultados que faltan BUN" in et["resumen"]["con_error"]
    assert n["jugados"] == 0 and faltan == {"BUN": 9}
    et, n, faltan = _resultados(pausada, _Csv())
    assert et["estado"] == "ok" and n["jugados"] == 18 and faltan == {}


def test_un_relleno_a_medias_no_se_guarda(pausada, monkeypatch):
    real = repo.upsert_partido
    llamadas = []
    def falla(*a, **k):
        llamadas.append(1)
        if len(llamadas) == 12:
            raise ValueError("x")
        return real(*a, **k)
    monkeypatch.setattr(pl.repo, "upsert_partido", falla)
    et, n, faltan = _resultados(pausada, _Csv())
    assert list(et["resumen"]["con_error"]) == ["resultados que faltan BUN"]
    assert n["n"] == 18 and n["jugados"] == 9 and faltan == {"BUN": 9}        # solo entró la última semana, por la consulta normal: sigue en pausa


# ------------------------------------------------------------------ lo que el archivo no resuelve
class _Espn:
    """El calendario de ESPN: (día, local, visitante, estado o marcador). `calla`: no contesta desde ese día."""

    def __init__(self, eventos=(), calla=None):
        self.eventos_, self.calla, self.dias = [], calla, []
        for k, (d, a, b, como) in enumerate(eventos):
            ini = datetime.strptime(d + " 14:30 +0000", "%d/%m/%Y %H:%M %z")
            goles = como if isinstance(como, tuple) else (None, None)
            self.eventos_.append(espn.EventoESPN(f"e{k}", ini, "finalizado" if isinstance(como, tuple) else como, "1", a, "2", b, *goles, "regular"))

    def eventos(self, liga, fecha):
        assert liga == "ger.1"
        self.dias.append(fecha.date())
        if self.calla and fecha.date() >= self.calla:
            raise ErrorTransitorio("espn", "timeout")
        return [e for e in self.eventos_ if e.inicio.astimezone(calendario_espn.ET).date() == fecha.date()]


@pytest.fixture(autouse=True)
def _sin_memoria():
    calendario_espn._ULTIMA.clear()
    yield
    calendario_espn._ULTIMA.clear()


def _uno(dsn, sql, *args):
    with contextlib.closing(db.conectar(dsn, autocommit=True)) as c:
        return c.execute(sql, args).fetchall()


def _con_historico(dsn):
    with contextlib.closing(db.conectar(dsn)) as c:
        c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                     SELECT liga_id, temporada, inicio - interval '60 days', visitante_id, local_id, 'finalizado', 1, 0 FROM partidos ORDER BY id LIMIT 1""")
        c.commit()


def _cobertura(dsn):
    """Lo que dice «Cobertura por liga» después de ajustar con lo que quedó guardado."""
    with contextlib.closing(db.conectar(dsn)) as c:
        c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version)
                     VALUES ('produccion', 'diario', now(), 0, jsonb_build_object('con_hueco', %s::jsonb), '{}', 'h', 'v')""",
                  (svc._json(repo.huecos(c, CFG, AHORA)),))
        return next(x["problema"] for x in vistas.cobertura_ligas(c, {**CFG, "ligas_activas": ["BUN"]}, AHORA))


ATRASADO = JUGADOS[:9] + [("30/11/2026", f"Club {k + 9}", f"Club {(k + 1) % 9}") for k in range(9)]
DICIEMBRE = [("05/12/2026", f"Club {k}", f"Club {9 + (k + 3) % 9}", (1, 1)) for k in range(9)]


def test_un_archivo_atrasado_no_da_el_hueco_por_cerrado(pausada):
    """Trae hasta el 30 de noviembre. Los de diciembre no están ni en la base: nadie sabría que faltan."""
    _con_historico(pausada)
    et, n, faltan = _resultados(pausada, _Csv(jugados=ATRASADO), _Espn(DICIEMBRE))
    assert faltan == {"BUN": 9} and n["n"] == 10 and n["jugados"] == 1                 # completo, o nada: solo está el de antes
    assert et["estado"] == "error" and "30/11" in et["resumen"]["con_error"]["resultados que faltan BUN"]
    assert "huecos" not in et["resumen"] and "30/11" in et["resumen"]["huecos_pendientes"]["BUN"] and "30/11" in _cobertura(pausada)
    et, n, faltan = _resultados(pausada, _Csv(jugados=ATRASADO + [(d, a, b) for d, a, b, _ in DICIEMBRE] + JUGADOS[9:]), _Espn(DICIEMBRE))
    assert et["estado"] == "ok" and faltan == {} and n["jugados"] == 37 and "huecos_pendientes" not in et["resumen"]


def test_un_archivo_que_llega_hasta_el_receso_esta_completo(pausada):
    fuente = _Espn([("16/12/2026", "Club 0", "Club 9", "pospuesto")])
    et, n, faltan = _resultados(pausada, _Csv(jugados=ATRASADO), fuente)
    assert et["estado"] == "ok" and faltan == {} and n["jugados"] == 18 and et["resumen"]["huecos"] == {"BUN": 18}
    assert {d.day for d in fuente.dias if d.month == 12 and d.day < 17} >= set(range(1, 17))              # miró hasta donde empieza la consulta normal


def test_unos_pocos_despues_del_archivo_se_avisan(pausada):
    """La misma tolerancia de `modelo.hueco`: no detienen a la liga, pero se dicen."""
    et, _, faltan = _resultados(pausada, _Csv(jugados=ATRASADO), _Espn(DICIEMBRE[:CFG["modelo"]["hueco"]["partidos"]]))
    assert et["estado"] == "ok" and faltan == {} and any("BUN" in a and "30/11" in a for a in et["resumen"]["avisos"])


@pytest.mark.parametrize("fuente", [None, _Espn(calla=datetime(2026, 12, 3).date())])
def test_si_no_se_puede_comprobar_hasta_donde_llega_no_se_da_por_cerrado(pausada, fuente):
    et, n, faltan = _resultados(pausada, _Csv(jugados=ATRASADO), fuente)
    assert faltan == {"BUN": 9} and n["jugados"] == 0 and "ESPN" in et["resumen"]["con_error"]["resultados que faltan BUN"]


def test_un_nombre_desconocido_no_crea_otro_equipo(pausada):
    """Queda en «Nombres por revisar» y no se guarda nada hasta que una persona diga quién es."""
    con_otro = [(d, *(("Atletico Tres" if x == "Club 3" else x) for x in par)) for d, *par in JUGADOS]
    _con_historico(pausada)
    antes = _uno(pausada, "SELECT count(*) AS n FROM equipos")
    et, n, faltan = _resultados(pausada, _Csv(jugados=con_otro))
    assert _uno(pausada, "SELECT count(*) AS n FROM equipos") == antes and faltan == {"BUN": 9}
    assert n["jugados"] == 9                                                    # el de antes y los 8 de la consulta normal, que ya resolvía los nombres
    assert "Atletico Tres" in et["resumen"]["con_error"]["resultados que faltan BUN"] and "Atletico Tres" in _cobertura(pausada)
    pend = _uno(pausada, "SELECT * FROM alias_pendientes WHERE NOT resuelto")
    assert [(p["fuente"], p["nombre_externo"]) for p in pend] == [("football_data_csv", "Atletico Tres")]
    with contextlib.closing(db.conectar(pausada)) as c:
        catalogo.resolver_alias(c, pend[0]["id"], c.execute("SELECT id FROM equipos WHERE nombre = 'Club 3'").fetchone()["id"], False)
        c.commit()
    et, n, faltan = _resultados(pausada, _Csv(jugados=con_otro))
    assert et["estado"] == "ok" and (n["n"], n["jugados"]) == (19, 19) and faltan == {}       # los tiros se piden una vez al día: mañana
    assert _uno(pausada, "SELECT count(*) AS n FROM equipos") == antes


def test_un_nombre_que_solo_vale_en_la_liga_carga_a_su_club(pausada):
    """football-data ya llama así a un club de otro país: el de la Bundesliga es el que dijo la persona."""
    with contextlib.closing(db.conectar(pausada)) as c:
        repo.equipo_canonico(c, "Rival", "Otro País", repo.ligas(c)["EPL"]["id"], "2026-2027")
        c.execute("INSERT INTO equipo_alias (equipo_id, liga_id, nombre_externo) SELECT e.id, l.id, 'Rival' FROM equipos e, ligas l WHERE e.nombre = 'Club 3' AND l.codigo = 'BUN'")
        c.commit()
    _, n, faltan = _resultados(pausada, _Csv(jugados=[(d, *("Rival" if x == "Club 3" else x for x in par)) for d, *par in JUGADOS]))
    assert faltan == {} and (n["n"], n["jugados"]) == (18, 18)


def test_un_ascendido_se_da_de_alta_desde_nombres_por_revisar(pausada):
    con_nuevo = [*JUGADOS, ("19/12/2026", "Recien Ascendido", "Club 5")]
    _con_historico(pausada)
    assert _resultados(pausada, _Csv(jugados=con_nuevo))[2] == {"BUN": 9}
    with contextlib.closing(db.conectar(pausada)) as c:
        catalogo.resolver_alias(c, c.execute("SELECT id FROM alias_pendientes WHERE NOT resuelto").fetchone()["id"], None, True)
        c.commit()
    assert _resultados(pausada, _Csv(jugados=con_nuevo))[2] == {}


# Cuatro que se quedaron en «programado» el 21 y 22 de noviembre: el archivo ya tiene lo que esos clubes jugaron después, y a ellos no.
SIN_ELLOS = JUGADOS[4:]
VIEJOS = JUGADOS[:4]


def test_los_que_no_se_jugaron_dejan_de_contar_y_se_dice_cuales(pausada):
    et, n, faltan = _resultados(pausada, _Csv(jugados=SIN_ELLOS), _Espn())
    assert faltan == {} and et["estado"] == "ok" and n["jugados"] == 14
    assert _uno(pausada, "SELECT count(*) AS n FROM partidos WHERE estado = 'pospuesto' AND goles_local IS NULL")[0]["n"] == 4
    aviso = next(a for a in et["resumen"]["avisos"] if a.startswith("BUN"))
    assert all(f"{a}-{b}" in aviso for _, a, b in VIEJOS) and "21/11" in aviso and "aplazado" in aviso
    assert "huecos_pendientes" not in _resultados(pausada, _Csv(jugados=SIN_ELLOS), _Espn())[0]["resumen"]


def test_los_que_se_jugaron_otro_dia_no_se_cuentan_dos_veces(pausada):
    """El archivo los trae el 2 de diciembre: su fecha vieja sobra."""
    movidos = [("02/12/2026", a, b) for _, a, b in VIEJOS]
    et, n, faltan = _resultados(pausada, _Csv(jugados=movidos + SIN_ELLOS), _Espn([(*x, (2, 1)) for x in movidos]))
    assert faltan == {} and n["jugados"] == 18
    assert {r["estado"] for r in _uno(pausada, "SELECT estado FROM partidos WHERE goles_local IS NULL")} <= {"pospuesto", "cancelado"}


def test_si_espn_si_los_da_por_jugados_se_toma_su_marcador(pausada):
    """Le faltan al archivo, no a la liga: son un hueco real."""
    et, n, faltan = _resultados(pausada, _Csv(jugados=SIN_ELLOS), _Espn([(d, a, b, (0, 3)) for d, a, b in VIEJOS]))
    assert faltan == {} and n["jugados"] == 18 and et["estado"] == "ok"
    assert _uno(pausada, "SELECT count(*) AS n FROM partidos WHERE resultado_fuente = 'espn' AND goles_visitante = 3")[0]["n"] == 4


@pytest.mark.parametrize("caso", ["ESPN no contesta", "sin ESPN", "ESPN trae un nombre que no se reconoce"])
def test_sin_poder_comprobarlo_siguen_contando_y_se_dice(pausada, caso):
    fuente = {"ESPN no contesta": _Espn(calla=datetime(2026, 11, 21).date()), "sin ESPN": None,
              "ESPN trae un nombre que no se reconoce": _Espn([("21/11/2026", "Quien Sabe", "Club 9", (1, 0))])}[caso]
    et, n, faltan = _resultados(pausada, _Csv(jugados=SIN_ELLOS), fuente)
    if caso == "ESPN no contesta":                                              # pueden ser semanas: al primer día que falla ya no se insiste
        assert sum(d.month == 11 for d in fuente.dias) == 1
    assert faltan == {"BUN": 4} and n["jugados"] == 14 and "ESPN" in et["resumen"]["con_error"]["resultados que faltan BUN"]
    assert _uno(pausada, "SELECT count(*) AS n FROM partidos WHERE estado = 'pospuesto'")[0]["n"] == 0
    dice = _cobertura(pausada)
    assert dice.startswith("Faltan 4 resultados") and "Club 0-Club 9" in dice


def test_los_que_el_archivo_todavia_no_alcanza_siguen_siendo_un_hueco(pausada):
    """Cuatro del sábado pasado que el archivo aún no trae: esos clubes no tienen nada posterior en él."""
    with contextlib.closing(db.conectar(pausada)) as c:
        for k in range(4):
            c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) SELECT p.liga_id, p.temporada, %s, a.id, b.id
                         FROM (SELECT liga_id, temporada FROM partidos LIMIT 1) p, equipos a, equipos b WHERE a.nombre = %s AND b.nombre = %s""",
                      (AHORA - timedelta(days=4), f"Club {k}", f"Club {k + 1}"))
        c.commit()
    et, _, faltan = _resultados(pausada, _Csv(), _Espn())
    assert faltan == {"BUN": 4} and "19/12" in et["resumen"]["huecos_pendientes"]["BUN"] and "19/12" in _cobertura(pausada)
    assert _uno(pausada, "SELECT count(*) AS n FROM partidos WHERE estado = 'pospuesto'")[0]["n"] == 0


def test_un_hueco_de_la_temporada_pasada_se_llena_con_su_archivo(pausada):
    with contextlib.closing(db.conectar(pausada)) as c:
        c.execute("UPDATE partidos SET temporada = '2025-2026', inicio = inicio - interval '200 days'")
        c.commit()
    csv = _Csv(jugados=[*JUGADOS, *((f"{5 + k % 2:02d}/05/2026", f"Club {k}", f"Club {k + 9}") for k in range(9))])
    _, _, faltan = _resultados(pausada, csv)
    assert faltan == {} and {"/mmz4281/2526/D1.csv", "/mmz4281/2627/D1.csv"} <= set(csv.rutas)


def test_los_de_una_temporada_terminada_no_esperan_al_archivo_para_siempre(pausada):
    """No hay nada posterior de esos equipos en él, y ya no lo habrá."""
    with contextlib.closing(db.conectar(pausada)) as c:
        c.execute("UPDATE partidos SET temporada = '2025-2026', inicio = inicio - interval '200 days'")
        c.commit()
    et, _, faltan = _resultados(pausada, _Csv(), _Espn())
    assert faltan == {} and et["estado"] == "ok" and any("Club 0-Club 9" in a for a in et["resumen"]["avisos"])


def test_lo_que_se_deshace_no_se_cuenta_como_cargado(pausada, monkeypatch):
    def rota(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(calendario_espn, "cerrar_viejos", rota)
    et, n, faltan = _resultados(pausada, _Csv(jugados=SIN_ELLOS), _Espn())
    assert faltan == {"BUN": 9} and "huecos" not in et["resumen"] and "BUN" in et["resumen"]["huecos_pendientes"]
