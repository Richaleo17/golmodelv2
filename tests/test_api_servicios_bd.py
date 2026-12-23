"""Lo que las rutas piden a `servicios` y `repositorio`: qué contesta cada una, qué guarda y qué fila deja apartada."""
from __future__ import annotations

import contextlib
from datetime import timedelta

import psycopg
import pytest

from golmodel import db, repositorio as repo
from golmodel.api import main
from golmodel.servicios import catalogo
from tests.test_api_limites import adm, datos  # noqa: F401
from tests.test_usuarios import luis, mundo_admin  # noqa: F401
from tests.test_usuarios_acceso import api_bd  # noqa: F401


def test_combinada_de_un_partido(adm, mundo_admin):  # noqa: F811
    def pide(partido, *selecciones):
        r = adm.post("/sgp/probabilidad", json={"partido_id": partido, "selecciones": list(selecciones)})
        return r.status_code, r.json()
    m = mundo_admin
    assert pide(99_999, "1X2:1") == (404, {"detail": "partido no encontrado"})
    codigo, r = pide(m["fin"], "1X2:1")                                      # sin predicción
    assert codigo == 409 and r["detail"].startswith("Sin predicción del modelo de goles")
    assert [pide(m["partido"], *s)[0] for s in (("NO",), ("1X2:1", "1X2:1"))] == [422, 422]
    codigo, r = pide(m["partido"], "1X2:1", "OU:2.5:over")
    assert codigo == 200 and set(r["marginales"]) == {"1X2:1", "OU:2.5:over"}
    assert r["cuota_justa"] == pytest.approx(1 / r["p_conjunta"]) and r["lift"] > 1
    assert r["p_independencia"] == pytest.approx(r["marginales"]["1X2:1"] * r["marginales"]["OU:2.5:over"], abs=0.02)
    codigo, r = pide(m["partido"], "1X2:1", "1X2:2")                         # no pueden darse a la vez
    assert (codigo, r["p_conjunta"], r["cuota_justa"]) == (200, 0, None)


def test_dashboard_trae_laboratorio_y_linea_base(adm, api_bd, mundo_admin):  # noqa: F811
    _, c = api_bd
    c.execute("""INSERT INTO dashboard_registro (partido_id, kpi, fuente, dia, prediccion_id, pick, p, acierto, grupo, log_loss_1x2)
                 VALUES (%s, 'Ganador', 'decision', %s, 1, 'x', 0.7, true, 'modelo', 0.4)""", (mundo_admin["fin"], main._dia("hoy", main._servicio)))
    c.execute("""INSERT INTO calibracion_kpi (kpi, version, n, n_ajuste, n_prueba, a, b, sesgo, brier_antes, brier_despues, estado, lectura)
                 VALUES ('Ganador', 1, 90, 60, 30, 0.1, 1.1, 0.02, 0.2, 0.19, 'activa', 'x')""")
    c.commit()
    kpis = {k["clave"]: k for k in adm.get("/dashboard").json()["kpis"]}
    base = main._servicio.cfg["dashboard"]["linea_base"]["Ganador"]
    g = kpis["Ganador"]
    assert (g["pct"], g["linea_base"], g["laboratorio"]["n"], type(g["laboratorio"]["creada_en"])) == (1.0, base, 90, str)
    assert g["vs_base"] == pytest.approx(1 - base)
    otro = kpis["Ambos anotan"]                                              # sin partidos ni laboratorio
    assert otro["linea_base"] and otro["vs_base"] is None and otro["laboratorio"] is None


def test_cuota_de_dos_selecciones_se_encuentra_en_cualquier_orden(adm, api_bd, datos):  # noqa: F811
    _, c = api_bd
    for a, b, cuota in (("OU:2.5:over", "1X2:1", 3.1), ("1X2:1", "OU:2.5:over", 3.2)):
        r = adm.post("/cuotas/manual", json={"partido_id": datos["partido"], "seleccion": a, "seleccion_b": b, "cuota": cuota})
        assert (r.status_code, r.json()) == (201, {"tipo": "sgp", "selecciones": ["1X2:1", "OU:2.5:over"], "cuota": cuota})
    vigentes = repo.cuotas_sgp_vigentes(c, datos["partido"], repo.casa_id(c, "manual"))
    assert {k: v[0] for k, v in vigentes.items()} == {("1X2:1", "OU:2.5:over"): 3.2}


def test_elegir_la_casa_no_cambia_donde_se_guarda_la_captura(adm, api_bd, datos, monkeypatch):  # noqa: F811
    """La casa elegida todavía no tiene su propia fila en la base: lo capturado va a la de siempre y no nace ninguna casa."""
    _, c = api_bd
    casas = c.execute("SELECT * FROM casas_apuestas ORDER BY id").fetchall()
    monkeypatch.setenv("GOLMODEL_CASA", "draftea")
    pid = datos["partido"]
    for ruta, cuerpo in (("/cuotas/manual", {"partido_id": pid, "seleccion": "1X2:1", "cuota": 2.5}),
                         ("/cuotas/manual", {"partido_id": pid, "seleccion": "1X2:1", "seleccion_b": "OU:2.5:over", "cuota": 4.1}),
                         ("/cuotas/manual/lote", {"items": [{"partido_id": pid, "seleccion": "1X2:X", "cuota": 3.3}]})):
        assert adm.post(ruta, json=cuerpo).status_code == 201
    assert c.execute("SELECT * FROM casas_apuestas ORDER BY id").fetchall() == casas
    for tabla, n in (("cuotas", 2), ("cuotas_sgp", 1)):
        guardadas = c.execute(f"""SELECT h.clave, q.fuente, count(*) AS n FROM {tabla} q JOIN casas_apuestas h ON h.id = q.casa_id
                                  WHERE q.partido_id = %s AND q.fuente = 'manual' GROUP BY 1, 2""", (pid,)).fetchall()
        assert guardadas == [{"clave": "manual", "fuente": "manual", "n": n}]


def test_la_cuota_de_dos_selecciones_vigente_es_de_antes_del_inicio(api_bd, datos):  # noqa: F811
    """Como en `cuotas_vigentes`: la guardada con el partido empezado no cuenta, y manda la hora que hoy tiene el partido."""
    _, c = api_bd
    casa, inicio = repo.casa_id(c, "manual"), repo.inicio_y_estado(c, datos["partido"])["inicio"]
    for minutos, cuota in ((-10, 3.1), (0, 2.0), (40, 1.5)):
        repo.insertar_cuota_sgp(c, datos["partido"], casa, "1X2:1", "OU:2.5:over", cuota, "manual", inicio + timedelta(minutes=minutos))
    vigentes = lambda: [v[0] for v in repo.cuotas_sgp_vigentes(c, datos["partido"], casa).values()]              # noqa: E731
    assert vigentes() == [3.1]
    c.execute("UPDATE partidos SET inicio = inicio - interval '1 hour' WHERE id = %s", (datos["partido"],))
    assert vigentes() == []


@pytest.mark.parametrize("inicio, estado", [("now() - interval '1 second'", "programado"), ("now() + interval '20 minutes'", "en_juego")],
                         ids=["sigue_programado", "empezo_antes"])
def test_la_combinada_de_un_partido_que_ya_empezo_no_se_calcula(adm, api_bd, mundo_admin, inicio, estado):  # noqa: F811
    _, c = api_bd
    c.execute(f"UPDATE partidos SET inicio = {inicio}, estado = %s WHERE id = %s", (estado, mundo_admin["partido"]))
    c.commit()
    r = adm.post("/sgp/probabilidad", json={"partido_id": mundo_admin["partido"], "selecciones": ["1X2:1", "OU:2.5:over"]})
    assert r.status_code == 409 and "ya empezó" in r.json()["detail"]


def test_resolver_un_alias_aparta_su_fila_y_no_confirma(api_bd, datos):  # noqa: F811
    """Dos personas no resuelven el mismo pendiente a la vez, y quien llama decide si se guarda."""
    _, c = api_bd
    aparta = "SELECT resuelto FROM alias_pendientes WHERE id = %s FOR UPDATE NOWAIT"
    with contextlib.closing(db.conectar(main._servicio.dsn)) as una:
        r = catalogo.resolver_alias(una, datos["nuevo"], None, True)
        assert r["antes"] == {"equipo_id": None, "resuelto": False} and r["despues"]["equipo_nuevo"]
        with pytest.raises(psycopg.errors.LockNotAvailable):
            c.execute(aparta, (datos["nuevo"],))
        c.rollback()
        una.rollback()
    assert c.execute(aparta, (datos["nuevo"],)).fetchone() == {"resuelto": False}
    assert c.execute("SELECT count(*) AS n FROM equipos WHERE nombre = 'Equipo Nuevo'").fetchone()["n"] == 0


def test_un_alias_de_otra_rama_responde_422_y_no_cambia_nada(adm, api_bd, datos):  # noqa: F811
    _, c = api_bd
    femenil = c.execute("INSERT INTO equipos (nombre, pais) VALUES ('Equipo Tres Femenil', 'x') RETURNING id").fetchone()["id"]
    c.commit()

    def base() -> dict:
        tablas = ("equipos", "equipo_alias", "equipo_temporada", "alias_pendientes", "partidos", "acciones_admin")
        filas = {t: c.execute(f"SELECT * FROM {t} ORDER BY 1, 2, 3").fetchall() for t in tablas}
        c.rollback()
        return filas
    antes = base()
    r = adm.post(f"/alias/pendientes/{datos['nuevo']}", json={"equipo_id": femenil})
    assert (r.status_code, r.json()) == (422, {"detail": "«Equipo Nuevo» y «Equipo Tres Femenil» no son de la misma rama: "
                                                         "el club varonil y el femenil son dos equipos."})
    assert base() == antes
