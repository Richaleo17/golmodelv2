"""Tope de 5u por día entre dos corridas del mismo día, con PostgreSQL real y el mundo simulado de `test_integracion`.

El tope cuenta todo pick del día con stake, liquidado o no, salvo anulado o descartado (invariante 5 de `docs/arquitectura/07_decision.md`)."""
from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from golmodel import db, repositorio as repo
from golmodel.ingesta.pipeline import Pipeline
from golmodel.ingesta.tipos import PartidoExterno
from golmodel.integracion import benchmark, beta
from golmodel.servicios import modelo as svc_modelo, prediccion, vistas
from golmodel.servicios.liquidacion import liquidar
from tests.test_cerebro2 import _mercado
from tests.test_integracion import AHORA, cadenas, cargado, cfg, correr, dsn, mundo  # noqa: F401  (fixtures de la BD real)
from tests.test_tickets import DATOS_POOL, _cand, _cfg, _version

CDMX = ZoneInfo("America/Mexico_City")
HOY = AHORA.astimezone(CDMX).date()


def _picks(conn) -> list[dict]:
    return conn.execute("SELECT partido_id, stake_u FROM picks").fetchall()


def test_segunda_corrida_solo_usa_lo_que_queda_del_tope(dsn, cfg, mundo, cargado):  # noqa: F811
    # Primera corrida con tope de 2.5u: compromete una parte del día y deja partidos con valor sin apostar
    chico = copy.deepcopy(cfg)
    chico["bankroll"]["exposicion_diaria_max_u"] = 2.5
    conn, _, etapas = correr(dsn, chico, mundo, "actualizar_todo", AHORA)
    assert not [e for e in etapas.values() if e["estado"] == "error"], etapas
    antes = _picks(conn)
    conn.close()
    assert sum(float(p["stake_u"]) for p in antes) == pytest.approx(2.5)

    # Segunda corrida con el tope normal: los picks del día ya cuentan, así que solo caben otras 2.5u
    assert cfg["bankroll"]["exposicion_diaria_max_u"] == 5.0
    conn, _, etapas = correr(dsn, cfg, mundo, "solo_cuotas", AHORA + timedelta(minutes=30))
    assert not [e for e in etapas.values() if e["estado"] == "error"], etapas
    despues = _picks(conn)
    assert prediccion.stake_comprometido(conn, HOY) == 5.0                   # la cuenta del motor son todos los picks del día
    conn.close()
    assert len(despues) > len(antes)
    assert sum(float(p["stake_u"]) for p in despues) == pytest.approx(5.0)
    assert len({p["partido_id"] for p in despues}) == len(despues)           # una simple por partido


# ------------------------------------------------------------------ con el día lleno: qué sigue contando y qué suelta su parte

class Dia:
    """Un día con las 5u comprometidas y valor de sobra en todos sus partidos, dentro de una transacción que se deshace."""

    def __init__(self, conn, cfg):  # noqa: F811
        self.conn, self.cfg, self.ahora = conn, cfg, AHORA + timedelta(minutes=40)
        self.vid, self.modelo, self.hp = svc_modelo.cargar_modelo(conn)
        self.picks = conn.execute("SELECT id, partido_id, seleccion, stake_u FROM picks ORDER BY stake_u DESC, id").fetchall()
        self.minuto = 0

    def evento(self, pick: dict, *tipos: str) -> None:
        for tipo in tipos:
            self.minuto += 1
            self.conn.execute("INSERT INTO pick_eventos (pick_id, tipo, creado_en) VALUES (%s, %s, %s)",
                              (pick["id"], tipo, self.ahora + timedelta(seconds=self.minuto)))

    def estado(self, pick: dict, estado: str) -> None:
        goles = (2, 1) if estado == "finalizado" else (None, None)
        self.conn.execute("UPDATE partidos SET estado = %s, goles_local = %s, goles_visitante = %s, resultado_confirmado = %s WHERE id = %s",
                          (estado, *goles, estado == "finalizado", pick["partido_id"]))

    def liquidar(self) -> None:
        for pk in self.picks:
            self.estado(pk, "finalizado")
            repo.insertar_cuotas(self.conn, pk["partido_id"], repo.casa_id(self.conn, "bet365"), [("1X2:1", 2.0), ("OU:2.5:over", 2.0)], "cierre",
                                 "odds_api", self.ahora)
        assert liquidar(self.conn, self.cfg, self.ahora)["picks"] == len(self.picks)

    def mover(self, pid: int, inicio: datetime) -> None:
        self.conn.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (inicio, pid))

    def ingesta(self, pid: int, minutos: float = 0, *, inicio: datetime | None = None, estado: str = "programado") -> None:
        """Llega de la fuente otra hora (`minutos` desde ahora, o `inicio`) u otro estado para el partido, por la ruta real de la ingesta."""
        p = self.conn.execute("SELECT * FROM partidos WHERE id = %s", (pid,)).fetchone()
        liga = self.conn.execute("SELECT * FROM ligas WHERE id = %s", (p["liga_id"],)).fetchone()
        ext = PartidoExterno("odds_api", liga["codigo"], inicio or self.ahora + timedelta(minutes=minutos), "", "", estado)
        assert repo.upsert_partido(self.conn, liga, ext, p["local_id"], p["visitante_id"]) == (pid, "reprogramado")

    def libres(self) -> list[int]:
        return [r["id"] for r in self.conn.execute("""SELECT p.id FROM partidos p WHERE p.estado = 'programado' AND p.inicio > %s
                AND NOT EXISTS (SELECT 1 FROM picks k WHERE k.partido_id = p.id) ORDER BY p.id""", (self.ahora,))]

    def cotizar(self, *, de_mas: float = 1.3, s: str = "1X2:1", partidos: list[int] | None = None) -> None:
        """La casa paga de más por la selección `s` en cada partido por jugar (o solo en `partidos`)."""
        for r in self.conn.execute("""SELECT DISTINCT ON (pr.partido_id) pr.partido_id, s.p_adj FROM predicciones pr
                JOIN predicciones_seleccion s ON s.prediccion_id = pr.id AND s.seleccion = %s JOIN partidos p ON p.id = pr.partido_id
                WHERE p.estado = 'programado' AND (%s::bigint[] IS NULL OR p.id = ANY(%s)) ORDER BY pr.partido_id, pr.id DESC""",
                                   (s, partidos, partidos)).fetchall():
            repo.insertar_cuotas(self.conn, r["partido_id"], repo.casa_id(self.conn, "bet365"), [(s, round(de_mas / r["p_adj"], 3))], "actual",
                                 "odds_api", self.ahora)

    def parlay(self, stake: float) -> None:
        """El parlay del día guardado en `parlays_sugeridos`."""
        self.conn.execute("""INSERT INTO parlays_sugeridos (origen, version_id, dia, ranking, n_bloques, p_parlay, cuota_combinada, cuota_justa, ev,
                                                            log_crecimiento, kelly_completo, stake_u, config_hash)
                             VALUES ('paper', %s, %s, 1, 3, 0.2, 5.5, 5.0, 0.1, 0.01, 0.02, %s, 'prueba')""", (self.vid, HOY, round(stake, 3)))

    def recalcular(self, *dias) -> tuple[list[dict], dict]:
        """(picks que agrega esta corrida, resumen)."""
        ultimo = self.conn.execute("SELECT max(id) AS id FROM picks").fetchone()["id"]
        r = prediccion.recalcular(self.conn, self.cfg, self.modelo, self.vid, self.hp, list(dias) or [HOY], self.ahora)
        nuevos = self.conn.execute("SELECT id, partido_id, seleccion, stake_u FROM picks WHERE id > %s ORDER BY id", (ultimo,)).fetchall()
        assert len(nuevos) == r["picks_nuevos"]
        return nuevos, r

    def usado(self, dia=HOY) -> float:
        return prediccion.stake_comprometido(self.conn, dia)

    def corre(self, monkeypatch, partidos=(), *, minutos: int = 0, dias=(HOY,), **kw) -> tuple[list[dict], dict]:
        """Una corrida, `minutos` después de la anterior, en la que V3 decide un ticket de `partidos` (o se abstiene) para el último de `dias`."""
        self.ahora += timedelta(minutes=minutos)
        self.cotizar()
        monkeypatch.setattr(benchmark, "generar_decision_v3",
                            lambda conn, d, ahora, *a, **k: decision_v3(d, ahora, list(partidos) if d == dias[-1] else [], **kw))
        return self.recalcular(*dias)

    def ticket(self, d=HOY) -> dict | None:
        """El ticket del día como lo reciben las pantallas."""
        return next((p for p in vistas.parlays(self.conn, d) if p["fuente"] == "v3"), None)

    def stake_ticket(self) -> float:
        return self.ticket()["stake_u"]

    def juega_en(self, partidos: list[int], minutos: int) -> None:
        for pid in partidos:
            self.mover(pid, self.ahora + timedelta(minutes=minutos))


@pytest.fixture
def dia(dsn, cfg, mundo, cargado):  # noqa: F811
    conn = db.conectar(dsn)
    if not _picks(conn):
        correr(dsn, cfg, mundo, "actualizar_todo", AHORA)[0].close()
    d = Dia(conn, cfg)
    assert d.usado() == 5.0 and float(d.picks[0]["stake_u"]) == 2.0 and len(d.libres()) >= 4
    d.cotizar()
    yield d
    conn.rollback()
    conn.close()


def _stake(picks: list[dict]) -> float:
    return float(sum(pk["stake_u"] for pk in picks))


CUENTAN = {
    "abiertos": lambda d: None,
    "liquidados": lambda d: d.liquidar(),
    "con el valor perdido": lambda d: [d.evento(pk, "valor_perdido") for pk in d.picks],
    "con la cuota vencida": lambda d: [d.evento(pk, "cuota_no_vigente") for pk in d.picks],
    "apostados": lambda d: [d.evento(pk, "apostado_real") for pk in d.picks],
    "apostados que luego pierden valor": lambda d: [d.evento(pk, "apostado_real", "valor_perdido") for pk in d.picks],
    "con el valor perdido y luego apostados": lambda d: [d.evento(pk, "valor_perdido", "apostado_real") for pk in d.picks],
    "con el valor perdido y luego liquidados": lambda d: ([d.evento(pk, "valor_perdido") for pk in d.picks], d.liquidar()),
    "de partidos en juego": lambda d: [d.estado(pk, "en_juego") for pk in d.picks],
    "de partidos pospuestos": lambda d: [d.estado(pk, "pospuesto") for pk in d.picks],
    "de partidos cancelados y liquidados": lambda d: ([d.estado(pk, "cancelado") for pk in d.picks], liquidar(d.conn, d.cfg, d.ahora)),
}


@pytest.mark.parametrize("caso", CUENTAN)
def test_el_stake_del_dia_sigue_contando(dia, caso):
    CUENTAN[caso](dia)
    nuevos, r = dia.recalcular()
    assert nuevos == [] and dia.usado() == 5.0
    assert sum("límite diario alcanzado" in a for a in r["avisos"]) >= 4                    # había valor: lo que falta es lugar


@pytest.mark.parametrize("evento", ["anulado", "descartado_usuario"])
def test_un_pick_anulado_o_descartado_suelta_su_parte_y_nada_mas(dia, evento):
    pk = dia.picks[0]
    dia.evento(pk, "valor_perdido", evento)
    assert dia.usado() == 3.0
    nuevos, _ = dia.recalcular()
    assert _stake(nuevos) == 2.0 and dia.usado() == 5.0
    assert dia.recalcular()[0] == []                                                        # el lugar que soltó se usa una sola vez


def test_un_partido_con_un_pick_que_cuenta_no_recibe_otro_aunque_haya_lugar(dia):
    soltado, *cuentan = dia.picks
    con_pick = {pk["partido_id"] for pk in cuentan}
    for pk in cuentan:
        dia.evento(pk, "valor_perdido")
    dia.evento(soltado, "anulado")
    for s in ("1X2:1", "OU:2.5:over"):                                                      # el valor vuelve justo ahí, y es el mejor del día
        dia.cotizar(de_mas=1.6, s=s, partidos=list(con_pick))
    nuevos, _ = dia.recalcular()
    assert _stake(nuevos) == float(soltado["stake_u"]) and not {pk["partido_id"] for pk in nuevos} & con_pick


def test_lo_que_la_persona_descarta_no_se_le_vuelve_a_proponer(dia):
    for pk in dia.picks:
        dia.evento(pk, "descartado_usuario")
    assert dia.usado() == 0.0
    nuevos, _ = dia.recalcular()
    assert _stake(nuevos) == 5.0 == dia.usado()
    assert not {(pk["partido_id"], pk["seleccion"]) for pk in nuevos} & {(pk["partido_id"], pk["seleccion"]) for pk in dia.picks}


def test_un_evento_de_valor_posterior_no_revive_un_pick_descartado(dia):
    dia.evento(dia.picks[0], "descartado_usuario", "cuota_no_vigente")                      # un recálculo que ya lo estaba revisando
    assert dia.usado() == 3.0


def test_el_parlay_del_dia_ocupa_el_mismo_tope(dia):
    dia.parlay(0.5)
    dia.evento(dia.picks[0], "descartado_usuario")
    assert dia.usado() == 3.5
    assert _stake(dia.recalcular()[0]) == 1.5 and dia.usado() == 5.0


def test_un_partido_que_cambia_de_fecha_se_lleva_su_stake_a_su_nuevo_dia(dia):
    manana, pk = HOY + timedelta(days=1), dia.picks[0]
    inicio = dia.conn.execute("SELECT inicio FROM partidos WHERE id = %s", (pk["partido_id"],)).fetchone()["inicio"] + timedelta(days=1)
    for pid in (pk["partido_id"], *dia.libres()[:3]):
        dia.mover(pid, inicio)
    assert (dia.usado(), dia.usado(manana)) == (3.0, 2.0)
    dia.recalcular(HOY, manana)
    assert dia.usado() <= 5.0 and dia.usado(manana) == 5.0                                  # mañana solo caben 3u más


def test_el_dia_del_tope_termina_a_medianoche_de_cdmx(dia):
    manana, (antes, despues) = HOY + timedelta(days=1), dia.picks[:2]
    medianoche = datetime.combine(manana, time(), CDMX)
    dia.mover(antes["partido_id"], medianoche - timedelta(seconds=1))
    dia.mover(despues["partido_id"], medianoche)
    assert dia.usado() == 5.0 - float(despues["stake_u"]) and dia.usado(manana) == float(despues["stake_u"])


def test_una_cuota_no_valida_no_da_stake_ni_detiene_a_los_demas(dia):
    con_pick, libre, por_jugar = dia.picks[0], dia.libres()[0], len(dia.picks) + len(dia.libres())
    for pid, s in ((con_pick["partido_id"], con_pick["seleccion"]), (libre, "1X2:1")):
        dia.conn.execute("""INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                            VALUES (%s, %s, %s, 'NaN', 'actual', 'odds_api', %s, gen_random_uuid())""",
                         (pid, repo.casa_id(dia.conn, "bet365"), s, dia.ahora + timedelta(seconds=1)))
    dia.ahora += timedelta(minutes=1)
    dia.evento(dia.picks[1], "anulado")
    nuevos, r = dia.recalcular()
    assert r["omitidos"] == [] and r["predicciones"] == por_jugar
    assert _stake(nuevos) == float(dia.picks[1]["stake_u"]) and libre not in {pk["partido_id"] for pk in nuevos}
    assert {f"Partido {pid} · {s}: cuota o probabilidad no válida; no se evaluó." for pid, s in (
        (con_pick["partido_id"], con_pick["seleccion"]), (libre, "1X2:1"))} == {a for a in r["avisos"] if "no válida" in a}
    assert dia.conn.execute("SELECT count(*) AS n FROM pick_eventos WHERE pick_id = %s", (con_pick["id"],)).fetchone()["n"] == 0


@pytest.mark.parametrize("caso", ["liquidados", "con el valor perdido", "de partidos pospuestos"])
def test_la_vista_del_dia_da_la_misma_cifra_que_el_motor(dia, caso):
    CUENTAN[caso](dia)
    dia.evento(dia.picks[0], "descartado_usuario")
    vista = vistas.dia(dia.conn, dia.cfg, HOY, dia.ahora)
    assert {p["exposicion_dia_u"] for p in vista} == {dia.usado()} == {3.0}
    assert {k["id"]: k["en_tope"] for p in vista for k in p["picks"]} == {pk["id"]: pk != dia.picks[0] for pk in dia.picks}


# ------------------------------------------------------------------ el Ticket V3 ocupa el mismo tope

def decision_v3(dia, ahora: datetime, partidos: list[int], *, stake: float = 0.5, estado: str = "APROBADO",  # noqa: F811
                calibrado_con: str = "oos_real") -> benchmark.DecisionV3:
    """Lo que devuelve `benchmark.generar_decision_v3`: un ticket de `partidos` armado por tickets.py y auditado de verdad, con el stake y el estado que
    pide la prueba. Sin `partidos`, abstención. Con otra calibración que no sea `oos_real` el modo Beta no surte efecto y el ticket no es promovible."""
    cfg_v3, ver = _cfg(), _version(con=calibrado_con)
    pool = [replace(_cand(pid, *d[1:]), info_hasta=ahora - timedelta(hours=1)) for pid, d in zip(partidos, DATOS_POOL)]
    salida, veredicto, error = benchmark.decidir(pool, {}, ver, cfg_v3, semilla=11, ahora=ahora)
    if partidos:
        _, veredicto, _ = benchmark.decidir(pool, _mercado(salida), ver, cfg_v3, semilla=11, ahora=ahora)
        assert set(salida.ticket.partidos) == set(partidos)
        if calibrado_con == "oos_real":
            assert salida.ticket.promovible and veredicto.estado == "APROBADO"
            veredicto = replace(veredicto, estado=estado)
        salida = replace(salida, ticket=replace(salida.ticket, stake_u=stake))
    return benchmark.DecisionV3(dia, ahora, benchmark.ResultadoCandidatas(dia, ahora, tuple(pool), ()), salida, veredicto, error,
                                beta.resolver(cfg_v3, ver)[2])


@pytest.fixture
def v3(dia):
    """El mismo día, con 2u libres: el pick más grande está descartado."""
    dia.evento(dia.picks[0], "descartado_usuario")
    assert dia.usado() == 3.0
    return dia


def test_el_ticket_aprobado_ocupa_su_lugar_y_las_simples_nuevas_lo_que_queda(v3, monkeypatch):
    nuevos, _ = v3.corre(monkeypatch, v3.libres()[:3])
    assert v3.stake_ticket() == 0.5 and _stake(nuevos) == 1.5 and v3.usado() == 5.0
    assert v3.ticket()["es_apuesta_del_dia"] is True and v3.ticket()["stake_motivo"] is None
    vista = vistas.dia(v3.conn, v3.cfg, HOY, v3.ahora)
    assert {p["exposicion_dia_u"] for p in vista} == {5.0}
    assert sum(float(k["stake_u"]) for p in vista for k in p["picks"] if k["en_tope"]) + v3.stake_ticket() == 5.0


def test_recalcular_con_el_mismo_ticket_no_lo_cuenta_dos_veces_ni_le_quita_su_lugar(v3, monkeypatch):
    piernas = v3.libres()[:3]
    v3.corre(monkeypatch, piernas)
    for _ in range(3):
        nuevos, r = v3.corre(monkeypatch, piernas, minutos=10)
        assert nuevos == [] and v3.stake_ticket() == 0.5 and v3.usado() == 5.0 and _stake(_en_tope(v3)) == 4.5
        assert not [a for a in r["avisos"] if a.startswith("v3:")]


@pytest.mark.parametrize("ocupado,aviso", [(5.0, "límite diario alcanzado"), (4.8, "no cabe en el límite diario (0.5 > 0.2)")])
def test_un_ticket_que_no_cabe_entero_queda_sin_stake_y_lo_dice(v3, monkeypatch, ocupado, aviso):
    v3.parlay(ocupado - v3.usado())
    nuevos, r = v3.corre(monkeypatch, v3.libres()[:3])
    assert v3.ticket()["stake_u"] == 0.0 and v3.ticket()["es_apuesta_del_dia"] is False and v3.ticket()["stake_motivo"] == aviso
    assert f"v3:{HOY}: {aviso}" in r["avisos"]
    assert _stake(nuevos) == pytest.approx(5.0 - ocupado) and v3.usado() == 5.0
    guardado = v3.conn.execute("SELECT payload FROM auditoria_decisiones WHERE componente = 'tickets' ORDER BY id DESC LIMIT 1").fetchone()["payload"]
    assert guardado["exposicion"] == {"stake_u": 0.0, "nota": aviso} and guardado["ticket"]["stake_u"] == 0.5     # lo que dio Kelly y lo que se decidió


def test_un_ticket_que_cabe_justo_lleva_su_stake_completo(v3, monkeypatch):
    v3.parlay(1.5)
    nuevos, _ = v3.corre(monkeypatch, v3.libres()[:3])
    assert v3.stake_ticket() == 0.5 and nuevos == [] and v3.usado() == 5.0


def test_un_ticket_nuevo_reemplaza_al_anterior_si_sus_partidos_no_han_empezado(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.corre(monkeypatch, a)
    nuevos, _ = v3.corre(monkeypatch, b, minutos=10, stake=0.3)
    assert v3.stake_ticket() == 0.3 and _stake(nuevos) == pytest.approx(0.2) and v3.usado() == 5.0
    nuevos, r = v3.corre(monkeypatch, a, minutos=10, stake=0.4)                             # con el día lleno, otro más grande ya no cabe
    assert v3.stake_ticket() == 0.0 and _stake(nuevos) == pytest.approx(0.3) and v3.usado() == 5.0
    assert f"v3:{HOY}: no cabe en el límite diario (0.4 > 0.3)" in r["avisos"]


def test_si_kelly_sube_y_no_cabe_el_mismo_ticket_conserva_el_stake_que_ya_tenia(v3, monkeypatch):
    piernas = v3.libres()[:3]
    v3.corre(monkeypatch, piernas, stake=0.3)
    nuevos, r = v3.corre(monkeypatch, piernas, minutos=10, stake=0.5)
    assert v3.stake_ticket() == 0.3 and nuevos == [] and v3.usado() == 5.0 and not [a for a in r["avisos"] if a.startswith("v3:")]


@pytest.mark.parametrize("despues", [{"partidos": ()}, {"estado": "RECHAZADO"}, {"estado": "ABSTENCION"}, {"calibrado_con": "sinteticos"}],
                         ids=["abstención", "rechazado", "abstención del auditor", "sin calibración real"])
def test_un_ticket_retirado_antes_de_empezar_suelta_su_lugar(v3, monkeypatch, despues):
    piernas = v3.libres()[:3]
    v3.corre(monkeypatch, piernas)
    nuevos, _ = v3.corre(monkeypatch, **{"partidos": piernas, "minutos": 10, **despues})
    assert _stake(nuevos) == 0.5 and v3.usado() == 5.0 == _stake(_en_tope(v3))              # el lugar es ahora de una simple


def _en_tope(d: Dia) -> list[dict]:
    return [pk for pk in prediccion._picks_del_dia(d.conn, HOY) if pk["en_tope"]]


@pytest.mark.parametrize("liquidado", [False, True], ids=["en juego", "liquidado"])
@pytest.mark.parametrize("minutos", [60, 90], ids=["a la hora exacta", "ya empezado"])
def test_un_ticket_en_juego_sigue_contando_aunque_la_corrida_siguiente_se_abstenga(v3, monkeypatch, minutos, liquidado):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    if liquidado:
        for pid in a:
            v3.mover(pid, v3.ahora + timedelta(minutes=30))
            v3.estado({"partido_id": pid}, "finalizado")
        liquidar(v3.conn, v3.cfg, v3.ahora)
    v3.evento(_en_tope(v3)[0], "anulado")                                                   # hay lugar y valor: solo se usa el que soltó este pick
    libre = 5.0 - v3.usado()
    nuevos, _ = v3.corre(monkeypatch, minutos=minutos)
    assert _stake(nuevos) == libre > 0 and v3.usado() == 5.0 and _stake(_en_tope(v3)) == 4.5
    assert v3.corre(monkeypatch, minutos=10)[0] == [] and v3.usado() == 5.0


def test_un_segundo_ticket_del_dia_se_suma_al_que_ya_esta_en_juego(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.juega_en(a[:1], 60)
    v3.parlay(1.0)
    v3.corre(monkeypatch, a)
    assert v3.usado() == 5.0                                                                # 3 en picks, 1 del parlay, 0.5 del ticket y 0.5 de simples
    v3.evento(_en_tope(v3)[-1], "anulado")
    assert v3.usado() == 4.5
    nuevos, _ = v3.corre(monkeypatch, b, minutos=90)
    assert v3.stake_ticket() == 0.5 and nuevos == [] and v3.usado() == 5.0
    nuevos, _ = v3.corre(monkeypatch, b, minutos=10)                                        # y al recalcular no se suma otra vez
    assert v3.stake_ticket() == 0.5 and nuevos == [] and v3.usado() == 5.0


@pytest.mark.parametrize("minutos", [60, 90], ids=["a la hora exacta", "ya empezado"])
def test_un_segundo_ticket_no_toma_el_lugar_del_que_ya_esta_en_juego(v3, monkeypatch, minutos):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    nuevos, r = v3.corre(monkeypatch, b, minutos=minutos)
    assert v3.stake_ticket() == 0.0 and nuevos == [] and v3.usado() == 5.0 and f"v3:{HOY}: límite diario alcanzado" in r["avisos"]


def test_corregir_la_hora_de_un_partido_no_cuenta_dos_veces_el_mismo_ticket(v3, monkeypatch):
    piernas = v3.libres()[:3]
    v3.corre(monkeypatch, piernas)
    v3.corre(monkeypatch, piernas, minutos=10)
    v3.juega_en(piernas[:1], -5)                                                            # en realidad había empezado entre las dos corridas
    assert v3.usado() == 5.0 and _stake(_en_tope(v3)) == 4.5


@pytest.mark.parametrize("kw", [{"estado": "RECHAZADO"}, {"estado": "ABSTENCION"}, {"estado": "EN_OBSERVACION"}, {"estado": "CON_RESERVAS"},
                                {"calibrado_con": "sinteticos"}], ids=lambda kw: next(iter(kw.values())))
def test_un_ticket_que_no_es_promovible_no_ocupa_tope_ni_cambia_lo_que_se_guarda(v3, monkeypatch, kw):
    piernas = v3.libres()[:3]
    nuevos, r = v3.corre(monkeypatch, piernas, **kw)
    assert _stake(nuevos) == 2.0 and v3.usado() == 5.0 == _stake(_en_tope(v3))
    assert v3.stake_ticket() == 0.0 and v3.ticket()["es_apuesta_del_dia"] is False and v3.ticket()["stake_motivo"]
    assert not [a for a in r["avisos"] if a.startswith("v3:")] and set(r["tickets_v3"][0]) == {"dia", "estado", "ticket", "n_candidatas", "motivo", "ids"}
    guardado = v3.conn.execute("SELECT payload FROM auditoria_decisiones WHERE id = %s", (r["tickets_v3"][0]["ids"]["tickets"],)).fetchone()["payload"]
    assert set(guardado) == {"dia", "beta", "auditoria", "ticket"} and guardado["ticket"]["stake_u"] == 0.5


def test_si_el_ticket_no_se_pudo_guardar_su_lugar_es_para_las_simples(v3, monkeypatch):
    monkeypatch.setattr(benchmark, "persistir", lambda *a, **k: 1 / 0)
    nuevos, r = v3.corre(monkeypatch, v3.libres()[:3])
    assert _stake(nuevos) == 2.0 and v3.usado() == 5.0 and any("no se pudo generar/guardar" in a for a in r["avisos"])


def test_sin_la_tabla_de_decisiones_no_hay_ticket_y_las_simples_siguen(v3, monkeypatch):
    v3.conn.execute("DROP TABLE auditoria_decisiones CASCADE")                              # se deshace con la transacción de la prueba
    nuevos, r = v3.corre(monkeypatch, v3.libres()[:3])
    assert _stake(nuevos) == 2.0 and v3.usado() == 5.0 and any("no se pudo generar/guardar" in a for a in r["avisos"])


def test_cada_dia_cuenta_su_propio_ticket(v3, monkeypatch):
    manana = HOY + timedelta(days=1)
    piernas = v3.libres()[:3]
    for pid in piernas:
        v3.mover(pid, AHORA + timedelta(days=1, hours=6))
    v3.corre(monkeypatch, piernas, dias=(HOY, manana))
    assert v3.ticket(manana)["stake_u"] == 0.5 and v3.ticket() is None
    assert v3.usado() == 5.0 == _stake(_en_tope(v3))
    assert v3.usado(manana) == pytest.approx(0.5 + _stake(prediccion._picks_del_dia(v3.conn, manana))) and 0.5 < v3.usado(manana) <= 5.0


# ------------------------------------------------------------------ el ticket y los cambios de hora: vale lo que se sabía al llegar la decisión siguiente

def _del_ticket(d: Dia) -> float:
    """Lo que ocupan los tickets en la cuenta del día."""
    return round(d.usado() - _stake(_en_tope(d)), 3)


def _guardado(d: Dia) -> dict:
    return d.conn.execute("SELECT id, payload FROM auditoria_decisiones WHERE componente = 'tickets' ORDER BY id DESC LIMIT 1").fetchone()


MANANA = datetime.combine(HOY + timedelta(days=1), time(), CDMX)
CAMBIOS = {
    "se retrasa": lambda d, pid: d.ingesta(pid, 35),
    "se retrasa hasta la medianoche": lambda d, pid: d.ingesta(pid, inicio=MANANA),
    "pasa a mañana": lambda d, pid: d.ingesta(pid, inicio=MANANA + timedelta(hours=12)),
    "se pospone sin fecha nueva": lambda d, pid: d.estado({"partido_id": pid}, "pospuesto"),
    "se cancela": lambda d, pid: d.estado({"partido_id": pid}, "cancelado"),
}


@pytest.mark.parametrize("cambio", CAMBIOS)
def test_un_ticket_en_juego_conserva_su_lugar_aunque_despues_cambie_la_hora_de_su_partido(v3, monkeypatch, cambio):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    assert v3.corre(monkeypatch, minutos=70)[0] == [] and v3.usado() == 5.0 and _del_ticket(v3) == 0.5
    CAMBIOS[cambio](v3, a[0])
    assert _del_ticket(v3) == 0.5
    v3.juega_en(a[1:], 90)
    for minutos in (10, 90, 10):                                                            # con sus otros partidos por jugar y ya empezados
        v3.corre(monkeypatch, minutos=minutos)
        assert v3.usado() == 5.0 and _del_ticket(v3) == 0.5
    assert prediccion.stake_comprometido(v3.conn, MANANA.date()) == _stake(prediccion._picks_del_dia(v3.conn, MANANA.date()))    # cuenta en su día


@pytest.mark.parametrize("cambio", CAMBIOS)
def test_un_ticket_que_no_ha_empezado_suelta_su_lugar_aunque_ya_pasara_la_hora_que_tenia(v3, monkeypatch, cambio):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.ahora += timedelta(minutes=65)
    CAMBIOS[cambio](v3, a[0])                                                               # el aviso llega antes que el recálculo
    v3.corre(monkeypatch, minutos=5)
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.0
    v3.corre(monkeypatch, minutos=60)                                                       # y no vuelve cuando el partido empieza
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.0


def test_un_ticket_cuyo_partido_se_adelanto_ya_esta_en_juego(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.corre(monkeypatch, a)
    v3.ingesta(a[0], 20)
    nuevos, _ = v3.corre(monkeypatch, b, minutos=30)
    assert nuevos == [] and v3.stake_ticket() == 0.0 and v3.usado() == 5.0 and _del_ticket(v3) == 0.5


def test_un_ticket_con_un_partido_en_vivo_esta_en_juego_aunque_su_hora_no_haya_llegado(v3, monkeypatch):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.estado({"partido_id": a[0]}, "en_juego")
    assert v3.corre(monkeypatch, minutos=50)[0] == [] and v3.usado() == 5.0 and _del_ticket(v3) == 0.5


@pytest.mark.parametrize("despues", [{"partidos": ()}, {"estado": "RECHAZADO"}, {"calibrado_con": "sinteticos"}],
                         ids=["abstención", "rechazado", "sin calibración real"])
def test_un_ticket_retirado_no_vuelve_a_contar_si_luego_se_corrige_la_hora_de_su_partido(v3, monkeypatch, despues):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.corre(monkeypatch, **{"partidos": a, "minutos": 30, **despues})
    assert v3.usado() == 5.0 == _stake(_en_tope(v3))                                        # su lugar ya es de una simple
    v3.ingesta(a[0], -5)
    assert v3.usado() == 5.0
    v3.corre(monkeypatch, minutos=10)
    assert v3.usado() == 5.0 == _stake(_en_tope(v3))


def test_un_ticket_reemplazado_no_vuelve_a_contar_si_luego_se_corrige_la_hora_de_su_partido(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.corre(monkeypatch, b, minutos=30, stake=0.3)
    v3.ingesta(a[0], -5)
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.3 == v3.stake_ticket()


def test_varios_tickets_del_dia_en_juego_cuentan_cada_uno_aunque_se_retrasen(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    c = [a[1], b[1], b[2]]                                                                  # otro ticket, con partidos que siguen por jugar
    v3.juega_en(a[:1], 60)
    v3.juega_en(b[:1], 120)
    con_valor = prediccion.simples
    monkeypatch.setattr(prediccion, "simples", lambda *a, **k: [])                          # solo tickets, para que quepan los tres
    v3.corre(monkeypatch, a, stake=0.5)
    ids = [_guardado(v3)["id"]]
    v3.corre(monkeypatch, b, minutos=70, stake=0.4)
    ids.append(_guardado(v3)["id"])
    v3.ingesta(a[0], 200)
    v3.corre(monkeypatch, c, minutos=60, stake=0.3)
    assert _guardado(v3)["payload"]["en_juego"] == ids and _del_ticket(v3) == 1.2
    v3.ingesta(b[0], 200)
    assert _del_ticket(v3) == 1.2
    v3.corre(monkeypatch, minutos=10)                                                       # el tercero no había empezado: es el único que se retira
    assert _guardado(v3)["payload"]["en_juego"] == ids and _del_ticket(v3) == 0.9
    monkeypatch.setattr(prediccion, "simples", con_valor)
    nuevos, _ = v3.corre(monkeypatch, minutos=10)
    assert _stake(nuevos) == pytest.approx(1.1) and v3.usado() == 5.0 and _del_ticket(v3) == 0.9


@pytest.mark.parametrize("stake", [0.5, 0.3], ids=["mismo stake", "Kelly da menos"])
def test_el_mismo_ticket_propuesto_otra_vez_por_un_retraso_conserva_su_lugar_y_cuenta_una_vez(v3, monkeypatch, stake):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.corre(monkeypatch, minutos=70)
    v3.ingesta(a[0], 60)
    nuevos, r = v3.corre(monkeypatch, a, minutos=10, stake=stake)
    assert nuevos == [] and v3.stake_ticket() == 0.5 == _del_ticket(v3) and v3.usado() == 5.0 and v3.ticket()["es_apuesta_del_dia"] is True
    assert not [x for x in r["avisos"] if x.startswith("v3:")]
    assert v3.corre(monkeypatch, minutos=10)[0] == [] and _del_ticket(v3) == 0.5 and v3.usado() == 5.0


# Decisiones guardadas sin decir qué tickets estaban en juego: se juzgan con la hora que tienen los partidos, hasta la decisión siguiente

def _sin_registro(d: Dia, partidos=(), *, minutos: int = 0, **kw) -> None:
    d.ahora += timedelta(minutes=minutos)
    benchmark.persistir(d.conn, decision_v3(HOY, d.ahora, list(partidos), **kw))


def test_una_decision_sin_registro_deja_contando_al_ticket_en_juego_y_la_siguiente_lo_fija(v3, monkeypatch):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    _sin_registro(v3, a)
    assert _del_ticket(v3) == 0.5
    _sin_registro(v3, minutos=70)
    assert _del_ticket(v3) == 0.5
    v3.corre(monkeypatch, minutos=10)
    v3.ingesta(a[0], 200)
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.5
    v3.corre(monkeypatch, minutos=10)
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.5


def test_una_decision_sin_registro_retira_al_ticket_que_no_habia_empezado_y_la_siguiente_lo_fija(v3, monkeypatch):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    _sin_registro(v3, a)
    _sin_registro(v3, minutos=30)
    assert _del_ticket(v3) == 0.0
    v3.corre(monkeypatch, minutos=10)
    v3.ingesta(a[0], -20)
    assert v3.usado() == 5.0 == _stake(_en_tope(v3))


def test_una_decision_sin_registro_despues_de_una_que_si_lo_tiene_no_suelta_lo_que_estaba_en_juego(v3, monkeypatch):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    _sin_registro(v3, minutos=70)                                                           # otra versión de la app, durante un despliegue
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.5
    v3.corre(monkeypatch, minutos=10)
    v3.ingesta(a[0], 200)
    assert v3.usado() == 5.0 and _del_ticket(v3) == 0.5


@pytest.mark.parametrize("cambio", CAMBIOS)
@pytest.mark.parametrize("otro", [False, True], ids=["abstención", "con otro ticket"])
def test_lo_que_una_decision_encontro_en_juego_sigue_contando_tras_una_sin_registro_y_un_cambio_de_hora(v3, monkeypatch, cambio, otro):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.corre(monkeypatch, minutos=70)
    CAMBIOS[cambio](v3, a[0])
    for _ in range(2):
        _sin_registro(v3, b if otro else (), minutos=5, stake=0.3)
        assert _del_ticket(v3) == (0.8 if otro else 0.5)                                    # el otro ticket también se mostró con su stake
        assert v3.corre(monkeypatch, minutos=5)[0] == [] and v3.usado() == 5.0 and _del_ticket(v3) == 0.5


def test_un_ticket_que_una_decision_encontro_en_vivo_sigue_contando_tras_una_sin_registro(v3, monkeypatch):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.estado({"partido_id": a[0]}, "en_juego")
    v3.corre(monkeypatch, minutos=50)
    _sin_registro(v3, minutos=5)                                                            # todavía no llega la hora del partido
    assert _del_ticket(v3) == 0.5
    assert v3.corre(monkeypatch, minutos=1)[0] == [] and v3.usado() == 5.0 and _del_ticket(v3) == 0.5


def test_una_decision_sin_registro_conserva_todos_los_que_ya_estaban_en_juego_y_retira_al_que_no(v3, monkeypatch):
    a, b = v3.libres()[:3], v3.libres()[3:6]
    c = [a[1], b[1], b[2]]
    v3.juega_en(a[:1], 60)
    v3.juega_en(b[:1], 65)
    con_valor = prediccion.simples
    monkeypatch.setattr(prediccion, "simples", lambda *a, **k: [])
    v3.corre(monkeypatch, a, stake=0.5)
    ids = [_guardado(v3)["id"]]
    v3.corre(monkeypatch, b, minutos=62, stake=0.4)
    ids.append(_guardado(v3)["id"])
    v3.corre(monkeypatch, c, minutos=8, stake=0.3)
    assert _guardado(v3)["payload"]["en_juego"] == ids and _del_ticket(v3) == 1.2
    v3.ingesta(a[0], 200)
    v3.ingesta(b[0], 100)
    _sin_registro(v3, minutos=5)
    assert _del_ticket(v3) == 0.9
    v3.juega_en(c[:1], 2)                                                                   # el retirado no vuelve cuando su partido empieza
    monkeypatch.setattr(prediccion, "simples", con_valor)
    v3.corre(monkeypatch, minutos=5)
    assert _guardado(v3)["payload"]["en_juego"] == ids and v3.usado() == 5.0 and _del_ticket(v3) == 0.9


@pytest.mark.parametrize("cambio", CAMBIOS)
def test_una_decision_sin_registro_no_deja_contando_a_un_ticket_que_ninguna_encontro_en_juego(v3, monkeypatch, cambio):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a)
    v3.corre(monkeypatch, a, minutos=30)
    v3.ahora += timedelta(minutes=35)
    CAMBIOS[cambio](v3, a[0])
    _sin_registro(v3, minutos=5)
    assert _del_ticket(v3) == 0.0
    for minutos in (5, 60):
        v3.corre(monkeypatch, minutos=minutos)
        assert v3.usado() == 5.0 == _stake(_en_tope(v3))


@pytest.mark.parametrize("antes, despues", [(0.5, 0.3), (0.3, 0.5)], ids=["con menos stake", "con más stake"])
def test_el_ticket_en_juego_que_una_decision_sin_registro_vuelve_a_proponer_cuenta_una_vez_con_el_stake_mayor(v3, monkeypatch, antes, despues):
    a = v3.libres()[:3]
    v3.juega_en(a[:1], 60)
    v3.corre(monkeypatch, a, stake=antes)
    v3.corre(monkeypatch, minutos=70)
    v3.ingesta(a[0], 60)
    _sin_registro(v3, a, minutos=5, stake=despues)
    assert _del_ticket(v3) == 0.5
    v3.corre(monkeypatch, minutos=70)                                                       # el partido empieza: las dos propuestas están en juego
    assert v3.corre(monkeypatch, minutos=5)[0] == [] and _del_ticket(v3) == 0.5


def test_sin_un_ticket_apostable_en_el_dia_la_decision_no_guarda_nada_de_mas(v3, monkeypatch):
    a = v3.libres()[:3]
    for kw in ({"partidos": a, "estado": "RECHAZADO"}, {"partidos": a, "calibrado_con": "sinteticos"}, {}):
        v3.corre(monkeypatch, minutos=10, **kw)
        assert not {"en_juego", "exposicion"} & set(_guardado(v3)["payload"])


def test_dos_corridas_a_la_vez_no_reparten_dos_veces_el_dia(dsn, cfg, mundo, cargado, monkeypatch):  # noqa: F811
    """Mientras una corrida recalcula (con sus picks sin confirmar todavía), la otra no entra."""
    rechazadas, real = [], prediccion._ticket_v3

    def otra_corrida(*a):
        with pytest.raises(db.Ocupado):
            Pipeline(cfg, cadenas(mundo, cfg), dsn=dsn, reloj=lambda: AHORA + timedelta(minutes=50)).ejecutar("solo_cuotas")
        rechazadas.append(a[1])
        return real(*a)
    monkeypatch.setattr(prediccion, "_ticket_v3", otra_corrida)
    conn, _, etapas = correr(dsn, cfg, mundo, "solo_cuotas", AHORA + timedelta(minutes=50))
    assert HOY in rechazadas and not [e for e in etapas.values() if e["estado"] == "error"], etapas
    assert prediccion.stake_comprometido(conn, HOY) == _stake(_picks(conn)) == 5.0
    conn.close()
