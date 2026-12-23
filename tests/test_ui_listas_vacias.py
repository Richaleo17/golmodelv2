"""Una lista vacía no rompe Streamlit: si un filtro, una búsqueda o un día dejan algo sin filas, eso se omite y el resto de la vista sigue.

La base trae a la vez todo lo que se pinta: oportunidades, picks (abierto, de un partido pospuesto y liquidado con CLV), parlays, boletos
registrados y cuotas capturadas por la API. Cada vista se abre como administrador y como lector."""
from __future__ import annotations

import itertools
import json
from datetime import timedelta

import pandas as pd
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from golmodel import db, repositorio as repo  # noqa: E402
from golmodel.api import main  # noqa: E402
from golmodel.integracion import benchmark as bm  # noqa: E402
from golmodel.modelos.mercados import GRUPO_DE, GRUPOS  # noqa: E402
from golmodel.servicios.liquidacion import liquidar  # noqa: E402
from tests.impuestos import paga  # noqa: E402
from tests.test_integracion import JORNADA  # noqa: E402
from tests.test_integracion_benchmark import _ticket_con_partidos_reales  # noqa: E402
from tests.test_ui_paridad import (VISTAS, _controles, _correr, _elegir_dia, _entrar, _filtro_ligas, _get, _huella,  # noqa: E402
                                   _metrica, _mover_todo, _tablas_de_picks, _tarjetas, rol)  # noqa: F401
from tests.test_ui_smoke import _textos, bd, cadenas, cargado, cfg, dsn, entorno, mundo, poblada  # noqa: E402,F401

OPORTUNIDADES = "#### 💡 Oportunidades del día"
SIN_PARTIDOS, SIN_ANALISIS = 1, 2                                                           # días después de HOY


@pytest.fixture(scope="module")
def completa(bd, cfg, mundo):  # noqa: F811
    """Llena el día. Es la base de este archivo: nada de esto se puede borrar después."""
    from fastapi.testclient import TestClient
    momento = pd.Timestamp(JORNADA).to_pydatetime() - timedelta(hours=3)      # con los partidos por jugar
    hoy = pd.Timestamp(JORNADA).tz_convert("America/Mexico_City").date()
    with pytest.MonkeyPatch.context() as mp, db.conectar(bd) as c:
        for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD"):
            mp.delenv(v, raising=False)
        mp.setenv("UI_BIND", "127.0.0.1")
        main._servicio = main.Servicio(cfg, cadenas(mundo, cfg), dsn=bd, reloj=lambda: momento)
        cli = TestClient(main.app)
        dia = cli.get(f"/dia/{hoy}").json()
        con_pick, libres = [p for p in dia if p["picks"]], [p for p in dia if not p["picks"]]
        assert len(con_pick) == 3 and len(libres) >= 3

        # cuotas de la casa: una con valor (15 % neto), una marginal (2 % neto) y un SGP
        p_local = {p["partido_id"]: next(m["p_adj"] for m in p["mercados"] if m["seleccion"] == "1X2:1") for p in libres}
        con_valor, marginal = sorted(p_local, key=p_local.get)[-2:]
        items = [{"partido_id": con_valor, "seleccion": "1X2:1", "cuota": round(paga(1.15 / p_local[con_valor]), 3)},
                 {"partido_id": marginal, "seleccion": "1X2:1", "cuota": round(paga(1.02 / p_local[marginal]), 3)}]
        assert cli.post("/cuotas/manual/lote", json={"items": items}).status_code == 201
        assert cli.post("/cuotas/manual", json={"partido_id": con_valor, "seleccion": "1X2:1", "seleccion_b": "OU:2.5:over",
                                                "cuota": 3.1}).status_code == 201
        main._servicio = None

        # picks: uno sigue abierto, otro es de un partido pospuesto y otro se liquida con su cuota de cierre
        pospuesto, jugado = con_pick[0]["partido_id"], con_pick[1]["partido_id"]
        c.execute("UPDATE partidos SET estado = 'pospuesto' WHERE id = %s", (pospuesto,))
        c.execute("""UPDATE partidos SET estado = 'finalizado', goles_local = 2, goles_visitante = 1, resultado_confirmado = true
                     WHERE id = %s""", (jugado,))
        cierre = [(s, 2.0 if len(GRUPOS[g]) == 2 else 2.9) for g in {GRUPO_DE[k["seleccion"]] for k in con_pick[1]["picks"]} for s in GRUPOS[g]]
        for casa in ("pinnacle", con_pick[1]["picks"][0]["casa"]):
            repo.insertar_cuotas(c, jugado, repo.casa_id(c, casa), cierre, "cierre", "odds_api", momento)
        assert liquidar(c, cfg, momento)["picks"] == 1

        # parlays: el ticket V3 y uno de los anteriores; boletos registrados; un conflicto entre fuentes
        bm.persistir(c, _ticket_con_partidos_reales(c, hoy))
        pid = c.execute("""INSERT INTO parlays_sugeridos (origen, version_id, dia, ranking, n_bloques, p_parlay, cuota_combinada, cuota_justa, ev,
                                                          log_crecimiento, kelly_completo, stake_u, config_hash)
                           SELECT 'paper', max(id), %s, 1, 3, 0.2, 5.5, 5.0, 0.1, 0.01, 0.02, 0.5, 'prueba' FROM versiones_modelo RETURNING id""",
                        (hoy,)).fetchone()["id"]
        for i, p in enumerate(libres[:3], start=1):
            c.execute("""INSERT INTO parlay_bloques (parlay_id, origen, orden, partido_id, prediccion_id, tipo, seleccion_a, p_modelo, p_adj, cuota,
                                                     cuota_id, ev, crs_total, crs_alerta)
                         SELECT %s, 'paper', %s, pr.partido_id, pr.id, 'simple', q.seleccion, 0.6, 0.6, q.cuota, q.id, 0.05, pr.crs_total, pr.crs_alerta
                         FROM predicciones pr JOIN cuotas q ON q.partido_id = pr.partido_id AND q.seleccion = 'OU:2.5:over'
                         WHERE pr.id = %s ORDER BY q.id LIMIT 1""", (pid, i, p["prediccion"]["id"]))
        c.execute("""INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma)
                     VALUES (%s, %s, 'actualizar_todo', 'boletos', 'Boleto de prueba', 1, 0.5, %s, 'prueba')""",
                  (hoy, momento, json.dumps([{"partido_id": con_valor, "jugada": "Gana local", "p": 0.5}])))
        c.execute("""INSERT INTO conflictos_datos (partido_id, campo, valor_actual, valor_nuevo, fuente_nueva)
                     SELECT min(id), 'resultado', '1-0', '1-1', 'espn' FROM partidos""")

        # otras ligas sin predicción: dos hoy y una pasado mañana; mañana no hay partidos
        for liga, dias in (("LL", 0), ("SA", 0), ("LL", SIN_ANALISIS)):
            local, visita = (c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id", (f"{x}-{liga}-{dias}",)).fetchone()["id"]
                             for x in ("Local", "Visita"))
            c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                         SELECT id, '2026', %s, %s, %s FROM ligas WHERE codigo = %s""", (momento + timedelta(days=dias), local, visita, liga))


def test_la_base_trae_de_todo(completa, entorno):  # noqa: F811
    dia = _get("dia")
    clases = {m.get("clasificacion") for p in dia for m in p["mercados"]}
    assert {"valor", "marginal"} <= clases
    assert sorted((k["abierto"], k["resultado"] is None) for p in dia for k in p["picks"]) == [(False, False), (True, True), (True, True)]
    assert {p["fuente"] for p in _get("parlays")} == {"v2", "v3"}
    assert {p["liga"] for p in _get("panel")["partidos"]} == {"EPL", "LL", "SA"} and _get("panel")["valor"]


# ------------------------------------------------------------------ «Análisis»: la gráfica de oportunidades y lo que va debajo

def _encabezados(at: AppTest) -> list[str]:
    return [m.value for m in at.markdown if m.value.startswith("##")]


def _graficas_ev(at: AppTest) -> int:
    return sum("Valor esperado (EV)" in g.proto.spec for g in at.get("vega_lite_chart"))


@pytest.mark.parametrize("elegidas", [[], ["LL"], ["LL", "SA"]], ids=["ninguna", "otra", "otras"])
def test_sin_oportunidades_a_la_vista_queda_el_resto_del_analisis(completa, rol, elegidas):  # noqa: F811
    at = _entrar(rol, 2)
    antes, cifras = _encabezados(at), [(m.label, m.value) for m in at.metric]
    assert OPORTUNIDADES in antes and _graficas_ev(at) == 1

    at = _correr(_filtro_ligas(at).set_value(elegidas))
    assert _encabezados(at) == [x for x in antes if x != OPORTUNIDADES] and _graficas_ev(at) == 0
    assert [(m.label, m.value) for m in at.metric] == cifras                                # las cifras son del día, no del filtro
    assert sum('<div class="equipos">' in m.value for m in at.markdown) == len(elegidas)
    assert "#### 🚫 Picks de partidos fuera del conteo" in antes and len(_tablas_de_picks(at)) == 1
    at = _correr(next(b for b in at.button if b.label == "Generar resumen del día").click())
    assert len(at.code) == 1 and "resumen del" in at.code[0].value

    at = _correr(_filtro_ligas(at).set_value(["EPL", *elegidas]))                           # vuelve en cuanto hay algo que mostrar
    assert _encabezados(at) == antes and _graficas_ev(at) == 1


# ------------------------------------------------------------------ lo que no descuenta impuestos lo dice

def _vista(rol: str, vista: str) -> tuple[AppTest, str]:
    at = _entrar(rol, *VISTAS[vista])
    return at, _textos(at)


def test_la_tabla_de_picks_dice_que_cifras_no_descuentan_impuestos(completa, rol):  # noqa: F811
    at, textos = _vista(rol, "analisis")
    tablas = _tablas_de_picks(at)
    assert tablas and all({"EV al registrar", "Ganancia antes de impuestos (u)"} <= set(t.columns) for t in tablas)
    assert not any({"EV", "Ganancia (u)"} & set(t.columns) for t in tablas)
    assert textos.count("Los picks registrados antes de descontar impuestos llevan su EV y su stake sin descontarlos") == len(tablas)
    at = _correr(next(b for b in at.button if b.label == "Generar resumen del día").click())
    assert "los registrados antes de descontar impuestos llevan su stake sin descontarlos" in at.code[0].value


def test_los_parlays_dicen_que_van_antes_de_impuestos(completa, rol):  # noqa: F811
    at, textos = _vista(rol, "parlay")
    metricas = [m for m in at.metric if m.label == "EV antes de impuestos"]
    assert len(metricas) == 2 and not any(m.label == "EV" for m in at.metric)                # el Ticket V3 y uno de los anteriores
    assert all("antes de impuestos" in m.help for m in at.metric if m.label in ("Cuota justa", "Stake"))
    assert "El EV y el stake de este parlay están calculados antes de impuestos." in textos


def test_el_clv_y_la_guia_no_prometen_ganancias_netas(completa, rol):  # noqa: F811
    at, _ = _vista(rol, "clv")
    graficas = b"".join(g.proto.SerializeToString() for g in at.get("vega_lite_chart"))        # el nombre de cada línea va en los datos
    assert b"Ganancia antes de impuestos (u)" in graficas and b"Ganancia acumulada" not in graficas
    resumen = next(t.value for t in at.dataframe if "n_picks" in t.value.columns)
    assert "ganancia antes de impuestos (u)" in resumen.columns and "ganancia_u" not in resumen.columns
    _, guia = _vista(rol, "guia")
    assert "«antes de impuestos»: Ticket V3 y demás parlays, soñadoras y ganancia de lo ya liquidado" in guia


# ------------------------------------------------------------------ todas las vistas, con cada filtro y en cada día

def _valores(w) -> list:
    """Lo que se puede poner en un control, incluido lo que deja la lista vacía."""
    if w.type == "multiselect":
        return [list(w.value), []] + ([w.value[1:]] if w.value[1:] else [])                 # todas, ninguna y todas menos la primera (EPL)
    if w.type in ("toggle", "checkbox"):
        return [False, True]
    if w.type in ("selectbox", "radio"):
        return list(w.options)
    if w.type == "number_input":
        return [w.min, w.max]
    return ["", "sin coincidencias"]


def _fijo(at: AppTest) -> dict:
    """Lo que no depende de los filtros: secciones, cifras del día y botones."""
    return {"secciones": [x for x in _encabezados(at) if x != OPORTUNIDADES], "cifras": [(m.label, m.value) for m in at.metric],
            "botones": [b.label for b in at.button]}


@pytest.mark.parametrize("vista", VISTAS)
def test_ningun_filtro_quita_el_resto_de_la_vista(completa, rol, vista):  # noqa: F811
    at = _entrar(rol, *VISTAS[vista])
    for dias in (0, SIN_PARTIDOS, SIN_ANALISIS):
        at = _elegir_dia(at, dias)
        fijo, controles = _fijo(at), _controles(at)
        for combinacion in itertools.product(*map(_valores, controles)):
            for w, valor in zip(_controles(at), combinacion, strict=True):
                w.set_value(valor)
            at = _correr(at)
            assert _fijo(at) == fijo, (dias, combinacion)


@pytest.mark.parametrize("vista", ["diario", "que_meter", "analisis"])                      # las que filtran los datos del día
def test_cada_dia_se_ve_completo_despues_de_vaciar_otro(completa, rol, vista):  # noqa: F811
    recorrido = (0, SIN_ANALISIS, 0)
    nueva = {i: _huella(_elegir_dia(_entrar(rol, *VISTAS[vista]), i)) for i in set(recorrido)}
    at = _entrar(rol, *VISTAS[vista])
    for i in recorrido:
        at = _elegir_dia(at, i)
        assert _huella(at) == nueva[i], i
        at = _mover_todo(at)


def test_diario_sin_coincidencias_lo_dice_y_conserva_las_cifras(completa, rol):  # noqa: F811
    at = _entrar(rol)
    assert _tarjetas(at) == int(_metrica(at, "Partidos")) > 0
    at.text_input[0].set_value("sin coincidencias")
    at = _correr(at)
    assert _tarjetas(at) == 0 and int(_metrica(at, "Partidos")) > 0
    assert any("No hay partidos de «sin coincidencias»" in w.value for w in at.warning)


@pytest.mark.parametrize("dias", [0, SIN_PARTIDOS])
def test_revisar_cuotas_sin_nada_reconocido_muestra_cada_linea(completa, rol, dias):  # noqa: F811
    at = _elegir_dia(_entrar(rol, 3, 1), dias)
    if rol == "lector":
        assert not at.text_area and not [b for b in at.button if "Revisar" in b.label]
        return
    at.text_area[0].set_value("Uno - Otro 2.10 3.20 3.40\nsin cuotas")
    at = _correr(next(b for b in at.button if b.label == "🔍 Revisar sin guardar").click())
    assert list(at.dataframe[0].value["Línea"]) == ["Uno - Otro 2.10 3.20 3.40", "sin cuotas"]
    assert set(at.dataframe[0].value["Partido reconocido"]) == {"—"}
