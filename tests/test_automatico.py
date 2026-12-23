"""Actualizaciones automáticas: qué toca correr según la hora, lo último que corrió y los partidos próximos."""
from __future__ import annotations

import copy
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from golmodel.config import cargar
from golmodel.jobs import automatico

CFG = cargar()
MX = ZoneInfo("America/Mexico_City")


def _t(h, m=0):
    return datetime(2026, 11, 18, h, m, tzinfo=MX).astimezone(timezone.utc)


@pytest.fixture()
def bd(admin_dsn):
    import psycopg
    from psycopg.rows import dict_row
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_auto_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    raiz = Path(__file__).resolve().parents[1]
    c = psycopg.connect(admin_dsn.replace("/postgres?", f"/{nombre}?"), row_factory=dict_row)
    c.execute((raiz / "db/schema.sql").read_text())
    c.execute("SET search_path TO golmodel, public")
    c.execute((raiz / "db/seed.sql").read_text())
    from golmodel import migraciones
    migraciones.aplicar(c)
    c.commit()
    yield c
    c.close()
    admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
    admin.close()


def _ejec(c, tipo, inicio, estado="ok", por="job"):
    c.execute("INSERT INTO ejecuciones (tipo, iniciada_en, estado, disparada_por) VALUES (%s, %s, %s, %s)", (tipo, inicio, estado, por))


def test_secuencia_del_dia(bd):
    assert automatico.decidir(bd, CFG, _t(2)) is None                      # de madrugada no corre nada
    assert automatico.decidir(bd, CFG, _t(7, 5)) is None                    # las cuotas las trae la completa, cinco minutos después
    assert automatico.decidir(bd, CFG, _t(7, 15)) == "actualizar_todo"     # la completa del día
    _ejec(bd, "actualizar_todo", _t(7, 15))
    assert automatico.decidir(bd, CFG, _t(8)) is None                       # cuotas recién traídas
    assert automatico.decidir(bd, CFG, _t(11, 20)) is None                  # sin partidos cerca: cada 6 h
    assert automatico.decidir(bd, CFG, _t(13, 20)) == "solo_cuotas"        # 6 h después
    _ejec(bd, "solo_cuotas", _t(13, 20), estado="en_curso")
    assert automatico.decidir(bd, CFG, _t(13, 25)) is None                  # nunca encima de otra actualización


def test_mas_seguido_si_hay_partido_cerca(bd):
    _ejec(bd, "actualizar_todo", _t(7, 15))
    _ejec(bd, "solo_cuotas", _t(11))
    assert automatico.decidir(bd, CFG, _t(13, 10)) is None                  # 2 h 10 min: sin partido cerca no toca
    liga = bd.execute("SELECT id FROM ligas LIMIT 1").fetchone()["id"]
    a = bd.execute("INSERT INTO equipos (nombre, pais) VALUES ('A', 'X') RETURNING id").fetchone()["id"]
    b = bd.execute("INSERT INTO equipos (nombre, pais) VALUES ('B', 'X') RETURNING id").fetchone()["id"]
    bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2026', %s, %s, %s)",
               (liga, _t(15), a, b))
    assert automatico.decidir(bd, CFG, _t(13, 10)) == "solo_cuotas"        # partido a < 3 h: cada 2 h


def test_apagado_y_arranque_solo_en_render(bd, monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["auto"]["activo"] = False
    assert automatico.decidir(bd, cfg, _t(9)) is None
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("GOLMODEL_AUTO", raising=False)

    class S:
        pass
    s = S()
    s.cfg = CFG
    assert automatico.arrancar(s) is None                                   # fuera de Render (pruebas, local): no arranca


def _partido_en(bd, liga_codigo, inicio, api_id=None):
    liga = bd.execute("SELECT id FROM ligas WHERE codigo = %s", (liga_codigo,)).fetchone()["id"]
    a = bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id", (f"A-{uuid.uuid4().hex[:5]}",)).fetchone()["id"]
    b = bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'X') RETURNING id", (f"B-{uuid.uuid4().hex[:5]}",)).fetchone()["id"]
    return bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, api_football_id) VALUES (%s, '2026', %s, %s, %s, %s) "
                      "RETURNING id", (liga, inicio, a, b, api_id)).fetchone()["id"], a


def test_alineaciones_se_piden_en_la_ventana_y_solo_si_falta(bd):
    _ejec(bd, "actualizar_todo", _t(7, 15))
    _ejec(bd, "solo_cuotas", _t(13, 0))
    pid, local = _partido_en(bd, "LL", _t(15))                                        # LaLiga: ESPN publica su alineación
    assert automatico.decidir(bd, CFG, _t(13, 10)) is None                           # faltan 110 min: aún fuera de la ventana de 100
    assert automatico.decidir(bd, CFG, _t(13, 45)) == "solo_alineaciones"            # a 75 min: toca
    _ejec(bd, "solo_alineaciones", _t(13, 45))
    assert automatico.decidir(bd, CFG, _t(13, 50)) is None                           # recién intentado: espera 10 min
    assert automatico.decidir(bd, CFG, _t(13, 58)) == "solo_alineaciones"            # 13 min después vuelve a intentar
    bd.execute("INSERT INTO alineaciones (partido_id, equipo_id, jugador_nombre, titular, confirmada, fuente) VALUES (%s, %s, 'J', true, true, 'espn')",
               (pid, local))
    assert automatico.decidir(bd, CFG, _t(13, 58)) is None                           # ya hay alineación confirmada: no insiste
    cfg = copy.deepcopy(CFG)
    cfg["auto"]["alineaciones"] = False
    bd.execute("DELETE FROM alineaciones")
    assert automatico.decidir(bd, cfg, _t(13, 58)) is None                           # se puede apagar


def test_alineaciones_ligas_sin_fuente_solo_con_id_de_api_football(bd):
    _ejec(bd, "actualizar_todo", _t(7, 15))
    _ejec(bd, "solo_cuotas", _t(13, 0))
    pid, _ = _partido_en(bd, "MXF", _t(15))                                          # Liga MX Femenil: ESPN no está mapeada
    assert automatico.decidir(bd, CFG, _t(13, 45)) is None
    bd.execute("UPDATE partidos SET api_football_id = 123 WHERE id = %s", (pid,))
    assert automatico.decidir(bd, CFG, _t(13, 45)) == "solo_alineaciones"           # con id de API-Football sí


# ------------------------------------------------------------------ previa (~50 min antes de cada horario)

def test_previa_50_min_antes_de_cada_horario_como_la_champions(bd):
    _ejec(bd, "actualizar_todo", _t(7, 15))
    _ejec(bd, "solo_cuotas", _t(10, 0))
    _partido_en(bd, "LL", _t(11, 45))
    _partido_en(bd, "LL", _t(11, 50))                                                 # 5 min después: lo cubre la misma previa
    _partido_en(bd, "LL", _t(14, 0))
    assert automatico.decidir(bd, CFG, _t(10, 50)) != "previa_partido"                # a 55 min: todavía no
    assert automatico.decidir(bd, CFG, _t(10, 56)) == "previa_partido"                # a 49 min de las 11:45
    _ejec(bd, "previa_partido", _t(10, 56))
    assert automatico.decidir(bd, CFG, _t(11, 2)) != "previa_partido"                 # 11:45 y 11:50 ya cubiertos
    assert automatico.decidir(bd, CFG, _t(13, 11)) == "previa_partido"                # el horario de las 14:00 lleva la suya
    _ejec(bd, "previa_partido", _t(13, 11), estado="error")
    assert automatico.decidir(bd, CFG, _t(13, 20)) != "previa_partido"                # un fallo no se reintenta en bucle


def test_previa_fuera_del_horario_diurno_y_no_si_ya_es_tarde(bd):
    _partido_en(bd, "EPL", _t(6, 30))
    assert automatico.decidir(bd, CFG, _t(5, 45)) == "previa_partido"                 # partido de las 6:30: antes de las 7:00 también
    assert automatico.decidir(bd, CFG, _t(6, 20)) is None                             # faltan 10 min (< 15): ya no sirve
    cfg = copy.deepcopy(CFG)
    cfg["auto"]["previa"]["activo"] = False
    assert automatico.decidir(bd, cfg, _t(5, 45)) is None                             # se puede apagar


def test_previa_pide_cuotas_solo_de_los_partidos_proximos(monkeypatch):
    from types import SimpleNamespace

    from golmodel.ingesta import pipeline as pl
    p = object.__new__(pl.Pipeline)
    p.cfg = CFG
    partidos = [{"id": 1, "liga": "LL", "inicio": _t(11, 45), "solo_mercado": False},
                {"id": 2, "liga": "MK:soccer_uefa_champs_league", "inicio": _t(14), "solo_mercado": True},
                {"id": 3, "liga": "EPL", "inicio": _t(20), "solo_mercado": False}]
    llamadas = []
    real = pl.Pipeline._etapa_cuotas

    def espia(self, st, *, tipo="actual", cap=pl.Capacidad.CUOTAS, partidos=None, _general=False):
        if partidos is not None:
            llamadas.append(sorted(x["id"] for x in partidos))
            return {"cuotas": 0, "avisos": []}
        if _general:
            llamadas.append("general")
            return {"cuotas": 0, "avisos": []}
        return real(self, st, tipo=tipo, cap=cap, partidos=partidos, _general=_general)
    monkeypatch.setattr(pl.repo, "partidos_de_dias", lambda conn, dias: partidos)
    monkeypatch.setattr(pl.Pipeline, "_previa_hace_general", lambda self, conn, ahora: False)
    monkeypatch.setattr(pl.Pipeline, "_etapa_cuotas", espia)
    monkeypatch.setattr(pl.Pipeline, "_competiciones_mercado", lambda self, st: llamadas.append("mercado") or {"creditos": 2})
    r = p._etapa_cuotas(SimpleNamespace(conn=None, ahora=_t(10, 55), tipo="previa_partido", dias=lambda: []))
    assert llamadas == [[1]] and r["partidos_previa"] == 1                            # solo LaLiga 11:45; nada de mercado
    llamadas.clear()
    r = p._etapa_cuotas(SimpleNamespace(conn=None, ahora=_t(13, 10), tipo="previa_partido", dias=lambda: []))
    assert llamadas == [[], "mercado"] and r["mercado"] == {"creditos": 2}           # Champions 14:00: competiciones de mercado
    # Si a la consulta general le falta poco, la previa la hace (todas las ligas) y queda marcada como completa
    llamadas.clear()
    monkeypatch.setattr(pl.Pipeline, "_previa_hace_general", lambda self, conn, ahora: True)
    r = p._etapa_cuotas(SimpleNamespace(conn=None, ahora=_t(13, 10), tipo="previa_partido", dias=lambda: []))
    assert llamadas == ["general"] and r["completa"] is True


def _previa_con_cuotas(bd, inicio, completa):
    eid = bd.execute("INSERT INTO ejecuciones (tipo, iniciada_en, estado, disparada_por) VALUES ('previa_partido', %s, 'ok', 'job') "
                     "RETURNING id", (inicio,)).fetchone()["id"]
    bd.execute("INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, resumen) VALUES (%s, 2, 'cuotas', 'ok', %s::jsonb)",
               (eid, '{"completa": true}' if completa else '{"partidos_previa": 2}'))


def test_previa_completa_cuenta_como_consulta_general_de_cuotas(bd):
    _ejec(bd, "actualizar_todo", _t(7, 15))
    _ejec(bd, "solo_cuotas", _t(11, 11))
    _partido_en(bd, "MXF", _t(14, 0))                                                 # sin fuente de alineaciones: aísla las cuotas
    _previa_con_cuotas(bd, _t(13, 10), completa=False)                                # previa chica: solo partidos próximos
    assert automatico.decidir(bd, CFG, _t(13, 14)) == "solo_cuotas"                  # la general sigue tocando (2 h desde 11:11)
    _previa_con_cuotas(bd, _t(13, 12), completa=True)                                 # previa que hizo la general
    assert automatico.decidir(bd, CFG, _t(13, 14)) is None                            # ya no se repite a los 3 minutos
    assert automatico.ultima_general_cuotas(bd) == _t(13, 12)


def test_la_previa_decide_hacer_la_general_si_le_falta_menos_del_adelanto(bd):
    from golmodel.ingesta import pipeline as pl
    p = object.__new__(pl.Pipeline)
    p.cfg = CFG
    _ejec(bd, "solo_cuotas", _t(11, 11))
    _partido_en(bd, "LL", _t(14, 0))                                                  # partido cerca: la general toca cada 2 h
    assert p._previa_hace_general(bd, _t(13, 10))                                     # a la general le falta 1 min: la hace la previa
    assert not p._previa_hace_general(bd, _t(11, 40))                                 # le faltan 91 min: previa chica
    cfg = copy.deepcopy(CFG)
    del cfg["auto"]["previa"]["adelantar_general_min"]
    p.cfg = cfg
    assert not p._previa_hace_general(bd, _t(13, 10))                                 # sin la clave: comportamiento anterior


def test_registro_de_parlays_guarda_una_vez_y_es_inmutable(bd):
    import psycopg
    from golmodel.servicios import parlays_usuario as pu
    pierna = lambda pid, p: {"partido_id": pid, "liga": "LL", "partido": f"A{pid} vs B{pid}", "inicio": "2026-11-18T20:00:00+00:00",
                             "tipo": "gana", "jugada": f"Gana A{pid}", "p": p, "detalle": "x"}
    armado = {"que_meter": [{"titulo": "Opción A · la más probable", "n": 3, "p": 0.5, "piernas": [pierna(1, 0.8), pierna(2, 0.8), pierna(3, 0.78)]}],
              "sonadoras": [], "boletos": [{"titulo": "🏆 Boleto seguro", "n": 2, "p": 0.6, "piernas": [pierna(4, 0.8), pierna(5, 0.75)]}]}
    dia = _t(12).date()
    assert pu.registrar(bd, CFG, dia, _t(7, 15), "actualizar_todo", armado=armado) == 2
    assert pu.registrar(bd, CFG, dia, _t(13, 10), "previa_partido", armado=armado) == 0          # mismas piernas: no se duplica
    fila = bd.execute("SELECT * FROM parlays_registro WHERE seccion = 'que_meter'").fetchone()
    assert fila["n"] == 3 and [x["partido_id"] for x in fila["piernas"]] == [1, 2, 3] and "detalle" not in fila["piernas"][0]
    with pytest.raises(psycopg.errors.RestrictViolation):
        bd.execute("UPDATE parlays_registro SET p = 0.9")


def test_un_parlay_guardado_sin_rastro_se_queda_como_esta(bd):
    """Las filas anteriores no dicen con qué umbral se auditaron. Volver a ver ese parlay no las cambia ni las repite; las nuevas sí lo llevan."""
    import json
    from golmodel.servicios import parlays_usuario as pu
    vieja = {"partido_id": 1, "liga": "LL", "partido": "A vs B", "inicio": "t", "tipo": "ganador", "jugada": "Gana A", "p": 0.8, "c2": "confirmada", "p_c2": 0.79}
    dia = _t(12).date()
    firma = hashlib.sha1(json.dumps([("1", "Gana A")]).encode()).hexdigest()[:16]
    bd.execute("""INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma)
                  VALUES (%s, %s, 'actualizar_todo', 'que_meter', 'Opción A', 1, 0.8, %s::jsonb, %s)""", (dia, _t(7, 15), json.dumps([vieja]), firma))
    antes = bd.execute("SELECT * FROM parlays_registro").fetchone()
    armado = {"que_meter": [{"titulo": "Opción A", "n": 1, "p": 0.8, "piernas": [{**vieja, "c2": {"estado": "confirmada", "p": 0.79, "casas": 5}}]}]}
    assert pu.registrar(bd, CFG, dia, _t(13, 10), "previa_partido", armado=armado) == 0
    assert bd.execute("SELECT * FROM parlays_registro").fetchall() == [antes] and antes["piernas"] == [vieja]
    assert pu.registrar(bd, CFG, dia + timedelta(days=1), _t(13, 10), "previa_partido", armado=armado) == 1
    nueva = bd.execute("SELECT piernas FROM parlays_registro ORDER BY id DESC LIMIT 1").fetchone()["piernas"][0]
    assert {k: nueva[k] for k in vieja} == vieja and nueva["casas_c2"] == 5 and nueva["auditor"]["veto_pp"] == 0.08


# ------------------------------------------------------------------ la completa que quedó a medias, la que falló y la que murió
TODAS = ["resultados_xg", "liquidacion_clv", "reajuste_modelo", "lesiones", "alineaciones", "cuotas", "recalculo_modulos"]
MURIO = "interrumpida: la API se reinició durante la actualización"


def _corrida(c, tipo, inicio, etapas, estado="parcial", fin=None, por="job", resumen=None):
    """Una corrida con cómo terminó cada etapa: ok, error (empezó y falló), murio (a la mitad) o sin_empezar (murió antes de llegar a ella)."""
    fin = fin or inicio + timedelta(minutes=3)
    eid = c.execute("INSERT INTO ejecuciones (tipo, iniciada_en, terminada_en, estado, disparada_por) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (tipo, inicio, fin, estado, por)).fetchone()["id"]
    for k, (etapa, como) in enumerate(etapas.items()):
        c.execute("""INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, iniciada_en, error, resumen) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)""",
                  (eid, k, etapa, como if como in ("ok", "omitida", "pendiente") else "error", None if como in ("sin_empezar", "pendiente") else inicio,
                   {"error": "ValueError: x", "murio": MURIO, "sin_empezar": MURIO}.get(como), resumen))
    return eid


def _todas(**cambian):
    return {**dict.fromkeys(TODAS, "ok"), **cambian}


def test_completa_en_error_se_reintenta_con_espera(bd):
    espera = CFG["auto"]["reintento_min"]
    assert espera == 15
    _corrida(bd, "actualizar_todo", _t(7, 10), _todas(resultados_xg="error"))                         # terminó a las 7:13
    assert automatico.decidir(bd, CFG, _t(7, 14)) is None                             # ni enseguida ni cada minuto
    assert automatico.decidir(bd, CFG, _t(7, 27)) is None
    assert automatico.decidir(bd, CFG, _t(7, 28)) == "actualizar_todo"               # 15 min después de terminar
    _corrida(bd, "actualizar_todo", _t(7, 28), {"resultados_xg": "ok", "liquidacion_clv": "ok"}, "ok")
    assert automatico.decidir(bd, CFG, _t(8)) is None                                 # entre las dos ya está completa


def test_la_completa_que_falla_siempre_no_se_repite_todo_el_dia(bd):
    veces = []
    ahora = _t(7, 10)
    while ahora < _t(23, 30):
        if automatico.decidir(bd, CFG, ahora) == "actualizar_todo":
            veces.append(ahora)
            _corrida(bd, "actualizar_todo", ahora, _todas(lesiones="error"), fin=ahora)
        ahora += timedelta(minutes=1)
    assert len(veces) == 1 + CFG["auto"]["reintentos_max"] == 4
    assert min(b - a for a, b in zip(veces, veces[1:])) >= timedelta(minutes=15)
    assert automatico.decidir(bd, CFG, _t(7, 10) + timedelta(days=1)) == "actualizar_todo"               # mañana, desde el principio


def test_la_que_ni_empezo_tampoco_se_repite_cada_minuto(bd):
    """Una falla antes de la primera etapa: no gasta créditos, pero dejaba una corrida en error por minuto."""
    _corrida(bd, "actualizar_todo", _t(7, 10), dict.fromkeys(TODAS, "pendiente"), "error", fin=_t(7, 10))
    assert [automatico.decidir(bd, CFG, _t(7, m)) for m in (11, 24, 25)] == [None, None, "actualizar_todo"]
    _corrida(bd, "actualizar_todo", _t(7, 25), _todas(), "ok")
    _corrida(bd, "solo_cuotas", _t(13, 25), {"cuotas": "pendiente", "recalculo_modulos": "pendiente"}, "error", fin=_t(13, 25))
    assert [automatico.decidir(bd, CFG, _t(13, m)) for m in (26, 39, 40)] == [None, None, "solo_cuotas"]


def test_la_que_murio_a_la_mitad_se_relanza_sin_esperar(bd):
    murio = _todas(reajuste_modelo="murio", lesiones="sin_empezar", alineaciones="sin_empezar", cuotas="sin_empezar", recalculo_modulos="sin_empezar")
    _corrida(bd, "actualizar_todo", _t(7, 10), murio, "error", fin=_t(7, 14))
    assert automatico.decidir(bd, CFG, _t(7, 14)) == "actualizar_todo"               # un despliegue no es una falla
    _corrida(bd, "actualizar_todo", _t(7, 14), murio, "error", fin=_t(7, 18))
    assert automatico.decidir(bd, CFG, _t(7, 19)) is None                             # si vuelve a morir, ya no es el despliegue: espera
    assert automatico.decidir(bd, CFG, _t(7, 33)) == "actualizar_todo"


# ------------------------------------------------------------------ las cuotas cuestan: cuándo se repiten
def test_la_consulta_de_cuotas_que_fallo_espera_su_turno(bd):
    """Pudo gastar créditos: no se repite antes de la cadencia, ni sola ni con el reintento de la completa."""
    _corrida(bd, "actualizar_todo", _t(7, 10), _todas(cuotas="error"))
    assert [automatico.decidir(bd, CFG, _t(h, m)) for h, m in ((7, 14), (7, 30), (9, 0), (13, 9))] == [None] * 4
    assert automatico.decidir(bd, CFG, _t(13, 10)) == "solo_cuotas"
    _corrida(bd, "solo_cuotas", _t(13, 10), {"cuotas": "error", "recalculo_modulos": "error"}, "error")
    assert automatico.decidir(bd, CFG, _t(13, 30)) is None and automatico.decidir(bd, CFG, _t(19, 9)) is None
    assert automatico.decidir(bd, CFG, _t(19, 10)) == "solo_cuotas"


def test_la_consulta_de_cuotas_que_murio_se_repite_una_vez(bd):
    _corrida(bd, "actualizar_todo", _t(7, 10), _todas(), "ok")
    muerta = {"cuotas": "murio", "recalculo_modulos": "sin_empezar"}
    _corrida(bd, "solo_cuotas", _t(13, 10), muerta, "error")
    assert automatico.decidir(bd, CFG, _t(13, 14)) == "solo_cuotas"
    _corrida(bd, "solo_cuotas", _t(13, 14), muerta, "error")
    assert [automatico.decidir(bd, CFG, _t(h, m)) for h, m in ((13, 18), (13, 45), (19, 13))] == [None] * 3      # si el proceso se cae siempre ahí, no paga sin fin
    assert automatico.decidir(bd, CFG, _t(19, 14)) == "solo_cuotas"


def test_el_reintento_de_la_completa_no_cuenta_como_consulta_general(bd):
    _corrida(bd, "actualizar_todo", _t(7, 10), _todas(lesiones="error"))
    _corrida(bd, "actualizar_todo", _t(7, 28), {"lesiones": "ok"}, "ok")
    assert automatico.ultima_general_cuotas(bd) == _t(7, 10)
    _corrida(bd, "solo_cuotas", _t(13, 10), {"cuotas": "ok", "recalculo_modulos": "error"})
    assert automatico.ultima_general_cuotas(bd) == _t(13, 10)


def test_previa_que_murio_se_repite_una_vez(bd):
    _corrida(bd, "actualizar_todo", _t(7, 10), _todas(), "ok")
    _partido_en(bd, "MXF", _t(12))
    muerta = {"alineaciones": "ok", "cuotas": "murio", "recalculo_modulos": "sin_empezar"}
    _corrida(bd, "previa_partido", _t(11, 10), muerta, "error")
    assert automatico.decidir(bd, CFG, _t(11, 14)) == "previa_partido"
    _corrida(bd, "previa_partido", _t(11, 14), muerta, "error")
    assert automatico.decidir(bd, CFG, _t(11, 20)) != "previa_partido"


def test_una_sola_consulta_general_por_manana(bd):
    from golmodel.ingesta import pipeline as pl
    p = object.__new__(pl.Pipeline)
    p.cfg = CFG
    _corrida(bd, "solo_cuotas", _t(1) - timedelta(hours=2), {"cuotas": "ok", "recalculo_modulos": "ok"}, "ok")                    # la última de anoche
    assert [automatico.decidir(bd, CFG, _t(7, m)) for m in range(10)] == [None] * 10  # la trae la completa de las 7:10
    assert not p._previa_hace_general(bd, _t(6, 40)) and not p._previa_hace_general(bd, _t(7, 11))        # una previa cerca de esa hora pide solo la suya
    assert p._previa_hace_general(bd, _t(5, 30))                                      # lejos de la completa, sí
    assert automatico.decidir(bd, CFG, _t(7, 10)) == "actualizar_todo"
    sin_empezar = dict.fromkeys(TODAS, "pendiente")
    _corrida(bd, "actualizar_todo", _t(7, 10), sin_empezar, "error", fin=_t(7, 10))
    assert automatico.decidir(bd, CFG, _t(7, 15)) is None and not p._previa_hace_general(bd, _t(7, 15))   # el reintento la va a traer
    _corrida(bd, "actualizar_todo", _t(7, 25), _todas(), "ok")
    assert automatico.decidir(bd, CFG, _t(9)) is None


# ------------------------------------------------------------------ la calibración semanal
def _semanal(c, creada, tipo="semanal"):
    c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, creado_en, datos_hasta, n_partidos, hiperparametros, config, config_hash, codigo_version)
                 VALUES ('produccion', %s, %s, %s, 1, '{}', '{}', 'x', 'x')""", (tipo, creada, creada))


def test_semanal_de_madrugada_cada_7_dias(bd):
    semana = timedelta(days=7)
    assert automatico.decidir(bd, CFG, _t(2, 5)) is None                              # nunca ha habido una: la hace la completa
    _semanal(bd, _t(2, 5) - semana + timedelta(minutes=58))                           # se guarda al terminar, casi una hora después de empezar
    _semanal(bd, _t(7, 12) - timedelta(days=1), "diario")
    assert automatico.decidir(bd, CFG, _t(1, 59)) is None and automatico.decidir(bd, CFG, _t(2, 5) - timedelta(days=1)) is None
    assert automatico.decidir(bd, CFG, _t(2, 5)) == "calibracion_semanal"             # al séptimo día, no al octavo
    assert automatico.decidir(bd, CFG, _t(4, 11)) is None                             # tarda una hora: que no se cruce con la completa
    assert automatico.decidir(bd, CFG, _t(9)) == "actualizar_todo"
    _corrida(bd, "actualizar_todo", _t(2, 5), {"reajuste_modelo": "error"}, "error")
    assert automatico.decidir(bd, CFG, _t(2, 40)) is None                             # si falla, a la noche siguiente
    assert automatico.decidir(bd, CFG, _t(2, 5) + timedelta(days=1)) == "calibracion_semanal"


def test_semanal_no_estorba_a_un_partido(bd):
    _semanal(bd, _t(2) - timedelta(days=7))
    _partido_en(bd, "MXF", _t(4, 50))
    assert automatico.decidir(bd, CFG, _t(2)) is None                                 # su previa caería a la mitad
    assert automatico.decidir(bd, CFG, _t(2) + timedelta(days=1)) == "calibracion_semanal"
    _partido_en(bd, "MXF", _t(4, 50) + timedelta(days=1))
    assert automatico.decidir(bd, CFG, _t(2) + timedelta(days=1)) == "calibracion_semanal"               # pero espera una noche, no todas


def test_semanal_que_murio_se_repite_una_vez_esa_noche(bd):
    _semanal(bd, _t(2) - timedelta(days=7))
    _corrida(bd, "actualizar_todo", _t(2), {"reajuste_modelo": "murio"}, "error", fin=_t(2, 30))
    assert automatico.decidir(bd, CFG, _t(2, 31)) == "calibracion_semanal"
    _corrida(bd, "actualizar_todo", _t(2, 31), {"reajuste_modelo": "murio"}, "error", fin=_t(3))
    assert automatico.decidir(bd, CFG, _t(3, 30)) is None


def test_la_semanal_de_la_noche_no_cuenta_como_la_completa(bd):
    _semanal(bd, _t(2) - timedelta(days=7))
    _corrida(bd, "actualizar_todo", _t(2), {"reajuste_modelo": "ok"}, "ok", fin=_t(3))
    assert automatico.ultima_general_cuotas(bd) is None
    assert automatico.decidir(bd, CFG, _t(7, 10)) == "actualizar_todo"


# ------------------------------------------------------------------ el hilo
class _Basta(BaseException):
    pass


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_hilo_arranca_aunque_falle_servicio(monkeypatch, caplog):
    monkeypatch.setenv("GOLMODEL_AUTO", "1")
    esperas, pasos, intentos = [], [], []

    def espera(s):
        esperas.append(s)
        if len(esperas) == 5:
            raise _Basta
    monkeypatch.setattr(automatico, "time", SimpleNamespace(sleep=espera))
    monkeypatch.setattr(automatico, "un_paso", pasos.append)

    def servicio():
        intentos.append(1)
        if len(intentos) < 3:
            raise RuntimeError("la base no contesta")
        return "servicio"
    hilo = automatico.arrancar(servicio)
    hilo.join(30)
    assert not hilo.is_alive() and esperas == [90, 60, 60, 60, 60]
    assert len(intentos) == 4 and pasos == ["servicio"] * 2 and [str(r.exc_info[1]) for r in caplog.records] == ["la base no contesta"] * 2


def test_la_api_arranca_el_hilo_aunque_no_haya_servicio(monkeypatch, caplog):
    from golmodel import migraciones
    from golmodel.api import main
    arrancados = []
    monkeypatch.setenv("GOLMODEL_AUTO", "1")
    monkeypatch.setattr(automatico, "arrancar", arrancados.append)

    def falla(e):
        def servicio():
            raise e
        monkeypatch.setattr(main, "servicio", servicio)
        return servicio
    s = falla(RuntimeError("la base no contesta"))
    main._arrancar_automatico()
    assert arrancados == [s] and "la base no contesta" in caplog.text
    falla(migraciones.Fallo("a medias"))
    with pytest.raises(migraciones.Fallo):                                            # con el esquema a medias no se sirve nada
        main._arrancar_automatico()
    assert len(arrancados) == 1
