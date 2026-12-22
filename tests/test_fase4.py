"""Fase 4: CRS y bankroll (el Módulo 2 se eliminó: los parlays son el ticket V3, tests/test_tickets.py)."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.optimize import minimize_scalar

from golmodel.backtest.sintetico import calendario
from golmodel.config import cargar
from golmodel.modelos import crs as crs_mod
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import probabilidad, probabilidad_push
from golmodel.motor import bankroll as bk

CFG = cargar()
T = datetime(2026, 11, 8, 20, 0, tzinfo=timezone.utc)


# ============================== CRS ==============================

def _historial(equipo="FAV", n=6, gf=2, gc=0, xgf=0.9, xgc=1.8, fin=T):
    """El favorito gana todo pero con xG en contra: sobre-rendimiento y fragilidad."""
    filas = []
    for k in range(n):
        filas.append({"inicio": pd.Timestamp(fin - timedelta(days=7 * (n - k))), "liga": "EPL",
                      "temporada": "2026-2027", "local": equipo, "visitante": f"R{k}",
                      "goles_local": gf, "goles_visitante": gc, "xg_local": xgf, "xg_visitante": xgc})
    return pd.DataFrame(filas)


def _calendario(horas_previo=60, competicion="copa", es_local=False, es_liga=False):
    return pd.DataFrame([{"equipo": "FAV", "inicio": pd.Timestamp(T - timedelta(hours=horas_previo)),
                          "competicion": competicion, "es_local": es_local, "es_liga": es_liga}])


def _tabla_fin_de_temporada():
    """FAV 2º seguro (no alcanza al 1º, no lo alcanza el 5º); RIV a 1 pt del descenso; 2 jornadas."""
    pts = [80, 70, 60, 55, 50] + [45 - k for k in range(12)] + [31, 30, 20]
    eqs = ["L1", "FAV", "E3", "E4", "E5"] + [f"M{k}" for k in range(11)] + ["RIV", "D18", "D19", "D20"]
    df = pd.DataFrame({"equipo": eqs, "pts": pts, "dg": 0, "gf": 0, "pj": 36, "restantes": 2})
    df = df.sort_values("pts", ascending=False).reset_index(drop=True)
    df["pos"] = np.arange(1, 21)
    return df


def _entrada(**kw):
    base = dict(inicio=T, local="FAV", visitante="RIV", p_modelo_local=0.50, p_modelo_visitante=0.22,
                p_mercado_local=0.64, p_mercado_visitante=0.15, historial=_historial(),
                calendario=_calendario(), calendario_completo=True, tabla=_tabla_fin_de_temporada(),
                fronteras=CFG["crs"]["objetivos"]["EPL"])
    base.update(kw)
    return crs_mod.EntradaCRS(**base)


def test_xpts_coherente():
    # λ = 1 y 1: P(empate) = e^-2·Σ1/(k!)² = 0.3085; P(gana) = (1 − 0.3085)/2 = 0.3457
    assert crs_mod.xpts(1.0, 1.0) == pytest.approx(3 * 0.3457 + 0.3085, abs=1e-3)
    assert crs_mod.xpts(3.0, 0.3) > 2.5


def test_crs_todos_los_parametros_activos():
    r = crs_mod.calcular(_entrada(), CFG)
    c = r.componentes
    assert r.favorito == "local" and r.completo
    assert c["divergencia_xpts"].activado and c["divergencia_xpts"].valor > 4
    assert c["brecha_probabilidad"].activado and c["brecha_probabilidad"].valor == pytest.approx(0.14)
    assert c["fatiga"].activado and c["fatiga"].valor == 60.0
    assert c["motivacion"].activado, c["motivacion"].detalle
    assert c["fragilidad_defensiva"].activado and c["fragilidad_defensiva"].valor == pytest.approx(1.8)
    assert (r.puntos_brutos, r.total, r.alerta, r.veto) == (100, 100, "ALTA", True)
    assert set(r.selecciones_vetadas) == {"1X2:1", "AH:local:-1.5", "AH:local:-1.0", "DC:1X"}


def test_crs_sin_riesgo():
    r = crs_mod.calcular(_entrada(p_mercado_local=0.52, p_mercado_visitante=0.22,
                                  historial=_historial(gf=1, gc=1, xgf=1.6, xgc=0.7),
                                  calendario=_calendario(horas_previo=150),
                                  tabla=_tabla_fin_de_temporada().assign(restantes=20)), CFG)
    assert r.total == 0 and r.alerta == "BAJA" and not r.veto and r.selecciones_vetadas == ()


def test_crs_brecha_usa_probabilidad_sin_margen_y_umbral_estricto():
    # brecha exactamente 0.10 NO activa (> 0.10)
    r = crs_mod.calcular(_entrada(p_mercado_local=0.60), CFG)
    assert not r.componentes["brecha_probabilidad"].activado
    r = crs_mod.calcular(_entrada(p_mercado_local=None, p_mercado_visitante=None), CFG)
    assert not r.componentes["brecha_probabilidad"].disponible


def test_crs_fatiga_requiere_previo_exigente_y_calendario_completo():
    r = crs_mod.calcular(_entrada(calendario=_calendario(60, "liga", es_local=True, es_liga=True)), CFG)
    assert not r.componentes["fatiga"].activado                    # previo de liga en casa
    r = crs_mod.calcular(_entrada(calendario_completo=False), CFG)
    assert not r.componentes["fatiga"].disponible                  # sin copas no se puede medir


def test_fatiga_disponible_con_calendario():
    """Descansado no es lo mismo que desconocido: sin partido reciente la fatiga se mide y vale 0."""
    vacio = _calendario().iloc[0:0]
    for cal, valor in ((_calendario(horas_previo=11 * 24), 264.0), (vacio, None)):
        r = crs_mod.calcular(_entrada(calendario=cal), CFG)
        c = r.componentes["fatiga"]
        assert (c.disponible, c.activado, c.puntos, c.maximo, c.valor) == (True, False, 0, 20, valor)
        assert r.completo and r.maximo_disponible == 100 and r.total == 80


def test_fatiga_no_disponible_si_no_se_conoce_el_calendario_del_favorito():
    r = crs_mod.calcular(_entrada(sin_calendario={"FAV": "sin partidos jugados que se conozcan"}), CFG)
    c = r.componentes["fatiga"]
    assert not c.disponible and not c.activado and c.detalle == "sin partidos jugados que se conozcan"
    assert r.maximo_disponible == 80 and not r.completo
    r = crs_mod.calcular(_entrada(sin_calendario={"RIV": "x"}), CFG)                 # solo cuenta el del favorito
    assert r.componentes["fatiga"].activado and r.completo


def _con_senales(activas, faltan=()):
    """Entrada con la configuración real en la que se activan justo las señales `activas` y no se miden las de `faltan`."""
    from golmodel.modelos.crs import PARAMETROS
    frag, div = "fragilidad_defensiva" in activas, "divergencia_xpts" in activas
    h = _historial(gf=2 if div else 1, gc=0 if div else 1, xgf=0.9 if div else 1.6, xgc=1.8 if frag else 0.7)
    if div and not frag:
        h = _historial(xgf=0.2, xgc=1.4)
    if "divergencia_xpts" in faltan:                                                  # queda xG para los últimos 3 y no para los 5
        h.loc[h.index[:2], ["xg_local", "xg_visitante"]] = np.nan
    if "fragilidad_defensiva" in faltan:
        h[["xg_local", "xg_visitante"]] = np.nan
    e = _entrada(historial=h, p_mercado_local=0.64 if "brecha_probabilidad" in activas else 0.55,
                 calendario=_calendario(60 if "fatiga" in activas else 150), calendario_completo="fatiga" not in faltan,
                 tabla=None if "motivacion" in faltan else _tabla_fin_de_temporada().assign(restantes=2 if "motivacion" in activas else 20))
    r = crs_mod.calcular(e, CFG)
    assert {k for k in PARAMETROS if r.componentes[k].activado} == set(activas)
    return r


def test_crs_veta_en_70_y_no_en_69_con_la_config_real():
    assert CFG["crs"]["veto"]["umbral"] == CFG["crs"]["alerta"]["alta"] == 70
    r = _con_senales({"divergencia_xpts", "motivacion", "fragilidad_defensiva"}, faltan={"fatiga"})      # 55 de 80 puntos
    assert (r.total, r.alerta, r.veto, r.selecciones_vetadas) == (69, "MEDIA", False, ())
    # Con los pesos reales ninguna combinación da 70 justos: la frontera se fija moviendo solo los pesos.
    for total, veto in ((69, False), (70, True)):
        cfg = CFG | {"crs": CFG["crs"] | {"pesos": {"divergencia_xpts": total - 50, "brecha_probabilidad": 50, "fatiga": 100 - total,
                                                    "motivacion": 0, "fragilidad_defensiva": 0}}}
        r = crs_mod.calcular(_entrada(calendario=_calendario(150)), cfg)
        assert (r.total, r.alerta, r.veto) == (total, "ALTA" if veto else "MEDIA", veto)
        assert set(r.selecciones_vetadas) == ({"1X2:1", "AH:local:-1.5", "AH:local:-1.0", "DC:1X"} if veto else set())


def test_un_componente_que_no_se_mide_sale_de_la_suma_y_del_maximo():
    """Regla vigente: el CRS es el porcentaje de los puntos que sí se pudieron medir, también para el veto."""
    dos = {"divergencia_xpts", "brecha_probabilidad"}
    assert (_con_senales(dos).total, _con_senales(dos).veto) == (45, False)                                 # 45 de 100
    assert (_con_senales(dos, {"fatiga"}).total, _con_senales(dos, {"fatiga"}).veto) == (56, False)          # 45 de 80
    r = _con_senales(dos, {"fatiga", "motivacion"})
    assert (r.puntos_brutos, r.maximo_disponible, r.total, r.veto) == (45, 60, 75, True) and not r.completo


def test_crs_liga_sin_xg_se_normaliza_y_marca_parcial():
    h = _historial().assign(xg_local=np.nan, xg_visitante=np.nan)
    r = crs_mod.calcular(_entrada(historial=h), CFG)
    assert not r.completo and r.maximo_disponible == 65 and r.puntos_brutos == 65
    assert r.total == 100 and r.veto                                # 3/3 disponibles activados
    r = crs_mod.calcular(_entrada(historial=h, tabla=None), CFG)    # solo 2 disponibles
    assert r.total is None and r.alerta == "INSUFICIENTE" and not r.veto


def test_crs_sin_favorito_claro():
    r = crs_mod.calcular(_entrada(p_mercado_local=0.36, p_mercado_visitante=0.35), CFG)
    assert r.favorito is None and r.alerta == "INSUFICIENTE"


def test_crs_favorito_visitante():
    r = crs_mod.calcular(_entrada(local="RIV", visitante="FAV", p_modelo_local=0.22, p_modelo_visitante=0.50,
                                  p_mercado_local=0.15, p_mercado_visitante=0.64), CFG)
    assert r.favorito == "visitante" and "1X2:2" in r.selecciones_vetadas and "DC:X2" in r.selecciones_vetadas


def test_crs_anti_look_ahead():
    futuro = _historial(fin=T + timedelta(days=60), gf=0, gc=5, xgf=0.1, xgc=4.0)
    a = crs_mod.calcular(_entrada(), CFG)
    b = crs_mod.calcular(_entrada(historial=pd.concat([_historial(), futuro])), CFG)
    assert a.componentes["divergencia_xpts"].valor == b.componentes["divergencia_xpts"].valor
    assert a.componentes["fragilidad_defensiva"].valor == b.componentes["fragilidad_defensiva"].valor


def test_motivacion_temporada_temprana_no_activa():
    t = _tabla_fin_de_temporada().assign(restantes=20)
    est, _ = crs_mod.estado_motivacion(t, "FAV", CFG["crs"]["objetivos"]["EPL"], 3)
    assert est == "normal"


def test_tabla_desde_partidos():
    h = pd.DataFrame([
        {"inicio": pd.Timestamp(T - timedelta(days=3)), "liga": "EPL", "temporada": "S", "local": "A",
         "visitante": "B", "goles_local": 2, "goles_visitante": 0},
        {"inicio": pd.Timestamp(T + timedelta(days=3)), "liga": "EPL", "temporada": "S", "local": "B",
         "visitante": "A", "goles_local": None, "goles_visitante": None}])
    t = crs_mod.tabla(h, "EPL", "S", T)
    assert list(t.equipo) == ["A", "B"] and list(t.pts) == [3, 0] and list(t.restantes) == [1, 1]


def test_tabla_temporada_sin_partidos():
    h = pd.DataFrame([{"inicio": pd.Timestamp(T - timedelta(days=90)), "liga": "EPL", "temporada": "S", "local": "A",
                       "visitante": "B", "goles_local": 2, "goles_visitante": 0}])
    for hist in (h, h.iloc[0:0]):                              # temporada nueva con histórico previo, y sin histórico
        t = crs_mod.tabla(hist, "EPL", "S2", T)
        assert t.empty and list(t.columns) == ["equipo", "pj", "pts", "dg", "gf", "restantes", "pos"]
        assert crs_mod.estado_motivacion(t, "A", CFG["crs"]["objetivos"]["EPL"], 3)[0] == "normal"


# ---- motivación con las jornadas reales de cada liga

# (liga, equipos, partidos por equipo en la última temporada cerrada): tablas públicas de ESPN, consultadas el 21-12-2026
CON_JORNADAS = [("EPL", 20, 38), ("LL", 20, 38), ("SA", 20, 38), ("BR1", 20, 38), ("L1", 18, 34), ("POR", 18, 34), ("BUN", 18, 34),
                ("ERE", 18, 34), ("MX1", 18, 17)]


def _torneo(liga, n, jugadas, temporada="S", fin=T, fase="regular"):
    """`jugadas` jornadas de todos contra todos, una por semana hasta `fin`. Gana siempre el de número más bajo: la tabla más abierta."""
    filas = []
    for k, ronda in enumerate(calendario([f"{i:02d}" for i in range(n)])[:jugadas]):
        for a, b in ronda:
            filas.append({"inicio": pd.Timestamp(fin - timedelta(days=7 * (jugadas - k))), "liga": liga, "temporada": temporada,
                          "local": a, "visitante": b, "goles_local": int(a < b), "goles_visitante": int(b < a), "fase": fase})
    return pd.DataFrame(filas)


def _estados(h, liga, jornadas):
    t = crs_mod.tabla(h, liga, "S", T, jornadas=jornadas)
    return {e: crs_mod.estado_motivacion(t, e, CFG["crs"]["objetivos"][liga], 3) for e in t.equipo}


@pytest.mark.parametrize("liga,n,jornadas", CON_JORNADAS)
def test_motivacion_no_decide_a_media_temporada(liga, n, jornadas):
    for jugadas in (1, jornadas // 3, jornadas // 2):
        t = crs_mod.tabla(_torneo(liga, n, jugadas), liga, "S", T, jornadas=jornadas)
        assert set(t.pj) == {jugadas} and set(t.restantes) == {jornadas - jugadas}
        assert not [e for e, (estado, _) in _estados(_torneo(liga, n, jugadas), liga, jornadas).items() if estado == "sin_objetivos"]


@pytest.mark.parametrize("liga,n,jornadas", CON_JORNADAS)
def test_motivacion_si_decide_al_final(liga, n, jornadas):
    textos = [txt for estado, txt in _estados(_torneo(liga, n, jornadas - 1), liga, jornadas).values() if estado == "sin_objetivos"]
    assert textos and all("con 1 jornadas restantes" in x for x in textos)


@pytest.mark.parametrize("jugados", [1, 2, 3])
def test_motivacion_al_abrir_la_primera_jornada(jugados):
    """Con 2 a 6 equipos en la tabla aún no existe la posición de corte (6.ª y 10.ª en Liga MX): no hay nada decidido."""
    estados = _estados(_torneo("MX1", 18, 1).head(jugados), "MX1", 17)
    assert len(estados) == 2 * jugados and {e for e, _ in estados.values()} == {"normal"}


# Última posición de cada competición europea por la vía de la liga: tablas de la temporada 2026-27, consultadas el 21-12-2026
EUROPA = [("EPL", (4, 5)), ("LL", (4, 5, 6)), ("SA", (4, 5, 6)), ("BUN", (4, 5, 6)), ("L1", (3, 4, 5, 6)), ("ERE", (1, 2, 3, 7)),
          ("POR", (2, 3, 4, 5))]


@pytest.mark.parametrize("liga,cortes", EUROPA)
def test_los_puestos_europeos_son_un_objetivo(liga, cortes):
    objetivos = CFG["crs"]["objetivos"][liga]
    assert set(cortes) <= {o["ultima_posicion"] for o in objetivos if o["tipo"] != "descenso"}
    b = cortes[-1]                                                      # el último puesto europeo y el primero que se queda fuera
    n = next(n for l, n, _ in CON_JORNADAS if l == liga)
    pts = [100 - 7 * k for k in range(n)]                               # todos separados por más de lo que falta por jugar
    pts[b] = pts[b - 1] - 4
    t = pd.DataFrame({"equipo": [f"{k:02d}" for k in range(1, n + 1)], "pts": pts, "pos": range(1, n + 1), "restantes": 2})
    estados = {e: crs_mod.estado_motivacion(t, e, objetivos, 3)[0] for e in t.equipo}
    assert estados[f"{b:02d}"] == estados[f"{b + 1:02d}"] == "normal"
    assert estados[f"{b + 3:02d}"] == "sin_objetivos"
    t.loc[b, "pts"] = pts[b - 1] - 2
    assert crs_mod.estado_motivacion(t, f"{b + 1:02d}", objetivos, 3)[0] == "en_lucha"


def test_la_liguilla_de_liga_mx_es_de_ocho_sin_play_in():
    assert CFG["crs"]["objetivos"]["MX1"] == [{"tipo": "clasificacion", "ultima_posicion": 8}]


def test_partidos_aplazados_cuentan_como_jornadas_restantes():
    h = _torneo("EPL", 20, 36)
    aplazado = h.index[(h.local == "09") | (h.visitante == "09")][4]
    rival = (set(h.loc[aplazado, ["local", "visitante"]]) - {"09"}).pop()
    h.loc[aplazado, ["goles_local", "goles_visitante"]] = np.nan
    t = crs_mod.tabla(h, "EPL", "S", T, jornadas=38).set_index("equipo")
    assert t.loc["09", "pj"] == t.loc[rival, "pj"] == 35 and t.loc["09", "restantes"] == t.loc[rival, "restantes"] == 3
    assert set(t.drop(index=["09", rival]).restantes) == {2}
    t = t.reset_index()

    def decididos(tab):
        return {(e, b) for e in tab.equipo for b in range(1, 20)
                if crs_mod.estado_motivacion(tab, e, [{"tipo": "titulo", "ultima_posicion": b}], 3)[0] == "sin_objetivos"}
    assert decididos(t) < decididos(t.assign(restantes=2))          # con un partido pendiente hay menos cosas decididas


def test_liguilla_no_entra_a_la_tabla_general():
    h = _torneo("MX1", 18, 17, fin=T - timedelta(days=14))
    fase_regular = crs_mod.tabla(h, "MX1", "S", T, jornadas=17)
    ida = pd.DataFrame([{"inicio": pd.Timestamp(T - timedelta(days=3)), "liga": "MX1", "temporada": "S", "local": "07", "visitante": "00",
                         "goles_local": 4, "goles_visitante": 0, "fase": "liguilla"}])
    con_liguilla = crs_mod.tabla(pd.concat([h, ida]), "MX1", "S", T, jornadas=17)
    pd.testing.assert_frame_equal(con_liguilla, fase_regular)
    assert set(con_liguilla.pj) == {17} and set(con_liguilla.restantes) == {0}
    sin_jornadas = crs_mod.tabla(pd.concat([h, ida]), "MX1", "S", T)
    assert set(sin_jornadas.pj) == {17}


def test_apertura_y_clausura_son_dos_tablas():
    h = pd.concat([_torneo("MX1", 18, 17, "2026-Apertura", fin=T - timedelta(days=90)), _torneo("MX1", 18, 3, "2027-Clausura")])
    t = crs_mod.tabla(h, "MX1", "2027-Clausura", T, jornadas=17)
    assert set(t.pj) == {3} and set(t.restantes) == {14}


def _motivacion(liga, h, jornadas, local="FAV", visitante="RIV", fase="regular"):
    tab, motivo = crs_mod.tabla_motivacion(h, liga, "S", T, jornadas, local, visitante, fase)
    e = _entrada(tabla=tab, motivo_sin_tabla=motivo, fronteras=CFG["crs"]["objetivos"]["EPL"], local=local, visitante=visitante)
    return crs_mod.calcular(e, CFG).componentes["motivacion"]


def test_liga_sin_jornadas_deja_el_componente_no_disponible():
    h = _torneo("EPL", 20, 12)
    assert _motivacion("EPL", h, 38, "09", "17").disponible
    c = _motivacion("EPL", h, None, "09", "17")
    assert not c.disponible and not c.activado and c.puntos == 0 and "jornadas" in c.detalle


def test_motivacion_no_aplica_en_eliminatorias():
    h = _torneo("MX1", 18, 17)
    assert not _motivacion("MX1", _torneo("MX1", 18, 16), 17, "00", "07", fase="liguilla").disponible
    assert _motivacion("MX1", _torneo("MX1", 18, 16), 17, "00", "07").disponible                   # última jornada: sí se mide
    assert not _motivacion("MX1", h, 17, "00", "07").disponible                                    # los dos ya completaron sus 17


def test_mas_partidos_que_jornadas_deja_el_componente_no_disponible():
    """Una eliminatoria guardada como 'regular', un partido repetido o un número de jornadas que ya no es el de la liga."""
    h = _torneo("EPL", 20, 35)
    assert not _motivacion("EPL", h, 34, "09", "17").disponible
    assert _motivacion("EPL", h, 38, "09", "17").disponible
    # basta con que a un tercero le sobren partidos: la tabla con la que se mide ya no es la de la fase regular
    otros = pd.concat([_torneo("EPL", 20, 30)] + [_torneo("EPL", 2, 2)] * 5)
    assert dict(zip((t := crs_mod.tabla(otros, "EPL", "S", T, jornadas=38)).equipo, t.pj))["09"] == 30 and t.pj.max() == 40
    assert not _motivacion("EPL", otros, 38, "09", "17").disponible


def test_jornadas_de_cada_liga():
    """Toda liga declara su número o null; el número es el de los partidos jugados en la temporada cerrada y el de su formato."""
    jornadas = CFG["crs"]["jornadas"]
    assert set(CFG["ligas_activas"]) <= set(jornadas) and set(CFG["crs"]["objetivos"]) == set(jornadas)
    assert {k: v for k, v in jornadas.items() if v is not None} == {liga: j for liga, _, j in CON_JORNADAS}
    for liga, n, j in CON_JORNADAS:
        assert j == (n - 1) * (1 if liga == "MX1" else 2)


@pytest.mark.parametrize("valor", [0, -1, 38.0, "38", True])
def test_jornadas_invalidas_no_cargan(tmp_path, valor):
    import yaml
    cfg = cargar()
    cfg["crs"]["jornadas"]["EPL"] = valor
    ruta = tmp_path / "config.yaml"
    ruta.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="crs.jornadas"):
        cargar(ruta)


def test_matriz_ajustada_y_sugerencia_handicap():
    r = crs_mod.calcular(_entrada(), CFG)
    m = matriz_marcadores(1.9, 0.9, -0.06)
    ma = crs_mod.matriz_ajustada(m, r, CFG)
    assert ma.lambda_local == pytest.approx(1.9 * 0.9) and ma.lambda_visitante == pytest.approx(0.9)
    assert probabilidad(ma, "1X2:1") < probabilidad(m, "1X2:1")
    assert sum(probabilidad(ma, s) for s in ("1X2:1", "1X2:X", "1X2:2")) == pytest.approx(1.0)
    sug = crs_mod.sugerencia_handicap(m, "local")
    w = probabilidad(m, "AH:visitante:+1.0")
    pp = probabilidad_push(m, "AH:visitante:+1.0")
    assert sug["AH:visitante:+1.0"]["cuota_justa"] == pytest.approx(1 + (1 - w - pp) / w, abs=1e-3)
    assert sug["AH:visitante:+1.5"]["cuota_justa"] == pytest.approx(1 / probabilidad(m, "AH:visitante:+1.5"), abs=1e-3)
    assert crs_mod.matriz_ajustada(m, crs_mod.calcular(_entrada(p_mercado_local=0.36,
                                                               p_mercado_visitante=0.35), CFG), CFG) is None


# ============================== Bankroll ==============================

def test_kelly_y_kelly_push_son_el_optimo():
    assert bk.kelly(0.55, 2.0) == pytest.approx(0.10)
    opt = minimize_scalar(lambda f: -bk.log_crecimiento(0.55, 2.0, f), bounds=(0, 0.99), method="bounded")
    assert opt.x == pytest.approx(0.10, abs=1e-4)
    f = bk.kelly_push(0.45, 0.30, 1.9)
    opt = minimize_scalar(lambda f: -bk.log_crecimiento_push(0.45, 0.30, 1.9, f), bounds=(0, 0.99), method="bounded")
    assert opt.x == pytest.approx(f, abs=1e-4)


def test_stake_fraccion_y_topes():
    assert bk.stake_u(0.10, fraccion=0.25, max_u=2.0, unidad_pct=0.01) == 2.0      # 2.5u -> tope 2u
    assert bk.stake_u(0.04, fraccion=0.25, max_u=2.0, unidad_pct=0.01) == 1.0
    assert bk.stake_u(-0.01, fraccion=0.25, max_u=2.0, unidad_pct=0.01) == 0.0


def test_exposicion_diaria():
    ap = [bk.Apuesta("a", "simple", frozenset({1}), 2.0, 0.0010), bk.Apuesta("b", "simple", frozenset({1}), 1.5, 0.0009),
          bk.Apuesta("c", "parlay", frozenset({1, 2, 3}), 0.5, 0.0008), bk.Apuesta("d", "simple", frozenset({2}), 2.0, 0.0007),
          bk.Apuesta("e", "simple", frozenset({3}), 2.0, 0.0006)]
    r = bk.asignar_exposicion(ap, max_diaria_u=5.0)
    final = {a.id: a.stake_final_u for a in r.apuestas}
    assert final == {"a": 2.0, "c": 0.5, "d": 2.0, "e": 0.5}            # b: misma partida; e recortada
    assert r.exposicion_u == 5.0 and [a.id for a in r.excluidas] == ["b"]


# ============================== Activación del ajuste CRS ==============================

def _simular_alta(n, efecto_real, semilla=0):
    """Partidos ALTA donde el favorito gana (1 − efecto_real) veces lo que dice el modelo base."""
    from golmodel.modelos.matriz import matriz_marcadores as mm
    rng = np.random.default_rng(semilla)
    filas = []
    for _ in range(n):
        m = mm(1.9, 0.9, -0.05)
        ma = mm(1.9 * 0.9, 0.9, -0.05)              # ajuste CRS (−10% λ del favorito)
        real = mm(1.9 * (1 - efecto_real), 0.9, -0.05)
        p_real = [probabilidad(real, s) for s in ("1X2:1", "1X2:X", "1X2:2")]
        y = rng.choice(3, p=np.array(p_real) / sum(p_real))
        filas.append({"p_sin_1": probabilidad(m, "1X2:1"), "p_sin_X": probabilidad(m, "1X2:X"),
                      "p_sin_2": probabilidad(m, "1X2:2"), "p_con_1": probabilidad(ma, "1X2:1"),
                      "p_con_X": probabilidad(ma, "1X2:X"), "p_con_2": probabilidad(ma, "1X2:2"),
                      "y": y, "fav_gana": int(y == 0), "p_fav_mercado": probabilidad(m, "1X2:1")})
    return pd.DataFrame(filas)


def test_activacion_crs():
    from golmodel.backtest.crs_eval import evaluar as evaluar_crs
    # Si el riesgo es real (favorito rinde 15% menos), el ajuste se puede activar
    r = evaluar_crs(_simular_alta(3000, 0.15))
    assert r.activable and r.diferencia < 0 and r.frecuencia_fav_gana < r.p_fav_mercado_media
    # Si el CRS no detecta nada real, el ajuste NO se activa
    r = evaluar_crs(_simular_alta(3000, 0.0))
    assert not r.activable and r.diferencia > 0
    # Con poca muestra, nunca
    assert "insuficiente" in evaluar_crs(_simular_alta(50, 0.15)).motivo


# ---- criterio propuesto para activar el ajuste (docs/v3_umbrales_prerregistro.md §2.15)

# Producción, 8 al 28-nov-2026, con el CRS anterior: partidos de alerta MEDIA o ALTA y, de ellos, los de alerta ALTA.
DIAS_OBSERVADOS, MEDIA_O_ALTA, SOLO_ALTA = 20, 33, 3
# 63 de los 96 vetos guardados dependían de los puntos de motivación que ya no se dan: el ritmo se descuenta en esa proporción.
DESCUENTO = 1 - 63 / 96
# Si se conociera el calendario completo de todas las ligas, el CRS se dividiría entre 100 y no entre 80: quedarían 500 de cada 703.
MENOR_TOTAL = 500 / 703
# Días con ligas europeas (15-ago a 25-may) desde enero de 2027 hasta la fecha límite del criterio.
TEMPORADAS = [(date(2027, 1, 1), date(2027, 5, 25)), (date(2027, 8, 15), date(2028, 5, 25)), (date(2028, 8, 15), date(2028, 12, 31))]


def _favoritos(n, efecto, semilla, crs=50):
    """`n` favoritos con el mismo pronóstico del mercado que ganan como si su λ fuera (1 − efecto) veces la del mercado."""
    rng = np.random.default_rng(semilla)
    p, real = (probabilidad(matriz_marcadores(1.9 * f, 0.9, -0.05), "1X2:1") for f in (1.0, 1 - efecto))
    return pd.DataFrame({"crs_total": crs, "p_fav_mercado": p, "fav_gana": (rng.random(n) < real).astype(int)})


def test_criterio_de_activacion_del_crs_es_alcanzable():
    from golmodel.backtest.crs_eval import evaluar_senal
    c = CFG["crs"]["ajuste_favorito"]["criterio_propuesto"]
    assert c["crs_min"] == CFG["crs"]["alerta"]["media"] and c["n_min"] == 200
    dias = [(b - a).days for a, b in TEMPORADAS]
    por_dia = MEDIA_O_ALTA / DIAS_OBSERVADOS * DESCUENTO                                   # partidos de CRS >= 40, ya sin la motivación de más
    assert c["n_min"] <= por_dia * MENOR_TOTAL * sum(dias)                                 # llega antes del plazo hasta con el ritmo más bajo
    assert c["n_min"] > por_dia * MENOR_TOTAL * sum(dias[:2])                              # y un plazo de una temporada menos no bastaría
    assert c["n_min"] > 5 * SOLO_ALTA / MEDIA_O_ALTA * por_dia * sum(dias)                 # solo con alerta ALTA, ni al quíntuple de ritmo

    def activa(efecto, altos=0):
        n = c["n_min"]
        return np.mean([evaluar_senal(pd.concat([_favoritos(n - altos, efecto, s), _favoritos(altos, efecto, 10_000 + s, crs=80)]), CFG).activable
                        for s in range(300)])
    assert activa(0.0) <= 0.05 and activa(0.20) >= 0.75               # casi nunca por azar; casi siempre si el favorito rinde 20% menos
    altos = round(c["n_min"] * SOLO_ALTA / MEDIA_O_ALTA)                                    # con la parte de CRS alto que se observó, 63%
    assert activa(0.0, altos) <= 0.05 and 0.55 <= np.mean([activa(0.20, altos), activa(0.20, altos + 2)]) <= 0.72


def test_el_criterio_nuevo_es_una_propuesta_y_el_anterior_sigue_vigente():
    aj = CFG["crs"]["ajuste_favorito"]
    assert aj["modo"] == "sombra" and "CRS ALTA (n >= 200)" in aj["criterio_activacion"] and "log-loss" in aj["criterio_activacion"]
    doc = (Path(__file__).resolve().parents[1] / "docs/v3_umbrales_prerregistro.md").read_text(encoding="utf-8")
    estado, seccion = doc[:doc.index("## 1.")], doc[doc.index("### 2.15"):doc.index("## 3.")]
    assert "§2.15" in estado and "pendiente de aprobación" in estado
    assert "pendiente de aprobación" in seccion and aj["criterio_activacion"] in seccion
    assert f"{TEMPORADAS[-1][1]:%d}-dic-{TEMPORADAS[-1][1].year}" in seccion                # la fecha límite de la cuenta es la del documento


def test_evaluar_senal_cuenta_solo_los_partidos_del_criterio():
    from golmodel.backtest.crs_eval import evaluar_senal
    malos = _favoritos(200, 0.4, 1)
    assert evaluar_senal(malos, CFG).activable
    r = evaluar_senal(malos.iloc[:199], CFG)
    assert not r.activable and "insuficiente" in r.motivo and r.n == 199
    r = evaluar_senal(pd.concat([malos.iloc[:199], _favoritos(500, 0.4, 2, crs=39)]), CFG)
    assert r.n == 199 and not r.activable                                             # por debajo de 40 no cuentan
    sin_mercado = malos.assign(p_fav_mercado=np.nan)
    assert evaluar_senal(sin_mercado, CFG).n == 0 and evaluar_senal(malos.iloc[0:0], CFG).n == 0
    buenos = _favoritos(200, 0.0, 3).assign(fav_gana=1)
    assert not evaluar_senal(buenos, CFG).activable


def test_evaluar_senal_no_mezcla_un_efecto_que_solo_esta_en_la_alerta_media():
    """El ajuste se aplicaría a los de CRS alto: si ahí el favorito no rinde menos, el grupo entero no alcanza."""
    from golmodel.backtest.crs_eval import evaluar_senal
    altos = _favoritos(20, 0.0, 4, crs=80).assign(fav_gana=1)
    r = evaluar_senal(pd.concat([_favoritos(300, 0.4, 5), altos]), CFG)
    assert not r.activable and "CRS alto" in r.motivo
