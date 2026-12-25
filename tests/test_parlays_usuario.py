"""Parlays de «Qué meter» (3-5), «Soñadoras» (6-10) y Boletos: menú abierto, Cerebro 2 por pierna, hasta 3 días, sin repetir partidos."""
from datetime import date, datetime, timedelta, timezone

import pytest

from golmodel.casas import PerfilImpuestos
from golmodel.config import cargar
from golmodel.servicios import parlays_usuario as pu
from tests.impuestos import MX, SIN, despliegue_sin_impuestos

CFG = cargar()
AHORA = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)      # 06:00 en CDMX
DIA = date(2026, 11, 14)


def _p(pid, gana, pa1, conf=8.0, hora="15:00", estado="programado", pred=True):
    return {"partido_id": pid, "liga": "EPL", "liga_nombre": "Premier", "local": f"L{pid}", "visitante": f"V{pid}", "hora": hora,
            "estado": estado, "prediccion": pred, "confianza": conf, "fuente": "mercado + modelo",
            "gana": {"favorito": f"L{pid}", "p": gana}, "primer_gol": {"equipo": f"L{pid}", "p": pa1}}


def test_elige_la_mas_probable_y_filtra():
    pan = {"partidos": [_p(1, 0.70, 0.74), _p(2, 0.80, 0.60), _p(3, 0.50, 0.52), _p(4, 0.9, 0.8, conf=2.0),
                        _p(5, 0.9, 0.8, hora="05:00"), _p(6, 0.9, 0.8, estado="finalizado"), _p(7, 0.9, 0.8)],
           "rompe": [{"partido_id": 7}]}
    pi = pu.piernas_de_panel(pan, DIA, AHORA, CFG, perfil=MX)
    assert {x["partido_id"] for x in pi} == {1, 2}                 # 3 bajo p_min, 4 confianza baja, 5 ya empezó, 6 jugado, 7 rompe
    por = {x["partido_id"]: x for x in pi}
    assert por[1]["tipo"] == "primer_gol" and por[1]["jugada"].startswith("PA(1)") and por[2]["tipo"] == "ganador"
    assert por[1]["sel"] == "PA1:local" and por[2]["sel"] == "1X2:1"
    assert [a["jugada"] for a in por[1]["alternativas"]] == ["Gana L1"]          # la otra jugada del partido, para cambiarla en la casa
    assert por[1]["dia_texto"] == "sáb 14/11"


def test_opciones_sin_repetir_y_probabilidad():
    piernas = [{"partido_id": k, "p": 0.9 - k * 0.02, "dia": "2026-11-14", "inicio": f"2026-11-14T{10 + k:02d}:00"} for k in range(12)]
    ops, rep = pu.armar_opciones(piernas, [3, 4, 5])
    assert [o["n"] for o in ops] == [3, 4, 5] and not rep
    ids = [x["partido_id"] for o in ops for x in o["piernas"]]
    assert len(ids) == len(set(ids))
    assert abs(ops[0]["p"] - 0.9 * 0.88 * 0.86) < 1e-9 and ops[0]["p"] > ops[1]["p"]
    son, rep2 = pu.armar_opciones(piernas, [6, 8, 10])
    assert [o["n"] for o in son] == [6, 8, 10] and rep2              # 24 piernas pedidas con 12 partidos: repite y avisa
    assert pu.armar_opciones(piernas[:2], [3])[0] == []              # ni repitiendo alcanza


def test_mismo_equipo_a_la_misma_hora_se_omite():
    a = {"partido_id": 1, "partido": "Austria vs Iceland", "inicio": "t", "p": 0.64, "dia_texto": "sáb", "hora": "13:45"}
    b = {"partido_id": 2, "partido": "Austria vs Republic of Ireland", "inicio": "t", "p": 0.63, "dia_texto": "sáb", "hora": "13:45"}
    out, av = pu.quitar_duplicados([b, a])
    assert [x["partido_id"] for x in out] == [1] and len(av) == 1


def test_boletos_de_7_por_banda_sin_repetir_partidos():
    from golmodel.servicios.parlays_usuario import armar_boletos
    cands = []
    for i in range(30):
        for tipo, p in (("ganador", 0.6 + (i % 10) * 0.035), ("mas15", 0.72 + (i % 5) * 0.03)):
            cands.append({"partido_id": i, "p": p, "jugada": f"{tipo} {i}", "inicio": f"2026-11-18T{10 + i % 10}:00", "dia": "2026-11-18"})
    bandas = [{"titulo": "seguro", "p_min": 0.75, "p_max": 0.92}, {"titulo": "balanceado", "p_min": 0.66, "p_max": 0.85},
              {"titulo": "paga", "p_min": 0.58, "p_max": 0.75}]
    b = armar_boletos(cands, bandas, 7)
    assert [x["titulo"] for x in b] == ["seguro", "balanceado", "paga"]
    assert all(x["n"] == 7 for x in b)
    ids = [p["partido_id"] for x in b for p in x["piernas"]]
    assert len(ids) == len(set(ids))                                   # ningún partido en dos boletos
    for x, band in zip(b, bandas):
        assert all(band["p_min"] <= p["p"] <= band["p_max"] for p in x["piernas"])
        assert x["p"] == pytest.approx(__import__("math").prod(p["p"] for p in x["piernas"]))
    assert b[0]["p"] > b[2]["p"]                                       # el seguro es más probable que el que paga más
    assert armar_boletos(cands[:6], bandas, 7) == []                  # menos de 7 partidos: no se arma


def _pm(pid, mercados, gana=0.6, empate=0.25, lado="local", fuente="mercado + modelo"):
    x = _p(pid, gana, 0.5)
    x.update(fuente=fuente, mercados=mercados)
    x["gana"].update(empate=empate, lado=lado)
    return x


def _m(clave, pick, p):
    return {"clave": clave, "titulo": {"mas15": "Más de 1.5 goles", "menos35": "Menos de 3.5 goles", "ambos": "Ambos anotan",
                                       "corners": "Córners"}.get(clave, clave), "pick": pick, "p": p}


def test_menu_abierto_toma_la_mas_segura_que_pague():
    pan = {"partidos": [
        _pm(1, [_m("ganador", "L1", 0.60), _m("mas15", "Sí", 0.84), _m("corners", "Más de 7.5", 0.90)]),   # DC 0.85 > Más 1.5; córners no entra
        _pm(2, [_m("ganador", "L2", 0.90), _m("mas15", "Sí", 0.96)], empate=0.07),                         # DC 0.97 y Más 1.5 0.96 > p_max
        _pm(3, [_m("ganador", "V3", 0.55), _m("menos35", "Sí", 0.70)], empate=0.25, lado="visitante")]}
    por = {x["partido_id"]: x for x in pu.piernas_de_panel(pan, DIA, AHORA, CFG, perfil=MX)}
    assert por[1]["tipo"] == "dc" and por[1]["sel"] == "DC:1X" and por[1]["p"] == pytest.approx(0.85)
    assert por[2]["tipo"] == "ganador" and por[2]["p"] == 0.90                                              # la que todavía paga (≥ 1.08)
    assert por[3]["tipo"] == "dc" and por[3]["sel"] == "DC:X2" and por[3]["jugada"] == "Doble oportunidad: L3 o empate"
    assert all(a["jugada"] != por[1]["jugada"] for a in por[1]["alternativas"]) and len(por[1]["alternativas"]) == 2


def test_cerebro2_veta_y_ordena_por_la_conservadora():
    c1 = {"partido_id": 1, "tipo": "ganador", "jugada": "Gana A", "p": 0.80, "c2": {"estado": "vetada", "p": 0.70}}
    c2 = {"partido_id": 1, "tipo": "mas15", "jugada": "Más de 1.5 goles: Sí", "p": 0.78, "c2": {"estado": "confirmada", "p": 0.79}}
    c3 = {"partido_id": 2, "tipo": "ganador", "jugada": "Gana B", "p": 0.84, "c2": {"estado": "con_reservas", "p": 0.78}}
    c4 = {"partido_id": 2, "tipo": "mas15", "jugada": "Más de 1.5 goles: Sí", "p": 0.82, "c2": {"estado": "confirmada", "p": 0.82}}
    por = {x["partido_id"]: x for x in pu.elegir_por_partido([c1, c2, c3, c4], CFG)}
    assert por[1]["jugada"] == "Más de 1.5 goles: Sí" and all(a["jugada"] != "Gana A" for a in por[1]["alternativas"])   # la vetada no sale ni de alternativa
    assert por[2]["jugada"] == "Más de 1.5 goles: Sí"                     # min(0.84, 0.78) = 0.78 < 0.82: gana lo que ambos cerebros ven
    assert pu.p_conservadora(c3) == 0.78 and pu.p_conservadora({"p": 0.7}) == 0.7


def _cuotas(casas, filas):
    import pandas as pd
    t = datetime(2026, 11, 14, 10, 0, tzinfo=timezone.utc)
    return pd.DataFrame([{"casa": c, "seleccion": s, "cuota": q, "capturada_en": t} for c in casas for s, q in filas])


def test_cerebro2_recalcula_con_el_consenso_y_decide():
    from golmodel.cerebro2 import parlays as c2
    from golmodel.config import cargar_v3
    v3 = cargar_v3()
    casas = ["pinnacle", "williamhill", "marathonbet", "nordicbet"]
    df = _cuotas(casas, [("1X2:1", 1.50), ("1X2:X", 4.20), ("1X2:2", 6.50), ("OU:2.5:over", 1.80), ("OU:2.5:under", 2.05)])
    cons = c2.consenso(_cuotas(["pinnacle", "betfair_ex_eu"], [("1X2:1", 1.5), ("1X2:X", 4.2), ("1X2:2", 6.5)]), v3)
    assert cons["p"] == {}                                           # 1 casa elegible (betfair no lo es): sin consenso, nunca se inventa
    cons = c2.consenso(df, v3)
    assert cons["casas"]["1X2"] == 4 and sum(cons["p"][s] for s in ("1X2:1", "1X2:X", "1X2:2")) == pytest.approx(1)
    pr = c2.probabilidades(cons)
    assert pr["DC:1X"] == pytest.approx(pr["1X2:1"] + pr["1X2:X"]) and 0.5 < pr["PA1:local"] < pr["1X2:1"] + 0.1
    assert 0.0 < pr["BTTS:si"] < 1.0 and pr["OU:1.5:over"] > pr["OU:2.5:over"]
    ahora = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    ok = c2.veredicto(pr["1X2:1"] + 0.01, "1X2:1", cons, pr, ahora, confirmado=True, cfg=CFG)
    assert ok["estado"] == "confirmada" and ok["casas"] == 4
    assert c2.veredicto(pr["1X2:1"] + 0.06, "1X2:1", cons, pr, ahora, confirmado=True, cfg=CFG)["estado"] == "con_reservas"
    assert c2.veredicto(pr["1X2:1"] + 0.12, "1X2:1", cons, pr, ahora, confirmado=True, cfg=CFG)["estado"] == "vetada"
    assert c2.veredicto(0.6, "1X2:1", cons, pr, ahora + timedelta(hours=20), confirmado=True, cfg=CFG)["estado"] == "con_reservas"  # cuotas viejas
    assert c2.veredicto(0.9, None, cons, pr, ahora, confirmado=True, cfg=CFG)["estado"] == "con_reservas"                        # córners: sin mercado
    vacio = {"p": {}, "casas": {}, "capturada": None}
    assert c2.veredicto(0.7, "1X2:1", vacio, {}, ahora, confirmado=True, cfg=CFG)["estado"] == "con_reservas"                   # solo modelo, partido confirmado
    v = c2.veredicto(0.7, "1X2:1", vacio, {}, ahora, confirmado=False, cfg=CFG)
    assert v["estado"] == "vetada" and "calendario" in v["nota"]                    # sin cuotas ni ESPN/FotMob: Cruz Azul-León del 27-nov


def test_auditar_marca_cada_pierna_y_deja_fuera_el_calendario_dudoso(monkeypatch):
    """Partido 1: con cuotas de 4 casas. Partido 2: sin cuotas ni ESPN/FotMob (como el Cruz Azul-León fantasma). NBA: sin auditoría multicasa."""
    from golmodel import repositorio as repo
    casas = ["pinnacle", "williamhill", "marathonbet", "nordicbet"]
    df = _cuotas(casas, [("1X2:1", 1.50), ("1X2:X", 4.20), ("1X2:2", 6.50), ("OU:2.5:over", 1.80), ("OU:2.5:under", 2.05)])
    vacio = df.iloc[0:0]
    monkeypatch.setattr(repo, "cuotas_vigentes", lambda conn, pid: df if pid == 1 else vacio)

    class Conn:
        def execute(self, sql, params=None):
            if "FROM partidos" in sql:
                return [{"id": 1, "espn_id": "401", "fotmob_id": None}, {"id": 2, "espn_id": None, "fotmob_id": None}]
            return None
    base = {"dia": "2026-11-14", "dia_texto": "sáb 14/11", "hora": "15:00", "inicio": "2026-11-14T15:00:00-06:00", "partido": "A vs B"}
    cands = [{**base, "partido_id": 1, "tipo": "ganador", "jugada": "Gana A", "p": 0.64, "sel": "1X2:1"},
             {**base, "partido_id": 1, "tipo": "primer_gol", "jugada": "PA(1) A", "p": 0.80, "sel": "PA1:local"},
             {**base, "partido_id": 2, "partido": "C vs D", "tipo": "ganador", "jugada": "Gana C", "p": 0.75, "sel": "1X2:1"},
             {**base, "partido_id": "nba:9", "partido": "E vs F", "tipo": "nba_ml", "jugada": "Gana E", "p": 0.70, "sel": None}]
    res = pu.auditar(Conn(), CFG, cands, datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc))
    est = {(c["partido_id"], c["tipo"]): c["c2"]["estado"] for c in cands}
    assert est[(1, "ganador")] == "confirmada" and est[(1, "primer_gol")] == "vetada"          # PA(1) muy por encima del consenso
    assert est[(2, "ganador")] == "vetada" and "calendario" in cands[2]["c2"]["nota"]
    assert est[("nba:9", "nba_ml")] == "sin_auditar" and res["piernas"]["vetada"] == 2
    cfg = {**CFG, "parlays_usuario": {**CFG["parlays_usuario"], "p_min": 0.60}}                 # «Gana A» (64%) dentro del rango
    elegidas = {x["partido_id"]: x for x in pu.elegir_por_partido(cands, cfg)}
    assert set(elegidas) == {1, "nba:9"} and elegidas[1]["jugada"] == "Gana A"               # el partido dudoso no entra


def test_las_piernas_usan_la_probabilidad_de_decision_no_la_recalibrada():
    recalibrado = {**_m("ganador", "L1", 0.66), "p_original": 0.58, "calibrado": "v3"}
    c = {x["tipo"]: x for x in pu.candidatos_de_panel({"partidos": [_pm(1, [recalibrado], gana=0.58)]}, DIA, AHORA, CFG, perfil=MX)}
    assert c["ganador"]["p"] == 0.58 and c["ganador"]["cuota_justa"] == pytest.approx(1 / 0.58)
    assert c["dc"]["p"] == pytest.approx(0.58 + 0.25)


@pytest.mark.parametrize("perfil, cobra, minima_dc", [
    (MX, 0.93, (1.38, -267)),                      # 1.06 / 0.83 = 1.2771 y en la casa 1.2771 / 0.93 = 1.3732; −268 paga 1.3731
    (SIN, 1.0, (1.28, -360)),                      # −361 paga 1.2770
], ids=["neto", "sin impuestos"])
def test_la_pierna_pide_lo_que_pide_la_tarjeta(perfil, cobra, minima_dc):
    """El umbral lo pone el panel, selección por selección; una pierna que llega sin él lleva el más alto."""
    mas15, corners = _m("mas15", "Sí", 0.80) | {"umbral": 0.04}, _m("corners", "Más de 7.5", 0.72)
    p = _pm(1, [mas15, corners], gana=0.58)
    p["gana"]["umbral_doble"], p["otro_anota"] = 0.06, {"equipo": "V1", "p": 0.70, "umbral": 0.06}
    c = {x["tipo"]: x for x in pu.candidatos_de_panel({"partidos": [p]}, DIA, AHORA, CFG, perfil=perfil)}
    neto = {k: x["cuota_min"] * cobra * x["p"] - 1 for k, x in c.items()}
    assert neto == pytest.approx({"mas15": 0.04, "corners": 0.08, "dc": 0.06, "otro": 0.06})
    assert (c["dc"]["cuota_min_mostrar"], c["dc"]["momio_min"]) == minima_dc


@pytest.mark.parametrize("sin_impuestos", [False, True], ids=["neto", "sin impuestos"])
def test_las_piernas_de_otros_deportes_llevan_la_minima_para_mostrar(monkeypatch, tmp_path, sin_impuestos):
    """Cada deporte dice cuánto hay que cobrar; la pantalla, qué cuota buscar en la casa."""
    from golmodel.motor_nba import servicio as nba
    from golmodel.servicios import sugerencias
    inicio = (AHORA + timedelta(hours=9)).isoformat()
    piernas = [{"partido_id": f"nba:{k}", "dia": "2026-11-14", "dia_texto": "sáb 14/11", "hora": "15:00", "inicio": inicio, "liga": "🏀 NBA",
                "partido": f"A{k} vs B{k}", "tipo": "nba_ml", "jugada": f"Gana A{k}", "detalle": "", "p": 0.70, "cuota_justa": 1 / 0.70,
                "cuota_min": 1.04 / 0.70, "confianza": None, "fuente": "línea", "cuota": None} for k in range(3)]
    monkeypatch.setattr(nba, "piernas_parlay", lambda *a: [dict(x) for x in piernas])
    monkeypatch.setattr(sugerencias, "panel", lambda *a: {"partidos": []})
    cfg = {**CFG, "parlays_usuario": {**CFG["parlays_usuario"], "incluir_nfl": False, "incluir_tenis": False, "incluir_nba": True},
           "nba": {**CFG["nba"], "activo": True}}
    if sin_impuestos:
        despliegue_sin_impuestos(monkeypatch, tmp_path)
    r = pu.armar(type("C", (), {"execute": lambda self, *a: None})(), cfg, DIA, AHORA)
    legs = r["que_meter"][0]["piernas"]
    # 1.04 / 0.70 = 1.4857; entre 0.93, 1.5975
    esperada = (1.04 / 0.70, 1.49, -205) if sin_impuestos else (pytest.approx(1.04 / 0.70 / 0.93), 1.60, -167)
    assert len(legs) == 3 and all((x["cuota_min"], x["cuota_min_mostrar"], x["momio_min"]) == esperada for x in legs)
    assert "con los impuestos ya descontados" in r["nota"] and "una sola vez" in r["nota"]


# ------------------------------------------------------------------ pago de verdad del boleto completo

@pytest.mark.parametrize("sin_impuestos, ganancia", [(False, 272.0), (True, 300.0)], ids=["neto", "sin impuestos"])
def test_ganancia_con_momio_de_la_casa_es_neta(monkeypatch, tmp_path, sin_impuestos, ganancia):
    """100 a 4.00: la casa paga 400, retiene 28 y entrega 372; menos los 100 apostados, 272."""
    if sin_impuestos:
        despliegue_sin_impuestos(monkeypatch, tmp_path)
    r = pu.pago_de_la_casa("4.00", 0.25)
    assert 100 * r["ganancia_por_unidad"] == pytest.approx(ganancia) and 100 * r["pago_por_unidad"] == pytest.approx(ganancia + 100)
    assert r["ev_neto"] == pytest.approx(0.25 * r["pago_por_unidad"] - 1) and r["llega_al_equilibrio"] is sin_impuestos


def test_el_impuesto_del_boleto_va_una_vez():
    """Tres piernas de 0.80: justo 1 / 0.512 = 1.9531. Una sola retención deja 1.8164; la casa tiene que pagar 2.1001."""
    d = pu.numeros_de_dinero(0.8 ** 3, "Caliente", MX)
    assert d["momio_justo"] == pytest.approx(1.953125) and d["pago_por_unidad_justo"] == pytest.approx(1.81640625)
    assert d["cuota_equilibrio_neta"] == pytest.approx(2.1001344) and (d["cuota_min_mostrar"], d["momio_min"]) == (2.11, 111)
    base_ganancia = PerfilImpuestos("g", (("isr", 0.07),), "ganancia", "verificada")
    d = pu.numeros_de_dinero(0.8 ** 3, "Caliente", base_ganancia)                                # 1 + 0.953125 · 0.93 y 1 + 0.953125 / 0.93
    assert d["pago_por_unidad_justo"] == pytest.approx(1.88640625) and d["cuota_equilibrio_neta"] == pytest.approx(2.0248656)


def test_una_pierna_segura_no_tumba_la_seccion():
    d = pu.numeros_de_dinero(1.0, "Caliente", MX)
    assert d["momio_justo"] == 1.0 and d["pago_por_unidad_justo"] is None


def test_ningun_titulo_dice_seguro(monkeypatch):
    """Con la configuración real. El boleto de más arriba sale menos de la mitad de las veces."""
    from golmodel.servicios import sugerencias
    monkeypatch.setattr(sugerencias, "panel", lambda conn, cfg, d, ahora: {"partidos": [_p(k + 100 * d.day, (0.80, 0.70, 0.66)[k % 3], 0.4) for k in range(12)]})
    monkeypatch.setattr(pu, "auditar", lambda *a: {"activo": False})
    r = pu.armar(type("C", (), {"execute": lambda self, *a: None})(), CFG, DIA, AHORA)
    titulos = [x["titulo"] for s in ("que_meter", "sonadoras", "boletos") for x in r[s]]
    assert len(r["boletos"]) == 3 and not [t for t in titulos if "segur" in t.lower()], titulos


def test_el_registro_guarda_lo_mismo_que_antes():
    """`parlays_registro` no lleva dinero: ni el momio justo ni lo neto se escriben, y lo ya guardado no se toca."""
    filas = []
    conn = type("C", (), {"execute": lambda self, sql, v: filas.append((sql, v)) or type("R", (), {"rowcount": 1})()})()
    pierna = {"partido_id": 1, "liga": "LL", "partido": "A vs B", "inicio": "t", "tipo": "gana", "jugada": "Gana A", "p": 0.8, "cuota_min": 1.4}
    armado = {"que_meter": [{"titulo": "Opción A", "n": 1, "p": 0.8, "piernas": [pierna], **pu.numeros_de_dinero(0.8, "Caliente", MX)}]}
    assert pu.registrar(conn, CFG, DIA, AHORA, "recalcular", armado=armado) == 1
    (sql, v), = filas
    assert sql.split("(")[1].split(")")[0] == "dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma"
    assert v[:7] == (DIA, AHORA, "recalcular", "que_meter", "Opción A", 1, 0.8) and "cuota" not in v[7] and "momio" not in v[7]


def test_auditor_de_parlays_deja_rastro(monkeypatch):
    """Cada pierna auditada guarda con qué umbrales y contra qué consenso. Una sin auditoría lo dice; lo demás se escribe como siempre."""
    import json
    from golmodel import repositorio as repo
    from golmodel.cerebro2 import parlays as c2
    df = _cuotas(["pinnacle", "williamhill", "marathonbet", "nordicbet"], [("1X2:1", 1.50), ("1X2:X", 4.20), ("1X2:2", 6.50)])
    monkeypatch.setattr(repo, "cuotas_vigentes", lambda conn, pid: df if pid == 1 else df.iloc[0:0])
    guardadas = []

    class Conn:
        rowcount = 1

        def execute(self, sql, v=None):
            if "FROM partidos" in sql:
                return [{"id": k, "espn_id": "401", "fotmob_id": None} for k in (1, 2)]
            if "INSERT INTO parlays_registro" in sql:
                guardadas.append((json.loads(v[7]), v[8]))
            return self
    base = {"liga": "LL", "partido": "A vs B", "inicio": "t", "tipo": "ganador", "sel": "1X2:1"}
    piernas = [{**base, "partido_id": pid, "jugada": f"Gana {pid}", "p": 0.66} for pid in (1, 2, "nba:9")]

    def registro(cfg):
        pu.auditar(Conn(), cfg, piernas, AHORA)
        pu.registrar(Conn(), cfg, DIA, AHORA, "recalcular", armado={"que_meter": [{"titulo": "A", "n": 3, "p": 0.3, "piernas": piernas}]})
        return guardadas[-1]
    (con_mercado, sin_cuotas, nba), firma = registro(CFG)
    regla = con_mercado["auditor"]
    assert {k: v for k, v in regla.items() if k != "config"} == {"version": c2.VERSION, "aviso_pp": 0.04, "veto_pp": 0.08, "frescura_aviso_h": 12}
    assert con_mercado["c2"] == "confirmada" and con_mercado["casas_c2"] == 4 and con_mercado["p_c2"] == pytest.approx(piernas[0]["c2"]["p"])
    assert (sin_cuotas["c2"], sin_cuotas["p_c2"], sin_cuotas["casas_c2"], sin_cuotas["auditor"]) == ("con_reservas", None, 0, regla)
    assert (nba["c2"], nba["auditor"]) == ("sin_auditar", None)
    assert set(nba) == {*pu.CAMPOS_PIERNA, "c2", "p_c2", "casas_c2", "auditor"}

    # Otro umbral se ve en el rastro y en la huella; la firma (que evita guardar dos veces el mismo parlay) no cambia
    cp = CFG["parlays_usuario"]
    otras, misma = registro({**CFG, "parlays_usuario": {**cp, "cerebro2": {**cp["cerebro2"], "veto_pp": 0.09}}})
    assert otras[0]["auditor"]["veto_pp"] == 0.09 and otras[0]["auditor"]["config"] != regla["config"] and misma == firma
    assert registro({**CFG, "zona_horaria": "UTC"})[0][0]["auditor"] == regla                    # lo que no es del auditor no mueve su huella


def test_la_huella_del_auditor_ve_el_consenso(monkeypatch):
    """Las casas, el mínimo de casas y el devig viven en v3_umbrales.yaml: cambiarlos también se nota."""
    import copy
    from golmodel import config
    antes, v3 = pu._regla_del_auditor(CFG), copy.deepcopy(config.cargar_v3())
    v3["cerebro2"]["consenso_mercado"]["n_min"] = 4
    monkeypatch.setattr(config, "cargar_v3", lambda: v3)
    assert pu._regla_del_auditor(CFG)["config"] != antes["config"]


# ------------------------------------------------------------------ Boletos de 7: qué pierna va primero y qué se dice de cada una
def _pierna(pid, p, estado, p_c2=None, **otros):
    return {"partido_id": pid, "p": p, "jugada": f"Gana {pid}", "inicio": "2026-11-14T15:00", "dia": "2026-11-14", "c2": {"estado": estado, "p": p_c2}, **otros}


def test_boletos_ordenan_por_confirmada_y_p_conservadora():
    """Una pierna que nadie comparó no le quita el lugar a una confirmada por traer un porcentaje un poco más alto."""
    banda = [{"titulo": "balanceado", "p_min": 0.66, "p_max": 0.85}]
    nba = [_pierna(f"nba:{k}", 0.85, "sin_auditar") for k in range(7)]
    futbol = [_pierna(k, 0.80 + k / 1000, "confirmada", 0.79 - k / 1000) for k in range(1, 8)]
    (b,) = pu.armar_boletos(nba + futbol, banda, 7)
    assert {x["partido_id"] for x in b["piernas"]} == set(range(1, 8)) and b["c2_confirmadas"] == 7
    (b,) = pu.armar_boletos(nba + futbol[:4], banda, 7)                                              # si no alcanzan, se completa con las demás
    assert b["c2_confirmadas"] == 4 and sum(str(x["partido_id"]).startswith("nba:") for x in b["piernas"]) == 3
    (b,) = pu.armar_boletos([_pierna(8, 0.84, "confirmada", 0.70)] + futbol, banda, 7)               # entre confirmadas manda la conservadora
    assert 8 not in {x["partido_id"] for x in b["piernas"]}


def test_boletos_eligen_dentro_del_partido_con_la_misma_regla():
    banda = [{"titulo": "x", "p_min": 0.58, "p_max": 0.75}]
    corners = _pierna(1, 0.75, "con_reservas")
    goles = _pierna(1, 0.68, "confirmada", 0.67)
    assert pu.armar_boletos([corners, goles], banda, 1)[0]["piernas"] == [goles]
    assert pu.armar_boletos([corners], banda, 1)[0]["piernas"] == [corners]                          # sola en su partido, sigue saliendo


def test_pierna_sin_mercado_va_rotulada_provisional():
    """Córners y tarjetas conservan su cuota mínima, pero dicen que nadie les ha comparado el porcentaje. También cuando salen de alternativa."""
    tarjetas = {"clave": "tarjetas", "titulo": "Tarjetas (amarillas)", "pick": "Más de 3.5", "p": 0.73}
    p = _pm(1, [_m("mas15", "Sí", 0.80), _m("corners", "Más de 7.5", 0.78), tarjetas], gana=0.40, empate=0.20)
    por = {x["tipo"]: x for x in pu.candidatos_de_panel({"partidos": [p]}, DIA, AHORA, CFG, perfil=MX)}
    assert {k for k, x in por.items() if x["provisional"]} == {"corners", "tarjetas"}
    assert por["corners"]["provisional"].startswith("provisional") and por["corners"]["cuota_min"] > 1 and por["corners"]["cuota_min_mostrar"] > 1
    (elegida,) = pu.piernas_de_panel({"partidos": [p]}, DIA, AHORA, CFG, perfil=MX)
    assert elegida["tipo"] == "mas15" and not elegida["provisional"]
    assert [bool(a["provisional"]) for a in elegida["alternativas"]] == [True, True]


def test_las_tarjetas_de_portugal_llevan_su_propia_advertencia():
    tarjetas = {"clave": "tarjetas", "titulo": "Tarjetas (amarillas)", "pick": "Más de 3.5", "p": 0.73}
    def dice(liga, m):
        p = {**_pm(1, [m]), "liga": liga}
        return {x["tipo"]: x["provisional"] for x in pu.candidatos_de_panel({"partidos": [p]}, DIA, AHORA, CFG, perfil=MX)}[m["clave"]]
    assert "Portugal" in dice("POR", tarjetas) and "Portugal" not in dice("EPL", tarjetas) and "Portugal" not in dice("POR", _m("corners", "Más de 7.5", 0.72))


def test_una_pierna_vetada_no_llega_a_ningun_boleto_ni_al_registro(monkeypatch):
    import json

    from golmodel.servicios import sugerencias
    monkeypatch.setattr(sugerencias, "panel", lambda conn, cfg, d, ahora: {"partidos": [_p(k + 100 * d.day, (0.80, 0.70, 0.66)[k % 3], 0.4) for k in range(14)]})

    def auditar(conn, cfg, cands, ahora):
        for c in cands:
            c["c2"] = {"estado": "vetada" if c["partido_id"] % 7 == 0 else "confirmada", "p": c["p"] - 0.01, "casas": 4, "nota": "x"}
        return {"activo": True}
    monkeypatch.setattr(pu, "auditar", auditar)
    guardado = []

    class Conn:
        rowcount = 1

        def execute(self, sql, v=None):
            if "INSERT" in sql:
                guardado.append(json.loads(v[7]))
            return self
    r = pu.armar(Conn(), CFG, DIA, AHORA)
    todas = [pi for s in ("que_meter", "sonadoras", "boletos") for x in r[s] for pi in x["piernas"]]
    assert len(r["boletos"]) == 3 and todas and not [pi["partido_id"] for pi in todas if pi["c2"]["estado"] == "vetada"]
    pu.registrar(Conn(), CFG, DIA, AHORA, "recalcular", armado=r)
    assert guardado and all(pi["c2"] == "confirmada" and pi["casas_c2"] == 4 and pi["auditor"]["veto_pp"] == 0.08 for g in guardado for pi in g)
