"""Un solo presupuesto para lo que cuesta: sale de la base, se descuenta en cada petición, lo comparten todos los procesos y aparta lo de los cierres.

El proveedor es falso: una red que cuenta las peticiones que le llegan. Requiere PostgreSQL."""
from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import psycopg
import pytest

from golmodel import db, repositorio as repo
from golmodel.config import cargar
from golmodel.ingesta.proveedores.api_football import ApiFootball
from golmodel.ingesta.proveedores.base import ErrorFormato, ErrorPlan, ErrorTransitorio, SinPresupuesto
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.proveedores.presupuesto import Presupuesto, sincronizar
from golmodel.ingesta.proveedores.registro import cliente_de_pago, construir_presupuestos, construir_proveedores
from golmodel.ingesta.tipos import Capacidad, CuotaExterna, PartidoExterno, Solicitud
from golmodel.jobs import cierre as job, deportes, trabajos
from golmodel.servicios import cierre, frescura
from tests.test_cierre_job import AHORA, INICIO, _cuota, _estado, _programar
from tests.test_ingesta_parcial import AHORA as AHORA_COPA, MANANA, _correr
from tests.test_integracion import Falso
from tests.test_registrador import RAIZ, base, con, filas, puente, ya  # noqa: F401 (fixtures)

CFG = cargar()
TOPE_S = 30                                                  # solo se agota si algo se atoró
UTC = timezone.utc


class Red:
    """El proveedor: cuenta las peticiones que le llegan y contesta lo que diga `responder(número de petición)`."""

    def __init__(self, responder: Callable[[int], httpx.Response]):
        self.responder, self.pedidas = responder, []

    def __call__(self, peticion: httpx.Request) -> httpx.Response:
        self.pedidas.append(peticion.url.path)
        return self.responder(len(self.pedidas))


def cobra(costo: int = 2, quedan: int | None = None, cuerpo=()) -> Callable[[int], httpx.Response]:
    """Contesta bien y dice lo que cobró; si se le da `quedan`, también lo que le queda a la llave."""
    return lambda n: httpx.Response(200, json=list(cuerpo) if cuerpo == () else cuerpo, headers={
        "x-requests-last": str(costo), **({} if quedan is None else {"x-requests-remaining": str(quedan - costo * n)})})


def odds(red: Red, pres: Presupuesto, **kw) -> OddsApi:
    return OddsApi("LLAVE", regiones=["eu"], mercados=["h2h", "totals"], presupuesto=pres, transport=httpx.MockTransport(red), dormir=lambda s: None, **kw)


def creditos(usado: int = 0, **kw) -> Presupuesto:
    return Presupuesto("odds_api", **{"limite": 500, "periodo": "mes", "reserva": 150, "usado": usado} | kw)


def pedir(prov: OddsApi, **kw) -> str:
    """Una consulta de cuotas (2 créditos): 'ok' o el error con que terminó."""
    try:
        prov.obtener(Solicitud(Capacidad.CUOTAS_CIERRE if kw.get("para_cierre") else Capacidad.CUOTAS, "EPL", **kw))
        return "ok"
    except (SinPresupuesto, ErrorTransitorio, ErrorFormato) as e:
        return type(e).__name__


def gastado(con, costo: int, proveedor: str = "odds_api", restante: int | None = None, hace: timedelta = timedelta(minutes=10)) -> None:  # noqa: F811
    con.execute("INSERT INTO llamadas_api (proveedor, endpoint, costo, http_status, restante_reportado, realizada_en) VALUES (%s, '/x', %s, 200, %s, %s)",
                (proveedor, costo, restante, datetime.now(UTC) - hace))


def otro_proceso(dsn: str) -> repo.RegistradorApi:
    """El registrador de otro proceso: el de este es uno por base."""
    return repo.RegistradorApi(dsn)


# ------------------------------------------------------------------ valores reales
def test_reservas_reales_contador_pesimista_y_el_cierre_pide_su_reserva(base, con):  # noqa: F811
    pres = construir_presupuestos(CFG)
    af, oa = pres["api_football"], pres["odds_api"]
    assert (af.limite, af.reserva, af.periodo) == (100, 10, "dia") and (oa.limite, oa.reserva, oa.periodo) == (20000, 1500, "mes")
    af.usado, af.restante_reportado = 20, 500
    assert af.restante == 80                                 # manda el más pesimista
    oa.usado = 18500
    assert not oa.puede_gastar(2) and oa.puede_gastar(2, para_cierre=True)

    pedidas = []
    prov = Falso("odds_api", {Capacidad.CUOTAS_CIERRE}, lambda s: pedidas.append(s) or [_cuota(s.ids_partido["odds_api"])])
    con.execute("UPDATE ligas SET activa = true WHERE codigo = 'EPL'")
    with db.conectar(base) as conn:
        _programar(conn, 1)
        cadenas = {Capacidad.CUOTAS_CIERRE: Cadena(Capacidad.CUOTAS_CIERRE, [Eslabon(prov)], interruptor=Interruptor())}
        assert cierre.procesar_pendientes(conn, CFG, cadenas, lambda: AHORA, al_terminar_etapa=conn.commit)["ok"] == 1
    assert [s.para_cierre for s in pedidas] == [True]


def test_interruptor_por_defecto_3_seguidas_15_min_y_plan_24_h():
    inicio = reloj = datetime(2026, 12, 1, tzinfo=UTC)
    inter = Interruptor(reloj=lambda: reloj)
    inter.falla("a", ErrorTransitorio("a", "x"))
    inter.falla("a", ErrorTransitorio("a", "x"))
    assert inter.disponible("a")
    inter.falla("a", ErrorTransitorio("a", "x"))
    inter.falla("b", ErrorPlan("b", "x"))
    for minutos, a, b in ((0, False, False), (15 - 1 / 60, False, False), (15, True, False), (24 * 60 - 1 / 60, True, False), (24 * 60, True, True)):
        reloj = inicio + timedelta(minutes=minutos)
        assert (inter.disponible("a"), inter.disponible("b")) == (a, b), minutos


# ------------------------------------------------------------------ se descuenta en la corrida
def test_presupuesto_descuenta_en_la_corrida():
    """Quedan 4 fuera de la reserva y cada consulta cuesta 2: pasan dos y las demás no llegan al proveedor."""
    red, pres = Red(cobra()), creditos(346)
    prov = odds(red, pres)
    cadena = Cadena(Capacidad.CUOTAS, [Eslabon(prov)], interruptor=(inter := Interruptor()), presupuestos={"odds_api": pres})
    como = [cadena.obtener(Solicitud(Capacidad.CUOTAS, "EPL")).intentos[0].resultado for _ in range(10)]
    assert como == ["vacio"] * 2 + ["sin_presupuesto"] * 8 and len(red.pedidas) == 2
    assert pres.usado == 350 and inter.disponible("odds_api")        # no es una falla del proveedor
    assert pedir(prov) == "SinPresupuesto" and len(red.pedidas) == 2  # tampoco sin pasar por la cadena
    assert pedir(prov, para_cierre=True) == "ok"                       # la reserva es de los cierres


def test_una_consulta_gratis_no_pide_presupuesto():
    red, pres = Red(cobra(costo=0, quedan=350)), creditos(400)
    assert odds(red, pres).deportes_futbol() == [] and len(red.pedidas) == 1 and (pres.usado, pres.restante_reportado) == (400, 350)


def test_un_punto_caido_no_rebasa_el_cupo_del_dia(base, con):  # noqa: F811
    """Cada intento cuenta para el cupo aunque el proveedor conteste con error: los reintentos se detienen al llegar a la reserva."""
    gastado(con, 85, "api_football")
    red, reg = Red(lambda n: httpx.Response(503)), otro_proceso(base)
    pres = construir_presupuestos(CFG)
    prov = ApiFootball("LLAVE", presupuesto=pres["api_football"], registrar=reg, transport=httpx.MockTransport(red), dormir=lambda s: None)
    cadena = Cadena(Capacidad.LESIONES, [Eslabon(prov)], interruptor=Interruptor(fallos_para_abrir=99), presupuestos=pres)
    with db.conectar(base) as conn:
        sincronizar(pres, conn, reg)
    for k in range(6):
        assert cadena.obtener(Solicitud(Capacidad.LESIONES, "EPL", ids_partido={"api_football": str(k)})).falla
    assert len(red.pedidas) == 5 and repo.consumo_actual(con)["api_football"]["hoy_utc"] == 90
    with pytest.raises(ErrorTransitorio):
        prov.obtener(Solicitud(Capacidad.CUOTAS_CIERRE, "EPL", ids_partido={"api_football": "1"}, para_cierre=True))
    assert len(red.pedidas) == 8                                       # los cierres siguen con lo suyo


def test_costo_real_se_anota_aunque_falle_el_parseo(base, con):  # noqa: F811
    """Cobró más de lo previsto y mandó algo que no se entiende: cuenta lo que cobró."""
    red, reg, pres = Red(cobra(costo=3, quedan=400, cuerpo={"message": "x"})), otro_proceso(base), creditos()
    assert pedir(odds(red, pres, registrar=reg)) == "ErrorFormato"
    assert [(f["endpoint"], f["costo"], f["http_status"], f["restante_reportado"]) for f in filas(con)] == [("/v4/sports/soccer_epl/odds", 3, 200, 397)]
    assert (pres.usado, pres.restante_reportado) == (3, 397)


@pytest.mark.parametrize("respuesta, costo", [(httpx.Response(200, json=[]), 2), (httpx.Response(422), 0)], ids=["bien", "rechazada"])
def test_si_no_dice_cuanto_cobro_cuenta_lo_previsto(respuesta, costo):
    pres = creditos()
    pedir(odds(Red(lambda n: respuesta), pres)) if costo else pytest.raises(Exception, odds(Red(lambda n: respuesta), pres).cuotas_deporte, "x", AHORA)
    assert pres.usado == costo


def test_lo_que_no_salio_a_la_red_se_devuelve(base, con):  # noqa: F811
    def sin_red(n):
        raise httpx.ConnectError("x")
    red, pres = Red(sin_red), creditos()
    assert pedir(odds(red, pres, registrar=otro_proceso(base))) == "ErrorTransitorio"
    assert len(red.pedidas) == 3 and pres.usado == 0 and [(f["costo"], f["http_status"]) for f in filas(con)] == [(0, None)] * 3


# ------------------------------------------------------------------ varios procesos, una sola cuenta
def test_dos_procesos_no_gastan_el_mismo_credito(base, con):  # noqa: F811
    """El primero espera su respuesta con los últimos 2 créditos apartados; el segundo, que arrancó con la misma cuenta, ya no los gasta."""
    gastado(con, 348)
    en_la_red, sigue = threading.Event(), threading.Event()

    def lento(n):
        en_la_red.set()
        assert sigue.wait(TOPE_S)
        return cobra()(n)
    uno, dos, como = Red(lento), Red(cobra()), []
    hilo = threading.Thread(target=lambda: como.append(pedir(odds(uno, creditos(348), registrar=otro_proceso(base)))))
    hilo.start()
    assert en_la_red.wait(TOPE_S)
    del_otro = creditos(348)
    como.append(pedir(odds(dos, del_otro, registrar=otro_proceso(base))))
    sigue.set()
    hilo.join(TOPE_S)
    assert como == ["SinPresupuesto", "ok"] and (len(uno.pedidas), len(dos.pedidas)) == (1, 0) and del_otro.usado == 350
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(348, 200), (2, 200)]


@pytest.mark.parametrize("usado, reportado", [(340, None), (0, 160)], ids=["por lo gastado", "por lo que dice el proveedor"])
def test_muchos_a_la_vez_no_pasan_del_limite(base, con, usado, reportado):  # noqa: F811
    """Alcanza para 5 consultas y la piden 12 a la vez, cada una con su cuenta y su conexión."""
    gastado(con, usado, restante=reportado)
    juntos, red, como = threading.Barrier(12), Red(cobra(quedan=reportado)), []

    def uno(prov):
        juntos.wait(TOPE_S)
        como.append(pedir(prov))
    hilos = [threading.Thread(target=uno, args=(odds(red, creditos(), registrar=otro_proceso(base)),)) for _ in range(12)]
    [h.start() for h in hilos]
    [h.join(TOPE_S) for h in hilos]
    assert sorted(como) == ["SinPresupuesto"] * 7 + ["ok"] * 5 and len(red.pedidas) == 5
    assert repo.consumo_actual(con)["odds_api"]["mes_utc"] == usado + 10


def test_si_el_proceso_muere_a_la_mitad_lo_apartado_se_queda_contado(base, con):  # noqa: F811
    class Muere(BaseException):
        pass

    def muere(n):
        raise Muere
    with pytest.raises(Muere):
        pedir(odds(Red(muere), creditos(), registrar=otro_proceso(base)))
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(2, None)]
    assert repo.consumo_actual(con)["odds_api"]["mes_utc"] == 2


def test_sin_base_no_se_gasta(con, puente):  # noqa: F811
    red, inter, reg = Red(cobra()), Interruptor(fallos_para_abrir=1), repo.registrador_api(puente.dsn)
    pres = creditos()
    cadena = Cadena(Capacidad.CUOTAS, [Eslabon(odds(red, pres, registrar=reg))], interruptor=inter, presupuestos={"odds_api": pres})
    puente.tirar()
    r = cadena.obtener(Solicitud(Capacidad.CUOTAS, "EPL"))
    assert red.pedidas == [] and r.intentos[0].resultado == "sin_presupuesto" and r.falla and inter.disponible("odds_api")
    assert "DATABASE_URL" not in r.intentos[0].detalle and puente.dsn not in r.intentos[0].detalle


def test_lo_que_espera_en_la_cola_reemplaza_lo_apartado(con, puente):  # noqa: F811
    """La base se corta mientras contesta el proveedor: el costo real espera en la cola, cuenta una vez y al volver corrige su fila."""
    def se_corta(n):
        puente.tirar()
        return cobra(costo=5, quedan=400)(n)
    reg = repo.registrador_api(puente.dsn)
    assert pedir(odds(Red(se_corta), creditos(), registrar=reg)) == "ok"
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(2, None)] and len(reg.pendientes()) == 1
    assert (repo.consumo_actual(con, reg)["odds_api"]["mes_utc"], repo.consumo_actual(con)["odds_api"]["mes_utc"]) == (5, 2)
    puente.modo = "pasa"
    ya(reg)
    assert [(f["costo"], f["http_status"], f["restante_reportado"]) for f in filas(con)] == [(5, 200, 395)] and reg.pendientes() == []


def test_lo_apartado_queda_en_su_corrida(base, con):  # noqa: F811
    eid = repo.nueva_ejecucion(con, "solo_cuotas", ["cuotas"], {})
    ficha = repo.EJECUCION_ACTUAL.set(eid)
    try:
        assert pedir(odds(Red(cobra()), creditos(), registrar=otro_proceso(base))) == "ok"
    finally:
        repo.EJECUCION_ACTUAL.reset(ficha)
    assert [f["ejecucion_id"] for f in filas(con)] == [eid]


# ------------------------------------------------------------------ la cuenta sale de la base
@pytest.mark.parametrize("proveedor, periodo", [("api_football", "dia"), ("odds_api", "mes")])
def test_lo_que_dijo_el_proveedor_en_otro_periodo_no_frena_este(base, con, proveedor, periodo):  # noqa: F811
    inicio = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    inicio = inicio.replace(day=1) if periodo == "mes" else inicio
    gastado(con, 90, proveedor, restante=3, hace=datetime.now(UTC) - inicio + timedelta(seconds=1))
    pres = construir_presupuestos(CFG)
    sincronizar(pres, con)
    assert (pres[proveedor].usado, pres[proveedor].restante_reportado) == (0, None) and pres[proveedor].puede_gastar(1)
    gastado(con, 1, proveedor, restante=3, hace=timedelta())
    sincronizar(pres, con)
    assert (pres[proveedor].usado, pres[proveedor].restante_reportado) == (1, 3) and not pres[proveedor].puede_gastar(1)


def test_presupuesto_del_cierre_sale_de_la_base(base, con, monkeypatch):  # noqa: F811
    """El proceso de cierre recién arrancado ya cuenta lo que gastaron los demás, y vuelve a mirarlo en cada vuelta."""
    monkeypatch.setenv("DATABASE_URL", base)
    monkeypatch.setenv("ODDS_API_KEY", "LLAVE")
    monkeypatch.delenv("API_FOOTBALL_KEY", raising=False)
    con.execute("UPDATE ligas SET activa = true WHERE codigo = 'EPL'")
    con.execute("DELETE FROM cierres_programados")
    gastado(con, 480)
    s, usado = job.preparar(), []

    def obtener(self, sol):
        usado.append(s.presupuestos["odds_api"].usado)
        return [_cuota(sol.ids_partido["odds_api"])]
    monkeypatch.setattr(OddsApi, "obtener", obtener)
    s = replace(s, dsn=base, reloj=lambda: AHORA)
    with db.conectar(base) as conn:
        _programar(conn, 1)
        assert job.un_ciclo(s)["ok"] == 1 and usado == [480]
        gastado(con, 5)
        _programar(conn, 1)
        assert job.un_ciclo(s)["ok"] == 1 and usado == [480, 485]


def test_el_proceso_de_cierre_no_consulta_el_csv(monkeypatch, base, con):  # noqa: F811
    """El CSV sale días después del partido: completa los cierres que falten en la liquidación, no a cinco minutos del inicio."""
    for llave in ("ODDS_API_KEY", "API_FOOTBALL_KEY"):
        monkeypatch.setenv(llave, "LLAVE")
    monkeypatch.setenv("DATABASE_URL", base)
    s = job.preparar()
    assert [e.proveedor.nombre for e in s.cadenas[Capacidad.CUOTAS_CIERRE].eslabones] == ["odds_api", "api_football"]
    assert "football_data_csv" in [e.proveedor.nombre for e in s.cadenas[Capacidad.RESULTADOS].eslabones]


def test_los_proveedores_con_costo_nacen_con_su_presupuesto():
    llaves = {"API_FOOTBALL_KEY": "a", "ODDS_API_KEY": "b"}
    pres = construir_presupuestos(CFG)
    provs = construir_proveedores(CFG, llaves, presupuestos=pres)
    assert all(provs[p].http.presupuesto is pres[p] for p in ("api_football", "odds_api"))
    sueltos = construir_proveedores(CFG, llaves)             # quien no los pasa tampoco se queda sin tope
    assert all(sueltos[p].http.presupuesto.limite == pres[p].limite for p in ("api_football", "odds_api"))


# ------------------------------------------------------------------ los demás deportes
GRATIS_NFL = "season,game_id,game_type,week,gameday,gametime,away_team,home_team,away_score,home_score\n2026,2026_16_KC_BUF,REG,16,2026-12-24,13:00,KC,BUF,,\n"
TORNEOS = [{"key": f"tennis_atp_{k}", "group": "Tennis", "title": k, "active": True, "has_outrights": False} for k in ("uno", "dos", "tres")]


def _evento(k: str) -> dict:
    return {"id": k, "home_team": f"{k} A", "away_team": f"{k} B", "commence_time": "2026-12-24T18:00:00Z", "bookmakers": [
        {"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [{"name": f"{k} A", "price": 1.8}, {"name": f"{k} B", "price": 2.0}]}]}]}


@pytest.fixture
def internet(monkeypatch):
    """Todo lo que sale a la red, de cualquier cliente. The Odds API cobra 1 crédito por mercado; lo demás es gratis. Devuelve lo que se le pidió a ella."""
    a_odds = []

    def contesta(peticion: httpx.Request) -> httpx.Response:
        ruta = peticion.url.path
        if peticion.url.host != "api.the-odds-api.com":
            return httpx.Response(200, text=GRATIS_NFL) if ruta.endswith("games.csv") else httpx.Response(200, json={"events": []}) if "espn" in peticion.url.host \
                else httpx.Response(404)
        a_odds.append(ruta)
        if ruta == "/v4/sports":
            return httpx.Response(200, json=TORNEOS, headers={"x-requests-last": "0"})
        cuerpo = [_evento(ruta.split("/")[3])] if "tennis" in ruta else []
        return httpx.Response(200, json=cuerpo, headers={"x-requests-last": str(len(peticion.url.params["markets"].split(",")))})
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, peticion: contesta(peticion))
    monkeypatch.setenv("ODDS_API_KEY", "LLAVE")
    return a_odds


def _trabajo(base, con, tipo: str) -> dict:  # noqa: F811
    """Corre el trabajo de ese deporte como lo lanza la app y devuelve cómo quedó su fila."""
    cfg = CFG | {"nfl": CFG["nfl"] | {"epa": {"activo": False}}, "tenis": CFG["tenis"] | {"temporadas_historico": 0, "challenger": {"activo": False}}}
    s = SimpleNamespace(dsn=base, cfg=cfg, registrador=otro_proceso(base), reloj=lambda: datetime(2026, 12, 23, 18, tzinfo=UTC))
    eid = trabajos.correr(s, tipo, partial(getattr(deportes, tipo), s))
    return con.execute("SELECT e.id, e.estado, t.error FROM ejecuciones e JOIN ejecucion_etapas t ON t.ejecucion_id = e.id WHERE e.id = %s", (eid,)).fetchone()


def _hasta_la_reserva(con, libres: int = 0) -> None:  # noqa: F811
    f = CFG["fuentes"]["odds_api"]
    gastado(con, f["creditos_mensuales"] - f["reserva_cierres"] - libres)


def test_nfl_no_gasta_sin_presupuesto(base, con, internet):  # noqa: F811
    con.execute("DELETE FROM nfl_juegos")
    _hasta_la_reserva(con, 2)                                  # sus cuotas cuestan 3
    fila = _trabajo(base, con, "nfl")
    assert internet == [] and fila["estado"] == "error" and fila["error"].startswith("SinPresupuesto")
    assert con.execute("SELECT count(*) AS n FROM nfl_juegos").fetchone()["n"] == 1          # el calendario, que es gratis, sí quedó


def test_nfl_paga_con_la_cuenta_de_todos(base, con, internet):  # noqa: F811
    _hasta_la_reserva(con, 3)
    fila = _trabajo(base, con, "nfl")
    assert fila["estado"] == "ok" and internet == ["/v4/sports/americanfootball_nfl/odds"]
    assert [(f["costo"], f["http_status"], f["ejecucion_id"]) for f in filas(con) if f["proveedor"] == "odds_api"][1:] == [(3, 200, fila["id"])]
    assert _trabajo(base, con, "nfl")["estado"] == "error" and len(internet) == 1


def test_tenis_respeta_la_reserva_de_cierre(base, con, internet):  # noqa: F811
    _hasta_la_reserva(con)
    fila = _trabajo(base, con, "tenis")
    assert internet == [] and fila["estado"] == "error" and fila["error"].startswith("SinPresupuesto")
    assert [f for f in filas(con) if f["proveedor"] == "espn"]                  # lo gratis se siguió pidiendo


def test_tenis_se_detiene_donde_se_acaba(base, con, internet):  # noqa: F811
    """Alcanza para dos torneos de tres: esos dos quedan guardados y el trabajo no se da por hecho."""
    con.execute("DELETE FROM tenis_eventos")
    _hasta_la_reserva(con, 2)
    fila = _trabajo(base, con, "tenis")
    assert internet == ["/v4/sports", "/v4/sports/tennis_atp_uno/odds", "/v4/sports/tennis_atp_dos/odds"] and fila["estado"] == "error"
    assert {r["torneo"] for r in con.execute("SELECT torneo FROM tenis_eventos")} == {"uno", "dos"}
    con.execute("DELETE FROM llamadas_api")
    assert _trabajo(base, con, "tenis")["estado"] == "ok" and con.execute("SELECT count(*) AS n FROM tenis_eventos").fetchone()["n"] == 3


def test_solo_hay_un_cliente_de_the_odds_api():
    """Quien lo usa lo recibe ya hecho, con su presupuesto y su registro."""
    fuera = [str(f) for f in (RAIZ / "src").rglob("*.py") if 'ClienteHTTP("odds_api"' in f.read_text() and "ingesta/proveedores" not in str(f)]
    assert fuera == []
    pres = construir_presupuestos(CFG)
    assert cliente_de_pago("odds_api", CFG, {}, pres) is None                    # sin llave no hay cliente
    prov = cliente_de_pago("odds_api", CFG, {"ODDS_API_KEY": "b"}, pres, registrar=(anota := lambda *a: None))
    assert prov.http.presupuesto is pres["odds_api"] and prov.http.registrar is anota


# ------------------------------------------------------------------ competiciones sin modelo propio
COPA, NATIONS = "soccer_uefa_champs_league", "soccer_uefa_nations_league"


@pytest.fixture
def copas():
    """The Odds API con dos copas, cada una con un partido mañana."""
    prov = Falso("odds_api", {Capacidad.CUOTAS}, lambda s: [])
    prov.regiones, prov.mercados, prov.ligas_claves = ["eu"], ["h2h", "totals"], {}
    prov.deportes_futbol = lambda: [{"key": COPA, "title": "UEFA Champions League", "active": True}, {"key": NATIONS, "title": "UEFA Nations League", "active": True}]
    prov.eventos_deporte = lambda clave, hasta: [PartidoExterno("odds_api", clave, MANANA, "Uno", "Dos", "programado", id_externo=clave)]
    prov.cuotas_deporte = Mock(side_effect=lambda clave, hasta: [
        CuotaExterna("odds_api", "pinnacle", s, 2.5, "actual", AHORA_COPA, "Uno", "Dos", MANANA, clave) for s in ("1X2:1", "1X2:X")])
    prov.resultados_deporte = Mock(side_effect=lambda clave, dias: [])
    return prov


def _cuotas(base, prov, pres: Presupuesto) -> dict:  # noqa: F811
    cad = Cadena(Capacidad.CUOTAS, [Eslabon(prov)], interruptor=Interruptor(), presupuestos={"odds_api": pres})
    return _correr(base, CFG, {Capacidad.CUOTAS: cad}, ["cuotas"], "solo_cuotas")["cuotas"]


def test_solo_mercado_respeta_reserva(base, con, copas):  # noqa: F811
    et = _cuotas(base, copas, creditos(350))
    assert copas.cuotas_deporte.call_count == copas.resultados_deporte.call_count == 0
    mk = et["resumen"]["mercado"]
    assert et["estado"] == "error" and (mk["creditos"], mk["cuotas"], mk["por_jugar"]) == (0, 0, 2) and mk["resultados"]["guardados"] == 0
    assert set(mk["con_error"]) == {"UEFA Champions League", "UEFA Nations League", f"marcadores de {NATIONS}"}
    fresco, alertas = frescura.fuentes(con, CFG, AHORA_COPA)
    assert fresco["Cuotas"] is None and any("falló en:" in a and "UEFA Champions League" in a and "UEFA Nations League" in a for a in alertas)


def test_solo_mercado_gasta_lo_que_queda_y_lo_dice(base, con, copas):  # noqa: F811
    """El cliente se queda sin créditos a la mitad: la primera copa queda guardada y se nombra la que faltó."""
    pres = creditos(348)
    contesta = copas.cuotas_deporte.side_effect

    def cobra_dos(clave, hasta):
        pres.apartar(lambda *a: None, "/x", 2)
        return contesta(clave, hasta)
    copas.cuotas_deporte.side_effect = cobra_dos
    et = _cuotas(base, copas, pres)
    mk = et["resumen"]["mercado"]
    assert et["estado"] == "error" and (mk["creditos"], mk["cuotas"], mk["competiciones"], pres.usado) == (2, 2, 1, 350)
    assert "UEFA Nations League" in mk["con_error"] and "UEFA Champions League" not in mk["con_error"]


def test_si_otro_proceso_gasto_lo_ultimo_la_copa_tampoco_se_da_por_hecha(base, con, copas):  # noqa: F811
    copas.cuotas_deporte.side_effect = copas.resultados_deporte.side_effect = SinPresupuesto("odds_api", "costo 2, quedan 1")
    mk = _cuotas(base, copas, creditos())["resumen"]["mercado"]
    assert mk["creditos"] == 0 and set(mk["con_error"]) == {"UEFA Champions League", "UEFA Nations League", f"marcadores de {NATIONS}"} and mk["sin_respuesta"] == []


def test_los_marcadores_que_no_se_pagaron_siguen_pendientes(base, con, copas):  # noqa: F811
    liga, cache = repo.asegurar_liga_mercado(con, NATIONS, "UEFA Nations League"), {}
    eq = [repo.equipo_mercado(con, liga["id"], x, cache) for x in ("Tres", "Cuatro")]
    pid = con.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, 'mercado', %s, %s, %s, 'programado') RETURNING id",
                      (liga["id"], AHORA_COPA - timedelta(hours=20), *eq)).fetchone()["id"]
    try:
        r = _cuotas(base, copas, creditos(350))["resumen"]["mercado"]["resultados"]
        assert (r["pendientes"], r["sin_consultar"], r["errores"]) == (1, [NATIONS], []) and copas.resultados_deporte.call_count == 0
    finally:
        con.execute("DELETE FROM partidos WHERE id = %s", (pid,))


# ------------------------------------------------------------------ el registro de llamadas
def test_el_registro_acepta_a_todos_los_proveedores(con):  # noqa: F811
    antes = ("api_football", "odds_api", "understat", "football_data_csv", "football_data_org", "thesportsdb", "nflverse", "tennis_data", "espn", "fotmob",
             "sackmann", "livescore")
    for proveedor in (*antes, "anthropic", "open_meteo", "github"):
        gastado(con, 0, proveedor)
    with pytest.raises(psycopg.errors.CheckViolation):
        gastado(con, 0, "otro")
    assert [r["convalidated"] for r in con.execute("""SELECT convalidated FROM pg_constraint
                                                      WHERE conrelid = 'golmodel.llamadas_api'::regclass AND contype = 'c' AND conname LIKE '%proveedor%'""")] == [True]


def test_un_mes_completo_no_se_queda_sin_creditos_para_los_cierres(base, con):  # noqa: F811
    """31 días de fútbol, NFL, tenis y cierres con un plan que no alcanza: nadie le pide nada al proveedor sin crédito y los cierres llegan al final."""
    llave = {"quedan": 200}

    def proveedor(n):
        if llave["quedan"] < 2:
            return httpx.Response(401, json={"error_code": "OUT_OF_USAGE_CREDITS"})
        llave["quedan"] -= 2
        return httpx.Response(200, json=[], headers={"x-requests-last": "2", "x-requests-remaining": str(llave["quedan"])})
    red, como = Red(proveedor), Counter()
    app, del_cierre = (odds(red, creditos(limite=200, reserva=62), registrar=otro_proceso(base)) for _ in range(2))
    for _ in range(31):
        como.update(("app", pedir(app)) for _ in range(4))
        como["cierre", pedir(del_cierre, para_cierre=True)] += 1
    assert como == {("app", "ok"): 56, ("app", "SinPresupuesto"): 68, ("cierre", "ok"): 31} and llave["quedan"] == 200 - 2 * (56 + 31)
    assert all(f["http_status"] == 200 for f in filas(con))


# ------------------------------------------------------------------ un cierre no se pierde por la cuenta
@pytest.fixture
def cierres(base, con):  # noqa: F811
    """El proceso de cierre con dos partidos por empezar. El proveedor da la cuota del partido que se le pide y cobra 2 créditos."""
    def contesta(peticion):
        s.pedidas.append(ext := peticion.url.params["eventIds"])
        evento = _evento(ext) | {"commence_time": INICIO.isoformat()}
        return httpx.Response(200, json=[evento], headers={"x-requests-last": "2"})

    def proceso(dsn: str = base) -> job.Proceso:
        reg, pres = otro_proceso(dsn), creditos()
        prov = OddsApi("LLAVE", regiones=["eu"], mercados=["h2h", "totals"], presupuesto=pres, registrar=reg, transport=httpx.MockTransport(contesta),
                       dormir=lambda x: None)
        cadena = Cadena(Capacidad.CUOTAS_CIERRE, [Eslabon(prov)], interruptor=Interruptor(), presupuestos={"odds_api": pres})
        return job.Proceso(CFG, {Capacidad.CUOTAS_CIERRE: cadena}, reg, base, lambda: AHORA, {"odds_api": pres})
    con.execute("UPDATE ligas SET activa = true WHERE codigo = 'EPL'")
    con.execute("DELETE FROM cierres_programados")
    with db.conectar(base) as conn:
        s = SimpleNamespace(proceso=proceso, pedidas=[], partidos=_programar(conn, 2))
    yield s
    con.execute("DELETE FROM cierres_programados")


def _con_plazo(hacer):
    """Lo que devuelve `hacer`, o None si se quedó esperando."""
    salida = []
    hilo = threading.Thread(target=lambda: salida.append(hacer()), daemon=True)
    hilo.start()
    hilo.join(TOPE_S)
    return salida[0] if salida else None


def _se_congela_con_el_candado(puente) -> threading.Thread:  # noqa: F811
    """Un proceso empieza a apartar y pierde la red ahí mismo: su sesión sigue abierta en la base y ya nadie va a terminarla."""
    dentro, reg = threading.Event(), otro_proceso(puente.dsn)

    def revisar(consumo):
        puente.modo = "congelada"
        dentro.set()

    def apartar():
        with pytest.raises(psycopg.Error):
            reg.apartar("odds_api", "/x", 2, revisar)
    hilo = threading.Thread(target=apartar, daemon=True)
    hilo.start()
    assert dentro.wait(TOPE_S)
    return hilo


def test_quien_pierde_la_red_al_apartar_no_detiene_a_los_demas(base, con, puente):  # noqa: F811
    prov = odds(Red(cobra()), creditos(), registrar=otro_proceso(base))
    hilo, t = _se_congela_con_el_candado(puente), time.monotonic()
    assert pedir(prov) == "ok" and time.monotonic() - t < repo.PLAZO_S
    hilo.join(TOPE_S)
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(2, 200)]          # lo que aquel no alcanzó a apartar no cuenta


def test_quien_pierde_la_red_al_apartar_no_se_lleva_los_cierres(base, con, puente, cierres):  # noqa: F811
    s = cierres.proceso()
    hilo = _se_congela_con_el_candado(puente)
    assert _con_plazo(lambda: job.un_ciclo(s)) == {"ok": 2, "fallido": 0, "reintentar": 0}
    hilo.join(TOPE_S)
    assert _estado(base, cierres.partidos) == [("ok", 1)] * 2 and [f["costo"] for f in filas(con)] == [2, 2]


@pytest.mark.parametrize("ocupa", ["LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE", "LOCK TABLE llamadas_api IN EXCLUSIVE MODE",
                                   f"SELECT pg_advisory_xact_lock({db.CLAVE_GASTO})"], ids=["la tabla", "quien escribe", "el turno"])
def test_con_la_cuenta_ocupada_el_cierre_sale_y_se_anota_despues(base, con, cierres, monkeypatch, ocupa):  # noqa: F811
    """Lo general espera; los cierres salen contra su reserva al primer intento. Al desocuparse, cada uno queda anotado una vez."""
    s, red = cierres.proceso(), Red(cobra())
    general = odds(red, creditos(), registrar=otro_proceso(base))
    monkeypatch.setattr(repo, "PLAZO_S", 1)
    with con.transaction():
        con.execute(ocupa)
        assert _con_plazo(lambda: job.un_ciclo(s)) == {"ok": 2, "fallido": 0, "reintentar": 0}
        assert _con_plazo(lambda: pedir(general)) == "SinPresupuesto" and red.pedidas == []
    assert _estado(base, cierres.partidos) == [("ok", 1)] * 2 and len(cierres.pedidas) == 2
    ya(s.registrador)
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(2, 200)] * 2 and s.registrador.pendientes() == []


def test_si_no_se_puede_abrir_otra_conexion_el_cierre_sale(base, con, puente, cierres):  # noqa: F811
    """La base sigue ahí: contesta por la conexión que el registrador ya tenía."""
    s = cierres.proceso(puente.dsn)
    puente.modo = "caida"                                    # las nuevas no entran; la abierta sigue
    assert _con_plazo(lambda: job.un_ciclo(s)) == {"ok": 2, "fallido": 0, "reintentar": 0}
    assert [(f["costo"], f["http_status"]) for f in filas(con)] == [(2, 200)] * 2


@pytest.mark.parametrize("modo", ["caida", "congelada"])
def test_sin_base_tampoco_salen_los_cierres(con, puente, modo):  # noqa: F811
    red = Red(cobra())
    prov = odds(red, creditos(), registrar=otro_proceso(puente.dsn))
    puente.tirar() if modo == "caida" else setattr(puente, "modo", modo)
    assert _con_plazo(lambda: pedir(prov, para_cierre=True)) == "SinPresupuesto" and red.pedidas == []


@pytest.mark.parametrize("usado, salen", [(0, 3), (496, 2), (500, 0)], ids=["su reserva", "lo que quedaba", "ya no quedaba"])
def test_sin_ver_la_cuenta_un_cierre_no_gasta_mas_que_la_reserva(base, con, monkeypatch, usado, salen):  # noqa: F811
    """La reserva son 6 créditos y cada consulta cuesta 2. Cuando la cuenta se vuelve a ver, manda ella."""
    gastado(con, usado)
    red, reg, pres = Red(cobra()), otro_proceso(base), creditos(reserva=6)
    prov = odds(red, pres, registrar=reg)
    sincronizar({"odds_api": pres}, con, reg)
    monkeypatch.setattr(repo, "PLAZO_S", 0.3)
    with con.transaction():
        con.execute("LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE")
        assert [pedir(prov, para_cierre=True) for _ in range(4)] == ["ok"] * salen + ["SinPresupuesto"] * (4 - salen) and len(red.pedidas) == salen
    monkeypatch.undo()
    ya(reg)
    assert repo.consumo_actual(con)["odds_api"]["mes_utc"] == usado + 2 * salen
    assert pedir(prov, para_cierre=True) == ("SinPresupuesto" if usado else "ok")


def test_lo_que_sigue_sin_anotar_cuenta_contra_la_reserva(base, con, monkeypatch):  # noqa: F811
    """Los demás procesos no ven lo que espera en esta cola: haber visto la cuenta no devuelve esa parte de la reserva."""
    red, reg, pres = Red(cobra()), otro_proceso(base), creditos(reserva=6)
    prov = odds(red, pres, registrar=reg)
    monkeypatch.setattr(repo, "PLAZO_S", 0.3)
    reg._no_antes_de = float("inf")
    for salen in (2, 1):                                     # 4 créditos; después solo quedan 2 de los 6
        with con.transaction():
            con.execute("LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE")
            assert [pedir(prov, para_cierre=True) for _ in range(2)].count("ok") == salen
        sincronizar({"odds_api": pres}, con, reg)
    assert len(red.pedidas) == 3 and filas(con) == [] and pres.usado == 6


def test_lo_que_no_salio_a_la_red_regresa_a_la_reserva(base, con, monkeypatch):  # noqa: F811
    def sin_red(n):
        if n <= 6:
            raise httpx.ConnectError("x")
        return cobra()(n)
    prov = odds(Red(sin_red), pres := creditos(reserva=2), registrar=otro_proceso(base))
    monkeypatch.setattr(repo, "PLAZO_S", 0.3)
    with con.transaction():
        con.execute("LOCK TABLE llamadas_api IN ACCESS EXCLUSIVE MODE")
        assert [pedir(prov, para_cierre=True) for _ in range(4)] == ["ErrorTransitorio"] * 2 + ["ok", "SinPresupuesto"] and pres.usado == 2


def test_la_cuenta_solo_lee_lo_de_su_periodo(base, con):  # noqa: F811
    """La tabla no se purga: lo de otros meses y de otros proveedores no se recorre en cada petición."""
    con.execute("""INSERT INTO llamadas_api (proveedor, endpoint, costo, http_status, restante_reportado, realizada_en)
                   SELECT (ARRAY['odds_api','api_football','understat'])[1 + i % 3], '/x', 1, 200, CASE WHEN i % 3 < 2 THEN i END,
                          now() - interval '40 days' - i * interval '1 minute' FROM generate_series(1, 30000) i""")
    gastado(con, 7, restante=300)
    con.execute("ANALYZE llamadas_api")

    def leidas() -> int:
        return con.execute("SELECT seq_tup_read + idx_tup_fetch AS n FROM pg_stat_xact_user_tables WHERE relid = 'llamadas_api'::regclass").fetchone()["n"]
    with con.transaction():
        antes = leidas()
        c = repo.consumo_actual(con)
        assert leidas() - antes < 50
    assert (c["odds_api"]["mes_utc"], c["odds_api"]["restante_reportado"], c["api_football"]["mes_utc"]) == (7, 300, None)


def test_la_cuenta_mira_a_todos_los_que_tienen_presupuesto():
    assert set(construir_presupuestos(CFG)) == set(repo.CON_CUPO)


# ------------------------------------------------------------------ lo que salió y no contestó
def no_contesta(n):
    raise httpx.ReadTimeout("x")


def test_lo_que_salio_y_no_contesto_cuenta_lo_previsto(base, con):  # noqa: F811
    """El proveedor pudo cobrarlo. Con API-Football muda todo el día, lo general se detiene en la reserva."""
    red, reg, pres = Red(no_contesta), otro_proceso(base), creditos()
    assert pedir(odds(red, pres, registrar=reg)) == "ErrorTransitorio"
    assert len(red.pedidas) == 3 and pres.usado == 6 and [f["costo"] for f in filas(con)] == [2] * 3

    muda, pres = Red(no_contesta), construir_presupuestos(CFG)
    prov = ApiFootball("LLAVE", presupuesto=pres["api_football"], registrar=reg, transport=httpx.MockTransport(muda), dormir=lambda s: None)
    for k in range(40):
        with pytest.raises((ErrorTransitorio, SinPresupuesto)):
            prov.obtener(Solicitud(Capacidad.LESIONES, "EPL", ids_partido={"api_football": str(k)}))
    assert len(muda.pedidas) == 90 == repo.consumo_actual(con)["api_football"]["hoy_utc"]


def test_una_respuesta_que_se_corta_a_la_mitad_cuenta_lo_previsto(base, con):  # noqa: F811
    class Cortada(httpx.SyncByteStream):
        def __iter__(self):
            yield b"[{"
            raise httpx.ReadError("x")
    red = Red(lambda n: httpx.Response(200, stream=Cortada()))
    assert pedir(odds(red, creditos(), registrar=otro_proceso(base))) == "ErrorTransitorio" and [f["costo"] for f in filas(con)] == [2] * 3


@pytest.mark.parametrize("quedan", [298, 292], ids=["no lo cobró", "lo cobró"])
def test_el_siguiente_contador_corrige_lo_que_no_contesto(base, con, quedan):  # noqa: F811
    """Tres consultas de 2 créditos sin respuesta: hasta que el proveedor diga cuánto queda se le descuentan; después vale lo que él diga."""
    gastado(con, 8, restante=300)
    reg, pres = otro_proceso(base), {"odds_api": creditos()}
    pedir(odds(Red(no_contesta), pres["odds_api"], registrar=reg))
    sincronizar(pres, con, reg)
    assert (pres["odds_api"].usado, pres["odds_api"].restante) == (14, 294)
    assert pedir(odds(Red(cobra(quedan=quedan + 2)), pres["odds_api"], registrar=reg)) == "ok"
    sincronizar(pres, con, reg)
    assert (pres["odds_api"].usado, pres["odds_api"].restante) == (10, quedan)


# ------------------------------------------------------------------ un proveedor mudo que vuelve
def af(restante: int | None = None, status: int = 200, **errores: str) -> httpx.Response:
    """Lo que contesta API-Football: bien o con `errores`, con o sin el contador del día."""
    return httpx.Response(status, json={"errors": errores or [], "response": []}, headers={} if restante is None else {"x-ratelimit-requests-remaining": str(restante)})


class Dia:
    """Corridas de API-Football cada 16 minutos, como las lanza la app, con el interruptor de verdad y el mismo proveedor falso."""

    def __init__(self, base, con, responder, usadas: int = 0, restante: int | None = None):  # noqa: F811
        if usadas:
            gastado(con, usadas, "api_football", restante, hace=timedelta(seconds=1))
        self.con, self.reg, self.reloj, self.red, self.pres = con, otro_proceso(base), datetime(2026, 12, 23, tzinfo=UTC), Red(responder), construir_presupuestos(CFG)
        self.prov = ApiFootball("LLAVE", presupuesto=self.pres["api_football"], registrar=self.reg, transport=httpx.MockTransport(self.red), dormir=lambda s: None)
        self.cadena = Cadena(Capacidad.LESIONES, [Eslabon(self.prov)], interruptor=Interruptor(reloj=lambda: self.reloj), presupuestos=self.pres)

    def corrida(self, consultas: int = 12, a_la_mitad: Callable[[], None] = lambda: None) -> tuple[int, int]:
        """(peticiones que le llegaron al proveedor, consultas que trajeron respuesta)."""
        antes, bien = len(self.red.pedidas), 0
        sincronizar(self.pres, self.con, self.reg)
        eid = repo.nueva_ejecucion(self.con, "solo_cuotas", ["cuotas"], {})
        ficha = repo.EJECUCION_ACTUAL.set(eid)
        try:
            for k in range(consultas):
                bien += self.cadena.obtener(Solicitud(Capacidad.LESIONES, "EPL", ids_partido={"api_football": str(k)})).falla is None
                a_la_mitad()
        finally:
            repo.EJECUCION_ACTUAL.reset(ficha)
            repo.cerrar_ejecucion(self.con, eid)
        self.reloj += timedelta(minutes=16)
        return len(self.red.pedidas) - antes, bien

    def cierres(self, cuantos: int) -> list[str]:
        """Cómo terminan esos cierres, que pide otro proceso."""
        prov = ApiFootball("LLAVE", presupuesto=construir_presupuestos(CFG)["api_football"], registrar=otro_proceso(self.reg._dsn),
                           transport=httpx.MockTransport(self.red), dormir=lambda s: None)
        como = []
        for k in range(cuantos):
            try:
                prov.obtener(Solicitud(Capacidad.CUOTAS_CIERRE, "EPL", ids_partido={"api_football": str(k)}, para_cierre=True))
                como.append("ok")
            except (SinPresupuesto, ErrorTransitorio) as e:
                como.append(type(e).__name__)
        return como

    @property
    def hoy(self) -> int:
        return repo.consumo_actual(self.con)["api_football"]["hoy_utc"] or 0


@pytest.mark.parametrize("usadas, mudas", [(40, [9] * 5 + [5]), (40, [9] * 5 + [5, 1, 1, 1]), (0, [9] * 6), (0, [9] * 10 + [1, 1])],
                         ids=["80 min", "dos horas", "80 min sin uso", "tres horas sin uso"])
@pytest.mark.parametrize("cobro, contador", [(False, False), (False, True), (True, True)], ids=["sin contador", "contador que no cobró", "contador que cobró"])
def test_lo_general_sigue_en_cuanto_el_proveedor_vuelve(base, con, usadas, mudas, cobro, contador):  # noqa: F811
    """Mientras está mudo cada corrida pregunta al menos una vez. En la primera en que contesta pasan todas las que caben y lo que no contestó deja de contar."""
    muda, salieron = [True], sum(mudas)
    quedaban = 100 - usadas - (salieron if cobro else 0)

    def responder(n):
        if muda[0]:
            no_contesta(n)
        return af(quedaban - (n - salieron) if contador else None)
    dia = Dia(base, con, responder, usadas)
    assert [dia.corrida()[0] for _ in mudas] == mudas and dia.hoy == min(90, usadas + salieron)
    muda[0] = False
    caben = max(0, min(12, quedaban - 10))
    if cobro and not caben:                                             # la prueba salió y dijo cuánto queda: ya no hay para más
        assert dia.corrida() == (1, 1) and dia.corrida() == (0, 0)
        return
    assert dia.corrida() == (caben, caben) and dia.hoy == usadas + caben
    assert dia.corrida()[1] == max(0, min(12, quedaban - 10 - caben))


def test_vuelve_sin_el_contador_que_si_traia_antes(base, con):  # noqa: F811
    """Lo último que dijo (quedan 60) es de antes de quedarse mudo: vale sin descontarle lo que no contestó."""
    dia = Dia(base, con, lambda n: no_contesta(n) if n <= 52 else af(), usadas=40, restante=60)
    assert [dia.corrida()[0] for _ in range(8)] == [9] * 5 + [5, 1, 1] and dia.corrida() == (12, 12) and dia.hoy == 52


def test_si_contesta_a_la_mitad_sigue_en_la_misma_corrida(base, con):  # noqa: F811
    dia = Dia(base, con, lambda n: no_contesta(n) if n <= 2 else af(), usadas=87)
    assert dia.corrida() == (5, 3) and dia.hoy == 90        # dos sin respuesta y las tres que cabían


def test_un_proveedor_mudo_todo_el_dia_no_se_lleva_la_reserva(base, con):  # noqa: F811
    """90 corridas: después de las 90 peticiones generales sale una por corrida, y los cierres conservan sus 10, también con una prueba en la red."""
    muda, vistas = [True], []

    def responder(n):
        vistas.append(dia.hoy)
        return no_contesta(n) if muda[0] else af()
    dia = Dia(base, con, responder)
    assert [dia.corrida()[0] for _ in range(90)] == [9] * 10 + [1] * 80
    assert dia.hoy == 90 and set(vistas[90:]) == {90}
    assert dia.cierres(4) == ["ErrorTransitorio"] * 3 + ["SinPresupuesto"] and dia.hoy == 100 and len(vistas) == 180          # también cuentan los que no contestó
    assert dia.corrida()[0] == 1 and dia.hoy == 100
    muda[0] = False
    assert dia.corrida() == (12, 12) and dia.hoy == 12


def test_un_cierre_que_contesta_tambien_libera_lo_general(base, con):  # noqa: F811
    muda = [True]
    dia = Dia(base, con, lambda n: no_contesta(n) if muda[0] else af(), usadas=40)
    [dia.corrida() for _ in range(8)]
    muda[0] = False
    assert dia.cierres(1) == ["ok"] and dia.hoy == 41 and dia.corrida() == (12, 12)


@pytest.mark.parametrize("contesta", [lambda: af(status=503), lambda: af(status=429), lambda: httpx.Response(302)], ids=["caído", "demasiadas", "otra dirección"])
def test_contestar_con_error_no_libera_ni_gasta_la_reserva(base, con, contesta):  # noqa: F811
    como = [no_contesta]
    dia = Dia(base, con, lambda n: como[0](n), usadas=40)
    [dia.corrida() for _ in range(6)]
    como[0] = lambda n: contesta()
    assert [dia.corrida() for _ in range(12)] == [(1, 0)] * 12 and dia.hoy == 90
    como[0] = lambda n: af()
    assert dia.cierres(1) == ["ok"] and dia.corrida() == (12, 12)


def test_que_no_exista_lo_que_se_pidio_tambien_dice_que_volvio(base, con):  # noqa: F811
    """Si no, una liga que ya no existe, pedida al empezar cada corrida, dejaría detenido todo lo demás."""
    dia = Dia(base, con, lambda n: no_contesta(n) if n <= 52 else af(status=404) if n == 53 else af(), usadas=40)
    assert [dia.corrida() for _ in range(9)] == [(9, 0)] * 5 + [(5, 0), (1, 0), (1, 0), (12, 11)] and dia.hoy == 52


def test_es_una_prueba_por_corrida(base, con):  # noqa: F811
    """Mirar la cuenta a la mitad, como hace la pantalla, no da otra. La que no llegó a salir a la red no la gasta."""
    como = [no_contesta]
    dia = Dia(base, con, lambda n: como[0](n), usadas=90 - 9)
    assert dia.corrida()[0] == 9
    assert [dia.corrida(a_la_mitad=lambda: sincronizar(dia.pres, con, dia.reg))[0] for _ in range(3)] == [1] * 3

    def sin_red(n):
        if n <= 13:
            raise httpx.ConnectError("x")
        return af()
    como[0] = sin_red
    assert dia.corrida() == (10, 9) and dia.hoy == 90               # quedaban 9; la primera se repitió


# ------------------------------------------------------------------ lo que se agotó de verdad
@pytest.mark.parametrize("usadas, restante", [(90, None), (20, 10), (20, 0)], ids=["contestadas", "el contador", "el contador en cero"])
@pytest.mark.parametrize("sin_respuesta", [0, 6])
def test_con_el_plan_agotado_no_hay_pruebas(base, con, usadas, restante, sin_respuesta):  # noqa: F811
    dia = Dia(base, con, lambda n: af(), usadas, restante)
    if sin_respuesta:
        con.execute("INSERT INTO llamadas_api (proveedor, endpoint, costo, http_status) VALUES ('api_football', '/x', %s, 0)", (sin_respuesta,))
    assert [dia.corrida()[0] for _ in range(5)] == [0] * 5 and dia.red.pedidas == []


def test_la_ultima_del_plan_sale_y_ya_no_hay_otra(base, con):  # noqa: F811
    dia = Dia(base, con, lambda n: no_contesta(n) if n == 1 else af(), usadas=89)
    assert [dia.corrida() for _ in range(3)] == [(1, 0), (1, 1), (0, 0)] and dia.hoy == 90


@pytest.mark.parametrize("errores", [{"requests": "You have reached the request limit for the day"}, {"rateLimit": "limit for the day"}])
@pytest.mark.parametrize("restante", [None, 0], ids=["sin contador", "con contador"])
def test_si_el_proveedor_dice_que_ya_no_hay_cupo_no_se_le_insiste(base, con, errores, restante):  # noqa: F811
    """Vale como su contador en cero, aunque no lo traiga: no sale nada más ese día, tampoco la prueba. No es «contestó y ya se puede seguir»."""
    dia = Dia(base, con, lambda n: no_contesta(n) if n <= 50 else af(restante, **errores), usadas=40)
    assert [dia.corrida()[0] for _ in range(10)] == [9] * 5 + [5, 1, 0, 0, 0] and dia.cierres(1) == ["SinPresupuesto"]


@pytest.mark.parametrize("respuesta", [{"text": "<html>"}, {"json": [1]}, {"json": {"errors": ["x"], "response": []}}, {"json": {"errors": 5}},
                                       {"stream": httpx.ByteStream(b"no es gzip"), "headers": {"content-encoding": "gzip"}}],
                         ids=["no es JSON", "una lista", "errores sin nombre", "errores en un número", "ilegible"])
def test_una_respuesta_que_no_se_entiende_queda_anotada(base, con, respuesta):  # noqa: F811
    dia = Dia(base, con, lambda n: httpx.Response(200, **respuesta))
    with pytest.raises(ErrorFormato):
        dia.prov.obtener(Solicitud(Capacidad.LESIONES, "EPL", ids_partido={"api_football": "1"}))
    assert [(f["costo"], f["http_status"], f["restante_reportado"]) for f in filas(con)] == [(1, 200, None)]


# ------------------------------------------------------------------ un proveedor intermitente
@pytest.mark.parametrize("cobra_mudas, contador, enviadas, contestadas", [(False, False, 270, 90), (False, True, 270, 90), (True, True, 90, 30), (True, False, 102, 33)],
                         ids=["no cobra", "no cobra, con contador", "cobra", "cobra, sin contador"])
def test_api_football_contesta_una_de_cada_tres_todo_el_dia(base, con, cobra_mudas, contador, enviadas, contestadas):  # noqa: F811
    """Cuántas peticiones salen en un día con un plan de 100. Si las cobra todas, se detiene en cuanto dice que ya no hay."""
    cobradas = [0]

    def responder(n):
        contesta = n % 3 == 0
        hay = cobradas[0] < 100
        cobradas[0] += hay and (contesta or cobra_mudas)
        if not contesta:
            no_contesta(n)
        return af(100 - cobradas[0] if contador else None, **({} if hay else {"requests": "x"}))
    dia = Dia(base, con, responder)
    bien = sum(dia.corrida()[1] for _ in range(90))
    assert (len(dia.red.pedidas), bien) == (enviadas, contestadas)


def test_the_odds_api_contesta_una_de_cada_tres(base, con):  # noqa: F811
    """Siempre dice cuánto le queda: aunque cobre lo que no contestó, lo general se detiene en la reserva. Las dos últimas son pruebas de dos corridas que
    también cobró, y eso solo se sabe cuando contesta. A los cierres les queda lo demás."""
    quedan = [200]

    def responder(n):
        assert quedan[0] >= 2
        quedan[0] -= 2
        return httpx.Response(200, json=[], headers={"x-requests-last": "2", "x-requests-remaining": str(quedan[0])}) if n % 3 == 0 else no_contesta(n)
    red, reg = Red(responder), otro_proceso(base)
    for _ in range(60):                                                 # corridas de otros deportes: cada una con su cuenta y sin interruptor
        prov = odds(red, pres := creditos(limite=200, reserva=60), registrar=reg)
        sincronizar({"odds_api": pres}, con, reg)
        [pedir(prov) for _ in range(3)]
    assert len(red.pedidas) == 72 and quedan[0] == 56
    prov = odds(Red(cobra(quedan=56)), creditos(limite=200, reserva=60), registrar=reg)
    assert [pedir(prov, para_cierre=True) for _ in range(29)] == ["ok"] * 28 + ["SinPresupuesto"]


# ------------------------------------------------------------------ las piezas de la cuenta, una por una
def test_dos_respuestas_en_desorden_vale_la_menor(base, con):  # noqa: F811
    """La que salió después contestó antes de que se cobrara la otra. Lo de hace más de 5 minutos ya no cuenta: el plan pudo renovarse."""
    pres = {"odds_api": creditos()}
    gastado(con, 2, restante=50, hace=timedelta(minutes=6))
    gastado(con, 2, restante=396, hace=timedelta(seconds=20))
    gastado(con, 2, restante=398, hace=timedelta(seconds=10))
    sincronizar(pres, con)
    assert pres["odds_api"].restante_reportado == 396


def test_a_lo_que_dijo_el_proveedor_se_le_quita_lo_apartado(base, con):  # noqa: F811
    """Quien aparta mientras otra petición sigue en la red no cuenta con esos créditos aunque el contador del proveedor todavía los traiga."""
    gastado(con, 2, restante=160)
    reg, visto = otro_proceso(base), []
    reg.apartar("odds_api", "/x", 2, lambda c: visto.append(c["reportado_mes"]))
    reg.apartar("odds_api", "/x", 2, lambda c: visto.append(c["reportado_mes"]))
    assert visto == [160, 158]


def test_al_resumir_la_cola_lo_apartado_conserva_su_fila(base, con, monkeypatch):  # noqa: F811
    """Su fila ya está en la base con lo previsto: junta con otras se contaría dos veces."""
    monkeypatch.setattr(repo, "TOPE_COLA", 6)
    reg = otro_proceso(base)
    apartadas = [reg.apartar("odds_api", f"/{i}", 2, lambda c: None) for i in range(3)]
    reg._no_antes_de = float("inf")
    for i in range(3):
        reg("odds_api", "/suelta", 1, 200, None)
    for a in apartadas:
        reg("odds_api", a.endpoint, 3, 200, None, a)
    reg("odds_api", "/suelta", 1, 200, None)
    assert any(f.endpoint == "(varias llamadas)" for f in reg.pendientes()) and {a.id for a in apartadas} <= {f.id for f in reg.pendientes()}
    assert repo.consumo_actual(con, reg)["odds_api"]["mes_utc"] == 13
    ya(reg)
    assert repo.consumo_actual(con)["odds_api"]["mes_utc"] == 13


@pytest.mark.parametrize("ids", [{}, {"api_football": "7"}], ids=["por liga y fecha", "por partido"])
def test_el_cierre_por_api_football_usa_su_reserva(ids):
    red, pres = Red(lambda n: httpx.Response(200, json={"errors": [], "response": []})), Presupuesto("api_football", 100, "dia", reserva=10, usado=90)
    prov = ApiFootball("LLAVE", presupuesto=pres, transport=httpx.MockTransport(red), dormir=lambda s: None)
    sol = partial(Solicitud, Capacidad.CUOTAS_CIERRE, "EPL", temporada="2026-2027", desde=AHORA.date(), hasta=AHORA.date(), ids_partido=ids)
    with pytest.raises(SinPresupuesto):
        prov.obtener(sol())
    assert prov.obtener(sol(para_cierre=True)) == [] and red.pedidas == ["/odds"]
