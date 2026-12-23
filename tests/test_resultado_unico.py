"""El resultado de un partido: qué queda guardado y qué se liquida según lo que ya había y quién escribe (R10b).

La tabla se escribió contra los tres escritores que había antes de `repositorio.py::aplicar_resultado`: cambiar un renglón es cambiar una regla."""
from __future__ import annotations

import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from golmodel import repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.proveedores.espn import EventoESPN
from golmodel.ingesta.tipos import PartidoExterno
from golmodel.servicios import calendario_espn, liquidacion

RAIZ = Path(__file__).resolve().parents[1]
CFG = cargar()
AHORA = datetime(2026, 11, 27, 6, tzinfo=timezone.utc)
INICIO = datetime(2026, 11, 26, 1, tzinfo=timezone.utc)
H = timedelta(hours=1)


@pytest.fixture(scope="module")
def dsn(admin_dsn):
    nombre = f"golmodel_res_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        suyo = admin_dsn.replace("/postgres?", f"/{nombre}?")
        with psycopg.connect(suyo, row_factory=dict_row) as c:
            c.execute((RAIZ / "db/schema.sql").read_text(encoding="utf-8"))
            c.execute("SET search_path TO golmodel, public")
            c.execute((RAIZ / "db/seed.sql").read_text(encoding="utf-8"))
            from golmodel import migraciones
            migraciones.aplicar(c)
            c.execute("""INSERT INTO versiones_modelo (id, origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version)
                         VALUES (1, 'produccion', 'diario', '2026-11-01', 1, '{}', '{}', 'x', 'x')""")
        yield suyo
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


def _abrir(dsn):
    c = psycopg.connect(dsn, row_factory=dict_row)
    c.execute("SET search_path TO golmodel, public")
    c.commit()
    return c


@pytest.fixture
def bd(dsn):
    """Lo que hace cada prueba se deshace al final."""
    c = _abrir(dsn)
    yield c
    c.rollback()
    c.close()


@pytest.fixture
def otra(dsn):
    c = _abrir(dsn)
    yield c
    c.rollback()
    c.close()


def _partido(c, estado="programado", goles=(None, None), fuente=None, confirmado=False, inicio=INICIO) -> dict:
    liga = repo.ligas(c)["MX1"]
    marca = uuid.uuid4().hex[:8]
    eq = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'México') RETURNING id", (f"{lado} {marca}",)).fetchone()["id"]
          for lado in ("Local", "Visita", "Ajeno")]
    for e in eq:
        c.execute("INSERT INTO equipo_temporada (equipo_id, liga_id, temporada) VALUES (%s, %s, '2026-Apertura')", (e, liga["id"]))
    pid = c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante, resultado_fuente,
                                             resultado_confirmado) VALUES (%s, '2026-Apertura', %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                    (liga["id"], inicio, eq[0], eq[1], estado, *goles, fuente, confirmado)).fetchone()["id"]
    # otro partido pendiente de la misma liga: ESPN solo consulta las ligas que tienen algo pendiente
    c.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2026-Apertura', %s, %s, %s)",
              (liga["id"], inicio, eq[2], eq[0]))
    return {"id": pid, "liga": liga, "marca": marca, "local": eq[0], "visita": eq[1], "inicio": inicio}


def _proveedor(c, p, fuente, estado, goles=(None, None), *, equivalente=True, mueve=0 * H) -> str:
    ext = PartidoExterno(fuente, "MX1", p["inicio"] + mueve, "x", "y", estado, goles_local=goles[0], goles_visitante=goles[1])
    return repo.upsert_partido(c, p["liga"], ext, p["local"], p["visita"], equivalente=equivalente)[1]


class _ESPN:
    """La fuente de ESPN con un solo evento. `antes` corre cuando ya se leyó la base y todavía no se escribe."""

    def __init__(self, evento, antes=None):
        self.evento, self.antes = evento, antes

    def eventos(self, liga, fecha):
        if self.antes:
            self.antes, antes = None, self.antes
            antes()
        return [self.evento]


def _espn(c, p, estado, goles=(None, None), *, mueve=0 * H, antes=None) -> dict:
    ev = EventoESPN(f"e{p['id']}", p["inicio"] + mueve, estado, "1", f"Local {p['marca']}", "2", f"Visita {p['marca']}", *goles)
    return calendario_espn.conciliar(c, _ESPN(ev, antes), CFG, AHORA, forzar=True)


def _manual(c, p, correcto, nuevo, monkeypatch, fuente="api_football") -> None:
    from golmodel.api import main
    monkeypatch.setattr(main, "_anotar", lambda *a, **k: None)              # la bitácora se prueba en test_usuarios.py
    cid = c.execute("""INSERT INTO conflictos_datos (partido_id, campo, valor_actual, valor_nuevo, fuente_nueva) VALUES (%s, 'resultado', 'x', %s, %s)
                       RETURNING id""", (p["id"], nuevo, fuente)).fetchone()["id"]
    assert main.post_conflicto(cid, main.ResolverConflicto(correcto=correcto), None, c) == {"ok": True}


def _guardado(c, p) -> tuple:
    f = c.execute("""SELECT *, (SELECT count(*) FROM conflictos_datos WHERE partido_id = p.id AND NOT resuelto) AS abiertos FROM partidos p
                     WHERE id = %s""", (p["id"],)).fetchone()
    marcador = None if f["goles_local"] is None else (f["goles_local"], f["goles_visitante"])
    return f["estado"], marcador, f["resultado_fuente"], f["resultado_confirmado"], (f["inicio"] - p["inicio"]) / H, f["abiertos"]


def _liquida(c, p) -> str | None:
    """Con qué resultado se liquida un pick a gana local; None = no se liquida."""
    n = p["id"] + 1_000_000
    c.execute("""INSERT INTO predicciones (id, partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante, rho, matriz,
                 masa_truncada) VALUES (%s, %s, 1, 'produccion', %s, %s, 1.4, 1.1, -0.05, array_fill(1.0/121, ARRAY[121]), 0)""",
              (n, p["id"], p["inicio"] - 48 * H, p["inicio"] - 48 * H))
    c.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_mercado, metodo_devig, alpha,
                 alpha_calibrado, p_adj) VALUES (%s, '1X2:1', 'produccion', 0.5, 0.5, 0.46, 'shin', 0.4, true, 0.476)""", (n,))
    c.execute("""INSERT INTO cuotas (id, partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                 VALUES (%s, %s, 1, '1X2:1', 2.25, 'actual', 'odds_api', %s, gen_random_uuid())""", (n, p["id"], p["inicio"] - 48 * H))
    c.execute("""INSERT INTO picks (id, prediccion_id, seleccion, partido_id, origen, cuota_id, casa_id, cuota_sugerida, p_modelo, p_mercado, p_adj, ev,
                 umbral_edge, kelly_completo, stake_u, config_hash)
                 VALUES (%s, %s, '1X2:1', %s, 'paper', %s, 1, 2.25, 0.5, 0.46, 0.476, 0.071, 0.04, 0.057, 1.43, 'x')""", (n, n, p["id"], n))
    liquidacion.liquidar(c, CFG, p["inicio"] + timedelta(days=60))
    f = c.execute("SELECT resultado FROM pick_liquidaciones WHERE pick_id = %s", (n,)).fetchone()
    return f and f["resultado"]


# ------------------------------------------------------------------ la tabla
NADA = ("programado",)                                                      # sin resultado
CSV = ("finalizado", (2, 1), "football_data_csv", True)
TSDB = ("finalizado", (2, 1), "thesportsdb", False)                         # una fuente que no confirma sola
FIN = "finalizado"

CASOS = {
    # (lo que había, quién escribe, qué dice) → estado, marcador, fuente, confirmado, horas que se movió, conflictos abiertos; con qué se liquida
    "proveedor_da_el_resultado": (NADA, "proveedor", ("api_football", FIN, (2, 1)), (FIN, (2, 1), "api_football", True, 0, 0), "gana"),
    "proveedor_con_otra_hora_no_mueve_el_terminado": (NADA, "proveedor", ("api_football", FIN, (2, 1), {"mueve": 3 * H}),
                                                      (FIN, (2, 1), "api_football", True, 0, 0), "gana"),
    "no_equivalente_no_confirma": (NADA, "proveedor", ("thesportsdb", FIN, (2, 1), {"equivalente": False}),
                                   (FIN, (2, 1), "thesportsdb", False, 0, 0), None),
    "no_equivalente_repetida_sigue_sin_confirmar": (TSDB, "proveedor", ("thesportsdb", FIN, (2, 1), {"equivalente": False}),
                                                    (FIN, (2, 1), "thesportsdb", False, 0, 0), None),
    "no_equivalente_confirma_a_otra_fuente": (("finalizado", (2, 1), "otra", False), "proveedor", ("thesportsdb", FIN, (2, 1), {"equivalente": False}),
                                              (FIN, (2, 1), "otra", True, 0, 0), "gana"),
    "equivalente_confirma_y_no_cambia_la_fuente": (TSDB, "proveedor", ("api_football", FIN, (2, 1)), (FIN, (2, 1), "thesportsdb", True, 0, 0), "gana"),
    "proveedor_igual_a_lo_confirmado": (CSV, "proveedor", ("api_football", FIN, (2, 1)), (FIN, (2, 1), "football_data_csv", True, 0, 0), "gana"),
    "proveedor_distinto_es_conflicto": (CSV, "proveedor", ("api_football", FIN, (0, 1)), (FIN, (2, 1), "football_data_csv", True, 0, 1), None),
    "no_equivalente_distinta_es_conflicto": (CSV, "proveedor", ("thesportsdb", FIN, (0, 1), {"equivalente": False}),
                                             (FIN, (2, 1), "football_data_csv", True, 0, 1), None),
    "proveedor_revive_un_cancelado_con_marcador": (("cancelado",), "proveedor", ("api_football", FIN, (0, 1)),
                                                   (FIN, (0, 1), "api_football", True, 0, 0), "pierde"),
    "proveedor_reprograma": (NADA, "proveedor", ("api_football", "pospuesto", (None, None), {"mueve": 5 * H}), ("pospuesto", None, None, False, 5, 0), None),
    "proveedor_cancela": (NADA, "proveedor", ("api_football", "cancelado"), ("cancelado", None, None, False, 0, 0), "nulo"),
    "no_equivalente_no_reprograma": (NADA, "proveedor", ("thesportsdb", "pospuesto", (None, None), {"equivalente": False, "mueve": 5 * H}),
                                     ("programado", None, None, False, 0, 0), None),
    "proveedor_no_regresa_un_terminado": (CSV, "proveedor", ("api_football", "programado", (None, None), {"mueve": 5 * H}),
                                          (FIN, (2, 1), "football_data_csv", True, 0, 0), "gana"),
    "espn_da_el_resultado_y_la_hora": (NADA, "espn", (FIN, (0, 1), {"mueve": 3 * H}), (FIN, (0, 1), "espn", True, 3, 0), "pierde"),
    "espn_confirma_y_no_cambia_la_fuente_ni_la_hora": (TSDB, "espn", (FIN, (2, 1), {"mueve": 3 * H}), (FIN, (2, 1), "thesportsdb", True, 0, 0), "gana"),
    "espn_igual_a_lo_confirmado": (CSV, "espn", (FIN, (2, 1)), (FIN, (2, 1), "football_data_csv", True, 0, 0), "gana"),
    "espn_distinto_es_conflicto": (CSV, "espn", (FIN, (1, 1)), (FIN, (2, 1), "football_data_csv", True, 0, 1), None),
    "espn_distinto_a_lo_no_confirmado_es_conflicto": (TSDB, "espn", (FIN, (1, 1)), (FIN, (2, 1), "thesportsdb", False, 0, 1), None),
    "espn_revive_un_cancelado_con_marcador": (("cancelado",), "espn", (FIN, (2, 1)), (FIN, (2, 1), "espn", True, 0, 0), "gana"),
    "espn_en_juego_no_mueve_la_hora": (NADA, "espn", ("en_juego", (1, 0), {"mueve": 2 * H}), ("en_juego", None, None, False, 0, 0), None),
    "espn_reprograma": (NADA, "espn", ("programado", (None, None), {"mueve": 20 * H}), ("programado", None, None, False, 20, 0), None),
    "espn_cancela_a_la_misma_hora": (NADA, "espn", ("cancelado",), ("cancelado", None, None, False, 0, 0), "nulo"),
    "espn_aplazado_con_la_fecha_vieja": (NADA, "espn", ("pospuesto", (None, None), {"mueve": -20 * H}), ("programado", None, None, False, 0, 0), None),
    "espn_no_regresa_un_terminado": (CSV, "espn", ("en_juego", (1, 0)), (FIN, (2, 1), "football_data_csv", True, 0, 0), "gana"),
    "persona_elige_el_nuevo": (CSV, "manual", ("nuevo", "0-1"), (FIN, (0, 1), "api_football", True, 0, 0), "pierde"),
    "persona_elige_el_nuevo_sin_confirmar": (TSDB, "manual", ("nuevo", "0-1"), (FIN, (0, 1), "api_football", True, 0, 0), "pierde"),
    "persona_elige_uno_igual_a_lo_guardado": (TSDB, "manual", ("nuevo", "2-1"), (FIN, (2, 1), "api_football", True, 0, 0), "gana"),
    "persona_da_por_bueno_lo_guardado": (TSDB, "manual", ("actual", "0-1"), (FIN, (2, 1), "thesportsdb", True, 0, 0), "gana"),
}


@pytest.mark.parametrize("caso", CASOS)
def test_tabla_de_casos_igual_que_hoy(bd, monkeypatch, caso):
    habia, quien, dice, queda, se_liquida = CASOS[caso]
    p = _partido(bd, *habia)
    opciones = dice[-1] if isinstance(dice[-1], dict) else {}
    dice = [x for x in dice if not isinstance(x, dict)]
    if quien == "proveedor":
        _proveedor(bd, p, *dice, **opciones)
    elif quien == "espn":
        _espn(bd, p, *dice, **opciones)
    else:
        _manual(bd, p, *dice, monkeypatch)
    assert _guardado(bd, p) == queda
    assert _liquida(bd, p) == se_liquida


def test_un_terminado_sin_marcador_no_se_guarda(bd):
    p = _partido(bd)
    with pytest.raises(psycopg.errors.CheckViolation):
        _proveedor(bd, p, "api_football", FIN)


@pytest.mark.parametrize("fuente,equivalente,estado,goles,queda", [
    ("api_football", True, FIN, (2, 1), (FIN, (2, 1), "api_football", True, 0, 0)),
    ("thesportsdb", False, FIN, (2, 1), (FIN, (2, 1), "thesportsdb", False, 0, 0)),
    ("api_football", True, FIN, (None, None), ("programado", None, None, False, 0, 0)),
    ("api_football", True, "pospuesto", (None, None), ("pospuesto", None, None, False, 0, 0)),
])
def test_un_partido_que_nace_con_resultado_sigue_la_misma_politica(bd, fuente, equivalente, estado, goles, queda):
    p = _partido(bd)
    bd.execute("DELETE FROM partidos WHERE id = %s", (p["id"],))
    assert _proveedor(bd, p, fuente, estado, goles, equivalente=equivalente) == "nuevo"
    p["id"] = bd.execute("SELECT id FROM partidos WHERE local_id = %s", (p["local"],)).fetchone()["id"]
    assert _guardado(bd, p) == queda


# ------------------------------------------------------------------ un solo lugar
def test_solo_repositorio_decide_confirmado_y_cancelado():
    """`resultado_confirmado` y el estado cancelado de un partido solo se escriben en `repositorio.py`."""
    escribe = re.compile(r"(?:UPDATE\s+(?:golmodel\.)?partidos\s+SET|INSERT\s+INTO\s+(?:golmodel\.)?partidos\b)(.*?)(?:\bWHERE\b|\"\"\"|\"$)", re.I | re.S | re.M)
    decide = re.compile(r"\bresultado_confirmado\b|\bestado\b", re.I)
    archivos = {a.relative_to(RAIZ / "src/golmodel").as_posix() for a in (RAIZ / "src/golmodel").rglob("*.py")
                if any(decide.search(m) for m in escribe.findall(a.read_text(encoding="utf-8")))}
    assert archivos == {"repositorio.py"}


# ------------------------------------------------------------------ dos escritores a la vez
def _otro_escribe(otra, p, fuente="football_data_csv", goles=(2, 1)):
    def escribir():
        _proveedor(otra, p, fuente, FIN, goles)
        otra.commit()
    return escribir


@pytest.mark.parametrize("estado,goles,conflictos", [(FIN, (1, 1), 1), (FIN, (2, 1), 0), ("en_juego", (1, 0), 0), ("programado", (None, None), 0)])
def test_espn_no_pisa_lo_que_otro_guardo_mientras_consultaba(bd, otra, estado, goles, conflictos):
    p = _partido(bd)
    bd.commit()
    r = _espn(bd, p, estado, goles, mueve=20 * H, antes=_otro_escribe(otra, p))
    assert _guardado(bd, p) == (FIN, (2, 1), "football_data_csv", True, 0, conflictos)
    assert (r["conflictos"], r["resultados"], r["reprogramados"], r["cambios"]) == (conflictos, 0, 0, [])


def _con_duplicado(c) -> tuple[dict, int]:
    """Un partido repetido y, dos días después, el de verdad. Devuelve el repetido y el id del otro."""
    p = _partido(c)
    return p, c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2026-Apertura', %s, %s, %s) RETURNING id""",
                        (p["liga"]["id"], INICIO + 48 * H, p["local"], p["visita"])).fetchone()["id"]


@pytest.mark.parametrize("recibe,queda", [
    ("un_resultado", (FIN, (2, 1), "football_data_csv", True, 0, 0)),
    ("solo_el_marcador", ("programado", (2, 1), "odds_api", True, 0, 0)),
    ("su_propio_evento", ("programado", None, None, False, 0, 0)),
    ("otro_estado", ("abandonado", None, None, False, 0, 0)),
])
def test_un_duplicado_que_dejo_de_serlo_mientras_se_consultaba_no_se_cancela(bd, otra, recibe, queda):
    p, real = _con_duplicado(bd)
    bd.commit()

    def recibir():
        if recibe == "un_resultado":
            _proveedor(otra, p, "football_data_csv", FIN, (2, 1))
        elif recibe == "solo_el_marcador":
            repo.aplicar_resultado(otra, p, (2, 1), "odds_api", "persona")
        elif recibe == "otro_estado":
            repo.marcar_estado(otra, p["id"], "abandonado")
        else:
            repo.fijar_id_externo(otra, p["id"], "espn", "otro")
        otra.commit()
    r = _espn(bd, p, "programado", mueve=48 * H, antes=recibir)
    assert _guardado(bd, p) == queda and r["duplicados"] == 0
    assert bd.execute("SELECT espn_id FROM partidos WHERE id = %s", (real,)).fetchone()["espn_id"] == f"e{p['id']}"


@pytest.mark.parametrize("evento", [None, ""])
def test_un_duplicado_sin_evento_propio_se_cancela(bd, evento):
    p, _ = _con_duplicado(bd)
    bd.execute("UPDATE partidos SET espn_id = %s WHERE id = %s", (evento, p["id"]))
    r = _espn(bd, p, "programado", mueve=48 * H)
    assert _guardado(bd, p) == ("cancelado", None, None, False, 0, 0) and r["duplicados"] == 1


def _llega_despues(bd, otra, primero, segundo, *, confirma=True):
    """`primero` ya escribió y no ha confirmado cuando llega `segundo`, que lo espera. Devuelve lo que dijo `segundo`."""
    primero(bd)
    dijo = []
    hilo = threading.Thread(target=lambda: (dijo.append(segundo(otra)), confirma and otra.commit()))
    hilo.start()
    limite = time.monotonic() + 20
    while not bd.execute("SELECT pg_blocking_pids(%s) <> '{}' AS espera", (otra.info.backend_pid,)).fetchone()["espera"]:
        assert time.monotonic() < limite and hilo.is_alive()
        time.sleep(0.02)
    bd.commit()
    hilo.join(20)
    return dijo[0]


LLEGADAS = {
    # (quién escribe primero, quién llega después) → lo que dice el segundo, lo que queda
    "mismo_marcador": (("football_data_csv", FIN, (2, 1)), ("api_football", FIN, (2, 1)), "sin_cambios", (FIN, (2, 1), "football_data_csv", True, 0, 0)),
    "otro_marcador": (("football_data_csv", FIN, (2, 1)), ("api_football", FIN, (0, 1)), "conflicto", (FIN, (2, 1), "football_data_csv", True, 0, 1)),
    "otro_marcador_al_reves": (("api_football", FIN, (0, 1)), ("football_data_csv", FIN, (2, 1)), "conflicto", (FIN, (0, 1), "api_football", True, 0, 1)),
    "no_equivalente_antes": (("thesportsdb", FIN, (2, 1), {"equivalente": False}), ("api_football", FIN, (2, 1)), "confirmado",
                             (FIN, (2, 1), "thesportsdb", True, 0, 0)),
    "no_equivalente_despues": (("api_football", FIN, (2, 1)), ("thesportsdb", FIN, (2, 1), {"equivalente": False}), "sin_cambios",
                               (FIN, (2, 1), "api_football", True, 0, 0)),
    "no_equivalente_despues_con_otro_marcador": (("api_football", FIN, (2, 1)), ("thesportsdb", FIN, (0, 1), {"equivalente": False}), "conflicto",
                                                 (FIN, (2, 1), "api_football", True, 0, 1)),
    "reprograma_despues": (("football_data_csv", FIN, (2, 1)), ("api_football", "pospuesto", (None, None), {"mueve": 5 * H}), "sin_cambios",
                           (FIN, (2, 1), "football_data_csv", True, 0, 0)),
    "reprograma_antes": (("api_football", "pospuesto", (None, None), {"mueve": 5 * H}), ("football_data_csv", FIN, (2, 1)), "resultado",
                         (FIN, (2, 1), "football_data_csv", True, 5, 0)),
}


@pytest.mark.parametrize("caso", LLEGADAS)
def test_dos_proveedores_a_la_vez(bd, otra, caso):
    """El segundo espera al primero y decide con lo que el primero dejó."""
    *quienes, dice, queda = LLEGADAS[caso]
    p = _partido(bd)
    bd.commit()

    def escribe(q):
        return lambda c: _proveedor(c, p, *[x for x in q if not isinstance(x, dict)], **(q[-1] if isinstance(q[-1], dict) else {}))
    assert _llega_despues(bd, otra, *map(escribe, quienes)) == dice
    assert _guardado(bd, p) == queda


def test_espn_y_un_proveedor_a_la_vez(bd, otra):
    p, q = _partido(bd), _partido(bd)
    bd.commit()
    r = _llega_despues(bd, otra, lambda c: _proveedor(c, p, "football_data_csv", FIN, (2, 1)), lambda c: _espn(c, p, FIN, (1, 1), mueve=3 * H))
    assert (r["conflictos"], r["resultados"]) == (1, 0) and _guardado(bd, p) == (FIN, (2, 1), "football_data_csv", True, 0, 1)
    assert _llega_despues(bd, otra, lambda c: _espn(c, q, FIN, (1, 1)), lambda c: _proveedor(c, q, "football_data_csv", FIN, (2, 1))) == "conflicto"
    assert _guardado(bd, q) == (FIN, (1, 1), "espn", True, 0, 1)


def test_cancelar_un_duplicado_y_dar_su_resultado_a_la_vez(bd, otra):
    p, q = _partido(bd), _partido(bd)
    bd.commit()
    assert _llega_despues(bd, otra, lambda c: _proveedor(c, p, "football_data_csv", FIN, (2, 1)), lambda c: repo.cancelar_duplicado(c, p["id"])) is False
    assert _llega_despues(bd, otra, lambda c: repo.cancelar_duplicado(c, q["id"]), lambda c: _proveedor(c, q, "football_data_csv", FIN, (2, 1))) == "resultado"
    assert _guardado(bd, p) == _guardado(bd, q) == (FIN, (2, 1), "football_data_csv", True, 0, 0)


class _Intercala:
    """La conexión de siempre, con otro escritor que confirma `entre` la lectura del partido y la primera escritura del marcador."""

    def __init__(self, conn, entre):
        self.conn, self.entre = conn, entre

    def __getattr__(self, nombre):
        return getattr(self.conn, nombre)

    def execute(self, sql, *args):
        if self.entre and re.search(r"UPDATE partidos SET.*resultado_confirmado = ", sql, re.S):
            self.entre, entre = None, self.entre
            entre()
        return self.conn.execute(sql, *args)


@pytest.mark.parametrize("habia,trae,otro,dice,queda", [
    (NADA, (2, 1), ("football_data_csv", "equivalente", (2, 1)), "sin_cambios", (FIN, (2, 1), "football_data_csv", True, 0, 0)),
    (NADA, (0, 1), ("football_data_csv", "equivalente", (2, 1)), "conflicto", (FIN, (2, 1), "football_data_csv", True, 0, 1)),
    (NADA, (2, 1), ("thesportsdb", "no_equivalente", (2, 1)), "confirmado", (FIN, (2, 1), "thesportsdb", True, 0, 0)),
    (NADA, (2, 1), None, "resultado", (FIN, (2, 1), "api_football", True, 0, 0)),
    (TSDB, (2, 1), ("football_data_csv", "equivalente", (2, 1)), "sin_cambios", (FIN, (2, 1), "thesportsdb", True, 0, 0)),
    (TSDB, (2, 1), ("odds_api", "persona", (0, 1)), "conflicto", (FIN, (0, 1), "odds_api", True, 0, 1)),
    (TSDB, (2, 1), ("thesportsdb", "directo", (0, 1)), "conflicto", (FIN, (0, 1), "thesportsdb", False, 0, 1)),
], ids=["mismo_marcador", "otro_marcador", "sin_confirmar", "se_cancelo", "ya_confirmado", "una_persona_lo_cambio", "cambio_sin_confirmarse"])
def test_el_partido_cambia_entre_la_lectura_y_la_escritura(bd, otra, habia, trae, otro, dice, queda):
    p = _partido(bd, *habia)
    bd.commit()
    otra.execute("SET lock_timeout = '2s'")

    def escribir():
        if otro and otro[1] == "directo":
            otra.execute("UPDATE partidos SET goles_local = %s, goles_visitante = %s WHERE id = %s", (*otro[2], p["id"]))
        elif otro:
            repo.aplicar_resultado(otra, dict(otra.execute("SELECT * FROM partidos WHERE id = %s", (p["id"],)).fetchone()), otro[2], otro[0], otro[1])
        else:
            repo.marcar_estado(otra, p["id"], "cancelado")
        otra.commit()
    c = _Intercala(bd, escribir)
    assert _proveedor(c, p, "api_football", FIN, trae) == dice and c.entre is None
    assert _guardado(bd, p) == queda


# ------------------------------------------------------------------ registrar un conflicto no retiene el partido
@pytest.mark.parametrize("otra_vez", ["espn", "proveedor", "otro_proveedor"])
def test_quien_resuelve_un_conflicto_no_espera_a_la_corrida(bd, otra, monkeypatch, otra_vez):
    """La corrida vuelve a traer un marcador distinto y sigue con otras ligas sin confirmar."""
    from golmodel.api import main
    monkeypatch.setattr(main, "_anotar", lambda *a, **k: None)
    p = _partido(bd, *CSV)

    def corrida(fuente):
        if fuente == "espn":
            assert _espn(bd, p, FIN, (1, 1))["conflictos"] == 1
        else:
            assert _proveedor(bd, p, fuente, FIN, (1, 1)) == "conflicto"
    corrida("espn" if otra_vez == "espn" else "api_football")
    cid = bd.execute("SELECT id FROM conflictos_datos WHERE partido_id = %s", (p["id"],)).fetchone()["id"]
    bd.commit()
    corrida({"espn": "espn", "proveedor": "api_football", "otro_proveedor": "odds_api"}[otra_vez])
    otra.execute("SET lock_timeout = '2s'")
    assert main.post_conflicto(cid, main.ResolverConflicto(correcto="nuevo"), None, otra) == {"ok": True}
    otra.commit()
    bd.commit()
    assert _guardado(bd, p) == (FIN, (1, 1), "espn" if otra_vez == "espn" else "api_football", True, 0, int(otra_vez == "otro_proveedor"))


def test_dos_que_registran_conflictos_en_orden_contrario_no_se_estorban(bd, otra):
    p, q = _partido(bd, *CSV), _partido(bd, *CSV)
    bd.commit()
    for c in (bd, otra):
        c.execute("SET lock_timeout = '2s'")
    for c, x, fuente in ((bd, p, "api_football"), (otra, q, "odds_api"), (bd, q, "api_football"), (otra, p, "odds_api")):
        assert _proveedor(c, x, fuente, FIN, (0, 1)) == "conflicto"
    bd.commit()
    otra.commit()
    assert _guardado(bd, p) == _guardado(bd, q) == (FIN, (2, 1), "football_data_csv", True, 0, 2)


@pytest.mark.parametrize("goles,dice", [((0, 1), "conflicto"), ((2, 1), "sin_cambios")])
def test_quien_llega_tarde_y_no_guarda_nada_suelta_el_partido(bd, otra, goles, dice):
    p = _partido(bd)
    bd.commit()
    assert _llega_despues(bd, otra, lambda c: _proveedor(c, p, "football_data_csv", FIN, (2, 1)),
                          lambda c: _proveedor(c, p, "api_football", FIN, goles), confirma=False) == dice
    assert bd.execute("SELECT id FROM partidos WHERE id = %s FOR NO KEY UPDATE NOWAIT", (p["id"],)).fetchone()["id"] == p["id"]
