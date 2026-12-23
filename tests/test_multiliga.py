"""Varias ligas de punta a punta: lo que antes solo funcionaba para Premier y Serie A debe funcionar
igual para Liga MX, MLS, La Liga y Bundesliga (calendario por The Odds API, nombres, predicción, panel)."""
from __future__ import annotations

import uuid
from pathlib import Path

import pandas as pd
import psycopg
import pytest

from golmodel import db, migraciones
from golmodel import repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Pipeline, cargar_historico
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import probabilidad, probabilidad_push
from golmodel.servicios import prediccion, sugerencias, vistas
from golmodel.servicios.modelo import cargar_modelo
from tests.impuestos import MX, paga
from tests.mundo_multiliga import LIGAS, Mundo, cadenas, configuracion

RAIZ = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def dsn(admin_dsn):
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_ml_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute((RAIZ / "db/schema.sql").read_text())
        c.execute("SET search_path TO golmodel, public")
        c.execute((RAIZ / "db/seed.sql").read_text())
        migraciones.aplicar(c)
    yield dsn
    admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
    admin.close()


@pytest.fixture(scope="module")
def corrida(dsn):
    mundo = Mundo()
    cfg = configuracion(cargar())
    conn = db.conectar(dsn)
    for liga in LIGAS:
        cargar_historico(conn, liga, mundo.hist[liga], mundo.cuotas_prepartido(liga))
    conn.commit()
    conn.close()
    prov = cadenas(mundo)
    eid = Pipeline(cfg, prov, dsn=dsn, reloj=lambda: mundo.ahora).ejecutar("actualizar_todo")
    conn = db.conectar(dsn)
    etapas = {r["etapa"]: r for r in conn.execute("SELECT etapa, estado, error, resumen FROM ejecucion_etapas "
                                                  "WHERE ejecucion_id = %s", (eid,))}
    yield mundo, cfg, conn, etapas, prov
    conn.close()


def test_todas_las_ligas_tienen_partidos_y_prediccion(corrida):
    mundo, cfg, conn, etapas, _ = corrida
    assert {k: v["error"] for k, v in etapas.items() if v["estado"] == "error"} == {}
    por_liga = {r["codigo"]: r["n"] for r in conn.execute("""
        SELECT l.codigo, count(*) AS n FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE p.estado = 'programado' GROUP BY l.codigo""")}
    assert por_liga == {l: len(mundo.hoy[l]) for l in LIGAS}              # incluye MX1 y MLS
    pred = {r["codigo"]: r["n"] for r in conn.execute("""
        SELECT l.codigo, count(DISTINCT pr.partido_id) AS n FROM predicciones pr JOIN partidos p ON p.id = pr.partido_id
        JOIN ligas l ON l.id = p.liga_id GROUP BY l.codigo""")}
    assert pred == por_liga
    assert conn.execute("SELECT count(*) AS n FROM alias_pendientes").fetchone()["n"] == 0
    temporadas = {r["codigo"]: {t["temporada"] for t in conn.execute(
        "SELECT DISTINCT temporada FROM partidos p JOIN ligas l ON l.id = p.liga_id WHERE l.codigo = %s", (r["codigo"],))}
        for r in [{"codigo": "MX1"}, {"codigo": "MLS"}, {"codigo": "EPL"}]}
    assert all(("Apertura" in t or "Clausura" in t) for t in temporadas["MX1"])
    assert all(t.isdigit() for t in temporadas["MLS"])
    assert all("-" in t for t in temporadas["EPL"])


def test_ligas_chicas_usan_alpha_agrupado(corrida):
    """Cada liga tiene pocos partidos evaluados (< 300): el α debe venir agrupado de todas, no ser un valor fijo."""
    _, _, _, etapas, _ = corrida
    alpha = etapas["reajuste_modelo"]["resumen"]["alpha"]
    assert "_global" in alpha and "1X2" in alpha["_global"]
    assert alpha["_global"]["1X2"]["n"] >= 300
    assert not [k for k in alpha if k != "_global"]                  # ninguna liga sola alcanza para calibrar


def test_cobertura_y_costo_de_cuotas_solo_ligas_con_partidos(corrida, dsn):
    mundo, cfg, conn, _, prov = corrida
    # 5 ligas con partidos por jugar × 2 créditos (h2h + totals en una región) = 10
    assert Pipeline(cfg, prov, dsn=dsn, reloj=lambda: mundo.ahora).costo_estimado("solo_cuotas") == {"odds_api": 10}
    cov = vistas.cobertura_ligas(conn, cfg, mundo.ahora)
    assert {c["codigo"] for c in cov} == set(LIGAS) and all(c["problema"] is None for c in cov)
    # Las ligas activas que no tienen partidos (aquí ninguna extra) no deben consultar cuotas
    cuotas_pedidas = {liga for cap, liga in prov[next(iter(prov))].eslabones[0].proveedor.llamadas if cap.value == "cuotas"}
    assert cuotas_pedidas == set(LIGAS)


def test_panel_diario_y_que_meter(corrida):
    mundo, cfg, conn, _, _ = corrida
    dia = mundo.jornada.tz_convert("America/Mexico_City").date()
    pan = sugerencias.panel(conn, cfg, dia, mundo.ahora)
    assert {p["liga"] for p in pan["partidos"]} == set(LIGAS)
    assert all(p["prediccion"] for p in pan["partidos"])
    for p in pan["partidos"]:
        g = p["gana"]
        assert g["p"] + g["empate"] + g["p_rival"] == pytest.approx(1.0, abs=1e-9)
        assert g["margen"] == pytest.approx(g["p"] - g["p_rival"]) and g["margen"] >= 0
        assert 0 < p["primer_gol"]["p"] < 1 and 0 <= p["confianza"] <= 10
        assert set(p["forma"]) == {"local", "visitante"} and set(p["forma"]["local"]) <= set("GEP")
    # Mejores jugadas: una por partido, con cuota mínima por encima de la justa, ordenadas por puntaje
    mejores = pan["mejores"]
    assert mejores and len({x["partido_id"] for x in mejores}) == len(mejores)
    assert all(x["cuota_min"] > x["cuota_justa"] >= cfg["sugerencias"]["cuota_justa_minima"] for x in mejores)
    assert [x["puntaje"] for x in mejores] == sorted((x["puntaje"] for x in mejores), reverse=True)
    # Combinadas: ya no hay parlays por perfil ni tickets de 5 equipos (se armaban bajo independencia); solo la decisión V3
    assert not {"parlays", "tickets", "mas_seguros", "advertencia"} & set(pan) and "v3" in pan
    assert pan["v3"] is None or pan["v3"]["estado"] in ("ABSTENCION", "CON_RESERVAS", "EN_OBSERVACION", "RECHAZADO")
    assert "## Mejores jugadas" in sugerencias.texto_panel(pan)


def test_los_picks_salen_solo_donde_la_casa_paga_de_mas(corrida):
    mundo, cfg, conn, _, _ = corrida
    picks = conn.execute("SELECT seleccion, cuota_sugerida, p_adj, ev, umbral_edge FROM picks").fetchall()
    assert picks and {p["seleccion"] for p in picks} <= {"1X2:1", "OU:2.5:over"}
    assert all(p["ev"] >= p["umbral_edge"] for p in picks)
    assert [p["ev"] for p in picks] == pytest.approx([p["p_adj"] * float(p["cuota_sugerida"]) * 0.93 - 1 for p in picks])      # neto


def test_panel_detalle_y_picks_coinciden_en_umbral_y_valor(corrida, monkeypatch):
    """Partidos con la p de mercado de Pinnacle, de consenso y mixta (1X2 de Pinnacle, Más/Menos 2.5 de consenso), con α propio
    de la liga en 1X2: las tres rutas dan el mismo umbral por selección y marcan «con valor» exactamente lo mismo."""
    mundo, cfg, conn, _, _ = corrida
    cfg = cfg | {"sugerencias": cfg["sugerencias"] | {"max_por_partido": 99}}
    dia, ahora = mundo.jornada.tz_convert("America/Mexico_City").date(), mundo.ahora + pd.Timedelta(minutes=1)
    partidos = repo.partidos_de_dias(conn, [dia])
    fuente = {p["id"]: ("pinnacle", "consenso", "mixta")[k % 3] for k, p in enumerate(partidos)}
    reales = repo.cuotas_vigentes

    def cuotas(c, pid, *hasta):
        df = reales(c, pid, *hasta)
        ref, goles = df["casa"] == "pinnacle", df["seleccion"].str.startswith("OU:")
        sin_ref = ref & (goles if fuente[pid] == "mixta" else fuente[pid] == "consenso")
        df.loc[(df["casa"] == "bet365") & df["seleccion"].isin(["1X2:2", "OU:2.5:over"]), "cuota"] *= paga(1.16)
        return pd.concat([df[~sin_ref], *(df[ref].assign(casa=x) for x in ("casa_a", "casa_b", "casa_c"))], ignore_index=True)

    monkeypatch.setattr(repo, "cuotas_vigentes", cuotas)
    version, modelo, hp = cargar_modelo(conn)
    hp = hp | {"alpha": {liga: {"1X2": {"valor": 0.10}} for liga in LIGAS}}
    hist = repo.historial(conn, hasta=ahora)
    ctxs = {p["id"]: prediccion.construir(conn, cfg, modelo, version, hp, p, hist, ahora) for p in partidos}
    conn.commit()                                          # el panel revierte lo pendiente si falta la tabla de decisiones V3
    pan = {p["partido_id"]: {j["seleccion"]: j for j in p["jugadas"]} for p in sugerencias.panel(conn, cfg, dia, ahora)["partidos"]}
    dias = vistas.dia(conn, cfg, dia, ahora)
    det = {p["partido_id"]: {m["seleccion"]: m for m in p["mercados"] if m.get("umbral") is not None} for p in dias}

    vistos, frenadas = set(), 0
    for pid, ctx in ctxs.items():
        picks = {x["seleccion"]: x["umbral"] for x in prediccion.simples(ctx, cfg, perfil=MX)}
        vetadas = set(ctx.crs.selecciones_vetadas) if ctx.crs.veto else set()
        for s, m in det[pid].items():
            directo = fuente[pid] == "pinnacle" or (fuente[pid] == "mixta" and s.startswith("1X2"))
            esperado = 0.08 if not directo else 0.04 if s.startswith("1X2") else 0.06
            vistos.add((fuente[pid], s, esperado))
            assert m["umbral"] == pytest.approx(esperado), (fuente[pid], s)
            assert m["clasificacion"] != "valor" or m["p_adj"] >= 0.30
            neta = m["cuota_casa"] * 0.93
            assert m["ev"] == pytest.approx(m["p_adj"] * (neta - 1) - (1 - m["p_adj"] - m["p_push"])), (fuente[pid], s)
            assert m["clasificacion"] != "valor" or m["ev"] >= m["umbral"]
            frenadas += m["ev"] >= m["umbral"] and m["p_adj"] < 0.30
            if s not in vetadas:
                assert (m["clasificacion"] == "valor") == (s in picks), (fuente[pid], s)
                assert s not in picks or picks[s] == m["umbral"]
            if s in pan[pid]:
                assert pan[pid][s]["umbral"] == m["umbral"] and pan[pid][s]["valor"] == (m["clasificacion"] == "valor")
        derivadas = [j for j in pan[pid].values() if j["cuota_min_estimada"]]
        assert derivadas and all(j["derivada"] and not j["valor"] for j in derivadas)
        assert {j["umbral"] for j in derivadas} == {0.06 if fuente[pid] == "pinnacle" else 0.08}
    assert frenadas and {(f, u) for f, _, u in vistos} == {("pinnacle", 0.04), ("pinnacle", 0.06), ("consenso", 0.08),
                                                           ("mixta", 0.04), ("mixta", 0.08)}
    mejores = [p["mejor"] for p in dias if p["mejor"]]
    assert mejores and all(m["p_adj"] >= 0.30 for m in mejores)


def test_detalle_y_panel_misma_cuota_justa_y_minima(corrida):
    """El detalle del partido (`/dia`) y el panel dan la misma cuota justa y la misma mínima, también a lo que no tiene precio de
    mercado propio: las dos salen de la probabilidad de decisión."""
    mundo, cfg, conn, _, _ = corrida
    cfg = cfg | {"sugerencias": cfg["sugerencias"] | {"max_por_partido": 99}}
    dia, ahora = mundo.jornada.tz_convert("America/Mexico_City").date(), mundo.ahora + pd.Timedelta(minutes=1)
    pan = {p["partido_id"]: p for p in sugerencias.panel(conn, cfg, dia, ahora)["partidos"] if p["prediccion"]}
    det = {p["partido_id"]: {m["seleccion"]: m for m in p["mercados"]} for p in vistas.dia(conn, cfg, dia, ahora)}
    campos = ("cuota_justa", "cuota_min", "cuota_min_mostrar", "momio_min", "cuota_min_estimada")
    vistas_, difieren = {"propia": 0, "derivada": 0}, 0
    for pid, p in pan.items():
        for j in p["jugadas"]:
            m = det[pid][j["seleccion"]]
            assert [m[k] for k in campos] == [pytest.approx(j[k]) for k in campos], (pid, j["seleccion"])
            vistas_[m["p_origen"]] += 1
            difieren += m["p_origen"] == "derivada" and abs(1 / m["p_modelo"] - m["cuota_justa"]) > 0.01
        ganador = next(t for t in p["mercados"] if t["clave"] == "ganador")
        sel = "1X2:1" if p["gana"]["lado"] == "local" else "1X2:2"
        assert ganador["cuota_min"] == pytest.approx(det[pid][sel]["cuota_min"])
    assert all(vistas_.values()) and difieren                                    # se probaron las dos y el modelo solo decía otra cosa


def test_el_detalle_cuenta_la_devolucion_en_la_cuota_minima(corrida):
    """Hándicap entero: a la cuota mínima, el EV neto que descuenta la devolución es justo el umbral. La justa no lleva impuestos: ahí la
    casa no gana ni pierde."""
    mundo, cfg, conn, _, _ = corrida
    dia, ahora = mundo.jornada.tz_convert("America/Mexico_City").date(), mundo.ahora + pd.Timedelta(minutes=1)
    vistas_ = 0
    for p in vistas.dia(conn, cfg, dia, ahora):
        if not p.get("prediccion"):
            continue
        pr = conn.execute("SELECT * FROM predicciones WHERE id = %s", (p["prediccion"]["id"],)).fetchone()
        consenso = conn.execute("""SELECT bool_or(p_mercado_consenso) AS c FROM predicciones_seleccion
                                   WHERE prediccion_id = %s AND seleccion IN ('1X2:1', 'OU:2.5:over')""", (pr["id"],)).fetchone()["c"]
        umbral = 0.08 if consenso else 0.06                      # sin α propio; +2 % si el mercado del que sale es el consenso de casas
        for m in p["mercados"]:
            if m["seleccion"] not in ("AH:local:-1.0", "AH:local:+1.0"):
                continue
            mk = matriz_marcadores(pr["lambda_mercado_local"], pr["lambda_mercado_visitante"], pr["rho"])
            a = m["alpha"]
            gana = a * m["p_modelo"] + (1 - a) * probabilidad(mk, m["seleccion"])
            devuelve = a * m["p_push"] + (1 - a) * probabilidad_push(mk, m["seleccion"])
            ev = lambda cuota: gana * (cuota - 1) - (1 - gana - devuelve)                 # noqa: E731
            assert m["p_origen"] == "derivada" and devuelve > 0
            assert ev(m["cuota_justa"]) == pytest.approx(0, abs=1e-9) and ev(m["cuota_min"] * 0.93) == pytest.approx(umbral, abs=1e-9)
            vistas_ += 1
    assert vistas_
