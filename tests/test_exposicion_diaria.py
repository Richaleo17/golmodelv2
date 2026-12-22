"""Tope de 5u por día entre dos corridas del mismo día, con PostgreSQL real y el mundo simulado de `test_integracion`.

El tope cuenta todo pick del día con stake, liquidado o no, salvo anulado o descartado (invariante 5 de `docs/arquitectura/07_decision.md`)."""
from __future__ import annotations

import copy
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from golmodel import db, repositorio as repo
from golmodel.ingesta.pipeline import Pipeline
from golmodel.servicios import modelo as svc_modelo, prediccion, vistas
from golmodel.servicios.liquidacion import liquidar
from tests.test_integracion import AHORA, cadenas, cargado, cfg, correr, dsn, mundo  # noqa: F401  (fixtures de la BD real)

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

    def recalcular(self, *dias) -> tuple[list[dict], dict]:
        """(picks que agrega esta corrida, resumen)."""
        ultimo = self.conn.execute("SELECT max(id) AS id FROM picks").fetchone()["id"]
        r = prediccion.recalcular(self.conn, self.cfg, self.modelo, self.vid, self.hp, list(dias) or [HOY], self.ahora)
        nuevos = self.conn.execute("SELECT id, partido_id, seleccion, stake_u FROM picks WHERE id > %s ORDER BY id", (ultimo,)).fetchall()
        assert len(nuevos) == r["picks_nuevos"]
        return nuevos, r

    def usado(self, dia=HOY) -> float:
        return prediccion.stake_comprometido(self.conn, dia)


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
    dia.conn.execute("""INSERT INTO parlays_sugeridos (origen, version_id, dia, ranking, n_bloques, p_parlay, cuota_combinada, cuota_justa, ev,
                                                       log_crecimiento, kelly_completo, stake_u, config_hash)
                        VALUES ('paper', %s, %s, 1, 3, 0.2, 5.5, 5.0, 0.1, 0.01, 0.02, 0.5, 'prueba')""", (dia.vid, HOY))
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
