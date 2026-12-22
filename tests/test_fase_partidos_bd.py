"""Fase de cada partido (`partidos.fase`) desde la ingesta hasta la motivación del CRS que se guarda en `predicciones`."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from golmodel import repositorio as repo
from golmodel.backtest.sintetico import calendario
from golmodel.config import cargar
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.tipos import Capacidad, PartidoExterno
from golmodel.modelos import crs
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios import prediccion

from tests.mundo_multiliga import Falso

CFG = cargar()
AHORA = datetime(2027, 5, 12, 18, 0, tzinfo=timezone.utc)
SEMANA = timedelta(days=7)


@pytest.fixture(scope="module")
def base(admin_dsn):
    import psycopg
    from psycopg.rows import dict_row
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_fase_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    raiz = Path(__file__).resolve().parents[1]
    c = psycopg.connect(admin_dsn.replace("/postgres?", f"/{nombre}?"), row_factory=dict_row)
    c.execute((raiz / "db/schema.sql").read_text())
    c.execute("SET search_path TO golmodel, public")
    c.execute((raiz / "db/seed.sql").read_text())
    from golmodel import migraciones
    migraciones.aplicar(c)
    c.commit()
    yield c
    c.close()
    admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
    admin.close()


@pytest.fixture()
def bd(base):
    yield base
    base.rollback()


def _equipos(bd, codigo, n):
    liga = repo.ligas(bd)[codigo]
    return liga, [bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, %s) RETURNING id", (f"{codigo} {k:02d}", liga["pais"])).fetchone()["id"]
                  for k in range(n)]


def _subir(bd, liga, local, visitante, inicio, goles=None, *, fase=None, fuente="football_data_csv", jornadas=None):
    gl, gv = goles or (None, None)
    ext = PartidoExterno(fuente, liga["codigo"], inicio, str(local), str(visitante), "finalizado" if goles else "programado",
                         goles_local=gl, goles_visitante=gv, fase=fase)
    return repo.upsert_partido(bd, liga, ext, local, visitante, jornadas=jornadas)[0]


def _jugar(bd, liga, ids, jugadas, ultima, omitir=()):
    """`jugadas` jornadas de todos contra todos hasta `ultima`; gana siempre el de número más bajo."""
    for k, ronda in enumerate(calendario(ids)[:jugadas]):
        for a, b in ronda:
            if (a, b) not in omitir:
                _subir(bd, liga, a, b, ultima - SEMANA * (jugadas - 1 - k), (1, 0) if ids.index(a) < ids.index(b) else (0, 1))


def _fase(bd, pid):
    return bd.execute("SELECT fase FROM partidos WHERE id = %s", (pid,)).fetchone()["fase"]


# ------------------------------------------------------------------ ingesta

def test_la_fase_es_la_que_dice_el_proveedor(bd):
    liga, (a, b, c, d) = _equipos(bd, "MLS", 4)
    assert _fase(bd, _subir(bd, liga, a, b, AHORA)) == "regular"                                   # el proveedor no dice nada
    assert _fase(bd, _subir(bd, liga, c, d, AHORA, fase="playoff")) == "playoff"
    pid = _subir(bd, liga, b, a, AHORA)
    assert _subir(bd, liga, b, a, AHORA, fase="playoff") == pid and _fase(bd, pid) == "playoff"      # se supo después de darlo de alta
    assert _subir(bd, liga, b, a, AHORA, (1, 0)) == pid and _fase(bd, pid) == "playoff"              # el resultado no la borra


def test_un_partido_terminado_conserva_la_fase_con_que_se_guardo(bd):
    liga, (a, b) = _equipos(bd, "MLS", 2)
    pid = _subir(bd, liga, a, b, AHORA, (2, 0))
    assert _subir(bd, liga, a, b, AHORA, (2, 0), fase="playoff") == pid and _fase(bd, pid) == "regular"


def test_despues_de_la_jornada_17_es_liguilla(bd):
    liga, ids = _equipos(bd, "MX1", 18)
    _jugar(bd, liga, ids, 16, AHORA - 2 * SEMANA)
    for a, b in calendario(ids)[16]:                                                               # jornada 17: todavía es fase regular
        assert _fase(bd, _subir(bd, liga, a, b, AHORA - SEMANA, fuente="odds_api", jornadas=17)) == "regular"
    ida = _subir(bd, liga, ids[7], ids[0], AHORA, fuente="odds_api", jornadas=17)
    assert _fase(bd, ida) == "regular"                                                             # la 17 aún no tiene resultados
    _jugar(bd, liga, ids, 17, AHORA - SEMANA)
    assert _subir(bd, liga, ids[7], ids[0], AHORA, fuente="odds_api", jornadas=17) == ida and _fase(bd, ida) == "liguilla"
    vuelta = _subir(bd, liga, ids[0], ids[7], AHORA + timedelta(days=3), fuente="odds_api", jornadas=17)
    assert _fase(bd, vuelta) == "liguilla"
    otro_torneo = _subir(bd, liga, ids[7], ids[0], datetime(2027, 7, 20, 1, tzinfo=timezone.utc), fuente="odds_api", jornadas=17)
    assert _fase(bd, otro_torneo) == "regular"                                                     # la jornada 1 del Apertura empieza de cero


def test_un_partido_aplazado_que_se_juega_tarde_sigue_siendo_de_fase_regular(bd):
    liga, ids = _equipos(bd, "MX1", 18)
    a, b = calendario(ids)[4][0]
    _jugar(bd, liga, ids, 17, AHORA - SEMANA, omitir={(a, b)})
    viejo = _subir(bd, liga, a, b, AHORA - 13 * SEMANA)
    bd.execute("UPDATE partidos SET estado = 'pospuesto' WHERE id = %s", (viejo,))
    nuevo = _subir(bd, liga, a, b, AHORA, fuente="odds_api", jornadas=17)
    assert nuevo != viejo and _fase(bd, nuevo) == "regular"


def test_sin_las_jornadas_completas_de_los_dos_no_se_supone_liguilla(bd):
    """Cuentan los partidos de fase regular de cada uno: si a alguno le falta el aplazado, no se sabe y se queda en regular."""
    liga, ids = _equipos(bd, "MX1", 18)
    a, b = calendario(ids)[4][0]
    _jugar(bd, liga, ids, 17, AHORA - 2 * SEMANA, omitir={(a, b)})
    c = next(i for i in ids if i not in (a, b))
    assert _fase(bd, _subir(bd, liga, a, c, AHORA, fuente="odds_api", jornadas=17)) == "regular"      # a `a` le falta uno
    _subir(bd, liga, b, a, AHORA - SEMANA, (0, 0), fase="liguilla")
    assert _fase(bd, _subir(bd, liga, a, b, AHORA, fuente="odds_api", jornadas=17)) == "regular"      # el de Liguilla no completa las 17


def test_el_proveedor_manda_sobre_el_conteo_de_jornadas(bd):
    liga, ids = _equipos(bd, "MX1", 18)
    _jugar(bd, liga, ids, 17, AHORA - SEMANA)
    assert _fase(bd, _subir(bd, liga, ids[0], ids[1], AHORA, fase="regular", jornadas=17)) == "regular"


def test_actualizar_datos_marca_la_liguilla_con_las_jornadas_de_la_configuracion(bd):
    """La etapa completa, con un calendario que no dice la fase (The Odds API)."""
    liga, ids = _equipos(bd, "MX1", 18)
    _jugar(bd, liga, ids, 17, AHORA - SEMANA)
    for k in (0, 7):
        bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, 'odds_api', %s)", (ids[k], f"Club {k}"))
    odds = Falso("odds_api", {Capacidad.FIXTURES}, lambda s: [PartidoExterno("odds_api", "MX1", AHORA, "Club 7", "Club 0", "programado")])
    cfg = CFG | {"ligas_activas": ["MX1"]}
    tuberia = Pipeline(cfg, {Capacidad.FIXTURES: Cadena(Capacidad.FIXTURES, [Eslabon(odds)], interruptor=Interruptor())})
    res = tuberia._etapa_resultados_xg(Estado(bd, cfg, AHORA, ResolverEquipos(bd), repo.ligas(bd)))
    assert dict(res["partidos"]) == {"nuevo": 1}
    assert _fase(bd, repo.buscar_partido(bd, liga["id"], ids[7], ids[0], AHORA)["id"]) == "liguilla"


# ------------------------------------------------------------------ predicción

def _predecir(bd, liga, local, visitante, inicio=AHORA + timedelta(days=1), fase=None, cfg=CFG):
    """cr_scores que guarda `construir` con un modelo fijo en el que el local es favorito."""
    pid = _subir(bd, liga, local, visitante, inicio, fase=fase, fuente="odds_api")
    version = bd.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash,
                                                          codigo_version)
                            VALUES ('produccion', 'semanal', %s, 0, '{}', '{}', 'h', 'v') RETURNING id""", (AHORA,)).fetchone()["id"]
    modelo = SimpleNamespace(peso_efectivo={str(local): 20.0, str(visitante): 20.0}, rho=-0.05,
                             matriz=lambda *a, gmax=10, **k: matriz_marcadores(1.9, 0.9, -0.05, gmax))
    partido = next(p for p in repo.partidos_de_dias(bd, [inicio.astimezone(timezone(timedelta(hours=-6))).date()]) if p["id"] == pid)
    ctx = prediccion.construir(bd, cfg, modelo, version, {}, partido, repo.historial(bd, hasta=AHORA), AHORA)
    return bd.execute("SELECT * FROM predicciones WHERE id = %s", (ctx.prediccion_id,)).fetchone()["cr_scores"]["motivacion"]


def test_la_prediccion_no_da_por_decidida_la_media_tabla_a_mitad_de_temporada(bd):
    liga, ids = _equipos(bd, "EPL", 20)
    _jugar(bd, liga, ids, 12, AHORA - timedelta(days=2))
    m = _predecir(bd, liga, ids[9], ids[17])
    assert m["disponible"] and not m["activado"] and m["puntos"] == 0 and "sin_objetivos" not in m["valor"]


def test_la_prediccion_si_mide_la_motivacion_en_las_ultimas_jornadas(bd):
    liga, ids = _equipos(bd, "EPL", 20)
    _jugar(bd, liga, ids, 36, AHORA - timedelta(days=2))
    m = _predecir(bd, liga, ids[9], ids[17])
    assert m["valor"].startswith("sin_objetivos vs") and "con 2 jornadas restantes" in m["detalle"]


def test_la_prediccion_sin_numero_de_jornadas_o_en_liguilla_no_mide_la_motivacion(bd):
    liga, ids = _equipos(bd, "MX1", 18)
    _jugar(bd, liga, ids, 16, AHORA - timedelta(days=2))
    assert _predecir(bd, liga, ids[0], ids[7])["disponible"]
    assert not _predecir(bd, liga, ids[1], ids[6], fase="liguilla")["disponible"]
    sin = CFG | {"crs": CFG["crs"] | {"jornadas": CFG["crs"]["jornadas"] | {"MX1": None}}}
    assert not _predecir(bd, liga, ids[2], ids[5], cfg=sin)["disponible"]


def test_la_liguilla_no_mueve_la_tabla_de_la_prediccion(bd):
    """El historial trae la fase: un partido de Liguilla sigue contando para el modelo, pero no para la tabla."""
    liga, ids = _equipos(bd, "MX1", 18)
    _jugar(bd, liga, ids, 17, AHORA - 2 * SEMANA)
    _subir(bd, liga, ids[7], ids[0], AHORA - SEMANA, (3, 0), fase="liguilla")
    h = repo.historial(bd, hasta=AHORA)
    assert len(h) == 17 * 9 + 1 and list(h["fase"]).count("liguilla") == 1
    assert set(crs.tabla(h, "MX1", "2027-Clausura", AHORA, jornadas=17)["pj"]) == {17}
