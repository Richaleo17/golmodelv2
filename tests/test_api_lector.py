"""Lo que ve el rol `lector` del estado de la app (`api/lector.py`): se entera de que algo falló y dónde; el texto del error es del administrador.

Los errores de prueba son reales (una violación de unicidad en PostgreSQL). Las frases que escribe la pantalla de Streamlit se comparan con sus propias
funciones, tomadas de `ui/app.py`."""
from __future__ import annotations

import ast
import json
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from golmodel import acceso, repositorio as repo
from golmodel.api import lector, main
from golmodel.ingesta.proveedores.base import ErrorPermanente, ErrorTransitorio, SinPresupuesto
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor, validador_casa_referencia
from golmodel.ingesta.proveedores.registro import EQUIVALENCIA
from golmodel.ingesta.tipos import Capacidad, Solicitud
from golmodel.motor.bankroll import Apuesta, asignar_exposicion
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios.modelo import GRUPOS_ALPHA
from tests.test_usuarios_acceso import ADMIN, LECTOR, _h, api_bd  # noqa: F401

FUENTE_UI = ast.parse((Path(__file__).resolve().parents[1] / "ui" / "app.py").read_text())


def de_la_pantalla(nombre: str):
    """Una función de `ui/app.py`, sin ejecutar el resto de la pantalla."""
    f = next(n for n in FUENTE_UI.body if isinstance(n, ast.FunctionDef) and n.name == nombre)
    ns = {"datetime": datetime, "ZONA": ZoneInfo("America/Mexico_City")}
    exec(compile(ast.Module([f], []), "ui/app.py", "exec"), ns)
    return ns[nombre]


@pytest.fixture
def ver(api_bd):  # noqa: F811
    """`ver(rol, ruta)` → el JSON que recibe ese rol."""
    cli = TestClient(main.app, raise_server_exceptions=False)

    def pedir(rol, ruta):
        r = cli.get(ruta, headers=_h(acceso.crear_token(rol, acceso.secreto(ADMIN, LECTOR, {}))))
        assert r.status_code == 200, (ruta, r.text)
        return r.json()
    return pedir


def choque(c) -> Exception:
    """Un error real de PostgreSQL: su texto trae la tabla y los valores."""
    try:
        with c.transaction():
            for _ in range(2):
                c.execute("INSERT INTO equipos (nombre, pais) VALUES ('Equipo Repetido', 'Pais Interno')")
    except psycopg.errors.UniqueViolation as e:
        return e
    raise AssertionError("no chocó")


INTERNO = ("UniqueViolation", "duplicate key", "DETAIL", "Equipo Repetido", "Pais Interno", "Traceback")


def sin_detalle(x) -> bool:
    return not any(p in json.dumps(x, ensure_ascii=False) for p in INTERNO)


def corrida(c, tipo: str, etapas: list[tuple]) -> int:
    eid = c.execute("INSERT INTO ejecuciones (tipo, estado, terminada_en) VALUES (%s, 'parcial', now()) RETURNING id", (tipo,)).fetchone()["id"]
    for i, (etapa, estado, error, resumen) in enumerate(etapas):
        c.execute("INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, error, resumen, progreso) VALUES (%s, %s, %s, %s, %s, %s, 1)",
                  (eid, i, etapa, estado, error, None if resumen is None else Jsonb(resumen)))
    c.commit()
    return eid


# ------------------------------------------------------------------ otros deportes: la última actualización
@pytest.mark.parametrize("ruta,servicio", [("nfl", nfl), ("tenis", tenis), ("nba", nba)])
def test_el_lector_sabe_que_fallo_la_actualizacion_pero_no_ve_el_error(api_bd, ver, monkeypatch, ruta, servicio):  # noqa: F811
    cli, _ = api_bd

    def falla(c, *a, **k):
        raise choque(c)
    monkeypatch.setattr(servicio, "actualizar", falla)
    adm = _h(acceso.crear_token(acceso.ADMIN, acceso.secreto(ADMIN, LECTOR, {})))
    assert cli.post(f"/{ruta}/actualizar", headers=adm).status_code == 202
    limite = time.monotonic() + 10
    while (a := ver(acceso.ADMIN, f"/{ruta}/semana")["actualizacion"])["estado"] == "en_curso" and time.monotonic() < limite:
        time.sleep(0.02)
    assert a["estado"] == "error" and "UniqueViolation" in a["error"] and "Equipo Repetido" in a["error"]
    todo = ver(acceso.LECTOR, f"/{ruta}/semana")
    l = todo["actualizacion"]
    assert sin_detalle(todo) and l["estado"] == "error" and l["inicio"] == a["inicio"] and "falló" in l["error"]


def test_si_no_hubo_error_el_lector_no_ve_ninguno():
    assert lector.actualizacion({"estado": "ok", "resumen": {"juegos": 3, "avisos": ["EPA 2025: no disponible (KeyError)"]}, "error": None, "inicio": "x"}) == {
        "estado": "ok", "inicio": "x", "error": None, "resumen": None}


# ------------------------------------------------------------------ etapas
def test_una_etapa_que_termina_bien_tampoco_entrega_errores_al_lector(api_bd, ver):  # noqa: F811
    _, c = api_bd
    e = choque(c)
    texto = f"{type(e).__name__}: {e}"
    etapas = [
        ("resultados_xg", "ok", None, {"partidos": {"nuevo": 4, "resultado": 2, "conflicto": 1}, "sin_resolver": 3, "avisos": [f"Estadísticas EPL 2025: {type(e).__name__}"],
                                       "calendario": {"registros": 9}, "espn": {"error": texto}}),
        ("liquidacion_clv", "error", texto, {"traza": "Traceback (most recent call last): " + texto}),
        ("reajuste_modelo", "ok", None, {"tipo": "semanal", "n_partidos": 900, "calibrado": True, "vida_media_dias": 231.5, "w_xg": 0.5, "motivo": texto}),
        ("lesiones", "ok", None, {"bajas": 7, "partidos": 3}),
        ("alineaciones", "ok", None, {"partidos": 2, "calendario_espn": {"error": texto}, "espn": {"error": texto}, "fotmob": {"error": texto}, "nota": texto}),
        ("cuotas", "ok", None, {"cuotas": 120, "sin_partido": 2, "calidad": {"EPL": "optima", "LIGA_MX": "sin_datos"}, "avisos": [], "sin_partido_detalle": [texto],
                                "mercado": {"cuotas": 5, "avisos": [texto]}}),
        ("recalculo_modulos", "ok", None, {"predicciones": 20, "picks_nuevos": 2, "parlays_registrados": 0, "crs_alta": 1, "dashboard_registrados": f"error: {type(e).__name__}",
                                           "omitidos": [{"partido_id": 41, "motivo": f"error: {texto}"}, {"partido_id": 42, "motivo": "equipo sin historial en el modelo"}],
                                           "avisos": [f"V3: no se pudo generar/guardar la decisión ({texto}); sin ticket.", "s:7:1X2:1: límite diario alcanzado"],
                                           "tickets_v3": [{"dia": "2026-11-28", "estado": "ABSTENCION", "error": type(e).__name__}]}),
    ]
    eid = corrida(c, "actualizar_todo", etapas)
    frase, avisos = de_la_pantalla("texto_etapa"), de_la_pantalla("avisos_legibles")
    for ruta, saca in ((f"/ejecuciones/{eid}", lambda j: j), ("/estado", lambda j: j["ultima_ejecucion"])):
        a, todo = saca(ver(acceso.ADMIN, ruta)), ver(acceso.LECTOR, ruta)
        l = saca(todo)
        assert [x["resumen"] for x in a["etapas"]] == [x[3] for x in etapas] and a["etapas"][1]["error"] == texto          # el administrador conserva todo
        assert sin_detalle(todo)
        assert {k: v for k, v in l.items() if k != "etapas"} == {k: v for k, v in a.items() if k != "etapas"}
        assert [(x["etapa"], x["estado"]) for x in l["etapas"]] == [(x["etapa"], x["estado"]) for x in a["etapas"]]
        for de_lector, de_admin in zip(l["etapas"], a["etapas"]):
            assert set(de_lector) == set(de_admin) and bool(de_lector["error"]) == bool(de_admin["error"])
            if de_admin["estado"] == "ok":
                assert frase(de_lector) == frase(de_admin)                                                                 # Streamlit escribe lo mismo para los dos
        assert "falló" in l["etapas"][1]["error"] and l["etapas"][1]["resumen"] == {}
        assert avisos(l["etapas"][6]) == [lector.SIN_TICKET, "1 apuesta(s) con valor no se registraron: ya se usaron las 5 u del día."]
        assert avisos(l["etapas"][0]) == [lector.AVISO]


@pytest.mark.parametrize("resumen", [[1, "KeyError: x"], "KeyError: x", 7, True, [], {}, {"avisos": "KeyError: x"}, {"avisos": [None, {"a": 1}]}, {"calidad": "KeyError"}])
def test_un_resumen_con_otra_forma_no_rompe_la_consulta(api_bd, ver, resumen):  # noqa: F811
    _, c = api_bd
    eid = corrida(c, "solo_cuotas", [("cuotas", "ok", None, resumen)])
    assert ver(acceso.ADMIN, f"/ejecuciones/{eid}")["etapas"][0]["resumen"] == resumen
    for ruta in (f"/ejecuciones/{eid}", "/estado"):
        assert "KeyError" not in json.dumps(ver(acceso.LECTOR, ruta))


# ------------------------------------------------------------------ avisos
def _avisos_de_la_app() -> list[str]:
    """Avisos que arma el propio código, con los datos de cada caso."""
    class Fuente:
        vacio_valido = frozenset()
        presupuesto = None
        familia_xg = None

        def __init__(self, nombre, capacidad, datos):
            self.nombre, self.capacidades, self._datos = nombre, {capacidad}, datos

        def cubre(self, s):
            return True

        def costo_estimado(self, s):
            return 0

        def obtener(self, s):
            return self._datos
    salida = []
    for (cap, nombre), (equivalente, nota) in EQUIVALENCIA.items():
        if cap in (Capacidad.XG, Capacidad.XG_JUGADORES):
            continue
        for datos in ([], [object()]):
            cadena = Cadena(cap, [Eslabon(Fuente("otra", cap, [])), Eslabon(Fuente(nombre, cap, datos), equivalente, nota)], interruptor=Interruptor())
            salida += cadena.obtener(Solicitud(cap, "LIGA_MX")).avisos
    salida += [a.removeprefix("DEGRADA:").strip() for a in validador_casa_referencia("pinnacle")([])]
    ap = [Apuesta(f"s:{i}:{sel}", "simple", frozenset({i // 2}), stake, 0.1) for i, (sel, stake) in
          enumerate([("1X2:1", 2.0), ("OU:2.5:over", 1.25), ("AH:-1.0:local", 2.0), ("BTTS:si", 0.0), ("DC:1X", 2.0), ("ANOTA:local:si", 1.5), ("1X2:X", float("nan"))])]
    for tope in (3.0, 2.0):
        salida += [f"{a.id}: {a.nota}" for a in asignar_exposicion(ap, max_diaria_u=tope, max_simples_por_partido=1).excluidas if a.nota]
    for stake, tope in ((0.5, 0.0), (0.5, 0.2), (0.0, 1.0), (float("nan"), 1.0)):                                     # el Ticket V3: completo o nada
        ticket = Apuesta("v3:2026-11-28", "parlay", frozenset({1, 2}), stake, 0.1, entera=True)
        salida += [f"{a.id}: {a.nota}" for a in asignar_exposicion([ticket], max_diaria_u=tope).excluidas]
    return sorted(set(salida))


@pytest.mark.parametrize("aviso", _avisos_de_la_app() + [
    "La liga LIGA_MX_FEM no existe en la base: reinicia la API para aplicar las migraciones (docker compose up -d --build).",
    "Sin partidos programados en los próximos días: no se consultaron cuotas (así no se gastan créditos).",
    "V3: config/v3_umbrales.yaml no cargada; sin ticket V3 (no se usa independencia).",
    "Modelo con 9 días sin reajuste",
    "Partido 41 · AH:local:-1.0: cuota o probabilidad no válida; no se evaluó.",
])
def test_los_avisos_de_la_app_llegan_iguales_al_lector(aviso):
    assert lector.frase(aviso) == aviso


@pytest.mark.parametrize("aviso,ve", [
    ("V3: ABSTENCIÓN por error en tickets/dependencia (KeyError: 'x'\nDETAIL: y); sin ticket.", lector.SIN_TICKET),
    ("V3: no se pudo generar/guardar la decisión (UniqueViolation: a\nDETAIL: b); sin ticket.", lector.SIN_TICKET),
    ("Estadísticas EPL 2025: HTTPError", lector.AVISO), ("Modelo con 9 días sin reajuste\nDETAIL: x", lector.AVISO), ("s:7:1X2:1: KeyError", lector.AVISO),
    ("Se usó api_football como respaldo. KeyError", lector.AVISO), ("lo que sea", lector.AVISO), ("", lector.AVISO), (None, lector.AVISO), ({"a": 1}, lector.AVISO),
])
def test_un_aviso_que_no_esta_en_la_lista_se_anuncia_sin_su_texto(aviso, ve):
    assert lector.frase(aviso) == ve


# ------------------------------------------------------------------ /estado
def test_las_alertas_del_lector_no_llevan_ids_y_el_administrador_las_conserva(api_bd, ver):  # noqa: F811
    _, c = api_bd
    corrida(c, "recalcular", [("recalculo_modulos", "ok", None, {"omitidos": [{"partido_id": i, "motivo": "error: KeyError: x"} for i in (901, 902)]})])
    motivos = {g: {"motivo": "muestra_insuficiente", "n": 12} for g in GRUPOS_ALPHA}
    c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, config, config_hash, codigo_version, hiperparametros)
                 VALUES ('produccion', 'semanal', now(), 0, '{}', 'x', 'x', %s)""", (Jsonb({"alpha_motivo": motivos}),))
    c.commit()
    a, l = ver(acceso.ADMIN, "/estado")["alertas"], ver(acceso.LECTOR, "/estado")["alertas"]
    assert len(a) == len(l) == 4 and "(id 901, 902)" in a[-1]
    assert l == [*a[:-1], "Recálculo incompleto: 2 partidos sin predicción nueva por un error."]
    assert any(all(f"{g}: 12 de" in x for g in GRUPOS_ALPHA) for x in l) and any(x.startswith("Cuotas vencidas") for x in l)


SIN_REFERENCIA = "sin cuotas de pinnacle; p_mercado = mediana sin margen de las casas disponibles y α queda como no calibrado."


def _hace(c, eid: int, horas: float) -> None:
    c.execute("UPDATE ejecuciones SET iniciada_en = now() - make_interval(mins => %s), terminada_en = NULL WHERE id = %s", (int(horas * 60), eid))
    c.execute("UPDATE ejecucion_etapas SET terminada_en = now() - make_interval(mins => %s) WHERE ejecucion_id = %s", (int(horas * 60), eid))
    c.commit()


def test_estado_trae_avisos_de_corridas_anteriores(api_bd, ver):  # noqa: F811
    """Lo que avisó una corrida se sigue viendo un día, aunque después haya otras: ni la semanal ni un reintento, que son una parte de la completa, lo borran
    ni se lo apropian."""
    _, c = api_bd
    assert ver(acceso.ADMIN, "/estado")["avisos_24h"] == []
    una = {"avisos": [SIN_REFERENCIA, SIN_REFERENCIA], "mercado": {"avisos": ["Champions League: KeyError"]}}
    picks = {"avisos": ["s:7:1X2:1: límite diario alcanzado", "v3:2026-11-28: límite diario alcanzado", "Modelo con 9 días sin reajuste"]}
    for horas, tipo, etapas in ((30, "actualizar_todo", [("cuotas", "ok", None, {"avisos": ["aviso de anteayer"]})]),
                                (6, "actualizar_todo", [("cuotas", "ok", None, una), ("recalculo_modulos", "ok", None, picks)]),
                                (4, "solo_cuotas", [("cuotas", "ok", None, {"avisos": [SIN_REFERENCIA]})]),
                                (3, "actualizar_todo", [("cuotas", "ok", None, {"avisos": []})]),                          # un reintento
                                (2, "actualizar_todo", [("reajuste_modelo", "ok", None, {"tipo": "semanal"})]),            # la semanal
                                (2, "nfl", [(repo.ETAPA_TRABAJO, "ok", None, {"avisos": ["EPA 2025: no disponible"]})]),
                                (1, "solo_alineaciones", [("alineaciones", "error", "KeyError: x", None)])):
        _hace(c, corrida(c, tipo, etapas), horas)
    a = ver(acceso.ADMIN, "/estado")
    assert [(x["aviso"], x["etapa"], x["corridas"]) for x in a["avisos_24h"]] == [
        (SIN_REFERENCIA, "cuotas", 2), ("Champions League: KeyError", "cuotas", 1), ("Modelo con 9 días sin reajuste", "recalculo_modulos", 1)]
    horas = [x["ultima"] for x in a["avisos_24h"]]
    assert all(re.fullmatch(r"\d\d/\d\d \d\d:\d\d", h) for h in horas) and horas[0] != horas[1] == horas[2]
    assert a["ultima_ejecucion"]["tipo"] == "solo_alineaciones"
    l = ver(acceso.LECTOR, "/estado")["avisos_24h"]
    assert l == [x | {"aviso": lector.AVISO} if "KeyError" in x["aviso"] else x for x in a["avisos_24h"]]


def test_una_alerta_nueva_se_anuncia_sin_su_texto_hasta_que_se_agregue_a_la_lista():
    assert lector.estado({"alertas": ["KeyError: x"], "otra_cosa": "KeyError: x"}) == {"alertas": [lector.AVISO]}


def test_el_lector_recibe_todos_los_datos_de_estado(ver):
    """Un campo nuevo de /estado hay que agregarlo también a `lector.ESTADO` (o decidir que es solo del administrador)."""
    a, l = ver(acceso.ADMIN, "/estado"), ver(acceso.LECTOR, "/estado")
    assert set(a) == set(l) and {k for k in a if a[k] != l[k]} <= {"ahora_local", "memoria"}        # se miden en cada petición
    assert set(a["memoria"]) == set(l["memoria"]) and a["memoria"]["limite_mb"] == l["memoria"]["limite_mb"]


def test_estado_dice_con_que_impuestos_se_calcula_el_valor(ver):
    """También al lector: sin eso no se explican las cuotas mínimas que ve."""
    for rol in (acceso.ADMIN, acceso.LECTOR):
        assert ver(rol, "/estado")["impuestos"] == {"perfil": "mx_cdmx", "tasa": 0.07, "base": "pago_bruto", "base_estado": "sin_resolver"}


def test_estado_dice_en_que_casa_se_apuesta_o_que_no_se_sabe(ver, monkeypatch):
    """Sin GOLMODEL_CASA no se adivina: el nombre de pantalla (`casa_manual`) no es una casa identificada."""
    monkeypatch.delenv("GOLMODEL_CASA", raising=False)
    for rol in ("admin", "lector"):
        e = ver(rol, "/estado")
        assert (e["casa_activa"], e["casa_identificada"], e["casa_manual"]) == ("casa sin identificar", False, "Caliente")
    monkeypatch.setenv("GOLMODEL_CASA", "draftea")
    e = ver("lector", "/estado")
    assert (e["casa_activa"], e["casa_identificada"], e["casa_manual"]) == ("Draftea", True, "Caliente")


@pytest.mark.parametrize("error", [
    ErrorPermanente("api_football", "HTTP 403 en /fixtures"), ErrorPermanente("api_football", "Free plans do not have access to this season"),
    SinPresupuesto("api_football", "You have reached the request limit for the day"), ErrorTransitorio("understat", "Understat está en mantenimiento ('We will come back soon')"),
    ErrorTransitorio("odds_api", "ConnectError: host interno"),
])
def test_la_pausa_de_un_proveedor_se_explica_sin_el_texto_del_error(error):
    inte = Interruptor()
    for _ in range(3):
        inte.falla(error.args[0] if len(error.args) > 1 else "p", error)
    (prov, a), = inte.estado().items()
    l = lector.estado({"interruptores": {prov: a}})["interruptores"][prov]
    explica = de_la_pantalla("explicar_pausa")
    assert l["hasta"] == a["hasta"] and l["motivo"] in ("plan", "límite", "mantenimiento", "")
    if l["motivo"]:
        assert explica(prov, l) == explica(prov, a)                                                                         # la misma causa en la pantalla
    else:
        assert "falló varias veces seguidas" in explica(prov, l)


# ------------------------------------------------------------------ parlays
def test_los_parlays_dicen_que_falto_sin_el_tipo_de_error():
    pierna = {"partido": "A vs B", "c2": {"estado": "sin_auditar", "nota": "Cerebro 2 no disponible (KeyError)"}}
    buena = {"partido": "C vs D", "c2": {"estado": "confirmada", "nota": "confirmada por 5 casas (61%)"}}
    avisos = ["A vs B (28/11 14:00): el equipo ya juega a esa hora en otro partido; dato dudoso, se omite",
              "Cerebro 2 dejó fuera A vs B (28/11 14:00): sin cuotas y sin confirmación en ESPN/FotMob: calendario dudoso"]
    d = {"que_meter": [{"piernas": [pierna, buena]}], "sonadoras": [], "boletos": [{"piernas": [dict(buena), {"partido": "E vs F"}]}], "nota": "Fútbol", "avisos": [
        *avisos, "NFL no disponible para los parlays (UndefinedTable)."]}
    esperado = json.loads(json.dumps(d))
    esperado["avisos"][2] = "NFL no disponible para los parlays."
    esperado["que_meter"][0]["piernas"][0]["c2"]["nota"] = "Cerebro 2 no disponible"
    assert lector.parlays(d) == esperado


def test_la_ruta_de_parlays_quita_el_detalle_solo_al_lector(api_bd, ver, monkeypatch):  # noqa: F811
    def falla(conn, *a, **k):
        raise choque(conn)
    monkeypatch.setattr(nfl, "piernas_parlay", falla)
    assert "NFL no disponible para los parlays (UniqueViolation)." in ver(acceso.ADMIN, "/parlays_usuario/hoy")["avisos"]
    assert ver(acceso.LECTOR, "/parlays_usuario/hoy")["avisos"] == ["NFL no disponible para los parlays."]
