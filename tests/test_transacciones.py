"""Quién confirma y quién deshace (R16): los servicios escriben en la transacción de quien los llama y la entrada decide cuándo queda guardado.

`otra` es una segunda conexión: solo ve lo confirmado."""
from __future__ import annotations

import contextlib
import importlib.util
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient

from golmodel import db, migraciones, repositorio as repo, usuarios
from golmodel.api import main
from golmodel.backtest.calibracion_tickets import VersionCalibradorTickets
from golmodel.config import cargar, config
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.tipos import Calidad, Capacidad, CuotaExterna
from golmodel.integracion import backtest_oos as bo
from golmodel.jobs import automatico, deportes, trabajos
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import parlays_usuario, vistas
from tests.test_nba import AHORA as AHORA_NBA, FuenteFalsa as FuenteNBA

RAIZ = Path(__file__).resolve().parents[1]
AHORA = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
TABLAS = ("nfl_juegos", "nfl_epa_juego", "nfl_cuotas", "tenis_partidos", "tenis_eventos", "nba_juegos", "nba_lesiones", "nba_jugadores",
          "parlays_registro", "accesos_app", "usuarios_app", "versiones_calibrador_tickets")


# ------------------------------------------------------------------ armado
@pytest.fixture
def base(admin_dsn):
    nombre = f"golmodel_trans_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute((RAIZ / "db/seed.sql").read_text())
        with contextlib.closing(db.conectar(dsn)) as c:
            migraciones.aplicar(c)
        yield dsn
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.fixture
def conn(base):
    """La conexión de quien llama."""
    with contextlib.closing(db.conectar(base)) as c:
        yield c


@pytest.fixture
def otra(base):
    with contextlib.closing(db.conectar(base, autocommit=True)) as c:
        yield c


@pytest.fixture
def s(base):
    """Lo que un trabajo usa de `Servicio`."""
    return SimpleNamespace(dsn=base, cfg=cargar(), registrador=None, reloj=lambda: AHORA)


def cuantas(c, *tablas: str) -> dict[str, int]:
    """Filas de cada tabla que tiene alguna."""
    n = {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in tablas or TABLAS}
    return {t: k for t, k in n.items() if k}


def ultima(c, tipo: str) -> dict:
    return c.execute("""SELECT e.estado, t.error, t.resumen FROM ejecuciones e JOIN ejecucion_etapas t ON t.ejecucion_id = e.id
                        WHERE e.tipo = %s ORDER BY e.id DESC LIMIT 1""", (tipo,)).fetchone()


def _juego(temporada: int, semana: int = 1) -> dict:
    return {"juego_id": f"{temporada}_{semana:02d}_BUF_KC", "temporada": temporada, "tipo": "REG", "semana": semana,
            "inicio": datetime(temporada, 9, 1, tzinfo=timezone.utc) + timedelta(days=7 * semana), "local": "KC", "visitante": "BUF",
            "puntos_local": 24, "puntos_visitante": 20, "neutral": False, "spread_cierre": None, "total_cierre": None}


class FuenteNFL:
    def games(self, temporadas):
        return [_juego(t) for t in temporadas]

    def pbp(self, t):
        return t                                             # lo convierte `epa` (abajo)

    def cuotas(self):
        j = _juego(2026)
        return [{"local": "KC", "visitante": "BUF", "inicio": j["inicio"], "odds_api_id": "ev1", "casa": "pinnacle", "mercado": "h2h",
                 "seleccion": x, "linea": None, "cuota": 1.9, "capturada_en": AHORA} for x in ("local", "visitante")]


def epa(t: int) -> list[dict]:
    return [{"juego_id": _juego(t)["juego_id"], "equipo": e, "epa_of": 0.1, "epa_def": 0.0, "jugadas": 60} for e in ("KC", "BUF")]


class FuenteTenis:
    def _partido(self, pid, tour, fecha):
        return {"id": pid, "tour": tour, "fecha": fecha, "torneo": "Paris Masters", "superficie": "Hard", "ronda": "R32", "best_of": 3,
                "ganador": "uno a", "perdedor": "dos b", "nombre_g": "Uno A.", "nombre_p": "Dos B.", "rank_g": None, "rank_p": None,
                "comentario": "Completed", "orden": 1, "cuota_g": None, "cuota_p": None}

    def temporada_challenger(self, anio):
        return [self._partido(f"c:{anio}", "atp", f"{anio}-11-01")]

    def temporada(self, anio, tour):
        return [self._partido(f"{tour}{anio}", tour, f"{anio}-11-01")]

    def torneos_activos(self):
        return [{"key": f"tennis_atp_{k}", "title": k} for k in ("a", "b")]

    def eventos(self, sp):
        return [{"odds_api_id": sp["key"], "tour": "atp", "sport_key": sp["key"], "torneo": sp["title"], "inicio": AHORA + timedelta(days=1),
                 "jugador1": f"Ana {sp['title']}", "jugador2": "Otro Mas", "cuota1": 1.8, "cuota2": 2.0, "casa": "pinnacle", "best_of": 3,
                 "capturada_en": AHORA}]

    def espn(self, tour, fecha):
        jugado = {"id": "4", "tour": "atp", "torneo": "Nuevo", "evento_inicio": "2026-11-16", "inicio": AHORA - timedelta(days=1), "estado": "post",
                  "status": "STATUS_FINAL", "jugador1": "Rey Uno", "jugador2": "Rey Dos", "ganador": 0, "rank1": None, "rank2": None, "ronda": "R32",
                  "best_of": 3}
        return [jugado, {**jugado, "id": "5", "inicio": AHORA + timedelta(days=1), "estado": "pre", "status": "STATUS_SCHEDULED", "ganador": None}]

    def livescore(self, fecha, comps):
        return []


class Mirada:
    """Una fuente que, en cada descarga, anota lo que otra conexión ya ve guardado y las tablas de la app que alguien tiene a medio escribir.
    El mantenimiento de PostgreSQL no cuenta: corre cuando quiere, y aparta sus catálogos y a veces los índices de la app."""

    def __init__(self, fuente, c):
        self.fuente, self.c, self.visto = fuente, c, []

    def __getattr__(self, metodo):
        def descarga(*a):
            medias = self.c.execute("""SELECT DISTINCT l.relation::regclass::text AS t FROM pg_locks l JOIN pg_class r ON r.oid = l.relation
                                       JOIN pg_stat_activity a ON a.pid = l.pid AND a.backend_type = 'client backend'
                                       WHERE l.locktype = 'relation' AND l.granted AND r.relnamespace = 'golmodel'::regnamespace
                                       AND l.mode = 'RowExclusiveLock' AND l.pid <> pg_backend_pid()
                                       AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())""").fetchall()
            self.visto.append((metodo, cuantas(self.c), [m["t"] for m in medias]))
            return getattr(self.fuente, metodo)(*a)
        return descarga


@pytest.fixture(autouse=True)
def sin_red(monkeypatch):
    monkeypatch.setattr(nfl, "epa_por_juego", epa)


@pytest.fixture
def correr(s, monkeypatch):
    """El trabajo de un deporte, completo, con esa fuente en lugar de la real."""
    def _correr(tipo: str, fuente) -> None:
        monkeypatch.setattr(deportes, {"nfl": "FuenteNFL", "nba": "FuenteNBA", "tenis": "FuenteTenis"}[tipo], lambda *a, **k: fuente)
        assert trabajos.correr(s, tipo, partial(getattr(deportes, tipo), s)) is not None
    return _correr


# ------------------------------------------------------------------ los deportes no cierran la transacción de quien llama
CON_DATOS = {"nfl": {"nfl_juegos", "nfl_epa_juego", "nfl_cuotas"}, "tenis": {"tenis_partidos", "tenis_eventos"}}


def _no_confirma(conn, otra, s, servicio, fuente, tablas: set[str], antes: bool) -> None:
    if antes:
        conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('De quien llama', 'x')")
    servicio.actualizar(conn, fuente, s.cfg, AHORA)
    assert set(cuantas(conn)) == tablas and cuantas(otra) == {}
    if antes:                                                # y tampoco deshizo lo que ya llevaba
        assert conn.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone()
    conn.rollback()
    assert cuantas(conn) == {} and not conn.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone()


@pytest.mark.parametrize("antes", [True, False], ids=["a_media_transaccion", "sin_transaccion"])
def test_nfl_no_confirma_la_transaccion_de_quien_llama(conn, otra, s, antes):
    _no_confirma(conn, otra, s, nfl, FuenteNFL(), CON_DATOS["nfl"], antes)


@pytest.mark.parametrize("antes", [True, False], ids=["a_media_transaccion", "sin_transaccion"])
def test_tenis_no_confirma_la_transaccion_de_quien_llama(conn, otra, s, antes):
    _no_confirma(conn, otra, s, tenis, FuenteTenis(), CON_DATOS["tenis"], antes)


# ------------------------------------------------------------------ el trabajo guarda etapa por etapa
def test_etapa_fallida_no_borra_las_anteriores(correr, otra, monkeypatch):
    """NFL: si la base rechaza el EPA de una temporada, se quedan el calendario y las temporadas anteriores."""
    monkeypatch.setattr(nfl, "epa_por_juego", lambda t: [{**e, "jugadas": 0 if t == 2025 and e["equipo"] == "BUF" else 60} for e in epa(t)])
    correr("nfl", FuenteNFL())
    fila = ultima(otra, "nfl")
    assert fila["estado"] == "error" and "CheckViolation" in fila["error"]
    guardadas = {r["temporada"] for r in otra.execute("SELECT j.temporada FROM nfl_epa_juego JOIN nfl_juegos j USING (juego_id)")}
    assert guardadas and max(guardadas) == 2024 and cuantas(otra, "nfl_juegos")["nfl_juegos"] > len(guardadas)      # de 2025, ni el equipo que sí entraba
    assert cuantas(otra, "nfl_cuotas") == {}


class SinBestOf(FuenteTenis):
    def espn(self, tour, fecha):
        jugado, por_jugar = super().espn(tour, fecha)
        return [jugado, {**por_jugar, "best_of": None}]                               # la base lo rechaza, con el resultado ya escrito


class SinHora(FuenteTenis):
    def espn(self, tour, fecha):
        jugado, por_jugar = super().espn(tour, fecha)
        return [jugado, {**por_jugar, "inicio": None}]                                # truena en Python, con el resultado ya escrito


ESPN = "SELECT id FROM tenis_partidos WHERE id LIKE 'e:%%' UNION SELECT odds_api_id FROM tenis_eventos WHERE odds_api_id LIKE 'espn:%%'"


@pytest.mark.parametrize("fuente", [SinBestOf, SinHora])
def test_si_espn_falla_se_quedan_los_momios(correr, otra, fuente):
    """ESPN es un complemento: su falla deshace solo lo suyo, no los momios que ya se pagaron."""
    correr("tenis", fuente())
    fila = ultima(otra, "tenis")
    assert fila["estado"] == "ok" and any(a.startswith("ESPN tenis: no disponible") for a in fila["resumen"]["avisos"])
    assert {r["odds_api_id"] for r in otra.execute("SELECT odds_api_id FROM tenis_eventos")} == {"tennis_atp_a", "tennis_atp_b"}
    assert fila["resumen"]["eventos"] == 2 and "tenis_partidos" in cuantas(otra) and otra.execute(ESPN).fetchall() == []


@pytest.mark.parametrize("fuente", [SinBestOf, SinHora])
def test_si_espn_falla_quien_llama_conserva_su_transaccion(conn, otra, s, fuente):
    conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('De quien llama', 'x')")
    assert any(a.startswith("ESPN tenis") for a in tenis.actualizar(conn, fuente(), s.cfg, AHORA)["avisos"])
    assert conn.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone() and conn.execute(ESPN).fetchall() == []
    assert cuantas(conn, "tenis_eventos") == {"tenis_eventos": 2} and cuantas(otra) == {}


def test_si_un_torneo_falla_se_quedan_los_anteriores(correr, otra):
    class SegundoMalo(FuenteTenis):
        def eventos(self, sp):
            return [{**e, "torneo": None if sp["title"] == "b" else "a"} for e in super().eventos(sp)]
    correr("tenis", SegundoMalo())
    assert ultima(otra, "tenis")["estado"] == "error"
    assert [r["odds_api_id"] for r in otra.execute("SELECT odds_api_id FROM tenis_eventos")] == ["tennis_atp_a"]


@pytest.mark.parametrize("tipo,fuente", [("nfl", FuenteNFL), ("tenis", FuenteTenis)])
def test_cada_etapa_queda_guardada_antes_de_la_siguiente_descarga(correr, s, otra, tipo, fuente):
    """Si el proceso muere mientras espera al proveedor, lo anterior ya está guardado; y mientras espera no aparta ninguna fila."""
    mirada = Mirada(fuente(), otra)
    correr(tipo, mirada)
    assert ultima(otra, tipo)["estado"] == "ok" and set(cuantas(otra)) == CON_DATOS[tipo]
    assert [(m, medias) for m, _, medias in mirada.visto if medias] == []
    al_pedir = {}
    for metodo, visto, _ in mirada.visto:
        al_pedir.setdefault(metodo, []).append(visto)
    if tipo == "tenis":
        assert len(otra.execute(ESPN).fetchall()) == 2
    if tipo == "nfl":
        juegos = len(range(2026 - s.cfg["nfl"]["temporadas_historico"], 2027))
        assert al_pedir["games"] == [{}]
        assert al_pedir["pbp"] == [{"nfl_juegos": juegos} | ({"nfl_epa_juego": 2 * k} if k else {}) for k in range(len(al_pedir["pbp"]))]
        assert al_pedir["cuotas"] == [{"nfl_juegos": juegos, "nfl_epa_juego": 2 * len(al_pedir["pbp"])}]
    else:
        historico = [v.get("tenis_partidos", 0) for m in ("temporada_challenger", "temporada") for v in al_pedir[m]]
        assert historico == list(range(len(historico)))
        assert [v.get("tenis_eventos", 0) for v in al_pedir["eventos"]] == [0, 1] and {v["tenis_eventos"] for v in al_pedir["espn"]} == {2}


def test_la_mirada_ve_lo_que_otra_sesion_deja_a_medias(conn, otra):
    mirada = Mirada(SimpleNamespace(leer=lambda: None), otra)
    mirada.leer()
    conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('A medias', 'x')")
    conn.execute("LOCK TABLE pg_catalog.pg_statistic IN ROW EXCLUSIVE MODE")          # como el mantenimiento: no es de la app
    mirada.leer()
    conn.rollback()
    mirada.leer()
    antes, durante, despues = [set(medias) for *_, medias in mirada.visto]
    assert antes == despues == set() and "equipos" in durante and "pg_statistic" not in durante


# ------------------------------------------------------------------ los que siguen siendo todo o nada
def test_nba_y_parlays_registro_son_todo_o_nada(correr, s, otra, monkeypatch):
    s.reloj = lambda: AHORA_NBA

    class Mala(FuenteNBA):
        def jugador(self, jugador_id):
            return {"partidos": "no es un número", "min": 30.0, "pts": 20.0}
    correr("nba", Mala())
    assert ultima(otra, "nba")["estado"] == "error" and cuantas(otra) == {}            # ni los juegos ni las lesiones que ya llevaba
    mirada = Mirada(FuenteNBA(), otra)
    correr("nba", mirada)
    assert ultima(otra, "nba")["estado"] == "ok" and set(cuantas(otra)) == {"nba_juegos", "nba_lesiones", "nba_jugadores"}
    assert all(visto == {} for _, visto, _ in mirada.visto)                           # y se ve completo o no se ve

    pierna = {"partido_id": 1, "jugada": "Gana X"}
    armado = {"que_meter": [{"n": 1, "p": 0.5, "piernas": [{**pierna, "partido_id": k}]} for k in (1, 2)]}
    malo = {"que_meter": [*armado["que_meter"], {"n": None, "p": 0.5, "piernas": [{**pierna, "partido_id": 3}]}]}
    for r, estado, n in ((malo, "error", {}), (armado, "ok", {"parlays_registro": 2})):
        monkeypatch.setattr(parlays_usuario, "armar", lambda *a, r=r, **k: r)
        automatico._registrar_parlays(s, "actualizar_todo")
        assert ultima(otra, "parlays_registro")["estado"] == estado and cuantas(otra, "parlays_registro") == n


# ------------------------------------------------------------------ una consulta que falla no deshace lo de quien llama
def test_decision_v3_no_deshace_a_quien_llama(conn):
    conn.execute("DROP TABLE auditoria_decisiones CASCADE")
    conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('De quien llama', 'x')")
    assert vistas.decision_v3(conn, AHORA.date()) is None
    assert conn.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone()
    conn.rollback()


# ------------------------------------------------------------------ el registro de accesos, con su propia conexión
def test_el_acceso_queda_guardado_completo_o_no_queda(base, otra, monkeypatch):
    uid = usuarios.crear(otra, "Ana")["id"]
    ctl, registrar = usuarios.Control(base), usuarios.registrar

    def a_medias(c, *a):
        registrar(c, *a)
        c.execute("SELECT 1 / 0")
    monkeypatch.setattr(usuarios, "registrar", a_medias)
    ctl.anotar("Ana", "login", uid, cada=600)                                         # no lanza
    acceso = lambda: otra.execute("SELECT ultimo_acceso FROM usuarios_app WHERE id = %s", (uid,)).fetchone()["ultimo_acceso"]  # noqa: E731
    assert cuantas(otra, "accesos_app") == {} and acceso() is None
    monkeypatch.setattr(usuarios, "registrar", registrar)
    ctl.anotar("Ana", "login", uid, cada=600)                                         # lo que no quedó guardado se vuelve a intentar
    assert cuantas(otra, "accesos_app") == {"accesos_app": 1} and acceso() is not None


# ------------------------------------------------------------------ el backtest: guarda el script
@pytest.fixture
def resultado(monkeypatch):
    """Un backtest ya calculado: aquí solo importa quién lo guarda."""
    version = VersionCalibradorTickets(datos_hasta=AHORA, config_hash="x", n_draws=10, semilla=0, metodo="prueba", segmentos_calibrados=[],
                                       segmentos_fallback=[], c_global=1.0, sigma_liga=0.0, sigma_g=0.0, calibrado_con="no_calibrado")
    r = SimpleNamespace(version=version, gates_ok=False, resultado_json={}, veredicto="no_evaluable", calibrado_con="no_calibrado", sigma_g=0.0, motivo="")
    monkeypatch.setattr(bo, "construir_cestas_historicas", lambda *a, **k: None)
    monkeypatch.setattr(bo, "ejecutar_con_cestas", lambda *a, **k: r)
    monkeypatch.setattr(bo, "reporte_md", lambda *a, **k: "")


def test_el_backtest_no_confirma_la_transaccion_de_quien_llama(conn, otra, s, resultado):
    conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('De quien llama', 'x')")
    _, vid = bo.ejecutar(conn, s.cfg, {}, desde=AHORA, hasta=AHORA, casa="pinnacle")
    assert vid and cuantas(conn) == {"versiones_calibrador_tickets": 1} and cuantas(otra) == {}
    conn.rollback()
    assert cuantas(conn) == {} and not conn.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone()


@pytest.mark.parametrize("opciones,guardadas", [([], {"versiones_calibrador_tickets": 1}), (["--sin-guardar"], {})], ids=["guarda", "sin_guardar"])
def test_el_script_del_backtest_guarda_la_version(base, otra, resultado, monkeypatch, tmp_path, opciones, guardadas):
    monkeypatch.setenv("DATABASE_URL", base)
    spec = importlib.util.spec_from_file_location("backtest_oos_transacciones", RAIZ / "scripts/backtest_oos.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    al_reportar = []
    monkeypatch.setattr(bo, "reporte_md", lambda *a, **k: al_reportar.append(cuantas(otra)) or "")
    assert script.main(["--casa", "pinnacle", "--reporte", str(tmp_path / "r.md"), *opciones]) == 4
    assert al_reportar == [guardadas] and cuantas(otra) == guardadas                  # ya estaba guardada al escribir el reporte


# ------------------------------------------------------------------ una petición no espera a la base sin tope
@pytest.fixture
def api(base, s, monkeypatch):
    """La app sobre esa base, con límites de una prueba."""
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "RENDER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setitem(config()["db"], "limites", {"sentencia_s": 1, "candado_s": 0.5})
    monkeypatch.setattr(main, "_servicio", s)
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture
def partido(otra) -> int:
    liga = otra.execute("SELECT id FROM ligas WHERE codigo = 'EPL'").fetchone()["id"]
    a, b = (otra.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'x') RETURNING id", (n,)).fetchone()["id"] for n in ("Uno", "Dos"))
    return otra.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2026-2027', %s, %s, %s) RETURNING id""",
                        (liga, AHORA + timedelta(days=1), a, b)).fetchone()["id"]


def _se_corto(r, dice: str) -> None:
    assert r.status_code == 503 and dice in r.json()["detail"], r.text
    assert not any(x in r.text.lower() for x in ("statement", "timeout", "canceling", "psycopg", "select", "partidos"))


def test_peticion_lenta_se_corta(api, conn, monkeypatch):
    monkeypatch.setattr(vistas, "conflictos", lambda c: c.execute("SELECT pg_sleep(3)").fetchall())
    _se_corto(api.get("/conflictos"), "tardó demasiado")
    monkeypatch.setattr(vistas, "conflictos", lambda c: c.execute("SELECT 1 AS uno").fetchall())
    assert api.get("/conflictos").json() == [{"uno": 1}]


def test_dos_cambios_cruzados_se_pueden_repetir(api, conn, monkeypatch):
    """La base deshace uno de los dos (40P01): es pasajero, no un error del servidor."""
    cruce = "DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$"
    monkeypatch.setattr(vistas, "conflictos", lambda c: c.execute(cruce).fetchall())
    _se_corto(api.get("/conflictos"), "no se guardó nada")


def test_una_captura_no_espera_sin_tope_a_un_partido_ocupado(api, conn, otra, partido):
    pide = {"partido_id": partido, "seleccion": "1X2:1", "cuota": 2.0}
    repo.fijar_id_externo(conn, partido, "odds_api", "ev1")                          # sin confirmar: el partido queda apartado
    _se_corto(api.post("/cuotas/manual", json=pide), "no se guardó nada")
    assert cuantas(otra, "cuotas", "acciones_admin") == {}
    conn.commit()
    assert api.post("/cuotas/manual", json=pide).status_code == 201
    assert cuantas(otra, "cuotas", "acciones_admin") == {"cuotas": 1, "acciones_admin": 1}


def test_un_codigo_que_no_se_alcanzo_a_revisar_no_es_incorrecto(api, conn, otra, monkeypatch):
    persona = usuarios.crear(otra, "Ana")
    monkeypatch.setenv("APP_PASSWORD", "clave-admin-1")
    monkeypatch.setenv("APP_SECRET", "x" * 40)
    conn.execute("UPDATE usuarios_app SET nota = 'x' WHERE id = %s", (persona["id"],))
    _se_corto(api.post("/auth/login", json={"clave": persona["codigo"]}), "no se guardó nada")


def test_los_limites_son_de_la_api_y_no_de_los_trabajos(base):
    def topes(c):
        return [c.execute("SELECT current_setting(%s) AS v", (n,)).fetchone()["v"]
                for n in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout")]
    with contextlib.closing(db.conectar(base)) as c:                                 # pipeline, jobs, migraciones y scripts
        assert topes(c) == ["0", "0", "0"] and c.espera_s is None
    with db.bloqueo(base) as c:
        assert topes(c) == ["0", "0", "0"] and c.espera_s is None
    with contextlib.closing(main._conectar(base)) as c:
        assert topes(c) == ["2min", "10s", "0"] and c.espera_s > 120
        c.rollback()
        assert topes(c) == ["2min", "10s", "0"]                                      # deshacer una petición no quita el límite


# ------------------------------------------------------------------ fijar el id de un partido
def test_fijar_odds_api_id_no_espera_sin_tope(conn, otra, base, partido):
    """Si otra sesión tiene el partido, se deja para la próxima: la etapa sigue, con lo suyo y sin quedarse el límite."""
    conn.execute("INSERT INTO equipos (nombre, pais) VALUES ('De quien llama', 'x')")
    with contextlib.closing(db.conectar(base)) as ocupa:
        ocupa.execute("SELECT 1 FROM partidos WHERE id = %s FOR KEY SHARE", (partido,))
        t = time.monotonic()
        assert repo.fijar_ids_externos(conn, "odds_api", {partido: "ev1", partido + 1: "ev2"}, 0.5) == 2
        assert time.monotonic() - t < 5
    assert conn.execute("SELECT current_setting('lock_timeout') AS v").fetchone()["v"] == "0"
    assert repo.fijar_ids_externos(conn, "odds_api", {partido: "ev1"}, 0.5) == 0
    assert conn.execute("SELECT current_setting('lock_timeout') AS v").fetchone()["v"] == "0"
    conn.commit()
    assert otra.execute("SELECT odds_api_id FROM partidos WHERE id = %s", (partido,)).fetchone()["odds_api_id"] == "ev1"
    assert otra.execute("SELECT 1 FROM equipos WHERE nombre = 'De quien llama'").fetchone()


def test_dos_sesiones_cruzadas_fijan_lo_que_pueden(conn, otra, base, partido):
    """Cada una tiene el partido que la otra quiere y la base saca a una del cruce: esa deja lo suyo para la próxima y conserva lo que ya llevaba."""
    otro = otra.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                           SELECT liga_id, temporada, inicio, visitante_id, local_id FROM partidos WHERE id = %s RETURNING id""", (partido,)).fetchone()["id"]
    fijar, limite = partial(repo.fijar_ids_externos, fuente="odds_api", espera_s=8), time.monotonic() + 8
    repo.insertar_cuotas(conn, partido, repo.casa_id(conn, "manual"), [("1X2:1", 2.0)], "actual", "manual", AHORA)
    with contextlib.closing(db.conectar(base)) as b, ThreadPoolExecutor(1) as hilo:
        b.execute("SET deadlock_timeout = '1min'")                                   # así la base siempre saca a `conn`
        assert fijar(conn, ids={partido: "ev-a"}) == fijar(b, ids={otro: "ev-b"}) == 0
        cruce = hilo.submit(fijar, b, ids={partido: "ev-c"})
        while not otra.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s AND wait_event_type = 'Lock'", (b.info.backend_pid,)).fetchone():
            assert time.monotonic() < limite, "la otra sesión no llegó a esperar"
            time.sleep(0.02)
        assert fijar(conn, ids={otro: "ev-d", otro + 1: "ev-e"}) == 2
        assert conn.execute("SELECT current_setting('lock_timeout') AS v").fetchone()["v"] == "0"
        conn.commit()
        assert cruce.result() == 0
        b.commit()
    assert {r["id"]: r["odds_api_id"] for r in otra.execute("SELECT id, odds_api_id FROM partidos")} == {partido: "ev-a", otro: "ev-b"}
    assert cuantas(otra, "cuotas") == {"cuotas": 1}


def test_la_etapa_de_cuotas_no_aparta_partidos_mientras_consulta(conn, otra, base, partido, monkeypatch):
    """El id se fija al terminar de consultar: antes, otra sesión todavía puede guardar cuotas de ese partido. Y si está ocupado, la etapa no falla."""
    cfg = cargar()
    monkeypatch.setitem(cfg["db"]["limites"], "candado_s", 0.5)
    monkeypatch.setitem(cfg["competiciones_mercado"], "activo", False)
    serie_a = otra.execute("SELECT id FROM ligas WHERE codigo = 'SA'").fetchone()["id"]
    otro = otra.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                           SELECT %s, temporada, inicio, visitante_id, local_id FROM partidos WHERE id = %s RETURNING id""", (serie_a, partido)).fetchone()["id"]
    otra.execute("SET lock_timeout = '1s'")
    casa, pedidas = repo.casa_id(otra, "manual"), []

    class Cadena:
        def obtener(self, sol):
            if len(pedidas) == 1:                                                     # ya leyó y guardó lo de la primera liga
                repo.insertar_cuotas(otra, partido, casa, [("1X2:1", 2.0)], "actual", "manual", AHORA)
            pedidas.append(sol.liga)
            uno, dos = ("Uno", "Dos") if sol.liga == "EPL" else ("Dos", "Uno")
            q = CuotaExterna("odds_api", casa="pinnacle", seleccion="1X2:1", cuota=2.1, tipo="actual", capturada_en=AHORA, local=uno, visitante=dos,
                             inicio=AHORA + timedelta(days=1), id_partido_externo=f"ev-{sol.liga}")
            return SimpleNamespace(datos=[q], proveedor="odds_api", calidad=Calidad.OPTIMA, avisos=[])

    class Resolver:
        def resolver(self, proveedor, nombre, liga_id):
            return conn.execute("SELECT id FROM equipos WHERE nombre = %s", (nombre,)).fetchone()["id"]
    pipe = Pipeline(cfg, {Capacidad.CUOTAS: Cadena()}, dsn=base, reloj=lambda: AHORA)
    etapa = lambda: pipe._etapa_cuotas(Estado(conn, cfg, AHORA, Resolver(), repo.ligas(conn)))                         # noqa: E731
    ids = lambda: {r["id"]: r["odds_api_id"] for r in otra.execute("SELECT id, odds_api_id FROM partidos")}           # noqa: E731
    with contextlib.closing(db.conectar(base)) as ocupa:
        ocupa.execute("SELECT 1 FROM partidos WHERE id = %s FOR KEY SHARE", (otro,))
        r = etapa()
    conn.commit()
    assert pedidas == ["EPL", "SA"] and r["cuotas"] == 2 and r["ids_pendientes"] == 1
    assert ids() == {partido: "ev-EPL", otro: None} and cuantas(otra, "cuotas") == {"cuotas": 3}
    r = etapa()
    conn.commit()
    assert "ids_pendientes" not in r and ids() == {partido: "ev-EPL", otro: "ev-SA"}
