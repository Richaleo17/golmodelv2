"""Respaldo automático: fallas, presupuesto, interruptor y reglas de precisión."""
import copy
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from golmodel.api import lector
from golmodel.config import cargar
from golmodel.ingesta.proveedores import registro, thesportsdb
from golmodel.ingesta.proveedores.base import (
    ErrorFormato,
    ErrorPermanente,
    ErrorPlan,
    ErrorTransitorio,
    Proveedor,
    SinPresupuesto,
)
from golmodel.ingesta.proveedores.cadena import (
    Cadena,
    Eslabon,
    Interruptor,
    validador_casa_referencia,
)
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.ingesta.proveedores.odds_api import OddsApi
from golmodel.ingesta.proveedores.presupuesto import Presupuesto
from golmodel.ingesta.tipos import Calidad, Capacidad, CuotaExterna, Solicitud

T0 = datetime(2026, 11, 8, 18, 0, tzinfo=timezone.utc)


class Falso(Proveedor):
    capacidades = frozenset(Capacidad)
    vacio_valido = frozenset({Capacidad.LESIONES})

    def __init__(self, nombre, respuestas, ligas=None, presupuesto=None, costo=1, familia_xg=None):
        self.nombre = nombre
        self._resp = list(respuestas)
        self.ligas = ligas
        self.presupuesto = presupuesto
        self._costo = costo
        self.familia_xg = familia_xg
        self.llamadas = 0

    def costo_estimado(self, s):
        return self._costo

    def obtener(self, s):
        self.llamadas += 1
        r = self._resp.pop(0) if len(self._resp) > 1 else self._resp[0]
        if isinstance(r, Exception):
            raise r
        return r


def sol(cap=Capacidad.FIXTURES, liga="MX1", **kw):
    return Solicitud(cap, liga, **kw)


def test_principal_ok_es_optima():
    a, b = Falso("a", [["x"]]), Falso("b", [["y"]])
    r = Cadena(Capacidad.FIXTURES, [Eslabon(a), Eslabon(b)], interruptor=Interruptor()).obtener(sol())
    assert (r.calidad, r.proveedor, r.datos, b.llamadas) == (Calidad.OPTIMA, "a", ["x"], 0)


def test_falla_transitoria_pasa_al_respaldo_equivalente():
    a = Falso("a", [ErrorTransitorio("a", "timeout")])
    b = Falso("b", [["y"]])
    r = Cadena(Capacidad.FIXTURES, [Eslabon(a), Eslabon(b)], interruptor=Interruptor()).obtener(sol())
    assert r.calidad is Calidad.SUSTITUTO_EQUIVALENTE and r.proveedor == "b"
    assert [i.resultado for i in r.intentos] == ["error", "ok"]


def test_respaldo_no_equivalente_degrada():
    a = Falso("a", [ErrorTransitorio("a", "500")])
    b = Falso("b", [["y"]])
    r = Cadena(Capacidad.RESULTADOS, [Eslabon(a), Eslabon(b, equivalente=False, nota="no confirmado")],
               interruptor=Interruptor()).obtener(sol(Capacidad.RESULTADOS))
    assert r.calidad is Calidad.DEGRADADA
    assert any("no confirmado" in av for av in r.avisos)


def test_todos_fallan_sin_datos_requiere_manual():
    a = Falso("a", [ErrorPlan("a", "plan")])
    r = Cadena(Capacidad.LESIONES, [Eslabon(a)], interruptor=Interruptor()).obtener(sol(Capacidad.LESIONES))
    assert r.calidad is Calidad.SIN_DATOS and r.requiere_manual and r.datos == []


def test_vacio_valido_en_lesiones_no_salta_al_respaldo():
    a, b = Falso("a", [[]]), Falso("b", [["baja"]])
    r = Cadena(Capacidad.LESIONES, [Eslabon(a), Eslabon(b)], interruptor=Interruptor()).obtener(
        sol(Capacidad.LESIONES))
    assert r.proveedor == "a" and r.datos == [] and b.llamadas == 0


def test_vacio_en_fixtures_si_salta_al_respaldo():
    a, b = Falso("a", [[]]), Falso("b", [["p"]])
    r = Cadena(Capacidad.FIXTURES, [Eslabon(a), Eslabon(b)], interruptor=Interruptor()).obtener(sol())
    assert r.proveedor == "b"


def test_liga_no_cubierta_se_omite_sin_llamar():
    a = Falso("a", [["x"]], ligas=frozenset({"EPL"}))
    b = Falso("b", [["y"]])
    r = Cadena(Capacidad.FIXTURES, [Eslabon(a), Eslabon(b)], interruptor=Interruptor()).obtener(sol(liga="MX1"))
    assert a.llamadas == 0 and r.proveedor == "b"


def test_presupuesto_respeta_reserva_de_cierres():
    pres = {"odds": Presupuesto("odds", limite=500, periodo="mes", reserva=150, usado=345)}
    a = Falso("a", [["c"]], presupuesto="odds", costo=10)    # quedan 155, 5 fuera de la reserva
    b = Falso("b", [["d"]])
    cad = Cadena(Capacidad.CUOTAS, [Eslabon(a), Eslabon(b)], interruptor=Interruptor(), presupuestos=pres)
    r = cad.obtener(sol(Capacidad.CUOTAS))
    assert a.llamadas == 0 and r.proveedor == "b" and r.intentos[0].resultado == "sin_presupuesto"
    r2 = cad.obtener(sol(Capacidad.CUOTAS, para_cierre=True))        # el cierre sí puede usar la reserva
    assert r2.proveedor == "a"


def test_presupuesto_usa_el_contador_del_proveedor_si_es_menor():
    p = Presupuesto("api", 100, "dia", reserva=10, usado=20, restante_reportado=12)
    assert p.restante == 12 and p.puede_gastar(2) and not p.puede_gastar(3)


def test_sin_presupuesto_del_proveedor_no_abre_interruptor():
    inter = Interruptor()
    a = Falso("a", [SinPresupuesto("a", "límite diario")])
    Cadena(Capacidad.FIXTURES, [Eslabon(a)], interruptor=inter).obtener(sol())
    assert inter.disponible("a")


def test_interruptor_abre_tras_fallas_y_se_recupera():
    reloj = [T0]
    inter = Interruptor(fallos_para_abrir=3, espera_transitorio=timedelta(minutes=15), reloj=lambda: reloj[0])
    a = Falso("a", [ErrorTransitorio("a", "x")])
    b = Falso("b", [["y"]])
    cad = Cadena(Capacidad.FIXTURES, [Eslabon(a), Eslabon(b)], interruptor=inter)
    for _ in range(3):
        cad.obtener(sol())
    assert a.llamadas == 3 and not inter.disponible("a")
    cad.obtener(sol())
    assert a.llamadas == 3                                   # ya no se intenta
    reloj[0] = T0 + timedelta(minutes=16)
    a._resp = [["ok"]]
    assert cad.obtener(sol()).proveedor == "a"


def test_error_de_plan_abre_interruptor_largo():
    reloj = [T0]
    inter = Interruptor(reloj=lambda: reloj[0])
    Cadena(Capacidad.FIXTURES, [Eslabon(Falso("a", [ErrorPlan("a", "season")]))],
           interruptor=inter).obtener(sol())
    reloj[0] = T0 + timedelta(hours=2)
    assert not inter.disponible("a")


def test_cadena_xg_rechaza_otra_familia():
    und = Falso("und", [[]], familia_xg="understat")
    otro = Falso("otro", [[]], familia_xg="opta")
    with pytest.raises(ValueError, match="familia"):
        Cadena(Capacidad.XG, [Eslabon(und), Eslabon(otro)], interruptor=Interruptor(), familia_xg="understat")
    with pytest.raises(ValueError, match="familia_xg"):
        Cadena(Capacidad.XG, [Eslabon(und)], interruptor=Interruptor())
    Cadena(Capacidad.XG, [Eslabon(und)], interruptor=Interruptor(), familia_xg="understat")


def _cuota(casa):
    return CuotaExterna("x", casa, "1X2:1", 2.0, "actual", T0, "A", "B")


def test_cuotas_sin_casa_de_referencia_degradan():
    a = Falso("a", [[_cuota("bet365"), _cuota("unibet")]])
    r = Cadena(Capacidad.CUOTAS, [Eslabon(a)], interruptor=Interruptor(),
               validador=validador_casa_referencia("pinnacle")).obtener(sol(Capacidad.CUOTAS))
    assert r.calidad is Calidad.DEGRADADA and "pinnacle" in r.avisos[0]
    b = Falso("b", [[_cuota("pinnacle")]])
    r2 = Cadena(Capacidad.CUOTAS, [Eslabon(b)], interruptor=Interruptor(),
                validador=validador_casa_referencia("pinnacle")).obtener(sol(Capacidad.CUOTAS))
    assert r2.calidad is Calidad.OPTIMA and not r2.avisos


def test_costo_estimado_para_la_ui():
    a = Falso("a", [["x"]], presupuesto="odds", costo=2)
    cad = Cadena(Capacidad.CUOTAS, [Eslabon(a)], interruptor=Interruptor())
    assert cad.costo_estimado(sol(Capacidad.CUOTAS)) == {"odds": 2}


# ------------------------------------------------------------------ una falla parcial no arrastra a lo demás
def _cadena(*eslabones, cap=Capacidad.FIXTURES, **kw):
    return Cadena(cap, [e if isinstance(e, Eslabon) else Eslabon(e) for e in eslabones], interruptor=kw.pop("interruptor", None) or Interruptor(), **kw)


def _http(manejar, **kw):
    return ClienteHTTP("odds_api", "https://a.test", transport=httpx.MockTransport(manejar), **{"dormir": lambda s: None, **kw})


@pytest.mark.parametrize("error", [KeyError("dato raro"), TypeError("dato raro"), ValueError("dato raro")])
def test_respuesta_mal_formada_cae_al_respaldo_y_no_revierte(error, caplog):
    a, b = Falso("a", [error]), Falso("b", [["y"]])
    r = _cadena(a, b).obtener(sol())
    assert (r.proveedor, r.datos, r.calidad) == ("b", ["y"], Calidad.SUSTITUTO_EQUIVALENTE) and not r.mal_formada
    assert [i.resultado for i in r.intentos] == ["error", "ok"] and type(error).__name__ in r.intentos[0].detalle
    assert "in obtener" in caplog.text                                     # dónde falló, para distinguir un error nuestro
    assert "dato raro" not in caplog.text + repr(r)                        # lo que mandó el proveedor no se copia (R28)


def test_sin_respaldo_se_distingue_no_hay_de_no_se_entendio():
    assert _cadena(Falso("a", [KeyError("x")])).obtener(sol()).mal_formada
    assert _cadena(Falso("a", [ErrorFormato("a", "faltan columnas")])).obtener(sol()).mal_formada
    for otra in ([], ErrorTransitorio("a", "timeout"), ErrorPlan("a", "plan")):
        r = _cadena(Falso("a", [otra])).obtener(sol())
        assert r.calidad is Calidad.SIN_DATOS and not r.mal_formada


@pytest.mark.parametrize("error", [ErrorPermanente("a", "HTTP 404"), ErrorFormato("a", "faltan columnas"), KeyError("x")])
def test_error_permanente_de_una_liga_no_apaga_las_demas(error):
    class A(Falso):
        def obtener(self, s):
            self.llamadas += 1
            if s.liga == "EPL":
                raise error
            return ["x"]
    reloj = [T0]
    a, inter = A("a", [[]]), Interruptor(reloj=lambda: reloj[0])
    cad = _cadena(a, interruptor=inter)
    assert cad.obtener(sol(liga="EPL")).calidad is Calidad.SIN_DATOS
    assert cad.obtener(sol(liga="MX1")).calidad is Calidad.OPTIMA
    assert cad.obtener(sol(liga="EPL")).intentos[0].resultado == "omitido_interruptor" and a.llamadas == 2       # la que falló sí descansa
    assert cad.costo_estimado(sol(liga="EPL")) == {}
    (nombre, pausa), = inter.estado().items()
    assert "a" in nombre and "EPL" in nombre and pausa["motivo"]
    reloj[0] += inter.espera_transitorio
    cad.obtener(sol(liga="EPL"))
    assert a.llamadas == 3 and inter.disponible("a")


def test_un_partido_que_falla_no_pausa_a_los_demas_de_su_liga():
    a = Falso("a", [KeyError("x"), ["y"]])
    cad = _cadena(a, cap=Capacidad.CUOTAS_CIERRE)
    cad.obtener(sol(Capacidad.CUOTAS_CIERRE, ids_partido={"a": "1"}))
    assert cad.obtener(sol(Capacidad.CUOTAS_CIERRE, ids_partido={"a": "2"})).datos == ["y"]


def test_un_partido_y_sus_resultados_salen_de_la_misma_consulta():
    """El proveedor que no se entendió al pedir los partidos no se vuelve a pagar un momento después para pedirle los marcadores."""
    a, b, inter = Falso("a", [KeyError("x")]), Falso("b", [["y"]]), Interruptor()
    _cadena(a, interruptor=inter).obtener(sol())
    r = _cadena(a, b, cap=Capacidad.RESULTADOS, interruptor=inter).obtener(sol(Capacidad.RESULTADOS))
    assert a.llamadas == 1 and r.proveedor == "b"


@pytest.mark.parametrize("error", [KeyError("x"), ErrorFormato("a", "JSON"), ErrorPermanente("a", "HTTP 404")])
def test_un_cierre_se_vuelve_a_pedir_en_la_vuelta_siguiente(error):
    """Los cierres tienen su propio tope de intentos y solo unos minutos: la pausa de 15 los dejaba sin el segundo."""
    a = Falso("a", [error, ["cuota"]])
    cad = _cadena(a, cap=Capacidad.CUOTAS_CIERRE)
    pide = sol(Capacidad.CUOTAS_CIERRE, ids_partido={"a": "1"}, para_cierre=True)
    assert cad.obtener(pide).calidad is Calidad.SIN_DATOS
    assert cad.obtener(pide).datos == ["cuota"]


def test_un_cierre_si_respeta_la_pausa_del_proveedor():
    pide = sol(Capacidad.CUOTAS_CIERRE, ids_partido={"a": "1"}, para_cierre=True)
    for error, veces in ((ErrorPlan("a", "llave"), 1), (ErrorTransitorio("a", "timeout"), 3)):
        a = Falso("a", [error])
        cad = _cadena(a, cap=Capacidad.CUOTAS_CIERRE)
        for _ in range(5):
            cad.obtener(pide)
        assert a.llamadas == veces


def test_el_costo_estimado_es_el_de_quien_no_esta_en_pausa():
    a, b = Falso("a", [KeyError("x")], presupuesto="odds", costo=2), Falso("b", [["y"]], presupuesto="af", costo=1)
    cad = _cadena(a, b, cap=Capacidad.CUOTAS)
    assert cad.costo_estimado(sol(Capacidad.CUOTAS)) == {"odds": 2}
    cad.obtener(sol(Capacidad.CUOTAS))
    assert cad.costo_estimado(sol(Capacidad.CUOTAS)) == {"af": 1}
    assert cad.costo_estimado(sol(Capacidad.CUOTAS, liga="EPL")) == {"odds": 2}


TIMEOUT, PLAN = ErrorTransitorio("a", "timeout"), ErrorPlan("a", "plan")


@pytest.mark.parametrize("respuestas, falla, por_plan", [
    ([["x"]], None, False), ([[]], None, False), ([TIMEOUT, ["x"]], None, False),
    ([TIMEOUT, []], None, False),                                          # el respaldo contestó que no hay
    ([TIMEOUT], "contestó", False), ([ErrorPermanente("a", "HTTP 404")], "contestó", False), ([TIMEOUT, PLAN], "contestó", False),
    ([PLAN], "contestó", True), ([PLAN, []], None, False), ([KeyError("x"), []], "entendió", False), ([KeyError("x"), PLAN], "entendió", False)])
def test_por_que_falta_lo_que_se_pidio(respuestas, falla, por_plan):
    cad = _cadena(*(Falso(f"p{k}", [r]) for k, r in enumerate(respuestas)))
    r = cad.obtener(sol())
    assert (falla in r.falla if falla else r.falla is None) and r.por_plan is por_plan


def test_la_pausa_por_el_plan_se_distingue_de_la_pausa_por_fallas():
    reloj = [T0]
    inter = Interruptor(reloj=lambda: reloj[0])
    a = Falso("a", [PLAN, TIMEOUT])
    cad = _cadena(a, interruptor=inter)
    assert [cad.obtener(sol()).por_plan for _ in range(2)] == [True, True] and a.llamadas == 1
    reloj[0] += timedelta(days=1)
    assert [cad.obtener(sol()).por_plan for _ in range(4)] == [False] * 4 and a.llamadas == 4      # la última ya está en pausa


def test_tras_una_pausa_se_vuelven_a_contar_las_fallas():
    reloj = [T0]
    inter = Interruptor(reloj=lambda: reloj[0])
    cad = _cadena(Falso("a", [ErrorTransitorio("a", "x")]), interruptor=inter)
    for _ in range(3):
        cad.obtener(sol())
    assert not inter.disponible("a")
    reloj[0] += timedelta(days=1)
    cad.obtener(sol())
    assert inter.disponible("a")                                          # una sola falla, un día después, no lo vuelve a pausar
    cad.obtener(sol())
    cad.obtener(sol())
    assert not inter.disponible("a")


def test_no_equivalente_sigue_degradado_aunque_sea_el_primero():
    r = _cadena(Eslabon(Falso("a", [["x"]]), equivalente=False), Falso("b", [["y"]])).obtener(sol())
    assert r.proveedor == "a" and r.calidad is Calidad.DEGRADADA


def _construir(**cadenas):
    cfg = copy.deepcopy(cargar())
    cfg["cadenas"].update(cadenas)
    return registro.construir_cadenas(cfg, registro.construir_proveedores(cfg, {}), {})


def test_proveedor_mal_escrito_avisa():
    with pytest.raises(ValueError, match="oddsapi"):
        _construir(cuotas=["oddsapi", "api_football"])
    with pytest.raises(ValueError, match="understat.*cuotas"):            # existe, pero no está aprobado para ese dato
        _construir(cuotas=["understat"])
    cadenas = _construir()                                                # uno conocido sin llave se omite, como siempre
    assert Capacidad.CUOTAS not in cadenas
    assert [e.proveedor.nombre for e in cadenas[Capacidad.RESULTADOS].eslabones] == ["football_data_csv", "thesportsdb"]


# ------------------------------------------------------------------ http: lo que llega ilegible y lo que pide esperar
@pytest.mark.parametrize("error", [httpx.DecodingError("x"), httpx.TooManyRedirects("x"), httpx.ConnectError("x")])
def test_un_error_de_la_libreria_sale_como_error_del_proveedor(error):
    def manejar(p):
        raise error
    with pytest.raises(ErrorTransitorio, match=type(error).__name__):
        _http(manejar).get("/x")


def test_una_respuesta_ilegible_se_cobra_una_sola_vez():
    """El proveedor ya la cobró: se anota con su costo y no se vuelve a pedir."""
    anotado = []
    def manejar(p):
        return httpx.Response(200, headers={"x-requests-last": "2", "x-requests-remaining": "90", "content-encoding": "gzip"},
                              stream=httpx.ByteStream(b"esto no es gzip"))
    p = OddsApi("LLAVE", regiones=["eu"], mercados=["h2h", "totals"], transport=httpx.MockTransport(manejar), dormir=lambda s: None,
                registrar=lambda *a: anotado.append(a))
    with pytest.raises(ErrorFormato, match="ilegible"):
        p.obtener(sol(Capacidad.CUOTAS, liga="EPL"))
    assert anotado == [("odds_api", "/v4/sports/soccer_epl/odds", 2, 200, 90)]


@pytest.mark.parametrize("pide, primera", [("7", 7), ("900", 30), ("Wed, 21 Oct 2026 07:28:00 GMT", 2), (None, 2)])
def test_429_espera_lo_que_pide_el_proveedor(pide, primera):
    esperas = []
    cabeceras = {"Retry-After": pide} if pide else {}
    with pytest.raises(ErrorTransitorio, match="429"):
        _http(lambda p: httpx.Response(429, headers=cabeceras), dormir=esperas.append).get("/x")
    assert esperas[0] == primera


# ------------------------------------------------------------------ TheSportsDB: conserva lo que sí obtuvo
def _tsdb(manejar):
    pausas = []
    return thesportsdb.TheSportsDb(transport=httpx.MockTransport(manejar), dormir=pausas.append, reintentos=0), pausas


def _evento(dia, n="1", estado="Match Finished", **kw):
    return {"idEvent": n, "strTimestamp": f"{dia}T20:00:00", "strHomeTeam": "Uno", "strAwayTeam": "Dos", "strStatus": estado,
            "intHomeScore": "2", "intAwayScore": "1", **kw}


def _dias(desde, hasta):
    return dict(desde=date(2026, 11, desde), hasta=date(2026, 11, hasta))


def test_429_espera_y_conserva_los_dias_obtenidos():
    pedidos = []
    def manejar(p):
        d = p.url.params["d"]
        pedidos.append(d)
        return httpx.Response(429) if d == "2026-11-05" else httpx.Response(200, json={"events": [_evento(d, d)]})
    p, pausas = _tsdb(manejar)
    r = _cadena(Eslabon(p, equivalente=False), cap=Capacidad.RESULTADOS).obtener(sol(Capacidad.RESULTADOS, **_dias(1, 8)))
    assert len(pedidos) == 8 and pausas == [p.pausa_s] * 7
    assert sorted(x.id_externo for x in r.datos) == [f"2026-11-0{k}" for k in (1, 2, 3, 4, 6, 7, 8)]
    [falto] = [a for a in r.avisos if "2026-11-05" in a]                    # dice qué faltó, también al lector
    assert falto.startswith("thesportsdb no entregó 1 de 8") and lector.frase(falto) == falto
    # La segunda consulta de la corrida no repite lo que ya se bajó
    p.obtener(sol(Capacidad.FIXTURES, **_dias(1, 8)))
    assert pedidos[8:] == ["2026-11-05"]


def test_sin_ningun_dia_es_una_falla_y_no_insiste_con_todos():
    pedidos = []
    p, _ = _tsdb(lambda r: pedidos.append(r.url.params["d"]) or httpx.Response(429))
    with pytest.raises(ErrorTransitorio):
        p.obtener(sol(Capacidad.RESULTADOS, **_dias(1, 8)))
    assert pedidos == ["2026-11-01", "2026-11-02"]                        # dos seguidos: el proveedor no está contestando


@pytest.mark.parametrize("caida, queda", [("eventsnextleague.php", "ultimo"), ("eventspastleague.php", "proximo")])
def test_past_aislado_de_next(caida, queda):
    hoy = datetime.now(timezone.utc).date()
    def manejar(p):
        ruta = p.url.path.rsplit("/", 1)[-1]
        if ruta == caida:
            return httpx.Response(429)
        n = {"eventsnextleague.php": "proximo", "eventspastleague.php": "ultimo"}.get(ruta)
        return httpx.Response(200, json={"events": [_evento(hoy, n)] if n else None})
    p, _ = _tsdb(manejar)
    datos = p.obtener(sol(Capacidad.RESULTADOS, liga="MXF", desde=hoy, hasta=hoy))
    assert [x.id_externo for x in datos] == [queda] and datos.aviso
    p, _ = _tsdb(lambda r: httpx.Response(429))
    with pytest.raises(ErrorTransitorio):
        p.obtener(sol(Capacidad.RESULTADOS, liga="MXF", desde=hoy, hasta=hoy))


def _mal(como):
    """Una respuesta que no sirve, y no por la red."""
    return {"404": httpx.Response(404), "json": httpx.Response(200, text="{"), "sin equipos": httpx.Response(200, json={"events": [{"idEvent": "1"}]}),
            "otra forma": httpx.Response(200, json=["x"])}[como]


@pytest.mark.parametrize("como", ["404", "json", "sin equipos", "otra forma"])
@pytest.mark.parametrize("caida, queda, falto", [("eventsnextleague.php", "ultimo", "próximos"), ("eventspastleague.php", "proximo", "últimos")])
def test_una_respuesta_rara_tampoco_se_lleva_a_la_otra(caida, queda, falto, como):
    hoy = datetime.now(timezone.utc).date()
    def manejar(p):
        ruta = p.url.path.rsplit("/", 1)[-1]
        n = {"eventsnextleague.php": "proximo", "eventspastleague.php": "ultimo"}[ruta]
        return _mal(como) if ruta == caida else httpx.Response(200, json={"events": [_evento(hoy, n)]})
    p, _ = _tsdb(manejar)
    r = _cadena(Eslabon(p, equivalente=False), cap=Capacidad.RESULTADOS).obtener(sol(Capacidad.RESULTADOS, liga="MXF", desde=hoy, hasta=hoy))
    assert [x.id_externo for x in r.datos] == [queda]
    [aviso] = [a for a in r.avisos if "no entregó 1 de 2" in a]
    assert falto in aviso and lector.frase(aviso) == aviso


@pytest.mark.parametrize("como, mal_formada", [("404", False), ("json", True), ("sin equipos", True)])
def test_si_ninguna_consulta_sirvio_se_dice_por_que(como, mal_formada):
    hoy = datetime.now(timezone.utc).date()
    p, _ = _tsdb(lambda p: _mal(como))
    r = _cadena(p, cap=Capacidad.RESULTADOS).obtener(sol(Capacidad.RESULTADOS, liga="MXF", desde=hoy, hasta=hoy))
    assert r.calidad is Calidad.SIN_DATOS and r.falla and r.mal_formada is mal_formada


def test_un_dia_que_no_se_entiende_no_se_lleva_a_los_demas():
    def manejar(p):
        d = p.url.params["d"]
        return _mal("sin equipos") if d == "2026-11-02" else httpx.Response(200, json={"events": [_evento(d, d)]})
    p, _ = _tsdb(manejar)
    datos = p.obtener(sol(Capacidad.RESULTADOS, **_dias(1, 4)))
    assert [x.id_externo for x in datos] == [f"2026-11-0{k}" for k in (1, 3, 4)] and "2026-11-02" in datos.aviso


def test_una_llave_rechazada_no_se_toma_por_un_dia_que_falto():
    pedidos = []
    p, _ = _tsdb(lambda r: pedidos.append(1) or httpx.Response(401))
    for liga in ("MX1", "MXF"):
        with pytest.raises(ErrorPlan):
            p.obtener(sol(Capacidad.RESULTADOS, liga=liga, **_dias(1, 4)))
    assert len(pedidos) == 2


def test_los_partidos_de_otra_liga_no_entran():
    """La consulta por día puede ignorar la liga que se le pide."""
    hoy = datetime.now(timezone.utc).date()
    def manejar(p):
        de_dia = p.url.path.endswith("eventsday.php")
        return httpx.Response(200, json={"events": [_evento(hoy, "suyo", idLeague="5206"), _evento(hoy, "ajeno", idLeague="4350"),
                                                    _evento(hoy, "sin liga")] if de_dia else None})
    p, _ = _tsdb(manejar)
    datos = p.obtener(sol(liga="MXF", desde=hoy, hasta=hoy))
    assert sorted(x.id_externo for x in datos) == ["sin liga", "suyo"]
