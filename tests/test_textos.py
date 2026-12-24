"""Cada porcentaje dice de dónde sale y ningún texto promete más de lo que hay (docs/arquitectura/08_pantallas.md, R8.3).

El servidor manda el origen de cada probabilidad y su rótulo; `web/app.js`, corrido en Node, los pinta como llegan."""
from __future__ import annotations

import re
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from golmodel.cerebro2 import parlays as c2
from golmodel.config import cargar, cargar_v3
from golmodel.integracion import mercados_extendidos as mx
from golmodel.modelos import factores_partido as fp
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.motor_nfl import derivados as nfl_derivados
from golmodel.servicios import parlays_usuario as pu
from golmodel.servicios import prediccion
from golmodel.servicios import pronostico_selecciones as ps
from golmodel.servicios import sugerencias as s
from tests.impuestos import MX
from tests.test_pwa_sin_navegador import app, vista

RAIZ = Path(__file__).resolve().parents[1]
JS = (RAIZ / "web/app.js").read_text(encoding="utf-8")
HTML = (RAIZ / "web/index.html").read_text(encoding="utf-8")
UI = (RAIZ / "ui/app.py").read_text(encoding="utf-8")
CFG = cargar()
INICIO = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)
ORIGENES = {"mercado", "modelo", "derivada"}
OVER = "OU:2.5:over"


def _fila(p: float, alpha: float = 0.0, consenso: bool = False, p_modelo: float | None = None) -> dict:
    return {"p_modelo": p if p_modelo is None else p_modelo, "p_adj": p, "p_mercado": p, "alpha": alpha, "alpha_calibrado": False, "p_mercado_consenso": consenso}


def _info(sels: dict[str, dict] | None = None, pesos: dict | None = None, **partido) -> dict:
    """La tarjeta de un partido. Sin más, con 1X2 y Más de 2.5 del mercado, sin λ de mercado y sin fila de Más de 1.5."""
    sels = {"1X2:1": _fila(0.50), "1X2:X": _fila(0.26), "1X2:2": _fila(0.24), OVER: _fila(0.52)} if sels is None else sels
    f = dict(partido_id=1, liga="EPL", liga_nombre="Premier League", solo_mercado=False, local_id=10, visitante_id=20, local="Local FC", visitante="Visita FC",
             inicio=INICIO, estado="programado", goles_local=None, goles_visitante=None, matriz=matriz_marcadores(1.6, 1.1, -0.05).aplanada(), lambda_local=1.6,
             lambda_visitante=1.1, rho=-0.05, lambda_mercado_local=None, lambda_mercado_visitante=None, ajuste_local=0.0, ajuste_visitante=0.0, crs_total=0,
             crs_alerta="INSUFICIENTE", crs_veto=False, crs_selecciones_vetadas=[], cr_scores=None) | partido
    return s.analizar_partido(f, sels, {10: 30.0, 20: 30.0} if pesos is None else pesos, {}, {}, CFG, ZoneInfo("America/Mexico_City"), perfil=MX)


def _pantalla(info: dict) -> dict:
    return {k: v for k, v in info.items() if k != "_piernas"}


def _tarjeta(info: dict) -> str:
    return app("return tarjetaDiario(datos.p, {});", p=_pantalla(info))


CON_LAMBDAS = {"lambda_mercado_local": 1.5, "lambda_mercado_visitante": 1.2}


# ------------------------------------------------------------------ de dónde sale cada probabilidad

def test_cada_p_trae_origen():
    info = _info()
    origen = {m["clave"]: m["origen"] for m in info["mercados"]}
    assert origen == {"ganador": "mercado", "mas25": "mercado", "mas15": "modelo", "ambos": "modelo", "menos35": "modelo", "primer_gol": "modelo"}
    assert (info["gana"]["origen"], info["primer_gol"]["origen"], info["otro_anota"]["origen"], info["goles_esperados"]["origen"]) == ("mercado", "modelo", "modelo", "modelo")
    con = _info(**CON_LAMBDAS)
    assert {m["clave"]: m["origen"] for m in con["mercados"]} == origen | {"mas15": "derivada", "ambos": "derivada", "menos35": "derivada"}
    assert con["otro_anota"]["origen"] == "derivada" and con["primer_gol"]["origen"] == "modelo"
    rotulos = [x["origen_texto"] for i in (info, con) for x in (*i["mercados"], *i["jugadas"], i["gana"], i["primer_gol"], i["otro_anota"], i["goles_esperados"])]
    assert all(rotulos) and max(map(len, rotulos)) <= 40
    assert info["jugadas"] and all(j["origen"] in ORIGENES for i in (info, con) for j in i["jugadas"])


def test_el_rotulo_dice_cuanto_pesa_el_modelo():
    def rotulo(clave, alpha, **kw):
        sels = {"1X2:1": _fila(0.50, alpha), "1X2:X": _fila(0.26, alpha), "1X2:2": _fila(0.24, alpha)} | ({"BTTS:si": _fila(0.55, alpha) | {"p_adj": None, "p_mercado": None}} if kw else {})
        return next(m["origen_texto"] for m in _info(sels, **kw)["mercados"] if m["clave"] == clave)
    assert rotulo("ganador", 0.0) == "mercado" and rotulo("ganador", 0.2) == "mercado 80% · modelo 20%"
    assert rotulo("ambos", 0.0, **CON_LAMBDAS) == "derivada del mercado" and rotulo("ambos", 0.2, **CON_LAMBDAS) == "derivada: mercado 80% · modelo 20%"
    assert rotulo("ambos", 0.0) == "modelo propio"


def test_en_solo_mercado_nada_es_del_modelo_propio():
    """Ahí la matriz guardada es la del mercado. Con el modelo de selecciones, es la mezcla."""
    info = _info(solo_mercado=True, cr_scores={"_solo_mercado": True}, **CON_LAMBDAS)
    assert {x["origen"] for x in (*info["mercados"], info["primer_gol"], info["otro_anota"], info["goles_esperados"])} == {"mercado", "derivada"}
    assert info["primer_gol"]["origen_texto"] == "derivada del mercado" and info["fuente"] == "solo mercado"
    mezcla = _info(solo_mercado=True, cr_scores={"_selecciones": {"fuente": "modelo propio 35% + mercado 65%", "alpha": 0.35, "razones": []}}, **CON_LAMBDAS)
    assert mezcla["primer_gol"]["origen_texto"] == "derivada: mercado 65% · modelo 35%" and mezcla["fuente"] == "modelo propio 35% + mercado 65%"


def test_corners_y_tarjetas_dicen_que_son_del_modelo():
    m = mx._mosaicos({"corners": (8.5, "Más", 0.74), "tarjetas": (3.5, "Más", 0.6)}, CFG, MX)
    assert [(x["origen"], x["origen_texto"]) for x in m] == [("modelo", "modelo propio")] * 2


def test_consenso_se_ve_en_la_tarjeta():
    """Sin la casa de referencia, la probabilidad sale de la mediana de otras casas."""
    sels = {k: _fila(p, consenso=True) for k, p in (("1X2:1", 0.50), ("1X2:X", 0.26), ("1X2:2", 0.24))}
    info = _info({**sels, OVER: _fila(0.52)})
    assert "consenso" in info["fuente"] and "consenso" not in _info()["fuente"]
    tile = {m["clave"]: m["origen_texto"] for m in info["mercados"]}
    assert "sin Pinnacle" in tile["ganador"] and tile["mas25"] == "mercado"
    assert any("sin Pinnacle" in r for r in info["razones"])
    html = _tarjeta(info)
    assert "consenso" in html and "sin Pinnacle" in html
    solo = _info({**sels, OVER: _fila(0.52, consenso=True)}, solo_mercado=True, **CON_LAMBDAS)
    assert solo["fuente"].startswith("solo mercado") and "consenso" in solo["fuente"]


def test_una_derivada_dice_si_falto_pinnacle():
    """Una derivada sale del 1X2 y de Más de 2.5: basta con que uno de los dos sea de consenso."""
    uno = {"1X2:1": _fila(0.50), "1X2:X": _fila(0.26), "1X2:2": _fila(0.24)}
    for consenso in ({**uno, OVER: _fila(0.52, consenso=True)}, {**uno, "1X2:1": _fila(0.50, consenso=True), OVER: _fila(0.52)}):
        info = _info(consenso, **CON_LAMBDAS)
        de = {m["clave"]: m["origen_texto"] for m in info["mercados"]} | {"otro": info["otro_anota"]["origen_texto"]}
        assert {k: de[k] for k in ("mas15", "ambos", "menos35", "otro")} == dict.fromkeys(("mas15", "ambos", "menos35", "otro"), "derivada del mercado, sin Pinnacle")
        solo = _info(consenso, solo_mercado=True, **CON_LAMBDAS)
        assert solo["primer_gol"]["origen_texto"] == solo["goles_esperados"]["origen_texto"] == "derivada del mercado, sin Pinnacle"
    assert "sin Pinnacle" not in str([m["origen_texto"] for m in _info(**CON_LAMBDAS)["mercados"]])


def test_la_alternativa_de_un_partido_de_riesgo_dice_su_origen():
    sels = {"1X2:1": _fila(0.40), "1X2:X": _fila(0.33), "1X2:2": _fila(0.27), OVER: _fila(0.45)}
    info = _info(sels, **CON_LAMBDAS)
    r = s.riesgo_del_favorito(info, CFG)
    de = {x.jugada: (x.origen, x.origen_texto) for x in info["_piernas"]}
    assert (r["alternativa"]["origen"], r["alternativa"]["origen_texto"]) == de[r["alternativa"]["jugada"]] == ("derivada", "derivada del mercado")
    texto = s.texto_panel({"fecha": "2026-11-08", "mejores": [], "rompe": [r], "v3": None})
    assert f"más probable: {r['alternativa']['jugada']} ({r['alternativa']['p']:.0%}, derivada del mercado)" in texto
    assert 'esc(r["alternativa"]["origen_texto"])' in UI and '{r["alternativa"]["p"]:.0%}{de_donde}' in UI


def test_el_resumen_dice_el_origen_de_cada_jugada():
    x = asdict(_info(**CON_LAMBDAS)["_piernas"][0])
    assert f"{x['p']:.0%} ({x['origen_texto']})" in s.texto_panel({"fecha": "2026-11-08", "mejores": [x], "rompe": [], "v3": None})


def test_la_pierna_conserva_el_origen_de_su_probabilidad():
    info = _info(**CON_LAMBDAS)
    info["mercados"].append(mx._mosaicos({"corners": (8.5, "Más", 0.74)}, CFG, MX)[0])
    c = {x["tipo"]: x for x in pu.candidatos_de_panel({"partidos": [info]}, date(2026, 11, 8), INICIO - timedelta(hours=5), CFG, perfil=MX)}
    assert {k: x["origen"] for k, x in c.items()} == {"ganador": "mercado", "dc": "mercado", "mas25": "mercado", "mas15": "derivada", "ambos": "derivada", "menos35": "derivada",
                                                      "otro": "derivada", "primer_gol": "modelo", "corners": "modelo"}
    assert c["dc"]["origen_texto"] == "mercado" and c["primer_gol"]["origen_texto"] == "modelo propio"
    elegida = pu.elegir_por_partido(list(c.values()), CFG)[0]
    assert elegida["origen_texto"] and all(a["origen_texto"] for a in elegida["alternativas"])


def test_las_piernas_de_otros_deportes_dicen_su_fuente(monkeypatch):
    from golmodel.motor_nba import servicio as nba
    ahora = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    piernas = [{"partido_id": f"nba:{k}", "dia": "2026-11-14", "dia_texto": "sáb 14/11", "hora": "15:00", "inicio": (ahora + timedelta(hours=9)).isoformat(), "liga": "NBA",
                "partido": f"A{k} vs B{k}", "tipo": "nba_ml", "jugada": f"Gana A{k}", "detalle": "", "p": 0.70, "cuota_justa": 1 / 0.70, "cuota_min": 1.04 / 0.70,
                "confianza": None, "fuente": "línea de DraftKings", "cuota": None} for k in range(3)]
    monkeypatch.setattr(nba, "piernas_parlay", lambda *a: [dict(x) for x in piernas])
    monkeypatch.setattr(s, "panel", lambda *a: {"partidos": []})
    cfg = {**CFG, "parlays_usuario": {**CFG["parlays_usuario"], "incluir_nfl": False, "incluir_tenis": False, "incluir_nba": True}, "nba": {**CFG["nba"], "activo": True}}
    r = pu.armar(type("C", (), {"execute": lambda self, *a: None})(), cfg, date(2026, 11, 14), ahora)
    assert {x["origen_texto"] for x in r["que_meter"][0]["piernas"]} == {"línea de DraftKings"}


def test_una_pierna_de_otro_deporte_puede_decir_mas_que_su_fuente(monkeypatch):
    from golmodel.motor_tenis import servicio as tenis
    ahora = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    piernas = [{"partido_id": f"tenis:{k}", "dia": "2026-11-14", "dia_texto": "sáb 14/11", "hora": "15:00", "inicio": (ahora + timedelta(hours=9)).isoformat(), "liga": "ATP",
                "partido": f"A{k} vs B{k}", "tipo": "tenis_sets", "jugada": f"A{k} −1.5 sets", "detalle": "", "p": 0.70, "cuota_justa": 1 / 0.70, "cuota_min": 1.04 / 0.70,
                "confianza": None, "fuente": "modelo + mercado", "origen": "derivada", "origen_texto": "derivada: mercado 70% · modelo 30%", "cuota": None} for k in range(3)]
    monkeypatch.setattr(tenis, "piernas_parlay", lambda *a: [dict(x) for x in piernas])
    monkeypatch.setattr(s, "panel", lambda *a: {"partidos": []})
    cfg = {**CFG, "parlays_usuario": {**CFG["parlays_usuario"], "incluir_nfl": False, "incluir_nba": False, "incluir_tenis": True}, "tenis": {**CFG["tenis"], "activo": True}}
    r = pu.armar(type("C", (), {"execute": lambda self, *a: None})(), cfg, date(2026, 11, 14), ahora)
    assert {(x["origen"], x["origen_texto"]) for x in r["que_meter"][0]["piernas"]} == {("derivada", "derivada: mercado 70% · modelo 30%")}


# ------------------------------------------------------------------ la pantalla lo pinta

def test_cada_porcentaje_de_la_tarjeta_lleva_su_origen():
    info = _info(**CON_LAMBDAS)
    marca = {m["clave"]: f"DE-{m['clave']}" for m in info["mercados"]}
    for m in info["mercados"]:
        m["origen_texto"] = marca[m["clave"]]
    for k in ("gana", "primer_gol", "otro_anota", "goles_esperados"):
        info[k]["origen_texto"] = f"DE-{k}-suelto"
    info["jugadas"][0]["origen_texto"] = "DE-jugada"
    html = _tarjeta(info)
    assert [t for t in (*marca.values(), "DE-gana-suelto", "DE-primer_gol-suelto", "DE-otro_anota-suelto", "DE-goles_esperados-suelto", "DE-jugada") if t not in html] == []
    ranking = app("return ['ganador', 'primer_gol', 'otro', 'mas15'].map((k) => { S.rkMercado = k; return rankingFutbol([datos.p], {}); });", p=_pantalla(info))
    assert [t in h for t, h in zip(("DE-ganador", "DE-primer_gol", "DE-otro_anota-suelto", "DE-mas15"), ranking)] == [True] * 4


def test_la_pierna_del_parlay_y_sus_alternativas_llevan_su_origen():
    pierna = {"jugada": "Gana A", "tipo": "ganador", "p": 0.7, "partido": "A vs B", "origen_texto": "DE-<pierna>",
              "alternativas": [{"jugada": "A o empate", "p": 0.8, "origen_texto": "DE-<una>"}, {"jugada": "Más de 1.5", "p": 0.75, "origen_texto": "DE-<otra>"}]}
    html = app("return htmlPiernaDraftea(datos.x);", x=pierna)
    assert "70% (DE-&lt;pierna&gt;)" in html and "80% (DE-&lt;una&gt;)" in html and "75% (DE-&lt;otra&gt;)" in html


def test_corners_tarjetas_y_jugadores_llevan_su_origen_en_la_pantalla():
    m = {"origen": "modelo", "origen_texto": "DE-<ext>", "local": "A", "visitante": "B", "corners": None, "avisos": [], "jugadores": [],
         "tarjetas": {"esperadas_local": 2, "esperadas_visitante": 2, "esperadas_total": 4, "total": [{"linea": 3.5, "mas": 0.6, "menos": 0.4}]}}
    html = app("return htmlMercadosExt(datos.m);", m=m)
    assert "DE-&lt;ext&gt;" in html and html.index("DE-&lt;ext&gt;") < html.index("60%")
    sin = app("return htmlMercadosExt(datos.m);", m={k: v for k, v in m.items() if not k.startswith("origen")})
    assert "60%" in sin and "undefined" not in sin and "De dónde" not in sin


def _renglones(html: str) -> list[str]:
    return html.split("rk-pie")[0].split('<div class="rk-fila">')[1:]


def _tenis(**x) -> dict:
    return {"id": "e", "tour": "atp", "torneo": "ATP Finals", "categoria": "ATP", "superficie": "Hard", "best_of": 3, "inicio": "2026-11-19T13:00:00-06:00", "elo1": 2000, "elo2": 1900,
            "partidos1": 90, "partidos2": 90, "cuota_justa1": None, "cuota_justa2": None, "momio_americano1": None, "momio_americano2": None, "cuota1": None, "cuota2": None,
            "casa": None, "modelo_confiable": True, "sets": None, "fuente": "x", **x}


TENIS = {"aviso": "", "n_historico": 9, "peso_modelo": 0.3, "ranking": {}, "partidos": [
    _tenis(jugador1="Mezcla", jugador2="B", p_modelo=0.7, p_mercado=0.8, p_final=0.77, casa="pinnacle", origen_texto="mercado 70% · modelo 30%, momio de pinnacle"),
    _tenis(jugador1="SoloElo", jugador2="D", p_modelo=0.72, p_mercado=None, p_final=0.72, origen_texto="modelo propio",
           sets={"jugador1": {"set1": 0.6, "dos_cero": 0.5, "mas_1_5": 0.8}, "jugador2": {"set1": 0.4, "dos_cero": 0.2, "mas_1_5": 0.5}, "tres_sets": 0.3}),
    _tenis(jugador1="SoloMomio", jugador2="F", p_modelo=0.5, p_mercado=0.66, p_final=0.66, casa="bet365", modelo_confiable=False, origen_texto="mercado, momio de bet365"),
    _tenis(jugador1="SinNada", jugador2="H", p_modelo=0.5, p_mercado=None, p_final=None, modelo_confiable=False, fuente="solo modelo", origen_texto=None)],
    "desempeno": {"atp": {"partidos": 9, "pct_aciertos": 0.65, "aciertos_esperados": 6, "brier": 0.2, "mercado": {"partidos": 9, "pct_aciertos": 0.69, "brier": 0.2, "coincide": 0.8}}}}


def test_el_tenis_dice_el_origen_partido_por_partido():
    html = vista("vTenis", TENIS)
    filas = _renglones(html)
    assert [[t in f for t in ("mercado 70% · modelo 30%, momio de pinnacle", "modelo propio", "mercado, momio de bet365")] for f in filas] == [
        [True, False, False], [False, True, False], [False, False, True]]
    pie = html[html.index("rk-pie"):][:200]
    assert not re.search(r"30%|70%|Pinnacle", pie) and "cada renglón dice de dónde sale" in pie
    assert not re.search(r"mezclado con el momio de Pinnacle|cierre de Pinnacle", html) and "Favorito del cierre del mercado" in html
    tarjetas = {n: html[html.index(f'<div class="mc-eq">{n} vs'):][:400] for n in ("Mezcla", "SoloElo", "SoloMomio", "SinNada")}
    assert "momio de pinnacle" in tarjetas["Mezcla"] and "modelo propio" in tarjetas["SoloElo"] and "momio de bet365" in tarjetas["SoloMomio"]
    assert "sin pronóstico" in tarjetas["SinNada"] and "solo modelo" not in tarjetas["SinNada"]
    assert "Sets, desde la probabilidad final" in html
    tablero = app("return dashboardTenis({ ok: true, data: datos.d });", d={"temporada": 2026, "curva": [], "desempeno": {
        "partidos": 9, "record": "6-3", "pct_aciertos": 0.66, "aciertos_esperados": 6, "brier": 0.2, "vegas": {"pct_aciertos": 0.7, "brier": 0.2}}})
    assert "por debajo de el cierre del mercado" in tablero and "Pinnacle" not in tablero


def test_el_aviso_del_tenis_cuenta_los_tres_casos():
    aviso = CFG["tenis"]["aviso"]
    assert "con momio e historial" in aviso and "solo el mercado" in aviso and "solo el Elo" in aviso


def test_la_nba_nombra_a_la_casa_de_cada_linea():
    def juego(quien, casa):
        return {"id": quien, "estado": "programado", "dia_texto": "jue", "hora": "18:00", "local": {"nombre": quien, "abrev": "L"}, "visitante": {"nombre": "Otro", "abrev": "V"},
                "linea": {"spread_local": -7.5, "total": 218.5, "proveedor": casa}, "favorito": {"nombre": quien, "p": 0.7, "origen_texto": f"línea de {casa}"},
                "prob": {"gana_local": 0.7, "gana_visitante": 0.3, "margen_esperado": 7.5, "ml_mercado_local": None},
                "recomendadas": [{"jugada": f"{quien} +6.5", "p": 0.85, "cuota_justa": 1.18, "origen_texto": f"línea de {casa}"}]}
    html = vista("vNba", {"nota": "", "juegos": [juego("Uno", "CasaA"), juego("Dos", "CasaB")]})
    assert [("línea de CasaA" in f, "línea de CasaB" in f) for f in _renglones(html)] == [(True, False), (False, True)] and "DraftKings" not in html
    assert "Uno +6.5 · 85% (línea de CasaA)" in html and "Dos +6.5 · 85% (línea de CasaB)" in html


def test_la_nfl_dice_el_origen_partido_por_partido():
    def juego(loc, **ml):
        dv = nfl_derivados.derivados(3.5, 44.5)
        return {"juego_id": loc, "semana": 11, "inicio": None, "local": loc, "visitante": "VIS", "local_nombre": loc, "visitante_nombre": "VIS",
                "modelo": {"mu_margen": 3, "margen_elo": 3, "margen_epa": None, "mu_total": 44}, "derivados": dv, "recomendadas": nfl_derivados.recomendadas(dv, loc, "VIS", 3.5),
                "mercados": [{"mercado": "Moneyline", "seleccion": "local", "linea": None, "cuota_justa": 1.5, "p_push": 0, **ml}]}
    juegos = [juego("CON", p_modelo=0.6, p_mercado=0.7, p_final=0.685, origen_texto="mercado 85% · modelo 15%"), juego("SIN", p_modelo=0.6, p_final=0.6, origen_texto="modelo propio")]
    destacado = {"partido": "VIS @ CON", "pick": "CON", "p_pick": 0.6, "margen": 3}
    html = vista("vNfl", {"aviso": "", "juegos": juegos, "semanas": [], "destacados": {"mas_seguro": destacado, "moneda_al_aire": destacado}, "ranking_elo": [], "proyeccion": []})
    assert [("mercado 85% · modelo 15%" in f, "modelo propio" in f) for f in _renglones(html)] == [(True, False), (False, True)]
    assert "cada renglón dice de dónde sale" in html[html.index("rk-pie"):][:200]
    recomendada = html[html.index("🎯"):][:200]
    assert "(derivada de la línea de Las Vegas)" in recomendada
    destacados = html[html.index("Destacados de los próximos juegos"):][:900]
    assert "solo del modelo propio" in destacados
    assert "par/impar es la frecuencia medida" in html and "Desde la línea de Las Vegas" not in html


def _pierna_boleto(**x) -> dict:
    return {"partido_id": 1, "partido": "A vs B", "selecciones": ["1X2:1"], "estado": "ok", "p_mostrar": 0.6, "cuota_justa": 1.67, **x}


def test_el_boleto_leido_dice_el_origen_de_cada_pierna():
    baja = {"tipo": "bajar", "partido": "A vs B", "de_etiqueta": "x", "a_etiqueta": "y", "p_pierna_antes": 0.5, "p_pierna_despues": 0.75, "cuota_justa_nueva": 1.33, "sube_x": 1.5}
    a = {"avisos": [], "piernas": [_pierna_boleto(origen_texto="DE-<motor>"), _pierna_boleto(origen_texto="DE-<aparte>", bloque="independiente", fuente=None, nota="Solo mercado."),
                                   _pierna_boleto(estado="ya_empezo", motivo="Ya empezó", p_mostrar=None)],
         "conjunta": {"n_partidos": 1, "p_media": 0.6, "p_conservadora": 0.5, "p_independencia": 0.6, "sugerencias": [{**baja, "p_conservadora_despues": 0.6, "origen_texto": "DE-<cambio>"}]},
         "independiente": {"n_partidos": 1, "sugerencias": [{**baja, "p_despues": 0.4, "origen_texto": "DE-<cambio2>"}]},
         "completo": {"n_partidos": 2, "p_media": 0.36, "p_conservadora": None, "supuesto": "Aproximado."}}
    html = app("return htmlBoletoResultado(datos.a);", a=a)
    assert [f"(DE-&lt;{x}&gt;)" in html for x in ("motor", "aparte", "cambio", "cambio2")] == [True] * 4
    assert "con modelo propio" not in html and "que el motor V3 calcula juntos" in html
    viejo = app("return htmlBoletoResultado(datos.a);", a={**a, "piernas": [_pierna_boleto()], "conjunta": None, "independiente": {"n_partidos": 1, "sugerencias": [{**baja, "p_despues": 0.4}]}})
    assert "60%" in viejo and "undefined" not in viejo and "()" not in viejo


def test_una_cuota_minima_estimada_lo_dice():
    x = {"cuota_min_mostrar": 1.5, "momio_min": -200}
    con, sin = app("return datos.xs.map((x) => cuotaMin(x));", xs=[{**x, "cuota_min_estimada": True}, x])
    assert "estimada" in con and "estimada" not in sin
    info = _info(**CON_LAMBDAS)
    html = _tarjeta(info)
    assert html.count(" · ESTIMADA</div>") == sum(m["cuota_min_estimada"] for m in info["mercados"]) > 0


def test_la_app_nueva_con_un_servidor_anterior_no_pinta_huecos():
    """Mientras termina un despliegue: sin los campos nuevos no sale «undefined»."""
    def viejo(x):
        if isinstance(x, dict):
            return {k: viejo(v) for k, v in x.items() if not k.startswith("origen")}
        return [viejo(v) for v in x] if isinstance(x, list) else x
    html = app("return tarjetaDiario(datos.p, {});", p=viejo(_pantalla(_info(**CON_LAMBDAS))))
    pierna = {"jugada": "Gana A", "tipo": "ganador", "p": 0.7, "partido": "A vs B", "alternativas": [{"jugada": "A o empate", "p": 0.8}],
              "c2": {"estado": "confirmada", "p": 0.7, "casas": 5, "nota": "confirmada por 5 casas (70%)"}}
    html += app("return htmlPiernaDraftea(datos.x);", x=pierna)
    html += vista("vTenis", viejo(TENIS))
    assert "undefined" not in html and "null" not in html and "()" not in html


# ------------------------------------------------------------------ el mercado no es una ventaja

def test_ningun_texto_llama_ventaja_a_la_p_de_mercado():
    pantallas = {"app.js": JS, "index.html": HTML, "manifiesto": (RAIZ / "web/manifest.webmanifest").read_text(encoding="utf-8"), "ui/app.py": UI}
    prohibidos = ("opinión del modelo", "Apuesta por esto hoy", "probabilidad real", "VALOR SIN MARGEN", "PROBABILIDADES CALIBRADAS", "Probabilidades calibradas", "RIESGO CONTROLADO")
    assert [(n, t) for n, texto in pantallas.items() for t in prohibidos if t in texto] == []
    lead = JS[JS.index("Los partidos de hoy y de los próximos días"):][:900]
    assert "no es una ventaja" in lead and all(x in lead for x in ("mercado", "derivada", "modelo propio"))


def _porque(p=0.68, p_mod=0.50, p_mk=0.68, **kw):
    return s._porque("Gana A", p, p_mod, p_mk, False, 7.0, [], "INSUFICIENTE", None, {}, {"local": "A"}, "local", **kw)


def test_porque_con_alpha_cero():
    con_cero = _porque(alpha=0.0)[0]
    assert "decisión = mercado" in con_cero and "pesa más el mercado" not in con_cero and "50%" in con_cero and "68%" in con_cero
    assert "pesa más el mercado" in _porque(p=0.65, alpha=0.2)[0]
    assert not any("más fiable" in x for x in _porque(p_mod=0.67, alpha=0.0))
    info = _info({"1X2:1": _fila(0.50, p_modelo=0.40), "1X2:X": _fila(0.26), "1X2:2": _fila(0.24), OVER: _fila(0.52)}, **CON_LAMBDAS)
    motivos = {x.seleccion: x.porque[0] for x in info["_piernas"]}
    assert "decisión = mercado" in motivos["1X2:1"] and "derivada" in motivos["OU:1.5:over"] and "derivada" not in motivos["1X2:1"]


# ------------------------------------------------------------------ comprobación de precio de los parlays

AHORA = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
CASAS = ("pinnacle", "williamhill", "marathonbet", "nordicbet")
UNO_X_DOS = [("1X2:1", 1.50), ("1X2:X", 4.20), ("1X2:2", 6.50), ("OU:2.5:over", 1.80), ("OU:2.5:under", 2.05)]


def _veredicto(sel: str, dif: float = 0.01, cuotas=UNO_X_DOS, horas: float = 2) -> dict:
    df = pd.DataFrame([{"casa": c, "seleccion": x, "cuota": q, "capturada_en": AHORA} for c in CASAS for x, q in cuotas])
    cons = c2.consenso(df, cargar_v3())
    probs = c2.probabilidades(cons)
    return c2.veredicto(probs[sel] + dif, sel, cons, probs, AHORA + timedelta(hours=horas), confirmado=True, cfg=CFG)


@pytest.mark.parametrize("sel", ["OU:1.5:over", "OU:3.5:under", "BTTS:si", "ANOTA:visitante:si", "PA1:local"])
def test_confirmada_solo_si_alguna_casa_cotiza(sel):
    v = _veredicto(sel)
    assert v["estado"] == "derivada" and v["casas"] == 4 and "confirmada" not in v["nota"] and "derivada" in v["nota"]


@pytest.mark.parametrize("sel", ["1X2:1", "DC:1X", "OU:2.5:over"])
def test_lo_que_las_casas_cotizan_sigue_confirmado(sel):
    """La doble oportunidad es la suma de dos precios del 1X2."""
    assert _veredicto(sel)["estado"] == "confirmada"


def test_una_linea_con_precio_propio_se_confirma():
    assert _veredicto("OU:1.5:over", cuotas=[*UNO_X_DOS, ("OU:1.5:over", 1.25), ("OU:1.5:under", 4.00)])["estado"] == "confirmada"


def test_una_derivada_conserva_el_veto_y_las_reservas():
    assert [_veredicto("OU:1.5:over", d)["estado"] for d in (0.03, 0.06, 0.10)] == ["derivada", "con_reservas", "vetada"]
    assert _veredicto("OU:1.5:over", horas=20)["estado"] == "con_reservas"


def test_dos_cerebros_dice_mismo_mercado():
    texto = _veredicto("1X2:1")["texto"]
    assert "mismo mercado" in texto and "4 casas" in texto and "Cerebro 2" not in texto
    pierna = {"jugada": "Gana A", "tipo": "ganador", "p": 0.7, "partido": "A vs B", "c2": _veredicto("1X2:1")}
    assert texto in app("return htmlPiernaDraftea(datos.x);", x=pierna)
    derivada = app("return htmlPiernaDraftea(datos.x);", x={**pierna, "c2": _veredicto("OU:1.5:over")})
    assert "derivada" in derivada and "✓" not in derivada and "dtk-c2 ok" not in derivada
    visible = re.sub(r"/\*.*?\*/", "", JS, flags=re.S)
    assert "Dos cerebros" not in visible and "Cerebro 2" not in visible
    meter = visible[visible.index("async function vMeter"):][:1500]
    assert "mismo mercado" in meter and "no dice que la apuesta convenga" in meter


def test_lo_que_sale_solo_del_modelo_no_dice_mismo_mercado():
    """Una predicción hecha sin cuotas puede parecerse al precio de hoy: coincide, pero no viene de ahí."""
    df = pd.DataFrame([{"casa": c, "seleccion": x, "cuota": q, "capturada_en": AHORA} for c in CASAS for x, q in UNO_X_DOS])
    cons = c2.consenso(df, cargar_v3())
    probs = c2.probabilidades(cons)
    del_modelo, del_mercado = (c2.veredicto(probs["1X2:1"], "1X2:1", cons, probs, AHORA, confirmado=True, cfg=CFG, solo_modelo=x) for x in (True, False))
    assert del_modelo["estado"] == del_mercado["estado"] == "confirmada" and "mismo mercado" in del_mercado["texto"]
    assert "mismo mercado" not in del_modelo["texto"] and "coincide" in del_modelo["texto"] and "4 casas" in del_modelo["texto"]


def test_el_auditor_sabe_que_piernas_son_solo_del_modelo(monkeypatch):
    vistas = []
    monkeypatch.setattr(c2, "consenso", lambda *a: {})
    monkeypatch.setattr(c2, "veredicto", lambda *a, solo_modelo=False, **k: vistas.append(solo_modelo) or {"estado": "derivada"})
    monkeypatch.setattr("golmodel.repositorio.cuotas_vigentes", lambda *a: None)
    conn = type("C", (), {"execute": lambda self, q, *a: [{"id": 1, "espn_id": 1, "fotmob_id": None}] if "FROM partidos" in q else []})()
    pu.auditar(conn, CFG, [{"partido_id": 1, "p": 0.7, "origen": o} for o in ("modelo", "mercado", "derivada")], AHORA)
    assert vistas == [True, False, False]


def test_la_regla_del_auditor_se_distingue_por_su_version():
    """El registro separa los veredictos de antes, que llamaban «confirmada» a lo que ninguna casa cotiza."""
    assert c2.VERSION != "cerebro2-parlays-v1" and _veredicto("1X2:1")["version"] == c2.VERSION


def test_el_consenso_conserva_a_la_casa_de_referencia():
    """Solo cambian los textos: la casa de referencia sigue contando entre las del consenso."""
    assert "pinnacle" in cargar_v3()["cerebro2"]["consenso_mercado"]["casas_elegibles"]


def test_una_pierna_sin_comparar_no_dice_el_tipo_de_error(monkeypatch):
    def truena(*a):
        raise KeyError("x")
    monkeypatch.setattr(c2, "consenso", truena)
    conn = type("C", (), {"execute": lambda self, *a: [], "fetchall": lambda self: []})()
    monkeypatch.setattr("golmodel.repositorio.cuotas_vigentes", lambda *a: None)
    cands = [{"partido_id": 1, "p": 0.7}, {"partido_id": "nba:1", "p": 0.7}]
    pu.auditar(conn, CFG, cands, AHORA)
    assert [c["c2"]["estado"] for c in cands] == ["sin_auditar"] * 2 and all(c["c2"]["texto"] for c in cands)
    assert not any("KeyError" in c["c2"]["texto"] for c in cands)


# ------------------------------------------------------------------ la confianza habla de los datos

def test_confianza_no_se_llama_seguridad():
    assert not any("segur" in x.lower() for x in s.ETIQUETAS.values()) and "Muy probable" in s.ETIQUETAS["segura"]
    x = asdict(next(j for j in _info(**CON_LAMBDAS)["_piernas"] if j.categoria == "segura"))
    texto = s.texto_panel({"fecha": "2026-11-08", "mejores": [x], "rompe": [], "v3": None})
    assert "Segura" not in texto and "respaldo de los datos" in texto and "confianza" not in texto
    assert "🛡️ Segura" not in UI
    html = _tarjeta(_info())
    assert "CONF " not in html and re.search(r"DATOS [\d.]+/10", html)
    assert "Ordenar por confianza" not in JS and "SEGURIDAD PROMEDIO" not in JS and "jugada más segura" not in JS


@pytest.mark.parametrize("pesos", [{}, {10: 1.0, 20: 1.0}, {10: 7.0, 20: 7.0}, {10: 40.0, 20: 40.0}], ids=["sin", "poco", "algo", "mucho"])
def test_confianza_solo_mercado_no_depende_del_historial(pesos):
    """El historial no entra en esa probabilidad, así que tampoco decide si el partido pasa `confianza_min` de los parlays."""
    sels = {k: _fila(p, consenso=True) for k, p in (("1X2:1", 0.70), ("1X2:X", 0.18), ("1X2:2", 0.12), (OVER, 0.55))}
    info, base = (_info(sels, x, solo_mercado=True, **CON_LAMBDAS) for x in (pesos, {}))
    assert info["confianza"] == base["confianza"] and info["razones"] == base["razones"]
    assert len(pu.candidatos_de_panel({"partidos": [info]}, date(2026, 11, 8), INICIO - timedelta(hours=5), CFG, perfil=MX)) > 0


def test_confianza_es_de_la_jugada():
    """Una jugada sin precio propio no hereda «cuotas de referencia» del 1X2."""
    r = {x.seleccion: x.razones for x in _info(**CON_LAMBDAS)["_piernas"]}
    assert any("Pinnacle" in t for t in r["1X2:1"]) and not any("Pinnacle" in t for t in r["OU:1.5:over"])


# ------------------------------------------------------------------ factores de club

def test_factores_de_club_dicen_el_efecto_aplicado(monkeypatch):
    """En clubes se aplica una fracción (`escala_clubes`): los textos dicen esa, y la probabilidad no cambia."""
    monkeypatch.setitem(ps._CACHE, "sedes", None)
    cf = CFG["factores_partido"]
    k = cf["escala_clubes"]
    entero = fp.calcular("Toluca", "Mazatlan FC", fp.cargar_sedes(), cf)
    f = prediccion._factores_club(CFG, {"local": "Toluca", "visitante": "Mazatlan FC", "inicio": None})
    assert (f.mult_local, f.mult_visitante) == pytest.approx((1 + (entero.mult_local - 1) * k, 1 + (entero.mult_visitante - 1) * k), abs=1e-12)
    altitud = next(r for r in f.razones if r.startswith("Altitud"))
    aplicado = {lado: f"{(x - 1) * k * 100:+.0f}%" for lado, x in entero.detalle["altitud_visitante"].items()}
    assert re.findall(r"[+-]\d+%", altitud) == [aplicado["visitante"], aplicado["local"]]
    total = f.razones[-1]
    assert "En total" in total and re.findall(r"[+-]\d+%", total) == [f"{(f.mult_local - 1) * 100:+.0f}%", f"{(f.mult_visitante - 1) * 100:+.0f}%"]


def test_los_factores_de_selecciones_no_cambian_de_texto():
    f = fp.calcular("Toluca", "Mazatlan FC", fp.cargar_sedes(), CFG["factores_partido"])
    assert not any("En total" in r for r in f.razones)
    altitud = f.detalle["altitud_visitante"]["visitante"]
    assert f"{(altitud - 1) * 100:+.0f}%" in f.razones[0]


# ------------------------------------------------------------------ Dashboard, Datos y Cuotas

KPI = {"clave": "Ganador", "titulo": "Gana", "aciertos": 12, "total": 20, "pct": 0.6, "rangos": [], "delta_ayer": 0.012, "delta_inicio": 0.0, "pct_7d": 0.6, "total_7d": 20,
       "pct_mercado": 0.6, "vs_mercado": 0.0, "serie": []}


def test_el_dashboard_no_presenta_ruido_como_aprendizaje():
    html = vista("vDashboard", {"hoy": "2026-11-28", "dias": ["2026-11-27", "2026-11-28"], "partidos": 20, "kpis": [KPI], "log_loss_app": 0.9, "log_loss_mercado": 0.9,
                                "mensajes": ["Gana: 1.2 pts más de acierto que ayer (60.0%)"], "versiones": []})
    assert "60.0%" in html and "ACIERTO PROMEDIO" in html and "días medidos" in html
    assert not re.search(r"ayer|aprend|SEGURIDAD|cómo va mejorando", html)


ESTADO = {"alertas": [], "llaves": {}, "frescura": {}, "consumo_api": {}, "cobertura_ligas": [],
          "modelo": {"version_id": 42, "tipo": "diaria", "creado": "28/11 07:00", "calibrado": True},
          "calibracion": {"version_id": 41, "filas": [{"liga": "Todas (agrupado)", "mercado": "1X2", "alpha": 0.0, "partidos": 336}, {"liga": "EPL", "mercado": "1X2", "alpha": 0.1, "partidos": 90},
                                                      {"liga": "Todas (agrupado)", "mercado": "OU:2.5", "alpha": 0.05, "partidos": 300}]}}


def test_datos_dice_cuanto_pesa_el_modelo():
    html = vista("vDatos", ESTADO)
    assert "calibrado: sí" not in html and "Versión 42" in html
    assert "1X2 0% (336 partidos)" in html and "OU:2.5 5% (300 partidos)" in html and "Peso del modelo propio" in html
    sin = vista("vDatos", {**ESTADO, "calibracion": None})
    assert "peso del modelo propio" in sin and "undefined" not in sin


def test_las_escalas_no_se_confunden():
    """«Alta» es buena en la probabilidad y mala en el riesgo: cada una dice de qué es."""
    html = _tarjeta(_info(crs_total=80, crs_alerta="ALTA"))
    assert not re.search(r">(ALTA|MEDIA|BAJA)<", html) and re.search(r">prob\. (alta|media|baja)<", html) and "riesgo alta" not in html and "riesgo alto" in html


def test_la_unidad_se_explica_junto_al_stake():
    ticket = {"fuente": "v3", "estado": "PROPUESTO", "cuota_combinada": 9.0, "cuota_justa": 8.0, "p_parlay": 0.125, "ev": 0.1, "stake_u": 0.5, "stake_motivo": None, "bloques": []}
    html = vista("vCuotas", [ticket])
    assert "0.50 u" in html and "no son pesos" in html


def test_el_ticket_v3_dice_de_donde_sale():
    ticket = {"fuente": "v3", "estado": "PROPUESTO", "cuota_combinada": 9.0, "cuota_justa": 8.0, "p_parlay": 0.125, "ev": 0.1, "stake_u": 0.0, "stake_motivo": "x", "bloques": []}
    for texto in ("modelo propio", "no quedó guardado", "<b>"):
        html = vista("vCuotas", [{**ticket, "origen": None, "origen_texto": texto}])
        assert f"De dónde sale esta probabilidad: {texto.replace('<', '&lt;').replace('>', '&gt;')}." in html
    assert "De dónde sale" not in vista("vCuotas", [ticket])                             # un servidor anterior no lo manda


def test_datos_pinta_los_avisos_del_ultimo_dia():
    avisos = [{"aviso": "sin cuotas de <pinnacle>", "etapa": "cuotas", "corridas": 2, "ultima": "28/11 07:10"}, {"aviso": "otro", "etapa": "lesiones", "corridas": 1, "ultima": "27/11 15:00"}]
    html = vista("vDatos", {**ESTADO, "avisos_24h": avisos})
    assert "Avisos de las últimas 24 horas" in html and "sin cuotas de &lt;pinnacle&gt;" in html
    assert "cuotas · 2 actualizaciones · la última, 28/11 07:10" in html and "lesiones · 1 actualización · 27/11 15:00" in html
    for sin in ({}, {"avisos_24h": []}):
        assert "últimas 24 horas" not in vista("vDatos", {**ESTADO, **sin})



def test_la_tarjeta_dice_de_cuando_es():
    p = _pantalla(_info()) | {"cuota_texto": "cuotas de <hace 3 h>", "cuota_vencida": True, "prediccion_vieja": True, "prediccion_texto": "predicción de <hace 14 h>"}
    html = app("return tarjetaDiario(datos.p, {});", p=p)
    assert '<span class="chip viejo">🕑 cuotas de &lt;hace 3 h&gt;</span>' in html and '<span class="chip rojo">⏳ predicción de &lt;hace 14 h&gt;</span>' in html
    assert '<span class="chip ok">🕑' in app("return tarjetaDiario(datos.p, {});", p=p | {"cuota_vencida": False})
    ranking = app("S.rkMercado = 'ganador'; return rankingFutbol([datos.p], {});", p=p)
    assert "predicción de &lt;hace 14 h&gt;" in ranking
    for sin in ({k: v for k, v in p.items() if not k.startswith(("cuota_", "prediccion_"))}, _pantalla(_info())):      # un servidor anterior no lo manda
        html = app("return tarjetaDiario(datos.p, {});", p=sin)
        assert "🕑 " not in html and "⏳" not in html and "undefined" not in html and "null" not in html


def test_datos_pinta_vencida_la_fuente_que_dice_el_servidor():
    fuente = {"utc": "", "local": "28/11 07:10", "minutos": 1500}
    chip = lambda v: re.search(r'<span class="chip (\w+)">Lesiones: ', vista("vDatos", {**ESTADO, "frescura": {"Lesiones": v}})).group(1)  # noqa: E731
    assert chip({**fuente, "vencida": False}) == "ok" and chip({**fuente, "minutos": 5, "vencida": True}) == "viejo"
    assert chip(fuente) == "viejo" and chip({**fuente, "minutos": 5}) == "ok"                 # un servidor anterior no lo dice

# ------------------------------------------------------------------ cambiar una pierna

def test_cambiar_una_pierna_pide_volver_a_analizar_el_boleto():
    sug = {"tipo": "bajar", "partido": "A vs B", "de_etiqueta": "Más de 2.5", "a_etiqueta": "Más de 1.5", "p_pierna_antes": 0.5, "p_pierna_despues": 0.75, "cuota_justa_nueva": 1.33,
           "sube_x": 1.5, "p_despues": 0.3}
    html = app("return htmlBoletoResultado(datos.a);", a={"piernas": [], "avisos": [], "independiente": {"sugerencias": [sug], "n_partidos": 1}})
    aviso = html[html.index("Qué sube la probabilidad"):html.index("cambia «")]
    assert "mételo solo si tu casa paga más que la cuota justa" not in aviso
    assert all(x in aviso for x in ("vuelve a analizar el boleto", "cuota mínima con impuestos", "una vez por boleto", "bajar el valor"))


def test_el_resumen_no_presenta_la_mas_probable_como_mejor():
    rompe = {"hora": "14:00", "partido": "A vs B", "razones": ["Partido cerrado"], "alternativa": {"jugada": "A o empate", "p": 0.8}}
    texto = s.texto_panel({"fecha": "2026-11-08", "mejores": [], "rompe": [rompe], "v3": None})
    assert "→ mejor:" not in texto and "más probable: A o empate (80%)" in texto
    assert s.AVISO_CAMBIO in texto and "vuelve a analizar el boleto" in s.AVISO_CAMBIO and "cuota mínima con impuestos" in s.AVISO_CAMBIO
    assert s.AVISO_CAMBIO not in s.texto_panel({"fecha": "2026-11-08", "mejores": [], "rompe": [], "v3": None})
