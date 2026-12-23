"""integracion/benchmark.py — V3 en la ruta en vivo (candidatas -> tickets.py + dependencia.py -> cerebro2).

Verificado con datos SINTÉTICOS. Los tests de paridad comparan contra llamadas DIRECTAS a tickets.py y a dependencia.py;
los negativos prueban que ante un fallo de dependencia.py el resultado es ABSTENCIÓN y jamás un ticket por independencia.
"""
from __future__ import annotations

import json
from datetime import timedelta

import numpy as np
import pytest

from golmodel import db
from golmodel.integracion import benchmark as bm
from golmodel.migraciones import aplicar
from golmodel.modelos import incertidumbre as inc
from golmodel.motor import dependencia as dep
from golmodel.motor import tickets as tk
# mundo real: pipeline V2 sobre PostgreSQL (mismos fixtures de test_integracion_candidatas)
from tests.test_integracion import AHORA as AHORA_BD, cargado, cfg, dsn, mundo  # noqa: F401
from tests.test_integracion_candidatas import _dia, poblada, v3  # noqa: F401
from tests.test_tickets import AHORA, _cand, _cfg, _pool, _version


def _json(x):
    return json.dumps(x.a_json(), sort_keys=True)


# ------------------------------------------------------------------ núcleo puro: paridad y fail-closed

def test_decidir_produce_el_mismo_ticket_que_tickets_py_sin_divergencias():
    cfg_v3, pool, ver = _cfg(), _pool(), _version()
    salida, veredicto, error = bm.decidir(pool, {}, ver, cfg_v3, semilla=11, ahora=AHORA)
    directo = tk.generar_tickets(pool, ver, cfg_v3, modo_experimental=cfg_v3["modo_experimental"], semilla=11, ahora=AHORA)
    assert error is None and salida.ticket is not None
    assert _json(salida) == _json(directo)                                       # byte a byte el mismo resultado
    assert salida.ticket.p_conservadora == directo.ticket.p_conservadora


def _piernas_del_ticket(t, pool, ver):
    por_clave = {(c.partido_id, tuple(c.selecciones)): c for c in pool}
    out = []
    for pt in t.piernas:
        c = por_clave[(pt.partido_id, tuple(pt.selecciones))]
        out.append(dep.Pierna(c.partido_id, c.liga, c.lambda_local, c.lambda_visitante, c.rho, tuple(c.selecciones),
                              inc.tau_idiosincratico(ver.c_global, c.peso_efectivo_local),
                              inc.tau_idiosincratico(ver.c_global, c.peso_efectivo_visitante)))
    return out


def test_la_conjunta_del_ticket_es_identica_bit_a_bit_a_dependencia_py_recalculada_aparte():
    """Deuda de las dos rutas de Monte Carlo RESUELTA (2026-11-09): probabilidad_conjunta (la de calibracion_tickets) y la ruta de
    tickets.py comparten fuente de aleatoriedad; mismos inputs y semilla => resultado idéntico (==), no 'dentro de 4 sigma'."""
    cfg_v3, pool, ver = _cfg(), _pool(), _version()
    salida, _, _ = bm.decidir(pool, {}, ver, cfg_v3, semilla=11, ahora=AHORA)
    t = salida.ticket
    sampler = inc.FactorSamplerJerarquico(sigma_g=ver.sigma_g, sigma_liga=ver.sigma_liga)
    r = dep.probabilidad_conjunta(_piernas_del_ticket(t, pool, ver), sampler, cfg_v3, 11)
    assert (r.p_media, r.p_conservadora, r.p_independencia, r.ic, r.lift, r.error_mc) == \
        (t.p_media, t.p_conservadora, t.p_independencia, t.ic, t.lift, t.error_mc)


def test_la_p_conservadora_difiere_del_producto_de_independencia():
    """El defecto que se corrige: con dependencia, la conjunta NO es el producto. (Si fueran iguales no habría nada que integrar.)"""
    salida, _, _ = bm.decidir(_pool(), {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    t = salida.ticket
    prod = float(np.prod([p.p_calibrada for p in t.piernas]))
    assert t.p_conservadora != pytest.approx(prod, rel=1e-6) and t.lift != pytest.approx(1.0, abs=1e-9)


@pytest.mark.parametrize("punto", ["p_pierna_sorteos", "resumir_conjunta", "factores_compartidos"])
def test_si_dependencia_falla_el_resultado_es_abstencion_no_independencia(monkeypatch, punto):
    def roto(*a, **k):
        raise RuntimeError("dependencia rota")
    monkeypatch.setattr(dep, punto, roto)
    salida, veredicto, error = bm.decidir(_pool(), {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    assert salida is None and veredicto is None and "RuntimeError" in error and "dependencia rota" in error
    d = bm.DecisionV3(AHORA.date(), AHORA, None, salida, veredicto, error)
    assert d.estado == "ABSTENCION" and d.ticket is None                       # y NO hay ticket por independencia


def test_el_fallo_de_dependencia_no_deja_pasar_un_ticket_calculado_con_el_producto(monkeypatch):
    """Aunque dependencia falle, si alguien hubiera puesto un respaldo con math.prod habría ticket: no debe haberlo."""
    monkeypatch.setattr(dep, "resumir_conjunta", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    salida, veredicto, error = bm.decidir(_pool(), {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    assert (salida, veredicto) == (None, None) and error.startswith("ValueError")


def test_sin_version_de_calibrador_es_abstencion_con_error_explicito():
    salida, veredicto, error = bm.decidir(_pool(), {}, None, _cfg(), semilla=11, ahora=AHORA)
    assert salida is None and veredicto is None and "ValueError" in error


def test_modo_experimental_viene_de_la_config_y_el_ticket_nunca_es_aprobado():
    cfg_v3 = _cfg()
    assert cfg_v3["modo_experimental"] is True
    salida, veredicto, _ = bm.decidir(_pool(), {}, _version(), cfg_v3, semilla=11, ahora=AHORA)
    assert salida.ticket.modo_experimental is True and salida.ticket.techo_estado == "CON_RESERVAS"
    assert salida.estado == "PROPUESTO" and veredicto.estado != "APROBADO"


def test_la_bandera_no_se_apaga_sin_oos_real():
    cfg_v3 = _cfg()
    cfg_v3["modo_experimental"] = False
    salida, veredicto, error = bm.decidir(_pool(), {}, _version(con="sinteticos"), cfg_v3, semilla=11, ahora=AHORA)
    assert salida is None and "oos_real" in error                              # el candado de tickets.py se respeta


def test_sin_candidatas_es_abstencion_no_error():
    salida, veredicto, error = bm.decidir([], {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    assert error is None and salida.estado == "ABSTENCION" and salida.ticket is None and veredicto is None
    assert bm.DecisionV3(AHORA.date(), AHORA, None, salida, veredicto, error).estado == "ABSTENCION"


def test_version_provisional_nunca_se_declara_calibrada():
    v = bm.version_provisional(_cfg(), AHORA)
    assert v.calibrado_con == "no_calibrado" and v.segmentos_calibrados == []


# ------------------------------------------------------------------ con PostgreSQL real

@pytest.fixture(scope="module")
def bd(poblada):  # noqa: F811
    with db.conectar(poblada) as c:
        aplicar(c)                                        # la 004 llega por el runner real
    return poblada


@pytest.fixture
def con(bd):
    c = db.conectar(bd)
    yield c
    c.rollback()
    c.close()


def test_bd_real_decision_end_to_end_ejecuta_tickets_dependencia_y_es_coherente(con, cfg, v3):  # noqa: F811
    d = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, v3)
    assert d.error is None and d.salida is not None and d.candidatas.candidatas
    assert d.salida.auditoria.n_candidatas == len(d.candidatas.candidatas)
    assert d.salida.auditoria.modo_experimental is True and d.salida.auditoria.calibrado_con == "no_calibrado"
    assert d.estado in {"ABSTENCION", "CON_RESERVAS", "EN_OBSERVACION", "RECHAZADO"} and d.estado != "APROBADO"
    if d.ticket is None:
        assert d.salida.auditoria.motivo_abstencion


def test_bd_real_es_reproducible(con, cfg, v3):  # noqa: F811
    a = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, v3)
    b = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, v3)
    assert _json(a.salida) == _json(b.salida) and a.estado == b.estado and a.candidatas == b.candidatas


def test_bd_real_persistir_guarda_la_decision_y_el_veredicto(con, cfg, v3):  # noqa: F811
    d = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, v3)
    ids = bm.persistir(con, d)
    assert "tickets" in ids
    fila = con.execute("SELECT componente, estado, modo_experimental, calibrado_con FROM auditoria_decisiones WHERE id = %s",
                       (ids["tickets"],)).fetchone()
    assert fila["componente"] == "tickets" and fila["modo_experimental"] is True and fila["calibrado_con"] == "no_calibrado"
    assert ("cerebro2" in ids) == (d.ticket is not None)


# ------------------------------------------------------------------ mercado para Cerebro 2 (cuotas crudas, sin devig, as-of)

def _cands(con, cfg, v3, ahora=AHORA_BD):
    from golmodel.integracion.candidatas import construir_candidatas
    return construir_candidatas(con, _dia(con), ahora, cfg, v3).candidatas


def test_mercado_trae_cuotas_crudas_del_grupo_completo_de_las_casas_elegibles(con, cfg, v3):  # noqa: F811
    from golmodel.modelos.mercados import GRUPO_DE, GRUPOS
    cands = _cands(con, cfg, v3)
    m = bm.mercado_de_candidatas(con, cands, AHORA_BD, cfg, v3)
    elegibles = set(v3["cerebro2"]["consenso_mercado"]["casas_elegibles"])
    assert m and set(m) == {(c.partido_id, tuple(c.selecciones)) for c in cands}
    for (pid, sels), mp in m.items():
        grupo = set(GRUPOS[GRUPO_DE[sels[0]]])
        assert mp.cuotas_por_casa and set(mp.cuotas_por_casa) <= elegibles
        assert tuple(mp.casas_esperadas) == tuple(v3["cerebro2"]["consenso_mercado"]["casas_elegibles"])
        for casa, d in mp.cuotas_por_casa.items():
            assert set(d) == grupo                                        # el grupo COMPLETO de cada casa (para el devig)
            for s, q in d.items():                                        # y son las cuotas crudas de la BD
                bd = con.execute("""SELECT q.cuota FROM cuotas q JOIN casas_apuestas c ON c.id = q.casa_id WHERE q.partido_id = %s
                                    AND c.clave = %s AND q.seleccion = %s AND q.tipo IN ('apertura','actual')
                                    ORDER BY q.capturada_en DESC LIMIT 1""", (pid, casa, s)).fetchone()
                assert q == pytest.approx(float(bd["cuota"]))


def test_mercado_omite_las_piernas_sgp_y_no_inventa_cuotas(con, cfg, v3):  # noqa: F811
    cands = _cands(con, cfg, v3)
    pid = cands[0].partido_id
    casa = con.execute("SELECT id FROM casas_apuestas WHERE clave = %s", (cfg["mercado"]["casa_ejecucion"],)).fetchone()["id"]
    con.execute("INSERT INTO cuotas_sgp (partido_id, casa_id, seleccion_a, seleccion_b, cuota, fuente, capturada_en) "
                "VALUES (%s, %s, '1X2:1', 'OU:2.5:over', 3.4, 'manual', %s)", (pid, casa, AHORA_BD))
    cands2 = _cands(con, cfg, v3)
    m = bm.mercado_de_candidatas(con, cands2, AHORA_BD, cfg, v3)
    assert any(len(c.selecciones) == 2 for c in cands2)
    assert not any(len(k[1]) == 2 for k in m)                             # el SGP no tiene grupo de devig: sin entrada


def test_mercado_con_cuotas_vencidas_queda_vacio_no_se_usan_cuotas_viejas(con, cfg, v3):  # noqa: F811
    cands = _cands(con, cfg, v3)
    tarde = AHORA_BD + timedelta(hours=5, minutes=30)                     # sigue antes del inicio, pero las cuotas ya vencieron
    m = bm.mercado_de_candidatas(con, cands, tarde, cfg, v3)
    assert all(not mp.cuotas_por_casa for mp in m.values())


def test_mercado_no_usa_cuotas_posteriores_a_ahora(con, cfg, v3):  # noqa: F811
    cands = _cands(con, cfg, v3)
    c0 = next(c for c in cands if len(c.selecciones) == 1)
    base = bm.mercado_de_candidatas(con, cands, AHORA_BD, cfg, v3)
    casa = con.execute("SELECT id FROM casas_apuestas WHERE clave = 'pinnacle'").fetchone()["id"]
    con.execute("INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote) "
                "VALUES (%s, %s, %s, 55.0, 'actual', 'manual', %s, gen_random_uuid())",
                (c0.partido_id, casa, c0.selecciones[0], AHORA_BD + timedelta(minutes=30)))
    assert bm.mercado_de_candidatas(con, cands, AHORA_BD, cfg, v3) == base


def test_la_semilla_por_defecto_es_la_fecha_y_la_decision_es_reproducible_con_ella(con, cfg, v3):  # noqa: F811
    dia = _dia(con)
    a = bm.generar_decision_v3(con, dia, AHORA_BD, cfg, v3)
    b = bm.generar_decision_v3(con, dia, AHORA_BD, cfg, v3, semilla=int(dia.strftime("%Y%m%d")))
    assert _json(a.salida) == _json(b.salida)
    assert a.salida.auditoria.semilla == int(dia.strftime("%Y%m%d"))


# ------------------------------------------------------------------ cobertura de las ramas con ticket (la BD sintética casi siempre se abstiene)

def test_el_estado_final_es_el_del_auditor_cuando_hay_ticket():
    cfg_v3, pool, ver = _cfg(), _pool(), _version()
    salida, veredicto, error = bm.decidir(pool, {}, ver, cfg_v3, semilla=11, ahora=AHORA)
    d = bm.DecisionV3(AHORA.date(), AHORA, None, salida, veredicto, error)
    assert veredicto is not None and d.ticket is not None
    assert d.estado == veredicto.estado and d.estado != "ABSTENCION" and d.estado != "APROBADO"


def test_persistir_con_ticket_guarda_decision_de_tickets_y_veredicto_de_cerebro2(con):
    cfg_v3, pool, ver = _cfg(), _pool(), _version()
    salida, veredicto, error = bm.decidir(pool, {}, ver, cfg_v3, semilla=11, ahora=AHORA)
    d = bm.DecisionV3(AHORA.date(), AHORA, None, salida, veredicto, error)
    ids = bm.persistir(con, d)
    assert set(ids) == {"tickets", "cerebro2"}
    filas = {r["componente"]: r for r in con.execute(
        "SELECT componente, estado, ticket_id FROM auditoria_decisiones WHERE id = ANY(%s)", (list(ids.values()),))}
    assert filas["tickets"]["estado"] == "PROPUESTO" and filas["cerebro2"]["estado"] == veredicto.estado
    assert filas["tickets"]["ticket_id"] == filas["cerebro2"]["ticket_id"]               # los une el ticket_id determinista
    assert con.execute("SELECT count(*) AS n FROM evaluaciones_riesgo WHERE auditoria_id = %s", (ids["cerebro2"],)).fetchone()["n"] > 0


def test_persistir_una_decision_con_error_no_escribe_nada(con):
    d = bm.DecisionV3(AHORA.date(), AHORA, None, None, None, "RuntimeError: x")
    antes = con.execute("SELECT count(*) AS n FROM auditoria_decisiones").fetchone()["n"]
    assert bm.persistir(con, d) == {}
    assert con.execute("SELECT count(*) AS n FROM auditoria_decisiones").fetchone()["n"] == antes


def test_version_provisional_respeta_sigma_g_y_sigma_liga_de_la_config():
    cfg_v3 = _cfg()
    cfg_v3["calibracion_tickets"]["version_provisional"].update({"c_global": 0.7, "sigma_g": 0.3, "sigma_liga": {"EPL": 0.2}})
    v = bm.version_provisional(cfg_v3, AHORA)
    assert (v.c_global, v.sigma_g, v.sigma_liga) == (0.7, 0.3, {"EPL": 0.2}) and v.calibrado_con == "no_calibrado"


# ------------------------------------------------------------------ lectura: vistas / API (el ticket V3 llega a /parlays y /tickets)

def _ticket_con_partidos_reales(con, dia):
    """Un ticket PROPUESTO por tickets.py, pero con partido_id de partidos REALES de la BD (para que la vista los resuelva)."""
    from tests.test_tickets import DATOS_POOL
    ids = [r["id"] for r in con.execute("SELECT id FROM partidos ORDER BY id LIMIT %s", (len(DATOS_POOL),))]
    assert len(ids) == len(DATOS_POOL)
    pool = [_cand(i, d[1], d[2], d[3]) for i, d in zip(ids, DATOS_POOL)]
    salida, veredicto, error = bm.decidir(pool, {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    assert salida.ticket is not None
    from golmodel.integracion.candidatas import ResultadoCandidatas
    return bm.DecisionV3(dia, AHORA, ResultadoCandidatas(dia, AHORA, tuple(pool), ()), salida, veredicto, error)


def test_la_decision_se_guarda_con_su_dia_y_se_lee_de_vuelta(con):
    from datetime import date as _d
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 9)
    d = _ticket_con_partidos_reales(con, dia)
    bm.persistir(con, d)
    dec = vistas.decision_v3(con, dia)
    assert dec["dia"] == "2026-11-09" and dec["estado"] == d.veredicto.estado and dec["estado_tickets"] == "PROPUESTO"
    assert dec["modo_experimental"] is True and dec["ticket"]["n"] == d.ticket.n and dec["veredicto"]["estado"] == d.veredicto.estado
    assert vistas.decision_v3(con, _d(2026, 11, 10)) is None                 # otro día: nada


def test_parlays_trae_el_ticket_v3_con_la_forma_que_consume_la_ui(con):
    from datetime import date as _d
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 9)
    d = _ticket_con_partidos_reales(con, dia)
    bm.persistir(con, d)
    filas = vistas.parlays(con, dia)
    f = filas[0]
    assert f["fuente"] == "v3" and f["es_apuesta_del_dia"] is False and f["ranking"] == 1 and f["n_bloques"] == d.ticket.n
    # claves que la UI lee de cada parlay y de cada bloque
    for k in ("cuota_combinada", "cuota_justa", "p_parlay", "ev", "stake_u", "resultado", "ganancia_u", "ganancia_simples_u", "bloques"):
        assert k in f
    assert f["p_parlay"] == pytest.approx(d.ticket.p_conservadora) and f["cuota_justa"] == pytest.approx(1 / d.ticket.p_conservadora)
    assert f["ev"] == pytest.approx(d.ticket.ev_cons) and f["advertencia"] == vistas.ADVERTENCIA_V3
    assert len(f["bloques"]) == d.ticket.n
    for b, pt in zip(f["bloques"], d.ticket.piernas):
        for k in ("local", "visitante", "seleccion_a", "seleccion_b", "p_adj", "cuota", "tipo", "crs_alerta", "crs_total"):
            assert k in b
        assert b["local"] != "?" and b["partido_id"] == pt.partido_id and b["p_adj"] == pytest.approx(pt.p_calibrada)
        assert b["p_conservadora"] == pytest.approx(pt.p_conservadora) and b["cuota"] == pytest.approx(pt.cuota)


def test_el_ticket_v3_dice_de_donde_sale_su_probabilidad(con, cfg, v3):  # noqa: F811
    """La del modelo propio. Lo dice la predicción con la que se armó; una de solo mercado que haya entrado antes dice la suya."""
    from golmodel.servicios import vistas
    dia = _dia(con)
    piernas = bm.generar_decision_v3(con, dia, AHORA_BD, cfg, v3).candidatas.candidatas
    por_partido = {c.partido_id: c for c in piernas if len(c.selecciones) == 1}
    assert len(por_partido) >= 3
    propias = {r["partido_id"]: r["p_modelo"] for r in con.execute(
        """SELECT DISTINCT ON (p.partido_id) p.partido_id, s.p_modelo FROM predicciones p JOIN predicciones_seleccion s ON s.prediccion_id = p.id
           WHERE p.partido_id = ANY(%s) AND s.seleccion = '1X2:1' ORDER BY p.partido_id, p.creada_en DESC, p.id DESC""", (list(por_partido),))}
    assert all(c.calibrada.p_calibrada == pytest.approx(propias[c.partido_id]) for c in piernas if c.selecciones == ("1X2:1",))

    def ticket(ids, asof=AHORA_BD):
        return vistas._ticket_v3_como_parlay(con, {
            "ticket": {"n": len(ids), "p_conservadora": 0.1, "p_media": 0.1, "p_independencia": 0.1, "lift": 1.0, "cuota_combinada": 12.0, "ev_cons": 0.1, "stake_u": 0.0, "promovible": False,
                       "piernas": [{"partido_id": i, "selecciones": ["1X2:1"], "p_calibrada": 0.5, "p_conservadora": 0.4, "cuota": 2.0, "crs_total": 0} for i in ids]},
            "info_asof": asof, "dia": str(dia), "estado": "CON_RESERVAS", "techo_estado": "CON_RESERVAS", "modo_experimental": True, "calibrado_con": "no_calibrado", "advertencia": ""})

    def origen(t):
        return [(x["origen"], x["origen_texto"]) for x in (t, *t["bloques"])]
    uno, dos, tres = list(por_partido)[:3]
    assert origen(ticket([uno, dos])) == [("modelo", "modelo propio")] * 3
    antes = ticket([uno, dos], AHORA_BD - timedelta(days=60))                            # sin la predicción de entonces no se sabe
    assert origen(antes) == [(None, "no quedó guardado")] * 3

    def de_mercado(partido_id, cr, consenso):
        """La predicción de una competición sin modelo propio, posterior a la que ya tiene."""
        pid = con.execute("""INSERT INTO predicciones (partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante, rho, ajuste_local, ajuste_visitante,
                                 matriz, masa_truncada, cr_scores, crs_completo, crs_alerta, crs_version, crs_modo_ajuste)
                             SELECT partido_id, version_id, origen, creada_en, info_hasta, lambda_local, lambda_visitante, rho, 0, 0, matriz, masa_truncada, %s, false, 'INSUFICIENTE',
                                 crs_version, crs_modo_ajuste FROM predicciones WHERE partido_id = %s ORDER BY id DESC LIMIT 1 RETURNING id""",
                          (json.dumps(cr), partido_id)).fetchone()["id"]
        con.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_push, p_mercado, metodo_devig, p_mercado_consenso, alpha,
                           alpha_calibrado, p_adj) VALUES (%s, '1X2:1', 'produccion', 0.5, 0.5, 0, 0.5, 'shin', %s, 0, false, 0.5)""", (pid, consenso))
    de_mercado(dos, {"_solo_mercado": True}, True)
    de_mercado(tres, {"_solo_mercado": False, "_selecciones": {"alpha": 0.3}}, False)
    mezcla = ticket([uno, dos, tres])
    assert origen(mezcla)[1:] == [("modelo", "modelo propio"), ("derivada", "derivada del mercado, sin Pinnacle"), ("derivada", "derivada: mercado 70% · modelo 30%")]
    assert (mezcla["origen"], mezcla["origen_texto"]) == (None, "modelo propio; derivada del mercado, sin Pinnacle; derivada: mercado 70% · modelo 30%")
    sin_prediccion = con.execute("SELECT id FROM partidos p WHERE NOT EXISTS (SELECT 1 FROM predicciones x WHERE x.partido_id = p.id) ORDER BY id LIMIT 1").fetchone()["id"]
    parte = ticket([uno, sin_prediccion])
    assert origen(parte) == [(None, "modelo propio; en 1 de 2 partidos no quedó guardado"), ("modelo", "modelo propio"), (None, "no quedó guardado")]


@pytest.mark.parametrize("pred,origen", [
    (None, None), ({"solo_mercado": None, "alpha": 0.0, "consenso": False}, None), ({"solo_mercado": False, "alpha": 0.0, "consenso": True}, "modelo"),
    ({"solo_mercado": True, "alpha": 0.0, "consenso": False}, "derivada")], ids=["sin_prediccion", "sin_marca", "propio", "solo_mercado"])
def test_sin_con_que_saberlo_el_origen_no_se_supone(pred, origen):
    from golmodel.servicios import vistas
    r = vistas._origen_v3(pred)
    assert r["origen"] == origen and (r["origen_texto"] == "no quedó guardado") == (origen is None)


def test_una_abstencion_no_aparece_como_parlay_pero_si_como_decision(con):
    from datetime import date as _d
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 8)
    salida, veredicto, error = bm.decidir([], {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    bm.persistir(con, bm.DecisionV3(dia, AHORA, None, salida, veredicto, error))
    assert vistas.parlays(con, dia) == []                                     # no hay parlay inventado
    dec = vistas.decision_v3(con, dia)
    assert dec["estado"] == "ABSTENCION" and dec["motivo"] and dec["ticket"] is None and dec["veredicto"] is None


def test_la_ultima_decision_del_dia_manda(con):
    from datetime import date as _d
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 7)
    vacia, _, _ = bm.decidir([], {}, _version(), _cfg(), semilla=11, ahora=AHORA)
    bm.persistir(con, bm.DecisionV3(dia, AHORA, None, vacia, None, None))
    d2 = _ticket_con_partidos_reales(con, dia)
    bm.persistir(con, d2)
    assert vistas.decision_v3(con, dia)["estado_tickets"] == "PROPUESTO"      # la más reciente, no la primera


def test_sin_la_migracion_004_la_vista_devuelve_none_no_inventa(con):
    from datetime import date as _d
    from golmodel.servicios import vistas
    con.execute("DROP TABLE auditoria_decisiones CASCADE")                    # DDL transaccional: el rollback del fixture lo deshace
    assert vistas.decision_v3(con, _d(2026, 11, 9)) is None


def test_api_parlays_y_tickets_sirven_la_decision_v3(con, bd, monkeypatch):
    from datetime import date as _d, datetime, timezone
    from fastapi.testclient import TestClient
    from golmodel.api import main
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 9)
    d = _ticket_con_partidos_reales(con, dia)
    bm.persistir(con, d)
    con.commit()                                                              # la API usa su propia conexión
    try:
        class _S:
            cfg = {"zona_horaria": "America/Mexico_City"}
            reloj = staticmethod(lambda: datetime(2026, 11, 9, 18, tzinfo=timezone.utc))
        main.app.dependency_overrides[main.servicio] = lambda: _S()
        def _conexion():
            c = db.conectar(bd)
            try:
                yield c
            finally:
                c.close()
        main.app.dependency_overrides[main.conexion] = _conexion
        cli = TestClient(main.app)
        pls = cli.get("/parlays/2026-11-09").json()
        assert pls[0]["fuente"] == "v3" and pls[0]["advertencia"] == vistas.ADVERTENCIA_V3     # V3: SU aviso, no el de independencia
        assert main.ADVERTENCIA_INDEPENDENCIA not in [p.get("advertencia") for p in pls if p["fuente"] == "v3"]
        dec = cli.get("/tickets/2026-11-09").json()
        assert dec["estado"] == d.veredicto.estado and dec["ticket"]["n"] == d.ticket.n
        assert cli.get("/tickets/2026-11-10").json() is None
    finally:
        main.app.dependency_overrides.clear()                                # (las filas commiteadas quedan: las tablas son inmutables)


# ------------------------------------------------------------------ cableado en la ruta en vivo (prediccion._ticket_v3)

def _ctx_v3(con, cfg, v3):
    from datetime import date as _d
    resumen = {"avisos": []}
    return _dia(con), AHORA_BD, cfg, resumen, v3, set()


def test_recalcular_ejecuta_v3_y_guarda_la_decision_del_dia(con, cfg, v3):  # noqa: F811
    from golmodel.servicios import prediccion
    dia, ahora, c2, resumen, v, cierres = _ctx_v3(con, cfg, v3)
    prediccion._ticket_v3(con, dia, ahora, c2, resumen, v, cierres)
    x = resumen["tickets_v3"][0]
    assert x["dia"] == str(dia) and x["n_candidatas"] > 0 and "tickets" in x["ids"]
    assert con.execute("SELECT payload ->> 'dia' AS d FROM auditoria_decisiones WHERE id = %s", (x["ids"]["tickets"],)).fetchone()["d"] == str(dia)


def test_si_v3_falla_se_registra_aviso_y_la_conexion_sigue_usable(con, cfg, v3, monkeypatch):  # noqa: F811
    """Fail-closed + aislamiento: sin la 004 el INSERT falla; el SAVEPOINT evita dejar la transacción abortada (los picks
    simples del mismo recálculo siguen) y NO se genera ningún ticket por independencia."""
    from golmodel.servicios import prediccion
    dia, ahora, c2, resumen, v, cierres = _ctx_v3(con, cfg, v3)
    con.execute("DROP TABLE auditoria_decisiones CASCADE")
    prediccion._ticket_v3(con, dia, ahora, c2, resumen, v, cierres)
    assert any("no se pudo generar/guardar" in a and "UndefinedTable" in a for a in resumen["avisos"])
    assert resumen["tickets_v3"][0]["estado"] == "ABSTENCION" and cierres == set()
    assert con.execute("SELECT 1 AS uno").fetchone()["uno"] == 1             # la transacción NO quedó abortada


def test_si_dependencia_falla_en_la_ruta_en_vivo_no_hay_ticket_ni_independencia(con, cfg, v3, monkeypatch):  # noqa: F811
    from golmodel.servicios import prediccion
    dia, ahora, c2, resumen, v, cierres = _ctx_v3(con, cfg, v3)
    antes = con.execute("SELECT count(*) AS n FROM auditoria_decisiones").fetchone()["n"]
    monkeypatch.setattr(dep, "p_pierna_sorteos", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dependencia rota")))
    prediccion._ticket_v3(con, dia, ahora, c2, resumen, v, cierres)
    assert any("ABSTENCIÓN por error" in a and "dependencia rota" in a for a in resumen["avisos"])
    assert resumen["tickets_v3"][0]["estado"] == "ABSTENCION" and resumen["tickets_v3"][0]["ticket"] is False and cierres == set()
    assert con.execute("SELECT count(*) AS n FROM auditoria_decisiones").fetchone()["n"] == antes     # y no se guardó un ticket


def test_sin_config_v3_no_hay_ticket_y_se_avisa(con, cfg):  # noqa: F811
    from golmodel.servicios import prediccion
    resumen = {"avisos": []}
    prediccion._ticket_v3(con, _dia(con), AHORA_BD, cfg, resumen, None, set())
    assert any("config/v3_umbrales.yaml" in a for a in resumen["avisos"]) and "tickets_v3" not in resumen


def test_recalcular_ya_no_usa_modulo2_ni_el_producto_de_probabilidades():
    import inspect
    from golmodel.servicios import prediccion
    src = inspect.getsource(prediccion)
    assert "modulo2" not in src.replace("Los parlays YA NO se arman con modulo2.generar", "") and "math.prod" not in src
    assert not hasattr(prediccion, "entrada_modulo2") and not hasattr(prediccion, "_insertar_parlay")


def test_el_ticket_con_piernas_cierra_esos_partidos_para_la_captura_de_cierre(con, cfg, v3, monkeypatch):  # noqa: F811
    from golmodel.servicios import prediccion
    dia, ahora, c2, resumen, v, cierres = _ctx_v3(con, cfg, v3)
    d = _ticket_con_partidos_reales(con, dia)
    monkeypatch.setattr(bm, "generar_decision_v3", lambda *a, **k: d)
    prediccion._ticket_v3(con, dia, ahora, c2, resumen, v, cierres)
    assert cierres == {pt.partido_id for pt in d.ticket.piernas}


def test_el_ticket_v3_va_primero_y_los_parlays_legados_de_v2_despues(con, monkeypatch):
    from datetime import date as _d
    from golmodel.servicios import vistas
    dia = _d(2026, 11, 9)
    bm.persistir(con, _ticket_con_partidos_reales(con, dia))
    monkeypatch.setattr(vistas, "_parlays_legados", lambda conn, d: [{"fuente": "v2", "ranking": 1, "id": 99}])
    assert [f["fuente"] for f in vistas.parlays(con, dia)] == ["v3", "v2"]
    monkeypatch.setattr(vistas, "_parlays_legados", lambda conn, d: [{"fuente": "v2", "ranking": 1, "id": 99}])
    assert [f["fuente"] for f in vistas.parlays(con, _d(2026, 1, 1))] == ["v2"]          # sin V3 ese día: solo los legados
