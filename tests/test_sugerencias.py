"""Panel «Diario» y «Qué meter»: textos, primer gol, confianza, riesgo y α agrupado.
(Los parlays por perfil, «más seguros» y tickets de 5 equipos se retiraron el 2026-11-09: ver tests/test_panel_v3.py.)"""

import pytest

from golmodel.config import cargar
from golmodel.servicios import sugerencias as s
from golmodel.servicios.modelo import alpha_para

CFG = cargar()
CS = CFG["sugerencias"]


def test_texto_jugada_en_lenguaje_de_apuestas():
    assert s.texto_jugada("DC:1X", "Napoli", "Lazio")[0] == "Napoli o empate"
    assert s.texto_jugada("AH:visitante:+1.5", "Napoli", "Lazio") == (
        "Lazio +1.5", "gana, empata o pierde por 1 gol (no pierde por 2 o más)")
    assert s.texto_jugada("OU:2.5:over", "A", "B")[0] == "Más de 2.5 goles"
    assert s.texto_jugada("OU:1.5:under", "A", "B")[0] == "Menos de 1.5 goles"
    assert s.texto_jugada("BTTS:si", "A", "B")[0] == "Ambos anotan"
    assert all(s.texto_jugada(k, "A", "B")[0] != k for k in s.SUGERIBLES)           # todas tienen texto


def test_primer_gol_es_coherente():
    pl, pv, p0 = s.primer_gol(1.6, 1.1)
    assert pl + pv + p0 == pytest.approx(1.0) and pl > pv
    a, b, _ = s.primer_gol(1.3, 1.3)
    assert a == pytest.approx(b)
    assert s.primer_gol(2.5, 1.1)[0] > s.primer_gol(1.6, 1.1)[0]                      # más λ, más probable
    assert s.primer_gol(0.4, 0.3)[2] > s.primer_gol(2.0, 2.0)[2]                      # pocos goles → más 0-0


def _conf(**kw):
    base = dict(peso_min=30, mercado_ok=True, consenso=False, p_fav_modelo=0.60, p_fav_mercado=0.60,
                alpha_calibrado=True, crs_alerta="BAJA", ajuste_bajas=0.0)
    return s.calcular_confianza(**{**base, **kw})


def test_confianza_sube_con_respaldo_y_baja_con_dudas():
    buena, _ = _conf()
    assert buena >= 8
    assert _conf(mercado_ok=False)[0] < buena - 1.5                    # sin cuotas de referencia
    assert _conf(p_fav_modelo=0.45)[0] < buena                           # modelo y mercado discrepan
    assert _conf(crs_alerta="ALTA")[0] < _conf(crs_alerta="BAJA")[0]
    assert _conf(peso_min=2)[0] < buena
    peor, razones = _conf(peso_min=2, mercado_ok=False, crs_alerta="ALTA", alpha_calibrado=False, ajuste_bajas=-0.1)
    assert 0 <= peor <= 10 and peor < 3 and razones
    assert _conf(peso_min=100, p_fav_modelo=0.6, p_fav_mercado=0.6, crs_alerta="BAJA")[0] <= 10


def _p(pid, p, conf=8.0, hora="09:00", sel="DC:1X", umbral=0.04):
    return s.Pierna(partido_id=pid, liga="EPL", partido=f"L{pid} vs V{pid}", hora=hora, seleccion=sel, jugada=f"J{pid}",
                    detalle="", p=p, cuota_justa=1 / p, cuota_min=(1 + umbral) / p, umbral=umbral, derivada=False,
                    confianza=conf, categoria="segura", puntaje=s._puntaje(p, conf))


def _info(**kw):
    base = {"partido_id": 1, "liga": "EPL", "hora": "09:00", "local": "A", "visitante": "B",
            "gana": {"favorito": "A", "p": 0.60, "empate": 0.22, "rival": "B", "p_rival": 0.18, "margen": 0.42},
            "crs": {"total": 20, "alerta": "BAJA", "veto": False}, "confianza": 8.0,
            "p_fav_modelo": 0.60, "p_fav_mercado": 0.61, "_piernas": [_p(1, 0.8)]}
    base.update(kw)
    return base


def test_rompe_parlays_solo_con_senales_reales():
    assert s.riesgo_del_favorito(_info(), CFG) is None                                   # partido sano
    r = s.riesgo_del_favorito(_info(crs={"total": 80, "alerta": "ALTA", "veto": True}), CFG)
    assert r and any("CRS" in x for x in r["razones"])
    r = s.riesgo_del_favorito(_info(p_fav_modelo=0.50, p_fav_mercado=0.62), CFG)          # modelo ≪ mercado
    assert r and any("más débil que el mercado" in x for x in r["razones"])
    r = s.riesgo_del_favorito(_info(gana={"favorito": "A", "p": 0.42, "empate": 0.33, "rival": "B", "p_rival": 0.25,
                                          "margen": 0.17}), CFG)
    assert r and any("cerrado" in x for x in r["razones"])
    r = s.riesgo_del_favorito(_info(p_fav_modelo=0.50, p_fav_mercado=0.62,
                                    _piernas=[_p(1, 0.80, sel="DC:1X"), _p(1, 0.40, sel="AH:visitante:+1.5")]), CFG)
    assert r["alternativa"]["jugada"] == "J1"                                              # alternativa probable
    r = s.riesgo_del_favorito(_info(p_fav_modelo=0.50, p_fav_mercado=0.62, _piernas=[_p(1, 0.40, sel="DC:1X")]), CFG)
    assert r["alternativa"] is None                                                       # no se ofrece una de 40%


def test_categoria_depende_de_probabilidad_y_confianza():
    assert s._categoria(0.80, 8.0, CS) == "segura"
    assert s._categoria(0.80, 3.0, CS) == "equilibrada"          # poca confianza: no se llama «segura»
    assert s._categoria(0.60, 9.0, CS) == "equilibrada"
    assert s._categoria(0.40, 9.0, CS) == "arriesgada"


def test_alpha_con_respaldo_agrupado_para_ligas_chicas():
    hp = {"alpha": {"EPL": {"1X2": {"valor": 0.10}, "OU:2.5": {"valor": 0.0}},
                    "_global": {"1X2": {"valor": 0.20}, "OU:2.5": {"valor": 0.05}}}}
    assert alpha_para(hp, CFG, "EPL", "1X2") == (0.10, True)                              # propio y calibrado
    assert alpha_para(hp, CFG, "MX1", "1X2") == (0.20, False)                             # agrupado, no propio
    assert alpha_para(hp, CFG, "MX1", "OU:2.5") == (0.05, False)
    f = CFG["mercado"]["factor_alpha_no_calibrado"]
    assert alpha_para(hp, CFG, "MX1", "BTTS") == (pytest.approx(f * 0.20, abs=1e-4), False)
    assert alpha_para({"alpha": {}}, CFG, "MX1", "1X2") == (CFG["mercado"]["alpha_por_defecto"], False)
    assert CFG["mercado"]["alpha_por_defecto"] <= 0.25                                    # el mercado manda por defecto


def test_porque_dice_lo_que_los_datos_realmente_dicen():
    r = s._porque("Gana A", 0.62, 0.50, 0.68, False, 7.0, [], "ALTA", 75.0, {"local": "GGPEG"}, {"local": "A"}, "local")
    txt = " | ".join(r)
    assert "Modelo 50%" in txt and "mercado sin margen 68%" in txt and "α por defecto" in txt
    assert "menos que el mercado" in txt and "CRS 75.0" in txt and "GGPEG" in txt


def test_discrepancia_por_pocos_datos_no_acusa_al_favorito():
    """Caso real (Hoffenheim–Schalke): el modelo dudaba porque el rival casi no tenía historial; eso no es
    fragilidad del favorito, así que no debe marcarlo como «rompe parlays»."""
    dudoso = _info(p_fav_modelo=0.57, p_fav_mercado=0.78, gana={**_info()["gana"], "p": 0.78}, peso_min=9.5)
    assert s.riesgo_del_favorito(dudoso, CFG) is None
    con_datos = _info(p_fav_modelo=0.57, p_fav_mercado=0.78, gana={**_info()["gana"], "p": 0.78}, peso_min=40.0)
    assert "más débil que el mercado" in " ".join(s.riesgo_del_favorito(con_datos, CFG)["razones"])


# ------------------------------------------------------------------ alineación y bajas

ALINEACION = {"estado": "publicada", "nivel": "alto", "aviso": "Faltan titulares habituales — Local: Uno (fuera de la convocatoria)"}
PREVIO = {"estado": "pendiente", "nivel": "medio", "aviso": "Bajas probables (aún sin alineación) — Visitante: Dos (lesión)"}


@pytest.fixture
def panel_de(monkeypatch):
    """`panel_de({partido: alineación}, max_mejores=…)`: el panel de dos partidos con 5.3 de respaldo. El 1 tiene las jugadas un poco más probables que el 2."""
    from datetime import datetime, timedelta, timezone

    import pandas as pd

    from golmodel.modelos.matriz import matriz_marcadores
    from golmodel.servicios import alineaciones
    from tests.test_panel_valores import ZONA, _Conn, _Filas, _partido

    ahora = datetime(2026, 11, 8, 15, 0, tzinfo=timezone.utc)
    lam = {1: (1.90, 0.90), 2: (1.85, 0.92)}
    filas = [_partido(partido_id=k, local=f"Local {k}", visitante=f"Visita {k}", inicio=ahora + timedelta(hours=5), liga_id=1, arbitro=None,
                      prediccion_id=k, version_id=None, crs_alerta="MEDIA", ajuste_local=-0.1, lambda_mercado_local=a, lambda_mercado_visitante=b, rho=-0.05,
                      matriz=matriz_marcadores(a, b, -0.05).aplanada()) for k, (a, b) in lam.items()]

    class Conn(_Conn):
        def transaction(self):
            import contextlib
            return contextlib.nullcontext()

        def execute(self, sql, params=None):
            if "FROM predicciones_seleccion" not in sql:
                return _Filas()
            return _Filas({"prediccion_id": k, "seleccion": sel, "p_modelo": p, "p_mercado": p, "p_adj": p, "alpha": 0.0, "alpha_calibrado": True,
                           "p_mercado_consenso": True} for k in lam for sel, p in (("1X2:1", 0.60), ("1X2:X", 0.24), ("1X2:2", 0.16)))

    monkeypatch.setattr(s, "_cargar", lambda conn, d: [dict(f) for f in filas])
    monkeypatch.setattr(s, "panel_v3", lambda conn, d, zona: None)
    monkeypatch.setattr(s, "_escudos", lambda conn, partidos, filas: None)
    monkeypatch.setattr(s.repo, "tiene_tabla", lambda conn, nombre: nombre == "plantilla_jugadores")
    monkeypatch.setattr(s.repo, "cuotas_vigentes", lambda conn, pid: pd.DataFrame())

    def armar(alineacion: dict, con_analisis: bool = True, **cs):
        def analizar(conn, pid, ahora):
            if not con_analisis:
                raise RuntimeError("sin alineaciones")
            return alineacion.get(pid, {"estado": "sin_datos"})
        monkeypatch.setattr(alineaciones, "analizar", analizar)
        return s.panel(Conn(), CFG | {"sugerencias": CS | cs}, filas[0]["inicio"].astimezone(ZONA).date(), ahora)
    return armar


def _tarjeta(pan, pid):
    return next(p for p in pan["partidos"] if p["partido_id"] == pid)


@pytest.mark.parametrize("al, rebaja", [(ALINEACION, 1.0), (PREVIO, 0.5)])
def test_rebaja_por_alineacion_llega_a_piernas_y_mejores(panel_de, al, rebaja):
    antes, pan = panel_de({}), panel_de({1: al})
    uno, dos = _tarjeta(pan, 1), _tarjeta(pan, 2)
    previa = _tarjeta(antes, 1)
    minimo = CS["confianza_min_segura"]
    assert round(previa["confianza"] - rebaja, 1) == uno["confianza"] < minimo <= previa["confianza"]
    assert "segura" in {j["categoria"] for j in previa["jugadas"]}

    assert uno["jugadas"] and {j["confianza"] for j in uno["jugadas"]} == {uno["confianza"]}           # las piernas, la de su tarjeta
    assert "segura" not in {j["categoria"] for j in uno["jugadas"]}
    for j in uno["jugadas"]:
        assert j["categoria"] == s._categoria(j["p"], uno["confianza"], CS) and j["puntaje"] == s._puntaje(j["p"], uno["confianza"])
        assert j["razones"][-1] == al["aviso"]                                                          # y dicen por qué bajó
    de = {x["partido_id"]: x for x in pan["mejores"]}
    assert de[1]["confianza"] == uno["confianza"] and de[1]["categoria"] != "segura" and de[2]["confianza"] == dos["confianza"]
    assert [x["partido_id"] for x in antes["mejores"]] == [1, 2] and [x["partido_id"] for x in pan["mejores"]] == [2, 1]
    assert [x["partido_id"] for x in panel_de({1: al}, max_mejores=1)["mejores"]] == [2]                # con un solo lugar, entra el otro

    # lo demás no se mueve: ni qué jugadas son, ni su probabilidad, ni su cuota, ni el otro partido
    mueve = {"confianza", "categoria", "puntaje", "razones"}
    assert [{k: v for k, v in j.items() if k not in mueve} for j in uno["jugadas"]] == [{k: v for k, v in j.items() if k not in mueve} for j in previa["jugadas"]]
    assert dos == _tarjeta(antes, 2) and uno["mercados"] == previa["mercados"]


@pytest.mark.parametrize("al", [{"estado": "publicada", "nivel": "bajo", "aviso": "Alineación publicada: están los titulares habituales."},
                                {"estado": "pendiente"}, {"estado": "sin_datos"}])
def test_sin_titulares_fuera_el_panel_queda_igual(panel_de, al):
    antes, pan = panel_de({}), panel_de({1: al, 2: al})
    for p in pan["partidos"]:
        p.pop("alineacion", None)
    assert pan == antes == panel_de({}, con_analisis=False)
