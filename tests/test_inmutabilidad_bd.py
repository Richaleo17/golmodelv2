"""R9 en la base de verdad: qué tablas solo reciben filas nuevas, que cada una rechace UPDATE, DELETE y TRUNCATE, y que siga funcionando
lo que sí se permite (agregar filas, purgar un backtest).

La lista sale de la norma (docs/arquitectura/03_datos.md, «R9 · Tablas inmutables») y se compara con el catálogo de la base."""
from __future__ import annotations

import itertools
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from golmodel import db, migraciones
from golmodel.ingesta.normalizacion import TABLAS_EQUIPO

RAIZ = Path(__file__).resolve().parents[1]
MIGRACION = "024_inmutables_truncate.sql"
DEFENSA = "027_defensa_anticipacion.sql"
Rechazo = psycopg.errors.RestrictViolation
Incoherente = psycopg.errors.CheckViolation


def _de_la_norma() -> frozenset[str]:
    texto = (RAIZ / "docs/arquitectura/03_datos.md").read_text(encoding="utf-8")
    lista = texto.split("## R9 ·")[1].split("Reglas:")[0]
    return frozenset(t for t in re.findall(r"`([a-z_]+)`", lista) if not t.startswith("bloquear_"))


INMUTABLES = _de_la_norma()
# Las demás, a propósito mutables. Una tabla nueva va aquí solo si guarda el último valor de algo que ya está en una inmutable, una
# preferencia o una señal de vida, y lo dice el ADR que la crea (R9, regla 3).
MUTABLES = frozenset("""
    ligas equipos equipo_alias equipo_temporada alias_pendientes casas_apuestas selecciones
    partidos conflictos_datos estadisticas_partido calendario_equipos calendario_cobertura
    jugadores jugador_produccion contexto_lesiones alineaciones bajas_partido plantilla_jugadores equipos_espn participaciones_espn
    dashboard_registro calibracion_kpi cierres_programados backtest_runs
    ejecuciones ejecucion_etapas llamadas_api latidos migraciones usuarios_app accesos_app
    nfl_juegos nfl_epa_juego nfl_cuotas nba_juegos nba_jugadores nba_lesiones tenis_partidos tenis_eventos
""".split())
# Qué filas son de backtest en cada tabla que puede tenerlas (las que crea `_poblar`).
DE_BACKTEST = {t: "origen = 'backtest'" for t in ("versiones_modelo", "predicciones", "predicciones_seleccion", "picks", "parlays_sugeridos",
                                                  "parlay_bloques", "auditoria_decisiones")} | {
    "parametros_liga": "version_id = 2", "parametros_equipo": "version_id = 2", "pick_eventos": "pick_id = 2",
    "pick_liquidaciones": "pick_id = 2", "parlay_eventos": "parlay_id = 2", "parlay_liquidaciones": "parlay_id = 2",
    "evaluaciones_riesgo": "auditoria_id = 2"}


# ------------------------------------------------------------------ preparación
@pytest.fixture(scope="module")
def crear(admin_dsn):
    """Crea bases con esquema, semilla y las migraciones de `carpeta` (si no se dice, las del repo). Se borran al final."""
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombres = []

    def nueva(carpeta: Path | None = None) -> str:
        nombres.append(f"golmodel_inm_{uuid.uuid4().hex[:8]}")
        admin.execute(f"CREATE DATABASE {nombres[-1]}")
        dsn = admin_dsn.replace("/postgres?", f"/{nombres[-1]}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text(encoding="utf-8"))
            c.execute((RAIZ / "db/seed.sql").read_text(encoding="utf-8"))
        with db.conectar(dsn) as c:
            migraciones.aplicar(c, carpeta)
        return dsn

    yield nueva
    for n in nombres:
        admin.execute(f"DROP DATABASE {n} WITH (FORCE)")
    admin.close()


@pytest.fixture(scope="module")
def poblada(crear):
    dsn = crear()
    with db.conectar(dsn) as c:
        _partidos(c)
        _poblar(c)
        c.execute("INSERT INTO acciones_admin (actor, accion, objeto) VALUES ('admin', 'usuario_alta', 'usuario:1')")
        c.execute("""INSERT INTO mercados_extra_registro (partido_id, mercado, lado, linea, p, version, registrado_en)
                     VALUES (1, 'corners', 'mas', 8.5, 0.71, 'prueba', '2026-11-08 13:00+00')""")
    return dsn


@pytest.fixture
def bd(poblada):
    """Cada prueba trabaja en su transacción, que se deshace al final."""
    c = db.conectar(poblada)
    yield c
    c.rollback()
    c.close()


def _carpeta(destino: Path, entra) -> Path:
    destino.mkdir()
    for f in migraciones.DIRECTORIO.glob("*.sql"):
        if entra(f.name):
            (destino / f.name).write_bytes(f.read_bytes())
    return destino


@pytest.fixture
def sin_la_024(tmp_path) -> Path:
    return _carpeta(tmp_path / "sin_la_024", lambda nombre: nombre < MIGRACION)


@pytest.fixture
def hasta_la_024(tmp_path) -> Path:
    return _carpeta(tmp_path / "hasta_la_024", lambda nombre: nombre <= MIGRACION)


def _partidos(c) -> None:
    c.execute("""
        INSERT INTO equipos (id, nombre, pais) SELECT g, 'Equipo ' || g, 'Inventado' FROM generate_series(1, 6) g;
        INSERT INTO partidos (id, liga_id, temporada, inicio, local_id, visitante_id)
            SELECT g, 1, '2026-2027', '2026-11-09 02:00+00', 2 * g - 1, 2 * g FROM generate_series(1, 3) g;
        INSERT INTO cuotas (id, partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
            SELECT g, g, 1, '1X2:1', 2.25, 'actual', 'odds_api', '2026-11-08 13:00+00', gen_random_uuid() FROM generate_series(1, 3) g;
        INSERT INTO cuotas_sgp (partido_id, casa_id, seleccion_a, seleccion_b, cuota, fuente) VALUES (1, 1, '1X2:1', 'OU:2.5:over', 3.1, 'manual');
        INSERT INTO versiones_calibrador_tickets (datos_hasta, config_hash, n_draws, semilla, metodo, c_seg_json, sigma_json, calibrado_con,
                                                  gates_ok, resultado_json)
            VALUES (now(), 'abc', 10, 1, 'prueba', '{}', '{}', 'sinteticos', false, '{}');
        INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma)
            VALUES ('2026-11-08', now(), 'prueba', 'boletos', 'Inventado', 2, 0.3, '[]', 'f1');
        INSERT INTO backtest_runs (id, desde, hasta, config) VALUES (1, '2024-01-01', '2024-12-31', '{}');""")


def _poblar(c) -> None:
    """Una corrida de producción (1) y una de backtest (2), con todo lo que cuelga de ellas, en el orden en que escribe la app."""
    for k, origen, apuesta, corrida in ((1, "produccion", "paper", None), (2, "backtest", "backtest", 1)):
        c.execute("""INSERT INTO versiones_modelo (id, origen, backtest_run_id, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config,
                                                   config_hash, codigo_version)
                     VALUES (%s, %s, %s, 'diario', '2026-11-08 00:00+00', 500, '{}', '{}', 'abc', 'prueba')""", (k, origen, corrida))
        c.execute("INSERT INTO parametros_liga VALUES (%s, 1, 0.1, 0.2)", (k,))
        c.execute("""INSERT INTO parametros_equipo (version_id, equipo_id, liga_id, ataque, defensa, peso_efectivo)
                     SELECT %s, g, 1, 0.1, 0.1, 9 FROM generate_series(1, 6) g""", (k,))
        c.execute("""INSERT INTO predicciones (id, partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante, rho,
                                               matriz, masa_truncada)
                     SELECT 10 * %s + g, g, %s, %s, '2026-11-08 13:00+00', '2026-11-08 13:00+00', 1.4, 1.1, -0.05, array_fill(1.0/121, ARRAY[121]), 0
                     FROM generate_series(1, 3) g""", (k, k, origen))
        c.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_mercado, metodo_devig,
                                                         alpha, alpha_calibrado, p_adj)
                     VALUES (10 * %s + 1, '1X2:1', %s, 0.5, 0.5, 0.46, 'shin', 0.4, true, 0.476)""", (k, origen))
        c.execute("""INSERT INTO picks (id, prediccion_id, seleccion, partido_id, origen, backtest_run_id, cuota_id, casa_id, cuota_sugerida,
                                        p_modelo, p_mercado, p_adj, ev, umbral_edge, kelly_completo, stake_u, config_hash)
                     VALUES (%s, 10 * %s + 1, '1X2:1', 1, %s, %s, 1, 1, 2.25, 0.5, 0.46, 0.476, 0.071, 0.04, 0.057, 1.43, 'abc')""",
                  (k, k, apuesta, corrida))
        c.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, 'valor_perdido')", (k,))
        c.execute("INSERT INTO pick_liquidaciones (pick_id, resultado, ganancia_u, sin_clv) VALUES (%s, 'pierde', -1.43, true)", (k,))
        c.execute("""INSERT INTO parlays_sugeridos (id, origen, backtest_run_id, version_id, dia, ranking, n_bloques, p_parlay, cuota_combinada,
                                                    cuota_justa, ev, log_crecimiento, kelly_completo, stake_u, config_hash)
                     VALUES (%s, %s, %s, %s, '2026-11-08', 1, 3, 0.2, 6, 5, 0.2, 0.001, 0.04, 0.4, 'abc')""", (k, apuesta, corrida, k))
        c.execute("""INSERT INTO parlay_bloques (parlay_id, origen, orden, partido_id, prediccion_id, tipo, seleccion_a, p_modelo, p_adj, cuota,
                                                 cuota_id, ev)
                     SELECT %s, %s, g, g, 10 * %s + g, 'simple', '1X2:1', 0.5, 0.476, 2.25, g, 0.071 FROM generate_series(1, 3) g""", (k, apuesta, k))
        c.execute("INSERT INTO parlay_eventos (parlay_id, tipo) VALUES (%s, 'anulado')", (k,))
        c.execute("INSERT INTO parlay_liquidaciones (parlay_id, resultado, ganancia_u) VALUES (%s, 'pierde', -0.4)", (k,))
        c.execute("""INSERT INTO auditoria_decisiones (id, info_asof, origen, backtest_run_id, componente, estado, modo_experimental, techo_estado,
                         calibrado_con, version_tickets, version_incertidumbre, version_dependencia, version_calibracion_tickets,
                         config_hash_restricciones, semilla, n_draws, payload)
                     VALUES (%s, now(), %s, %s, 'tickets', 'PROPUESTO', true, 'CON_RESERVAS', 'sinteticos', 't', 'i', 'd', 'c', 'h', 1, 10, '{}')""",
                  (k, origen, corrida))
        c.execute("INSERT INTO evaluaciones_riesgo (auditoria_id, orden, ambito, gate, severidad) VALUES (%s, 1, 'ticket', 'g', 'OK')", (k,))


# ------------------------------------------------------------------ el catálogo
def _creadas_despues_de(archivo: str) -> frozenset[str]:
    """Las tablas que crea una migración posterior: una base que llega solo hasta `archivo` no las tiene."""
    return frozenset(t for f in migraciones.DIRECTORIO.glob("*.sql") if f.name > archivo
                     for t in re.findall(r"^CREATE TABLE (?:IF NOT EXISTS )?(\w+)", f.read_text(encoding="utf-8"), re.M))


POSTERIORES = _creadas_despues_de(MIGRACION)


def _rechaza(c) -> dict[str, set[str]]:
    """{tabla: qué rechaza siempre}. Solo cuenta un trigger encendido, que actúa antes, sin condición y sobre cualquier columna."""
    r: dict[str, set[str]] = {}
    for f in c.execute("""SELECT t.tgrelid::regclass::text AS tabla, t.tgtype AS tipo FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
                          WHERE p.pronamespace = 'golmodel'::regnamespace AND p.proname IN ('bloquear_mutacion', 'bloquear_mutacion_hijo')
                            AND t.tgenabled IN ('O', 'A') AND t.tgqual IS NULL AND t.tgattr::text = '' AND t.tgtype & 2 = 2"""):
        bits = (("DELETE", 8), ("UPDATE", 16)) if f["tipo"] & 1 else (("TRUNCATE", 32),)       # por fila, o una vez por orden
        r.setdefault(f["tabla"], set()).update(op for op, bit in bits if f["tipo"] & bit)
    return r


def _faltas(c, aun_no: frozenset[str] = frozenset()) -> list[str]:
    """Lo que no coincide entre las dos listas y el catálogo. `aun_no`: tablas que esa base todavía no debe tener."""
    inmutables, mutables = INMUTABLES - aun_no, MUTABLES - aun_no
    tablas = {f["t"] for f in c.execute("SELECT oid::regclass::text AS t FROM pg_class WHERE relnamespace = 'golmodel'::regnamespace "
                                        "AND relkind IN ('r', 'p')")}
    rechaza = _rechaza(c)
    return ([f"{t} no rechaza {op}" for t in sorted(inmutables) for op in ("UPDATE", "DELETE", "TRUNCATE") if op not in rechaza.get(t, ())]
            + [f"{t} es nueva: si registra algo mostrado, decidido, apostado o cotizado, nace con sus triggers y entra a la lista de R9 en "
               "docs/arquitectura/03_datos.md; si no, a MUTABLES en esta prueba" for t in sorted(tablas - inmutables - mutables)]
            + [f"{t} está en la lista de inmutables o en MUTABLES y no existe" for t in sorted((inmutables | mutables) - tablas)]
            + [f"{t} lleva triggers de inmutabilidad y no está en la lista de R9" for t in sorted(set(rechaza) - inmutables)])


def test_toda_tabla_inmutable_tiene_trigger_de_update_delete_y_truncate(bd):
    assert _faltas(bd) == []
    assert len(INMUTABLES) >= 18 and not INMUTABLES & MUTABLES


@pytest.mark.parametrize("cambio,tabla", [
    ("CREATE TABLE apuestas_registro (id bigserial PRIMARY KEY, momio numeric)", "apuestas_registro"),
    ("DROP TRIGGER trg_predicciones_inmutable ON predicciones", "predicciones"),
    ("DROP TRIGGER trg_picks_truncate ON picks", "picks"),
    ("ALTER TABLE cuotas DISABLE TRIGGER trg_cuotas_truncate", "cuotas"),
    ("CREATE OR REPLACE TRIGGER trg_picks_inmutable BEFORE UPDATE ON picks FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion()", "picks"),
    ("CREATE OR REPLACE TRIGGER trg_picks_inmutable BEFORE UPDATE OF stake_u OR DELETE ON picks FOR EACH ROW EXECUTE FUNCTION "
     "bloquear_mutacion()", "picks"),
    ("CREATE OR REPLACE TRIGGER trg_picks_inmutable BEFORE UPDATE OR DELETE ON picks FOR EACH ROW WHEN (OLD.origen = 'real') "
     "EXECUTE FUNCTION bloquear_mutacion()", "picks"),
    ("CREATE TRIGGER trg_x BEFORE UPDATE OR DELETE ON partidos FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion()", "partidos"),
], ids=["tabla_nueva", "sin_trigger", "sin_truncate", "apagado", "sin_delete", "una_columna", "con_condicion", "fuera_de_la_lista"])
def test_la_comparacion_con_el_catalogo_nota_lo_que_falte(bd, cambio, tabla):
    bd.execute(cambio)
    assert _faltas(bd) and all(f.startswith(f"{tabla} ") for f in _faltas(bd))


# ------------------------------------------------------------------ lo que se rechaza
@pytest.mark.parametrize("purga", ["off", "on"])
@pytest.mark.parametrize("tabla", sorted(INMUTABLES))
def test_ninguna_se_modifica_ni_se_vacia(bd, tabla, purga):
    """La bandera de purga solo alcanza a las filas de backtest: con una sola de producción de por medio, no se borra nada."""
    bd.execute("SELECT set_config('golmodel.purga_backtest', %s, true)", (purga,))
    col = bd.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum = 1", (tabla,)).fetchone()["attname"]
    assert bd.execute(f"SELECT count(*) AS n FROM {tabla}").fetchone()["n"] > 0
    for orden in (f"UPDATE {tabla} SET {col} = {col}", f"DELETE FROM {tabla}", f"TRUNCATE {tabla} CASCADE"):
        with pytest.raises(Rechazo, match="inmutable"), bd.transaction():
            bd.execute(orden)


@pytest.mark.parametrize("madre", ["partidos", "equipos", "ligas", "casas_apuestas", "selecciones", "backtest_runs"])
def test_vaciar_una_tabla_madre_no_arrastra_a_las_inmutables(bd, madre):
    with pytest.raises(Rechazo, match="TRUNCATE"):
        bd.execute(f"TRUNCATE {madre} CASCADE")


def test_tablas_hermanas_protegidas(bd):
    for orden in ("UPDATE parametros_equipo SET ataque = 0 WHERE version_id = 1", "UPDATE parametros_liga SET mu = 0 WHERE version_id = 1",
                  "DELETE FROM parametros_equipo WHERE version_id = 1 AND equipo_id = 1",
                  "UPDATE predicciones_seleccion SET origen = 'backtest' WHERE prediccion_id = 11"):
        with pytest.raises(Rechazo), bd.transaction():
            bd.execute(orden)


def test_la_fusion_de_equipos_no_nombra_tablas_inmutables():
    assert {t for t, _ in TABLAS_EQUIPO} & INMUTABLES == set()


# ------------------------------------------------------------------ lo que sigue funcionando
def test_la_purga_de_backtest_borra_lo_suyo_y_nada_mas(bd):
    def quedan(tabla: str) -> tuple[int, int]:
        f = bd.execute(f"SELECT count(*) FILTER (WHERE {DE_BACKTEST[tabla]}) AS b, count(*) AS n FROM {tabla}").fetchone()
        return f["b"], f["n"] - f["b"]
    antes = {t: quedan(t) for t in DE_BACKTEST}
    assert all(b and n for b, n in antes.values())
    with pytest.raises(Rechazo), bd.transaction():
        bd.execute("DELETE FROM backtest_runs")
    bd.execute("SET LOCAL golmodel.purga_backtest = 'on'")
    for t, suyas in DE_BACKTEST.items():
        with pytest.raises(Rechazo), bd.transaction():                       # con la bandera se borran; modificarlas, nunca
            bd.execute(f"UPDATE {t} SET {suyas.split()[0]} = {suyas.split()[0]} WHERE {suyas}")
    bd.execute("DELETE FROM backtest_runs")
    assert {t: quedan(t) for t in DE_BACKTEST} == {t: (0, n) for t, (_, n) in antes.items()}


def test_agregar_filas_sigue_igual_tambien_con_copy(bd):
    """Un ajuste nuevo del modelo agrega su versión y sus parámetros; COPY es como carga los datos la restauración de un respaldo."""
    v, cols = 3, "origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version"
    bd.execute(f"INSERT INTO versiones_modelo (id, {cols}) SELECT %s, {cols} FROM versiones_modelo WHERE id = 1", (v,))
    bd.execute("INSERT INTO parametros_liga VALUES (%s, 1, 0.1, 0.2)", (v,))
    with bd.cursor().copy("COPY parametros_equipo (version_id, equipo_id, liga_id, ataque, defensa, peso_efectivo) FROM STDIN") as copia:
        for equipo in (1, 2):
            copia.write_row((v, equipo, 1, 0.1, 0.1, 9))
    assert bd.execute("SELECT count(*) AS n FROM parametros_equipo WHERE version_id = %s", (v,)).fetchone()["n"] == 2


def test_las_tablas_mutables_se_siguen_corrigiendo(bd):
    """`dashboard_registro` se recalcula en cada corrida: no es una tabla inmutable."""
    for t in ("dashboard_registro", "calibracion_kpi", "cierres_programados"):
        bd.execute(f"UPDATE {t} SET dia = dia" if t == "dashboard_registro" else f"DELETE FROM {t}")
        bd.execute(f"TRUNCATE {t}")
    bd.execute("UPDATE partidos SET estado = 'finalizado', goles_local = 1, goles_visitante = 0")


# ------------------------------------------------------------------ las pruebas en SQL
@pytest.mark.parametrize("archivo", ["test_schema.sql", "test_migracion_004.sql"])
def test_las_pruebas_sql_del_esquema_corren_en_pytest(crear, archivo):
    """Sobre una base sin datos y con todas las migraciones. `\\echo` es de psql."""
    sql = (RAIZ / "db/tests" / archivo).read_text(encoding="utf-8")
    avisos = []
    with psycopg.connect(crear(), autocommit=True) as c:
        c.add_notice_handler(lambda d: avisos.append(d.message_primary))
        c.execute(re.sub(r"^\\echo.*$", "", sql, flags=re.M))
        assert c.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    assert sum(a.startswith("OK (falló como se esperaba)") for a in avisos) == len(re.findall(r"^SELECT pg_temp\.debe_fallar\(", sql, re.M)) > 20


def test_los_comandos_documentados_se_detienen_en_el_primer_error():
    """Sin ON_ERROR_STOP, psql sigue después de un error y termina bien."""
    ordenes = [l for f in ("README.md", "docs/operacion.md", "docs/README_implementacion.md")
               for l in (RAIZ / f).read_text(encoding="utf-8").splitlines() if "psql" in l and "db/tests/" in l]
    assert len(ordenes) >= 3 and all("-v ON_ERROR_STOP=1" in l for l in ordenes)


# ------------------------------------------------------------------ la migración
def _foto(dsn: str) -> tuple[dict, set[str]]:
    """(todo lo que la migración no debe cambiar, sus triggers)."""
    with db.conectar(dsn) as c:
        filas = {t: c.execute(f"SELECT array_agg((ctid, xmin)::text ORDER BY ctid) AS f FROM {t}").fetchone()["f"] for t in INMUTABLES - POSTERIORES}
        otros = {q: sorted(map(str, c.execute(q).fetchall())) for q in (
            "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_schema = 'golmodel'",
            "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'golmodel'::regnamespace",
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'golmodel'",
            "SELECT pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace = 'golmodel'::regnamespace")}
        triggers = {r["d"] for r in c.execute("SELECT pg_get_triggerdef(oid) AS d FROM pg_trigger WHERE NOT tgisinternal")}
    return {"filas": filas, **otros}, triggers


def test_la_migracion_solo_agrega_triggers_y_se_puede_repetir(crear, sin_la_024, hasta_la_024):
    dsn = crear(sin_la_024)
    with db.conectar(dsn) as c:
        _partidos(c)
        _poblar(c)
    antes, triggers = _foto(dsn)
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c, hasta_la_024) == [MIGRACION]
        assert _faltas(c, POSTERIORES) == []
    despues, ahora = _foto(dsn)
    assert despues == antes and triggers < ahora
    assert len(ahora - triggers) == len(INMUTABLES - POSTERIORES) + 2                      # uno de TRUNCATE por tabla y los de las dos de parámetros
    with db.conectar(dsn) as c:
        c.execute((migraciones.DIRECTORIO / MIGRACION).read_text(encoding="utf-8"))
    assert _foto(dsn) == (antes, ahora)


def test_la_migracion_no_estorba_a_una_corrida_que_ya_empezo(crear, sin_la_024, hasta_la_024):
    """En un despliegue, la versión anterior puede estar a la mitad de una corrida: la migración la espera, la corrida termina, y quien
    solo lee no espera a nadie."""
    dsn = crear(sin_la_024)
    with db.conectar(dsn) as c:
        _partidos(c)
    with db.conectar(dsn) as corrida, db.conectar(dsn) as lector, db.conectar(dsn) as otra, ThreadPoolExecutor(1) as hilo:
        for c in (corrida, lector):
            c.execute("SET statement_timeout = '5s'")
            c.commit()
        corrida.execute("""INSERT INTO versiones_modelo (id, origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash,
                                                         codigo_version) VALUES (9, 'produccion', 'diario', now(), 1, '{}', '{}', 'x', 'x')""")
        migra = hilo.submit(migraciones.aplicar, otra, hasta_la_024)
        limite = time.monotonic() + 8
        while not lector.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'versiones_modelo'::regclass) AS e"
                                 ).fetchone()["e"]:
            assert time.monotonic() < limite and not migra.done()
            lector.rollback()
            time.sleep(0.05)
        assert all(lector.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] >= 0 for t in INMUTABLES - POSTERIORES)
        lector.rollback()
        _poblar(corrida)
        corrida.commit()
        assert migra.result(timeout=20) == [MIGRACION]
    with db.conectar(dsn) as c:
        assert _faltas(c, POSTERIORES) == [] and c.execute("SELECT count(*) AS n FROM versiones_modelo").fetchone()["n"] == 3


# ------------------------------------------------------------------ nada guardado usa información posterior (la 027)
INICIO, INFO = datetime(2026, 11, 9, 2, tzinfo=timezone.utc), datetime(2026, 11, 8, 13, tzinfo=timezone.utc)      # los de `_partidos` y `_poblar`
SEG, MIN = timedelta(seconds=1), timedelta(minutes=1)
IDS = itertools.count(1000)                                                  # las filas de `_poblar` traen su id a mano: aquí, aparte


def _insertar(c, tabla: str, fila: dict):
    return c.execute(f"INSERT INTO {tabla} ({', '.join(fila)}) VALUES ({', '.join(['%s'] * len(fila))}) RETURNING *", list(fila.values())).fetchone()


def _cuota(c, **cambia) -> dict:
    """De otra casa que las de `_partidos`."""
    return _insertar(c, "cuotas", {"id": next(IDS), "partido_id": 1, "casa_id": 3, "seleccion": "1X2:1", "cuota": 2.25, "tipo": "actual",
                                   "fuente": "odds_api", "capturada_en": INFO, "lote": uuid.uuid4(), **cambia})


def _prediccion(c, **cambia) -> dict:
    """Con su probabilidad de gana local, para poder colgarle un pick."""
    pr = _insertar(c, "predicciones", {"id": next(IDS), "partido_id": 1, "version_id": 1, "origen": "produccion", "creada_en": INFO,
                                       "info_hasta": INFO, "lambda_local": 1.4, "lambda_visitante": 1.1, "rho": -0.05, "matriz": [1 / 121] * 121, "masa_truncada": 0,
                                       **cambia})
    _insertar(c, "predicciones_seleccion", {"prediccion_id": pr["id"], "seleccion": "1X2:1", "origen": pr["origen"], "p_modelo": 0.5,
                                            "p_modelo_sin_ajuste": 0.5, "p_mercado": 0.46, "metodo_devig": "shin", "alpha": 0.4,
                                            "alpha_calibrado": True, "p_adj": 0.476})
    return pr


def _pick(c, pr: dict, q: dict, **cambia) -> dict:
    return _insertar(c, "picks", {"id": next(IDS), "prediccion_id": pr["id"], "seleccion": "1X2:1", "partido_id": pr["partido_id"],
                                  "origen": "paper", "cuota_id": q["id"], "casa_id": q["casa_id"], "cuota_sugerida": q["cuota"], "p_modelo": 0.5, "p_mercado": 0.46,
                                  "p_adj": 0.476, "ev": 0.071, "umbral_edge": 0.04, "kelly_completo": 0.057, "stake_u": 1, "config_hash": "x",
                                  **cambia})


@pytest.mark.parametrize("cuando, pasa", [(-MIN, True), (0 * SEG, True), (SEG, False), (12 * 60 * MIN, False)])
def test_prediccion_no_puede_ser_anterior_a_sus_cuotas(bd, cuando, pasa):
    """Dice qué captura usó (`lote_cuotas`): toda ella es de antes de `info_hasta`."""
    lote = uuid.uuid4()
    for s in ("1X2:1", "1X2:2"):
        _cuota(bd, seleccion=s, capturada_en=INFO + cuando, lote=lote)
    if pasa:
        assert _prediccion(bd, lote_cuotas=lote)["lote_cuotas"] == lote
    else:
        with pytest.raises(Incoherente, match="anterior a sus cuotas"):
            _prediccion(bd, lote_cuotas=lote)


def test_la_captura_de_una_prediccion_es_de_su_partido_y_existe(bd):
    ajena = _cuota(bd, partido_id=2)["lote"]
    for lote in (ajena, uuid.uuid4()):
        with pytest.raises(Incoherente, match="no son de ese partido"), bd.transaction():
            _prediccion(bd, lote_cuotas=lote)
    assert _prediccion(bd)["lote_cuotas"] is None                            # sin mercado, o escrita por la versión anterior: no dice cuáles usó


@pytest.mark.parametrize("manda", ["nada", None, INFO, INICIO + 900 * 24 * 60 * MIN], ids=["nada", "nulo", "pasado", "futuro"])
def test_escrita_en_no_la_pone_el_cliente(bd, manda):
    reloj = lambda: bd.execute("SELECT clock_timestamp() AS t").fetchone()["t"]                  # noqa: E731
    otros = {} if manda == "nada" else {"escrita_en": manda}
    antes = reloj()
    a, b = _prediccion(bd, **otros)["escrita_en"], _prediccion(bd, origen="backtest", version_id=2, **otros)["escrita_en"]
    assert antes < a < b < reloj()                                           # la hora del servidor en cada fila, no la de la transacción


INCOHERENTES = {
    "cuota de otro partido": ({"partido_id": 2}, {}, {}),
    "cuota de otra casa": ({"casa_id": 2}, {}, {"casa_id": 3}),
    "cuota de otra selección": ({"seleccion": "1X2:2"}, {}, {}),
    "otro precio": ({}, {}, {"cuota_sugerida": 2.251}),
    "predicción de otro partido": ({}, {"partido_id": 2}, {"partido_id": 1}),
    "cuota de la hora del inicio": ({"capturada_en": INICIO}, {}, {}),
    "cuota en vivo": ({"capturada_en": INICIO + 40 * MIN}, {}, {}),
}


@pytest.mark.parametrize("caso", INCOHERENTES)
def test_pick_incoherente_se_rechaza(bd, caso):
    cuota, prediccion, pick = INCOHERENTES[caso]
    with pytest.raises(Incoherente, match="[Ee]l pick"):
        _pick(bd, _prediccion(bd, **prediccion), _cuota(bd, **cuota), **pick)


def test_pick_coherente_se_guarda(bd):
    q = _cuota(bd, capturada_en=INICIO - SEG, cuota=2.2505)                    # la tabla guarda tres decimales; el pick manda el número que leyó
    assert _pick(bd, _prediccion(bd), q, cuota_sugerida=float(q["cuota"]))["cuota_id"] == q["id"]


def test_la_cuota_del_pick_es_de_antes_de_su_prediccion_si_ella_dice_cuales_uso(bd):
    """La versión anterior de la app no lo dice y fechaba la predicción antes de bajar las cuotas: a esa no se le exige."""
    lote, despues = _cuota(bd)["lote"], _cuota(bd, casa_id=2, capturada_en=INFO + SEG)
    assert _pick(bd, _prediccion(bd), despues)
    with pytest.raises(Incoherente, match="posterior a la predicción"):
        _pick(bd, _prediccion(bd, lote_cuotas=lote), despues)


@pytest.mark.parametrize("fuente, tipo, cuando, pasa", [
    ("odds_api", "cierre", -5 * MIN, True), ("odds_api", "cierre", 0 * MIN, True), ("odds_api", "cierre", MIN, True),
    ("odds_api", "cierre", MIN + SEG, False), ("api_football", "cierre", 120 * MIN, False), ("manual", "cierre", 120 * MIN, False),
    ("football_data_csv", "cierre", 0 * MIN, True), ("football_data_csv", "cierre", 60 * MIN, True), ("odds_api", "actual", 60 * MIN, True)])
def test_cierre_despues_del_inicio_no_es_cierre(bd, fuente, tipo, cuando, pasa):
    """El archivo de football-data no trae la hora de la captura: se le pone la de inicio que dice el archivo, que puede no ser la que hoy
    tiene el partido."""
    if pasa:
        assert _cuota(bd, fuente=fuente, tipo=tipo, capturada_en=INICIO + cuando)["tipo"] == tipo
    else:
        with pytest.raises(Incoherente, match="cierre"):
            _cuota(bd, fuente=fuente, tipo=tipo, capturada_en=INICIO + cuando)


@pytest.fixture
def sin_la_027(tmp_path) -> Path:
    return _carpeta(tmp_path / "sin_la_027", lambda nombre: nombre < DEFENSA)


@pytest.fixture
def hasta_la_027(tmp_path) -> Path:
    return _carpeta(tmp_path / "hasta_la_027", lambda nombre: nombre <= DEFENSA)


def test_la_027_no_toca_lo_guardado_y_solo_juzga_lo_nuevo(crear, sin_la_027, hasta_la_027):
    """Lo de antes se queda como está, también lo que hoy se rechazaría, y `escrita_en` en NULL lo distingue. Se puede repetir."""
    tablas = INMUTABLES - _creadas_despues_de(DEFENSA)
    dsn = crear(sin_la_027)
    with db.conectar(dsn) as c:
        _partidos(c)
        _poblar(c)
        tarde = _cuota(c, capturada_en=INICIO + 40 * MIN)
        _cuota(c, tipo="cierre", capturada_en=INICIO + 120 * MIN)
        _pick(c, _prediccion(c, lote_cuotas=tarde["lote"]), tarde)

    def foto():
        with db.conectar(dsn) as c:
            filas = {t: c.execute(f"SELECT array_agg((ctid, xmin)::text ORDER BY ctid) AS f FROM {t}").fetchone()["f"] for t in tablas}
            return filas, c.execute("SELECT count(*) AS n, count(escrita_en) AS con FROM predicciones").fetchone()
    with db.conectar(dsn) as c:
        antes = {t: c.execute(f"SELECT array_agg((ctid, xmin)::text ORDER BY ctid) AS f FROM {t}").fetchone()["f"] for t in tablas}
        assert migraciones.aplicar(c, hasta_la_027) == [DEFENSA]
    assert foto() == (antes, {"n": 7, "con": 0})
    with db.conectar(dsn) as c:
        assert _prediccion(c)["escrita_en"] is not None
        c.execute((migraciones.DIRECTORIO / DEFENSA).read_text(encoding="utf-8"))
        assert c.execute("SELECT count(*) AS n, count(escrita_en) AS con FROM predicciones").fetchone() == {"n": 8, "con": 1}
        with pytest.raises(Incoherente):
            _cuota(c, tipo="cierre", capturada_en=INICIO + 121 * MIN)
        c.rollback()


def test_la_027_espera_a_la_corrida_de_la_version_anterior(crear, sin_la_027, hasta_la_027):
    """La corrida del contenedor anterior ya escribió predicciones y le faltan los picks: termina, y después entra la migración."""
    dsn = crear(sin_la_027)
    with db.conectar(dsn) as c:
        _partidos(c)
        _insertar(c, "versiones_modelo", {"id": 9, "origen": "produccion", "tipo_ajuste": "diario", "datos_hasta": INFO, "n_partidos": 1,
                                          "hiperparametros": "{}", "config": "{}", "config_hash": "x", "codigo_version": "x"})
    with db.conectar(dsn) as corrida, db.conectar(dsn) as mira, db.conectar(dsn) as otra, ThreadPoolExecutor(1) as hilo:
        corrida.execute("SET statement_timeout = '5s'")
        pr = _prediccion(corrida, version_id=9)
        migra = hilo.submit(migraciones.aplicar, otra, hasta_la_027)
        limite = time.monotonic() + 8
        while not mira.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'predicciones'::regclass) AS e").fetchone()["e"]:
            assert time.monotonic() < limite and not migra.done()
            mira.rollback()
            time.sleep(0.05)
        mira.rollback()
        _pick(corrida, pr, corrida.execute("SELECT * FROM cuotas WHERE id = 1").fetchone())
        corrida.commit()
        assert migra.result(timeout=20) == [DEFENSA]
