"""Las dos pantallas dicen lo mismo: la misma probabilidad, los mismos partidos del día y la misma marca de valor.

La tarjeta «Gana» de Streamlit se compara con el mosaico «Ganador» de la PWA, y «Análisis» (/dia) con el Diario (/panel). Además, los picks
y la exposición de Streamlit se comparan con lo que cuenta el motor, y cada día se compara con una sesión nueva en ese mismo día."""
from __future__ import annotations

import html
import json
import os
import re
import uuid
from datetime import date, timedelta

import httpx
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from golmodel import db, repositorio as repo  # noqa: E402
from golmodel.api import main  # noqa: E402
from golmodel.servicios import calibracion_kpi, prediccion, sugerencias, vistas  # noqa: E402
from golmodel.servicios.liquidacion import liquidar  # noqa: E402
from tests.test_pwa_sin_navegador import app as en_la_pwa  # noqa: E402
from tests.test_ui_smoke import (APP, bd, cadenas, cargado, cfg, dsn, entorno, mundo, poblada)  # noqa: E402,F401


def test_gana_de_streamlit_igual_que_pwa(entorno, monkeypatch):  # noqa: F811
    subrama = {"version": 21, "a": 0.349, "b": 1.022, "estado": "activa"}
    monkeypatch.setattr(calibracion_kpi, "vigentes", lambda *a, **k: {"Ganador": dict(subrama)})
    pan = httpx.request("GET", f"http://localhost:8000/panel/{os.environ['GOLMODEL_FECHA']}").json()
    # la PWA pinta mercados[clave=ganador].p (web/app.js, función `mosaico`)
    pwa = {f"{p['local']} vs {p['visitante']}": f"{next(m for m in p['mercados'] if m['clave'] == 'ganador')['p']:.0%}"
           for p in pan["partidos"] if p["prediccion"]}
    assert pwa

    at = AppTest.from_file(APP, default_timeout=60).run(timeout=60)                       # abre en «Diario»
    assert not at.exception, [e.value for e in at.exception]
    streamlit = {}
    for t in (m.value for m in at.markdown if m.value.startswith('<div class="mc">')):
        gana = re.search(r'>GANA<.*?class="pct"[^>]*>(\d+%)<', t, re.S)
        if gana:
            streamlit[html.unescape(re.search(r'class="mc-eq">(.*?)</div>', t).group(1))] = gana.group(1)
    assert streamlit == pwa


def _get(ruta: str) -> dict | list:
    return httpx.request("GET", f"http://localhost:8000/{ruta}/{os.environ['GOLMODEL_FECHA']}").json()


def _abrir(seccion: int) -> AppTest:
    """Abre la app y pasa a la sección indicada (1 = «Qué meter», 2 = «Análisis»)."""
    at = AppTest.from_file(APP, default_timeout=60).run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    nav = next(r for r in at.radio if r.key == "nav")
    at = nav.set_value(nav.options[seccion]).run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    return at


# ------------------------------------------------------------------ mismos partidos

@pytest.fixture
def con_estado(bd):  # noqa: F811
    """Cambia el estado de un partido y lo devuelve a como estaba (la base se comparte en el módulo)."""
    previos = {}
    poner = "UPDATE partidos SET estado = %s, goles_local = %s, goles_visitante = %s WHERE id = %s"

    def cambiar(pid: int, estado: str) -> None:
        with db.conectar(bd) as c:
            f = c.execute("SELECT estado, goles_local, goles_visitante FROM partidos WHERE id = %s", (pid,)).fetchone()
            previos.setdefault(pid, (f["estado"], f["goles_local"], f["goles_visitante"]))
            goles = (1, 0) if estado == "finalizado" else (None, None)
            c.execute(poner, (estado, *goles, pid))
    yield cambiar
    with db.conectar(bd) as c:
        for pid, fila in previos.items():
            c.execute(poner, (*fila, pid))


@pytest.mark.parametrize("estado", ["cancelado", "abandonado", "pospuesto"])
def test_dia_y_analisis_no_muestran_cancelados(entorno, con_estado, estado):  # noqa: F811
    antes = _get("dia")
    fuera = next(p for p in antes if p["prediccion"] and not p["picks"])                     # los que tienen picks, más abajo
    con_estado(fuera["partido_id"], estado)

    dia, pan = _get("dia"), _get("panel")
    assert {p["partido_id"] for p in dia} == {p["partido_id"] for p in antes} - {fuera["partido_id"]}
    assert {p["partido_id"] for p in dia} == {p["partido_id"] for p in pan["partidos"]}      # /dia y /panel, los mismos
    titulo = f"{fuera['local']} vs {fuera['visitante']}"
    assert titulo not in _get("resumen")["texto"]

    at = _abrir(2)
    assert next(m.value for m in at.metric if m.label == "Partidos") == str(len(pan["partidos"]))
    tarjetas = [m.value for m in at.markdown if '<div class="equipos">' in m.value]
    assert len(tarjetas) == len(pan["partidos"])
    assert not any(f'{fuera["local"]}<br><small>vs</small> {fuera["visitante"]}' in t for t in tarjetas)


@pytest.mark.parametrize("estado", ["programado", "en_juego", "finalizado"])
def test_dia_conserva_los_partidos_que_si_se_juegan(entorno, con_estado, estado):  # noqa: F811
    pid = _get("dia")[0]["partido_id"]
    con_estado(pid, estado)
    assert pid in {p["partido_id"] for p in _get("dia")} & {p["partido_id"] for p in _get("panel")["partidos"]}


# ------------------------------------------------------------------ picks y exposición: lo mismo que cuenta el motor

NO_SE_JUEGA = ("cancelado", "abandonado", "pospuesto")


def _motor(c, d: date) -> dict[int, float]:
    """Picks que el motor da por abiertos en el día (los que se revalúan) y su stake."""
    return {k["id"]: float(k["stake_u"]) for k in prediccion._picks_abiertos(c, d) if k["ultimo"] not in prediccion.EVENTOS_CIERRAN}


def _abiertos(dia: list[dict]) -> dict[int, float]:
    return {k["id"]: float(k["stake_u"]) for p in dia for k in p["picks"] if k["abierto"]}


def _exposicion(c, dia: list[dict]) -> str:
    """El tope ya ocupado según el motor, como lo escribe la pantalla. La vista da ese total y dice qué picks lo forman."""
    usado = prediccion.stake_comprometido(c, _hoy())
    assert {p["exposicion_dia_u"] for p in dia} == {usado}
    assert usado == sum(float(k["stake_u"]) for p in dia for k in p["picks"] if k["en_tope"])
    return f"{usado:.1f} u"


def _hoy() -> date:
    return date.fromisoformat(os.environ["GOLMODEL_FECHA"])


def _metrica(at: AppTest, etiqueta: str) -> str:
    return next(m.value for m in at.metric if m.label == etiqueta)


def _tablas_de_picks(at: AppTest) -> list:
    return [t.value for t in at.dataframe if "Stake (u)" in t.value.columns]


@pytest.mark.parametrize("estado", ["programado", *NO_SE_JUEGA])
def test_un_pick_abierto_se_ve_y_cuenta_como_en_el_motor(entorno, bd, con_estado, estado):  # noqa: F811
    con_pick = next(p for p in _get("dia") if p["picks"])
    con_estado(con_pick["partido_id"], estado)
    with db.conectar(bd) as c:
        motor = _motor(c, _hoy())
    assert len(motor) == 3 and sum(motor.values()) == 5.0                                   # el cambio de estado no cierra ninguno

    dia, pan = _get("dia"), _get("panel")
    assert _abiertos(dia) == motor
    with db.conectar(bd) as c:
        assert _exposicion(c, dia) == "5.0 u"
    item = next(p for p in dia if p["partido_id"] == con_pick["partido_id"])
    assert item["estado"] == estado and item["fuera_del_conteo"] == (None if estado == "programado" else estado)
    assert {p["partido_id"] for p in dia if not p["fuera_del_conteo"]} == {p["partido_id"] for p in pan["partidos"]}
    if estado != "programado":                                                              # solo sus picks: ni mercados ni oportunidad
        assert item["mercados"] == [] and not item.get("mejor")

    lineas = _get("resumen")["texto"].splitlines()
    assert sum(x.startswith("  PICK ") for x in lineas) == 3
    titulo = next(i for i, x in enumerate(lineas) if f"{item['local']} vs {item['visitante']}" in x)
    assert (estado.upper() in lineas[titulo]) is (estado != "programado")

    at = _abrir(2)
    assert _metrica(at, "Partidos") == str(len(pan["partidos"]))
    assert _metrica(at, "Picks registrados") == "3" and _metrica(at, "Exposición") == "5.0 u"
    assert len(_tablas_de_picks(at)) == 3
    marcados = [m.value for m in at.markdown if item["local"] in m.value and item["visitante"] in m.value and estado.upper() in m.value]
    assert len(marcados) == (0 if estado == "programado" else 1)


def test_el_pick_de_un_partido_fuera_del_conteo_se_ve_aunque_no_quede_ninguno(entorno, bd, con_estado):  # noqa: F811
    for p in _get("dia"):
        con_estado(p["partido_id"], "pospuesto")
    assert _get("panel")["partidos"] == []
    at = _abrir(2)
    assert _metrica(at, "Partidos") == "0" and _metrica(at, "Exposición") == "5.0 u"
    assert len(_tablas_de_picks(at)) == 3


@pytest.fixture
def sin_guardar(bd):  # noqa: F811
    """Conexión para lo que no se puede borrar después (liquidaciones y eventos de un pick): nunca se confirma."""
    c = db.conectar(bd)
    yield c
    c.rollback()
    c.close()


def _dia_de(c) -> list[dict]:
    s = main._servicio
    return vistas.dia(c, s.cfg, _hoy(), s.reloj())


@pytest.mark.parametrize("estado", NO_SE_JUEGA)
def test_tras_liquidar_la_exposicion_sigue_siendo_la_del_motor(entorno, sin_guardar, monkeypatch, estado):  # noqa: F811
    c = sin_guardar
    pid = next(p["partido_id"] for p in _dia_de(c) if p["picks"])
    c.execute("UPDATE partidos SET estado = %s WHERE id = %s", (estado, pid))
    c.execute("INSERT INTO pick_eventos (pick_id, tipo) SELECT id, 'cuota_no_vigente' FROM picks WHERE partido_id = %s", (pid,))
    antes = _motor(c, _hoy())
    liquidar(c, main._servicio.cfg, main._servicio.reloj())
    motor = _motor(c, _hoy())
    assert (motor == antes) is (estado == "pospuesto")                                      # un pospuesto no se liquida

    dia = _dia_de(c)
    assert _abiertos(dia) == motor
    pick = next(p for p in dia if p["partido_id"] == pid)["picks"][0]                        # el pick no desaparece: se ve cómo quedó
    assert pick["resultado"] == (None if estado == "pospuesto" else "nulo")
    texto = vistas.resumen_texto(c, main._servicio.cfg, _hoy(), main._servicio.reloj())
    assert sum("  PICK " in x for x in texto.splitlines()) == 3
    assert ("liquidado nulo" in texto) is (estado != "pospuesto")

    monkeypatch.setattr(vistas, "dia", lambda *a, **k: dia)
    at = _abrir(2)
    assert _metrica(at, "Exposición") == _exposicion(c, dia) == "5.0 u" and _metrica(at, "Picks registrados") == "3"     # liquidado o no


@pytest.mark.parametrize("evento", ["valor_perdido", "anulado", "descartado_usuario", "cuota_no_vigente", "cuota_vigente", "apostado_real"])
def test_cada_evento_abre_o_cierra_el_pick_igual_que_en_el_motor(entorno, sin_guardar, monkeypatch, evento):  # noqa: F811
    c = sin_guardar
    pick = next(k for p in _dia_de(c) for k in p["picks"])
    c.execute("INSERT INTO pick_eventos (pick_id, tipo) VALUES (%s, %s)", (pick["id"], evento))
    motor, dia = _motor(c, _hoy()), _dia_de(c)
    assert _abiertos(dia) == motor
    assert (pick["id"] in motor) is (evento not in prediccion.EVENTOS_CIERRAN)
    monkeypatch.setattr(vistas, "dia", lambda *a, **k: dia)
    libera = evento in ("anulado", "descartado_usuario")                                    # que pierda valor no lo saca del tope
    esperado = f"{5.0 - (float(pick['stake_u']) if libera else 0.0):.1f} u"
    at = _abrir(2)
    assert _metrica(at, "Exposición") == _exposicion(c, dia) == esperado
    assert evento in {x for t in _tablas_de_picks(at) for x in t["Estado"]}


def test_los_picks_de_una_liga_desactivada_cuentan_como_en_el_motor(entorno, sin_guardar):  # noqa: F811
    c = sin_guardar
    c.execute("UPDATE ligas SET activa = false WHERE codigo = 'EPL'")
    dia = _dia_de(c)
    assert len(dia) == 3 and {p["fuera_del_conteo"] for p in dia} == {"liga desactivada"}
    assert _abiertos(dia) == _motor(c, _hoy())
    assert _exposicion(c, dia) == "5.0 u"


# ------------------------------------------------------------------ partidos de la misma hora: siempre en el mismo orden

PLANES = ((), ("enable_seqscan",), ("enable_hashjoin",), ("enable_nestloop",), ("enable_hashjoin", "enable_nestloop"),
          ("enable_sort", "enable_indexscan", "enable_indexonlyscan", "enable_bitmapscan"))


def _con_cada_plan(c, leer) -> list:
    """Lo que se lee con varios planes de consulta: el orden no puede depender del que elija PostgreSQL."""
    salidas = []
    for apagados in PLANES:
        for x in apagados:
            c.execute(f"SET LOCAL {x} = off")
        salidas.append(leer())
        for x in apagados:
            c.execute(f"SET LOCAL {x} = on")
    return salidas


def test_los_partidos_de_la_misma_hora_salen_como_en_el_diario(entorno, sin_guardar):  # noqa: F811
    c, s = sin_guardar, main._servicio
    d = _hoy() + timedelta(days=1)
    ids = [c.execute("SELECT nextval('partidos_id_seq') AS id").fetchone()["id"] for _ in range(11)]
    # Se guardan al revés de como deben salir: por liga y por local. Los tres últimos empatan en eso, y sus ids no van en orden ni al derecho
    # ni al revés.
    filas = [(liga, local) for liga in ("SA", "MLS", "BR1") for local in ("Zeta", "Medio", "Alfa")] + 2 * [("BR1", "Alfa")]
    ids[8:] = ids[9], ids[10], ids[8]
    esperado = sorted(ids[8:]) + ids[7::-1]
    equipo = "INSERT INTO equipos (nombre, pais) VALUES (%s, %s) ON CONFLICT (nombre, pais) DO UPDATE SET pais = excluded.pais RETURNING id"
    for pid, (liga, local) in zip(ids, filas, strict=True):
        par = [c.execute(equipo, (nombre, liga)).fetchone()["id"] for nombre in (local, f"Visita {pid}")]
        c.execute("""INSERT INTO partidos (id, liga_id, temporada, inicio, local_id, visitante_id)
                     SELECT %s, l.id, '2026', (SELECT max(inicio) FROM partidos WHERE dia_mx(inicio) = %s) + interval '1 day', %s, %s
                     FROM ligas l WHERE l.codigo = %s""", (pid, _hoy(), *par, liga))

    dias = _con_cada_plan(c, lambda: vistas.dia(c, s.cfg, d, s.reloj()))
    assert [[p["partido_id"] for p in dia] for dia in dias] == [esperado] * len(PLANES)
    pan = sugerencias.panel(c, s.cfg, d, s.reloj())["partidos"]
    assert [(p["liga"], p["local"]) for p in dias[0]] == [(p["liga"], p["local"]) for p in pan] == filas[::-1]


def test_la_serie_de_clv_tiene_un_solo_orden(entorno, sin_guardar):  # noqa: F811
    c = sin_guardar
    copia = [f["column_name"] for f in c.execute("""SELECT column_name FROM information_schema.columns
             WHERE table_schema = 'golmodel' AND table_name = 'picks' ORDER BY ordinal_position""")]
    cambia = {"id": "nextval('picks_id_seq')", "prediccion_id": "pr.id", "partido_id": "pr.partido_id", "seleccion": "'OU:2.5:over'",
              "crs_total": "pr.crs_total", "crs_alerta": "pr.crs_alerta",
              "cuota_id": "(SELECT max(q.id) FROM cuotas q WHERE q.partido_id = pr.partido_id AND q.seleccion = 'OU:2.5:over')"}
    c.execute("""INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                 SELECT pr.partido_id, k.casa_id, 'OU:2.5:over', k.cuota_sugerida, 'actual', 'odds_api', pr.info_hasta - interval '1 second', gen_random_uuid()
                 FROM predicciones pr CROSS JOIN (SELECT * FROM picks ORDER BY id LIMIT 1) k""")
    c.execute(f"""INSERT INTO picks ({', '.join(copia)}) SELECT {', '.join(cambia.get(x, f'k.{x}') for x in copia)}
                  FROM predicciones pr CROSS JOIN (SELECT * FROM picks ORDER BY id LIMIT 1) k
                  WHERE NOT EXISTS (SELECT 1 FROM picks o WHERE o.partido_id = pr.partido_id) ORDER BY pr.partido_id DESC""")
    c.execute("""INSERT INTO pick_liquidaciones (pick_id, resultado, ganancia_u, cuota_cierre, fuente_cierre, clv_log, clv_ev, sin_clv)
                 SELECT id, 'gana', 1, 1.9, 'snapshot', 0.01, 0.01 * id, false FROM picks""")
    series = _con_cada_plan(c, lambda: vistas.clv(c, main._servicio.cfg)["serie"])
    assert len(series[0]) == 10 and len({x["inicio"] for x in series[0]}) == 1
    assert [[x["partido_id"] for x in serie] for serie in series] == [sorted(x["partido_id"] for x in series[0])] * len(PLANES)


# ------------------------------------------------------------------ el resumen pertenece a su día

def _con_resumen() -> AppTest:
    at = _abrir(2)
    at = next(b for b in at.button if b.label == "Generar resumen del día").click().run(timeout=60)
    assert len(at.code) == 1 and "resumen del" in at.code[0].value
    return at


def _elegir_dia(at: AppTest, i: int) -> AppTest:
    dias = next(r for r in at.radio if r.key == "dias")
    at = dias.set_value(dias.options[i]).run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_resumen_cambia_al_cambiar_de_dia(entorno):  # noqa: F811
    at = _con_resumen()
    assert at.run(timeout=60).code                                                         # el mismo día lo conserva
    at = _elegir_dia(at, 1)
    assert not at.code
    at = next(b for b in at.button if b.label == "Generar resumen del día").click().run(timeout=60)
    manana = date.fromisoformat(os.environ["GOLMODEL_FECHA"]) + timedelta(days=1)
    assert f"resumen del {manana:%d/%m/%Y}" in at.code[0].value


def test_resumen_se_quita_al_terminar_una_actualizacion(entorno, bd):  # noqa: F811
    at = _con_resumen()
    with db.conectar(bd) as c:
        eid = c.execute("SELECT max(id) AS id FROM ejecuciones WHERE estado <> 'en_curso'").fetchone()["id"]
    at.session_state["ejecucion"] = eid
    at = at.run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    assert not at.code


# ------------------------------------------------------------------ cada día abre como una sesión nueva

VARIAS = {1: ["LL"], 2: ["EPL", "LL", "SA"], 3: ["LL"]}                                     # días después de HOY -> liga de cada partido


@pytest.fixture
def agregar(bd):  # noqa: F811
    """Agrega partidos sin predicción y los quita al terminar (la base se comparte en el módulo)."""
    partidos, equipos = [], []

    def _agregar(liga: str, dias: int) -> int:
        with db.conectar(bd) as c:
            par = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id",
                             (f"{x}-{liga}-{uuid.uuid4().hex[:4]}",)).fetchone()["id"] for x in ("Local", "Visita")]
            equipos.extend(par)
            partidos.append(c.execute("""
                INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id)
                SELECT l.id, '2026', (SELECT max(inicio) FROM partidos WHERE dia_mx(inicio) = %s) + make_interval(days => %s), %s, %s
                FROM ligas l WHERE l.codigo = %s RETURNING id""", (_hoy(), dias, *par, liga)).fetchone()["id"])
        return partidos[-1]
    yield _agregar
    with db.conectar(bd) as c:
        c.execute("DELETE FROM partidos WHERE id = ANY(%s)", (partidos,))
        c.execute("DELETE FROM equipos WHERE id = ANY(%s)", (equipos,))


@pytest.fixture
def varios_dias(agregar):
    for dias, ligas in VARIAS.items():
        for liga in ligas:
            agregar(liga, dias)


CLAVES = {"admin": "clave-admin-1", "lector": "clave-lector-1"}


@pytest.fixture(params=["admin", "lector"])
def rol(request, entorno, monkeypatch):  # noqa: F811
    monkeypatch.setenv("APP_PASSWORD", CLAVES["admin"])
    monkeypatch.setenv("APP_VIEWER_PASSWORD", CLAVES["lector"])
    monkeypatch.setenv("APP_SECRET", "s" * 40)
    return request.param


def _correr(at: AppTest) -> AppTest:
    at = at.run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    return at


def _entrar(rol: str, seccion: int = 0, vista: int | None = None) -> AppTest:
    at = _correr(AppTest.from_file(APP, default_timeout=60))
    at.text_input[0].set_value(CLAVES[rol])
    at = _correr(next(b for b in at.button if b.label == "Entrar").click())
    if seccion:
        nav = at.radio(key="nav")
        at = _correr(nav.set_value(nav.options[seccion]))
    if vista is not None:
        sub = at.radio(key="subnav")
        at = _correr(sub.set_value(sub.options[vista]))
    assert any("Solo consulta" in m.value for m in at.markdown) is (rol == "lector")
    return at


def _tarjetas(at: AppTest) -> int:
    return sum(m.value.startswith('<div class="mc">') for m in at.markdown)


def _filtro_ligas(at: AppTest):
    return next(m for m in at.multiselect if m.label == "Ligas")


@pytest.mark.parametrize("recorrido", [(0, 1, 0, 2), (0, 2, 1, 2, 0), (2, 3, 1, 0)])
def test_cada_dia_del_diario_abre_con_todas_sus_ligas(rol, varios_dias, recorrido):
    ligas = {0: ["EPL"], **VARIAS}
    n = {0: 10, **{d: len(x) for d, x in VARIAS.items()}}
    at = _entrar(rol)
    for i in recorrido:
        at = _elegir_dia(at, i)
        assert (_metrica(at, "Partidos"), _tarjetas(at)) == (str(n[i]), n[i]), i
        assert sorted(_filtro_ligas(at).value) == ligas[i]


@pytest.mark.parametrize("seccion", [0, 2])
def test_una_liga_que_llega_en_el_mismo_dia_no_queda_oculta(entorno, agregar, seccion):  # noqa: F811
    at = _abrir(seccion)
    assert _filtro_ligas(at).value == ["EPL"]
    agregar("LL", 0)
    assert sorted(_filtro_ligas(_correr(at)).value) == ["EPL", "LL"]


@pytest.mark.parametrize("seccion", [0, 2])
def test_lo_elegido_se_conserva_en_el_mismo_dia(entorno, agregar, seccion):  # noqa: F811
    agregar("LL", 0)
    at = _abrir(seccion)
    at = _correr(_correr(_filtro_ligas(at).set_value(["LL"])))
    assert _filtro_ligas(at).value == ["LL"]
    assert sum('<div class="mc">' in m.value or '<div class="equipos">' in m.value for m in at.markdown) == 1


def _controles(at: AppTest) -> list:
    """Todo lo que se puede elegir o escribir en la vista, menos el día, la navegación y el formulario de captura."""
    todos = [*at.multiselect, *at.toggle, *at.checkbox, *at.selectbox, *at.text_input, *at.text_area, *at.number_input,
             *(r for r in at.radio if r.key not in ("dias", "nav", "subnav"))]
    return [w for w in todos if not w.form_id]


def _huella(at: AppTest) -> dict:
    """Lo que se ve: textos, cifras, tablas y el valor de cada control."""
    textos = {t: [e.value for e in getattr(at, t)] for t in ("markdown", "caption", "info", "warning", "error", "success", "code")}
    return textos | {"metric": [(m.label, m.value) for m in at.metric], "tablas": [t.value.to_csv() for t in at.dataframe],
                     "controles": [(w.type, w.label, w.value) for w in _controles(at)]}


def _mover_todo(at: AppTest) -> AppTest:
    """Cambia cada control de la vista y genera lo que se pueda generar."""
    for _ in range(2):                                                                      # la 2.ª vuelta alcanza lo que aparece con la 1.ª
        for w in _controles(at):
            if w.type == "multiselect":
                w.set_value([])
            elif w.type in ("toggle", "checkbox"):
                w.set_value(True)
            elif w.type in ("selectbox", "radio"):
                w.set_value(w.options[-1])
            elif w.type == "number_input":
                w.set_value(w.max)
            else:
                w.set_value("texto de otro día")
        at = _correr(at)
    for b in at.button:
        if b.label == "Generar resumen del día":
            at = _correr(b.click())
    return at


VISTAS = {"diario": (0, None), "que_meter": (1, None), "analisis": (2, None), "parlay": (3, 0), "capturar": (3, 1),
          "clv": (4, 0), "guia": (4, 1), "datos": (4, 2)}


@pytest.mark.parametrize("vista", VISTAS)
def test_cada_dia_se_ve_igual_que_en_una_sesion_nueva(rol, varios_dias, vista):
    con_controles = vista in ("diario", "que_meter", "analisis") or (vista, rol) == ("capturar", "admin")
    recorrido = (0, 1, 3, 0, 2, 0) if con_controles else (0, 2, 0)                          # 1 y 3 tienen las mismas ligas
    nueva = {i: _huella(_elegir_dia(_entrar(rol, *VISTAS[vista]), i)) for i in set(recorrido)}
    assert bool(nueva[0]["controles"]) is con_controles
    at = _entrar(rol, *VISTAS[vista])
    for i in recorrido:
        at = _elegir_dia(at, i)
        assert _huella(at) == nueva[i], i
        at = _mover_todo(at)


# ------------------------------------------------------------------ «vale la pena» lo decide el servicio

CASOS = {   # la cuota de la casa llega a la mínima en los tres primeros: solo cambia lo que dice el servicio
    "con_valor": (dict(cuota_casa=2.5, cuota_min=2.0, cuota_min_mostrar=2.0, ev=0.2, valor=True, cuota_min_estimada=False), True),
    "sin_valor": (dict(cuota_casa=2.5, cuota_min=2.0, cuota_min_mostrar=2.0, ev=0.2, valor=False, cuota_min_estimada=False), False),
    "estimada": (dict(cuota_casa=2.5, cuota_min=2.0, cuota_min_mostrar=2.0, ev=0.2, valor=False, cuota_min_estimada=True), False),
    "paga_poco": (dict(cuota_casa=1.8, cuota_min=2.0, cuota_min_mostrar=2.0, ev=-0.1, valor=False, cuota_min_estimada=False), False),
}


@pytest.mark.parametrize("caso", CASOS)
def test_vale_la_pena_es_lo_que_dice_el_servicio(entorno, monkeypatch, caso):  # noqa: F811
    campos, vale = CASOS[caso]
    real = sugerencias.panel

    def panel(*a, **k):
        pan = real(*a, **k)
        x = pan["mejores"][0] | campos | {"casa": "Mi casa", "jugada": "JUGADA DE PRUEBA"}
        alternativa = {"jugada": "ALTERNATIVA", "p": 0.7, "cuota_min": 1.55, "cuota_min_mostrar": 1.55, "cuota_min_estimada": campos["cuota_min_estimada"]}
        tarjeta = next(p for p in pan["partidos"] if p["prediccion"])
        tarjeta["jugadas"] = [x]
        return pan | {"mejores": [x], "valor": [x] if x["valor"] else [],
                      "rompe": [{"hora": x["hora"], "liga": x["liga"], "partido": x["partido"], "razones": ["r"],
                                 "alternativa": alternativa}]}
    monkeypatch.setattr(sugerencias, "panel", panel)

    at = _abrir(1)
    filas = [m.value for m in at.markdown if "JUGADA DE PRUEBA" in m.value]
    assert len(filas) == (2 if vale else 1)                                                # «mejores» y, si tiene valor, «Con valor»
    for f in filas:
        assert ("✅" in f and "vale la pena (EV neto +20.0%)" in f) is vale
        assert ("❌" in f) is not vale
        assert ("2.00</b> (estimada)" in f) is campos["cuota_min_estimada"]
    alternativa = next(m.value for m in at.markdown if "ALTERNATIVA" in m.value)
    assert ("1.55</b> (estimada)" in alternativa) is campos["cuota_min_estimada"]

    nav = next(r for r in at.radio if r.key == "nav")
    at = nav.set_value(nav.options[0]).run(timeout=60)
    tarjeta = next(m.value for m in at.markdown if "JUGADA DE PRUEBA" in m.value)
    assert ("2.00</b> (estimada)" in tarjeta) is campos["cuota_min_estimada"]


def test_el_analisis_dice_que_la_prediccion_es_la_anterior(entorno, monkeypatch):  # noqa: F811
    pid = next(p["partido_id"] for p in _get("dia") if p["prediccion"])
    monkeypatch.setattr(repo, "con_prediccion_vieja", lambda conn, ahora: {pid})
    item = next(p for p in _get("dia") if p["partido_id"] == pid)
    assert item["prediccion_vieja"] and item["mejor"] is None
    avisos = [m.value for m in _abrir(2).markdown if "no se recomienda nada con ella" in m.value]
    assert len(avisos) == 1 and item["prediccion_texto"] in avisos[0]


# ------------------------------------------------------------------ avisos de alineación y de bajas

MALO = "Faltan titulares habituales — Local: <i>Uno</i> (fuera de la convocatoria)"
AVISOS = {
    "faltan_titulares": ({"estado": "publicada", "nivel": "alto", "aviso": MALO, "local": {"formacion": "4-3-3"}, "visitante": {"formacion": "4-4-2"}},
                         [("rompe", f"⚠️ {MALO} (4-3-3 · 4-4-2)")]),
    "completa": ({"estado": "publicada", "nivel": "bajo", "aviso": "Alineación publicada: están los titulares habituales.", "local": {"formacion": None}},
                 [("meta", "✅ Alineación publicada: están los titulares habituales.")]),
    "bajas_probables": ({"estado": "pendiente", "nivel": "medio", "aviso": "Bajas probables (aún sin alineación) — Visitante: Dos (lesión)"},
                        [("rompe", "⚠️ Bajas probables (aún sin alineación) — Visitante: Dos (lesión)"),
                         ("meta", "🕐 Alineación aún no publicada: se revisa sola desde ~100 min antes.")]),
    "pendiente": ({"estado": "pendiente"}, [("meta", "🕐 Alineación aún no publicada: se revisa sola desde ~100 min antes.")]),
    "ninguno": (None, []),
}


@pytest.mark.parametrize("caso", AVISOS)
def test_streamlit_pinta_avisos_de_alineacion_y_bajas(entorno, monkeypatch, caso):  # noqa: F811
    """Los mismos avisos, con las mismas palabras y en el mismo orden que la tarjeta de la PWA."""
    alineacion, avisos = AVISOS[caso]
    factores = ["Altitud: 2,240 m <b>x</b>"]
    esperado = [("meta", "🏔️ " + factores[0]), *avisos]
    real, tarjetas = sugerencias.panel, []

    def panel(*a, **k):
        pan = real(*a, **k)
        p = next(p for p in pan["partidos"] if p["prediccion"])
        p.update(local="EQUIPO DE PRUEBA", factores=factores, estado="programado")
        p.pop("rompe", None)
        p.pop("alineacion", None)
        if alineacion:
            p["alineacion"] = alineacion
        tarjetas.append(p)
        return pan
    monkeypatch.setattr(sugerencias, "panel", panel)

    def leer(tarjeta: str) -> list[tuple[str, str]]:
        return [(c, html.unescape(re.sub(r"</?small>", "", t))) for c, t in re.findall(r'<div class="(rompe|meta)">(.*?)</div>', tarjeta, re.S)]
    at = AppTest.from_file(APP, default_timeout=60).run(timeout=60)
    assert not at.exception, [e.value for e in at.exception]
    assert leer(next(m.value for m in at.markdown if m.value.startswith('<div class="mc">') and "EQUIPO DE PRUEBA" in m.value)) == esperado
    assert leer(en_la_pwa("return tarjetaDiario(datos.p, {});", p=json.loads(json.dumps(tarjetas[0], default=str)))) == esperado
