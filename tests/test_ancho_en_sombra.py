"""El modo sombra de `dependencia.modo_ancho`: la versión 2 de la conjunta se calcula y se guarda al lado, y nada de lo que se ve cambia.

PostgreSQL real con el mundo sintético. Boleto y soñadora no se guardan en la base: su comparación queda en el log."""
from __future__ import annotations

import copy
import dataclasses
import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from golmodel.backtest.calibracion_tickets import METODO_ANCHO
from golmodel.integracion import almacen_calibradores as al
from golmodel.integracion import benchmark as bm
from golmodel.integracion import sonadoras as son
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_v2 as dv2
from golmodel.servicios import vistas
from tests.test_almacen_calibradores import _v
from tests.test_boleto import _momento, _partidos
from tests.test_boleto_analizar import MERCADO, MODELO, _analizar, _leg, _predecir
from tests.test_integracion import AHORA as AHORA_BD, RAIZ, cargado, cfg, dsn, mundo  # noqa: F401
from tests.test_integracion_benchmark import bd, con  # noqa: F401
from tests.test_integracion_candidatas import _dia, poblada, v3  # noqa: F401
from tests.test_tickets import AHORA, _cand, _cfg, _pool, _version

EN_T = AHORA.replace(tzinfo=timezone.utc)


def _json(x):
    return json.dumps(x.a_json(), sort_keys=True)


def _comparar(con, pool, version, cfg_v3, salida):  # noqa: F811
    return bm.comparar_ancho(con, pool, {}, salida, version, cfg_v3, semilla=11, ahora=AHORA)


def _lineas(caplog, que):
    return [json.loads(r.getMessage().split(f"sombra_ancho {que} ", 1)[1]) for r in caplog.records if r.getMessage().startswith(f"sombra_ancho {que} ")]


# ------------------------------------------------------------------ ticket del día
def test_la_decision_del_dia_es_la_misma_y_la_comparacion_se_guarda_a_su_lado(con, cfg, v3, monkeypatch):  # noqa: F811
    dia = _dia(con)
    d = bm.generar_decision_v3(con, dia, AHORA_BD, cfg, v3)
    con_sombra = con.execute("SELECT payload FROM auditoria_decisiones WHERE id = %s", (bm.persistir(con, d)["tickets"],)).fetchone()["payload"]
    vista = vistas.decision_v3(con, dia)
    monkeypatch.setattr(bm, "comparar_ancho", lambda *a, **k: None)
    sin = bm.generar_decision_v3(con, dia, AHORA_BD, cfg, v3)
    sin_sombra = con.execute("SELECT payload FROM auditoria_decisiones WHERE id = %s", (bm.persistir(con, sin)["tickets"],)).fetchone()["payload"]
    assert _json(d.salida) == _json(sin.salida) and d.veredicto == sin.veredicto and d.estado == sin.estado
    assert d.salida.auditoria.version_dependencia == dep.VERSION and dataclasses.replace(d, salida=sin.salida, sombra=None) == sin
    sombra = con_sombra.pop("sombra_ancho")
    assert con_sombra == sin_sombra and sombra == d.sombra
    despues = vistas.decision_v3(con, dia)
    assert {k: v for k, v in vista.items() if k not in ("id", "creado_en")} == {k: v for k, v in despues.items() if k not in ("id", "creado_en")}
    assert "sombra_ancho" not in json.dumps(vista, default=str)
    assert sombra["version_dependencia"] == dv2.VERSION and sombra["piernas"] and {p["partido_id"] for p in sombra["piernas"]} <= {c.partido_id for c in d.candidatas.candidatas}


def test_la_comparacion_es_la_decision_que_daria_la_version_nueva(con):  # noqa: F811
    cfg_v3, pool, hoy = _cfg(), _pool(edge=1.25), _version(c=0.9, sigma_liga=0.0, con="oos_real")
    salida, veredicto, _ = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=AHORA)
    s = _comparar(con, pool, hoy, cfg_v3, salida)
    nueva, v, _ = bm.decidir(pool, {}, hoy, dv2.en_activo(cfg_v3), semilla=11, ahora=AHORA)          # sin versión propia: la misma de hoy
    assert (s["estado"], s["c_global"], s["c_global_hoy"], s["sin_peso_efectivo"]) == (v.estado, 0.9, 0.9, [])
    assert {k: s["ticket"][k] for k in ("n", "p_media", "p_conservadora", "ev_cons", "stake_u")} == {
        k: getattr(nueva.ticket, k) for k in ("n", "p_media", "p_conservadora", "ev_cons", "stake_u")}
    assert s["ticket"]["piernas"] == [[p.partido_id, list(p.selecciones)] for p in nueva.ticket.piernas]
    de_hoy = {(p.partido_id, p.selecciones): p.p_conservadora for p in salida.ticket.piernas}
    for x in s["piernas"]:
        k = (x["partido_id"], tuple(x["selecciones"]))
        assert x["p"] == nueva.diagnostico["cotas"][k][0] and x["p_conservadora"] == nueva.diagnostico["cotas"][k][1] < x["p"]
        assert k not in de_hoy or x["p_conservadora_hoy"] == de_hoy[k]
    assert len(s["piernas"]) == len(pool) and "cotas" not in salida.a_json()


def test_las_consultas_del_manual_leen_la_comparacion(con):  # noqa: F811
    cfg_v3, pool, hoy = _cfg(), _pool(edge=1.25), _version(c=0.9, sigma_liga=0.0, con="oos_real")
    salida, veredicto, error = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=AHORA)
    s = _comparar(con, pool, hoy, cfg_v3, salida)
    for sombra in ({"error": "una anterior del mismo día"}, s):
        bm.persistir(con, bm.DecisionV3(date(2026, 11, 9), AHORA, None, salida, veredicto, error, sombra=sombra))
    manual = (RAIZ / "docs/operacion.md").read_text(encoding="utf-8").split("## 19.", 1)[1]
    por_dia, por_p = (x.split("```", 1)[0] for x in manual.split("```sql")[1:])
    f, = [x for x in con.execute(por_dia) if x["dia"] == "2026-11-09"]
    assert (f["error"], f["n_hoy"], f["n_nuevo"], f["dictamen_nuevo"]) == (None, str(salida.ticket.n), str(s["ticket"]["n"]), s["estado"])
    assert float(f["cota_hoy"]) == pytest.approx(salida.ticket.p_conservadora, abs=1e-4) and float(f["cota_nuevo"]) == pytest.approx(s["ticket"]["p_conservadora"], abs=1e-4)
    filas = con.execute(por_p).fetchall()
    assert sum(x["piernas"] for x in filas) >= len(pool) and all(x["cambio"] is not None for x in filas)


def test_la_comparacion_usa_el_ancho_guardado_en_sombra_y_omite_a_los_de_poco_historial(con):  # noqa: F811
    al.guardar_version(con, dataclasses.replace(_v(c=0.3), metodo=METODO_ANCHO), gates_ok=True, resultado={}, creado_en=EN_T - timedelta(days=1))
    cfg_v3, hoy = _cfg(), _version(c=0.9)
    pool = _pool() + [_cand(77, "LL", 1.9, 1.4, peso=0.5)]
    salida, _, _ = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=EN_T.replace(tzinfo=None))
    s = bm.comparar_ancho(con, pool, {}, salida, hoy, cfg_v3, semilla=11, ahora=AHORA)
    assert (s["c_global"], s["c_global_hoy"], s["sin_peso_efectivo"]) == (0.3, 0.9, [77])
    x = next(p for p in s["piernas"] if p["partido_id"] == 77)
    assert x["p_conservadora"] is None and x["p_conservadora_hoy"] is not None                        # hoy sí se evalúa


@pytest.mark.parametrize("rota", ["p_pierna_sorteos", "resumir_conjunta", "cota"])
def test_un_fallo_de_la_comparacion_queda_escrito_y_no_toca_la_decision(con, monkeypatch, caplog, rota):  # noqa: F811
    cfg_v3, pool, hoy = _cfg(), _pool(), _version()
    antes, _, _ = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=AHORA)
    monkeypatch.setattr(dv2, rota, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("falla de prueba")))
    salida, _, error = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=AHORA)
    assert error is None and _json(salida) == _json(antes)
    assert "falla de prueba" in _comparar(con, pool, hoy, cfg_v3, salida)["error"]
    assert "el ticket del día no cambia" in caplog.text and "ABSTENCIÓN" not in caplog.text            # el log no dice que falló el ticket real


def test_lo_que_la_base_no_puede_guardar_no_llega_a_la_decision(con, monkeypatch):  # noqa: F811
    cfg_v3, pool, hoy = _cfg(), _pool(), _version()
    salida, veredicto, error = bm.decidir(pool, {}, hoy, cfg_v3, semilla=11, ahora=AHORA)
    monkeypatch.setattr(dv2, "cota", lambda *a: float("nan"))
    s = _comparar(con, pool, hoy, cfg_v3, salida)
    assert set(s) == {"error"} and "ValueError" in s["error"]
    assert bm.persistir(con, bm.DecisionV3(date(2026, 11, 9), AHORA, None, salida, veredicto, error, sombra=s))["tickets"]


def test_una_consulta_que_falla_en_la_comparacion_no_cancela_la_transaccion(con, cfg, v3, monkeypatch):  # noqa: F811
    def rota(conn, hasta=None):
        with conn.transaction():
            conn.execute("SELECT 1 / 0")
    monkeypatch.setattr(al, "cargar_ultima_en_sombra", rota)
    d = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, v3)
    assert d.error is None and "DivisionByZero" in d.sombra["error"] and bm.persistir(con, d)["tickets"]


def test_en_activo_decide_la_version_nueva_y_no_hay_nada_que_comparar(con, cfg, v3):  # noqa: F811
    d = bm.generar_decision_v3(con, _dia(con), AHORA_BD, cfg, dv2.en_activo(v3))
    assert d.sombra is None and d.salida.auditoria.version_dependencia == dv2.VERSION and d.salida.auditoria.version_incertidumbre == dv2.VERSION_TAU
    payload = con.execute("SELECT payload FROM auditoria_decisiones WHERE id = %s", (bm.persistir(con, d)["tickets"],)).fetchone()["payload"]
    assert "sombra_ancho" not in payload


# ------------------------------------------------------------------ boleto y soñadora
def test_el_boleto_se_ve_igual_y_la_comparacion_queda_en_el_log(con, cfg, monkeypatch, caplog):  # noqa: F811
    from golmodel.servicios import boleto as bo
    ps = _partidos(con, _dia(con))[:3]
    for p in ps:
        _predecir(con, p["id"], MODELO, MERCADO)
    legs = [_leg(p, "OU:2.5:over", 1.85) for p in ps]
    with caplog.at_level(logging.WARNING):
        r = _analizar(con, cfg, legs, 1.85 ** 3)
    x, = _lineas(caplog, "boleto")
    assert x["n_partidos"] == 3 and x["hoy"]["p_media"] == pytest.approx(r["conjunta"]["p_media"]) and x["hoy"]["p_conservadora"] == pytest.approx(r["conjunta"]["p_conservadora"])
    assert x["nueva"]["p_media"] == pytest.approx(r["conjunta"]["p_independencia"]) and x["nueva"]["p_conservadora"] < x["nueva"]["p_media"] and x["nueva"]["lift_dependencia"] == 1.0
    monkeypatch.setattr(bo, "_comparar_ancho", lambda *a, **k: None)
    assert _analizar(con, cfg, legs, 1.85 ** 3) == r
    monkeypatch.undo()
    monkeypatch.setattr(dv2, "p_pierna_sorteos", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("falla de prueba")))
    caplog.clear()
    assert _analizar(con, cfg, legs, 1.85 ** 3) == r and "falla de prueba" in caplog.text and not _lineas(caplog, "boleto")


def test_la_sonadora_se_ve_igual_y_la_comparacion_queda_en_el_log(con, cfg, v3, monkeypatch, caplog):  # noqa: F811
    with caplog.at_level(logging.WARNING):
        d = son.generar_sonadoras_dia(con, _dia(con), AHORA_BD, cfg, v3)
    x, = _lineas(caplog, "sonadora")
    assert x["dia"] == _dia(con).isoformat() and x["elegibles_hoy"] == d.salida.diagnostico["n_selecciones_elegibles"] and x["elegibles"] >= 0
    monkeypatch.setattr(son, "_comparar_ancho", lambda *a, **k: None)
    assert son.generar_sonadoras_dia(con, _dia(con), AHORA_BD, cfg, v3) == d
    monkeypatch.undo()
    monkeypatch.setattr(dv2, "cota", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("falla de prueba")))
    assert son.generar_sonadoras_dia(con, _dia(con), AHORA_BD, cfg, v3) == d
