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
from golmodel.servicios import prediccion, vistas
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
    def __init__(self, falla=None):
        self.rutas = []
        def get(ruta, costo=0):
            self.rutas.append(ruta)
            if falla:
                raise falla
            return SimpleNamespace(text=CABEZA + "".join(f"D1,{d},14:30,{a},{b},2,1,12,8,5,3,6,4,1,2,0,0\n" for d, a, b in JUGADOS))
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


def _resultados(dsn, csv):
    cfg = copy.deepcopy(CFG)
    cfg["ligas_activas"], cfg["competiciones_mercado"]["activo"] = ["BUN"], False
    et = _correr_job(dsn, cfg, {Capacidad.RESULTADOS: _cadena(Capacidad.RESULTADOS, csv)}, ["resultados_xg"], AHORA)["resultados_xg"]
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
