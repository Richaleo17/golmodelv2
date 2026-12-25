"""Contrato de la API, con base: los campos que trae la respuesta de cada ruta, contra la última columna de `tests/api_contrato.txt`.

Mira el primer nivel de la respuesta. Un campo nuevo no rompe nada; si falta uno, el mensaje dice la ruta y el campo.
`test_campos_de_dinero_presentes` baja más: cada número de dinero que pinta una pantalla llega hecho y sale de la probabilidad que lo acompaña."""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from golmodel import acceso
from golmodel.api import main
from golmodel.integracion import mercados_extendidos
from golmodel.jobs import deportes
from golmodel.modelos.corners import ModeloCorners
from golmodel.motor_nba import servicio as nba
from golmodel.motor_nfl import servicio as nfl
from golmodel.motor_tenis import servicio as tenis
from golmodel.servicios import boleto
from tests import test_nba as con_nba, test_nfl as con_nfl, test_tenis as con_tenis
from tests.test_api_contrato import ARCHIVO, CONTRATO
from tests.test_api_limites import adm, datos  # noqa: F401
from tests.test_trabajos import terminar
from tests.test_usuarios import casos, luis, mundo_admin  # noqa: F401
from tests.test_usuarios_acceso import ADMIN, LECTOR, _h, api_bd  # noqa: F401


SIN_CUERPO = ("/catalogo/competiciones/revisar", "/nfl/actualizar", "/nba/actualizar", "/tenis/actualizar")
CALCULOS = {                                                    # las que no dejan bitácora, así que no están en `casos`
    **dict.fromkeys(SIN_CUERPO, lambda pid: None),
    "/boleto/leer": lambda pid: {"imagen_base64": "aG9sYQ=="},
    "/sgp/probabilidad": lambda pid: {"partido_id": pid, "selecciones": ["1X2:1"]},
    "/boleto/analizar": lambda pid: {"legs": [{"partido_id": pid, "seleccion": "1X2:1", "cuota": 2.1}]},
}
PREGUNTAS = {"/pago_boleto": {"momio": "4.00", "p": 0.25}}          # consultas con parámetros obligatorios


class _OddsAPI:
    ligas_claves = {"EPL": "soccer_epl"}

    def deportes_futbol(self) -> list[dict]:
        return [{"key": "soccer_epl", "title": "EPL", "active": True}]


@pytest.fixture
def sin_red(api_bd, monkeypatch):  # noqa: F811
    """Lo que esas rutas piden afuera, contestado aquí."""
    monkeypatch.setattr(main._servicio.pipeline, "_proveedor_mercado", _OddsAPI)
    monkeypatch.setattr(boleto, "leer_captura", lambda imagenes, tipo, **k: {"partidos": [{"local": "Equipo Uno", "visita": "Equipo Dos", "selecciones": []}]})
    for deporte in ("nfl", "nba", "tenis"):
        monkeypatch.setattr(deportes, deporte, lambda s, conn: {})
    yield
    for deporte in ("nfl", "nba", "tenis"):
        terminar(deporte)


def _ticket_del_dia(c, dia: str, pid: int) -> None:
    """El ticket V3 que contestan `/tickets` y `/parlays`."""
    ticket = {"n": 1, "p_media": 0.5, "p_conservadora": 0.45, "p_independencia": 0.5, "lift": 1.0, "cuota_combinada": 2.4, "ev_cons": 0.08, "stake_u": 1.0,
              "promovible": True, "piernas": [{"partido_id": pid, "selecciones": ["1X2:1"], "p_calibrada": 0.5, "p_conservadora": 0.45, "cuota": 2.4, "crs_total": 0}]}
    c.execute("""INSERT INTO auditoria_decisiones (info_asof, origen, componente, estado, modo_experimental, techo_estado, calibrado_con, version_tickets,
                     version_incertidumbre, version_dependencia, version_calibracion_tickets, config_hash_restricciones, ticket_id, semilla, n_draws, payload)
                 VALUES (now(), 'paper', 'tickets', 'PROPUESTO', true, 'CON_RESERVAS', 'no_calibrado', 'x', 'x', 'x', 'x', 'x', 't1', 1, 1, %s)""",
              (Jsonb({"dia": dia, "auditoria": {"n_candidatas": 1}, "ticket": ticket}),))


@pytest.fixture
def respuestas(api_bd, casos, adm, mundo_admin, sin_red, monkeypatch):  # noqa: F811
    """«MÉTODO /ruta» → el JSON, de las que declaran campos de respuesta. Las consultas, con el rol que dice el contrato."""
    _, c = api_bd
    eid = c.execute("INSERT INTO ejecuciones (tipo, estado, terminada_en) VALUES ('recalcular', 'ok', now()) RETURNING id").fetchone()["id"]
    _ticket_del_dia(c, casos["/cuotas/manual/texto"][1]["fecha"], mundo_admin["partido"])
    c.commit()
    valores = {"fecha": casos["/cuotas/manual/texto"][1]["fecha"], "partido_id": mundo_admin["partido"], "eid": eid, "tipo": "solo_cuotas"}
    secreto = acceso.secreto(ADMIN, LECTOR, {})
    cli = TestClient(main.app)
    salida = {}
    for clave, linea in sorted(CONTRATO.items()):                                       # las consultas primero: las demás cambian datos
        metodo, ruta = clave.split(" ", 1)
        if not linea.da:
            continue
        sin_valor = set(re.findall(r"{(\w+)}", ruta)) - set(valores) if metodo == "GET" else {ruta} - {"/auth/login", *CALCULOS, *casos}
        assert not sin_valor, f"{clave}: para medir su respuesta falta un ejemplo de {', '.join(sorted(sin_valor))} (`valores` o `CALCULOS`)"
        if ruta == "/auth/login":
            r = cli.post(ruta, json={"clave": ADMIN})
        elif metodo == "GET":
            rol = acceso.LECTOR if linea.quien == "lector" else acceso.ADMIN
            r = cli.get(re.sub(r"{(\w+)}", lambda m: str(valores[m[1]]), ruta), params=PREGUNTAS.get(ruta), headers=_h(acceso.crear_token(rol, secreto)))
        elif ruta in CALCULOS:
            r = adm.post(ruta, json=CALCULOS[ruta](mundo_admin["partido"]))
        else:
            r = adm.post(casos[ruta][0], json=casos[ruta][1])
        assert r.status_code < 300, f"{clave}: contestó {r.status_code}: {r.text[:200]}"
        salida[clave] = r.json()
    return salida


def faltan(da: frozenset, respuesta) -> list[str]:
    """`campo` es de un objeto; `[].campo`, de cada elemento de una lista (vacía, no trae ninguno)."""
    if isinstance(respuesta, list):
        hay = set.intersection(*({f"[].{k}" for k in x} for x in respuesta)) if respuesta else set()
    else:
        hay = set(respuesta or ())
    return sorted(da - hay)


def test_ninguna_respuesta_pierde_un_campo(respuestas):
    malas = [f"{clave}: la respuesta ya no trae el campo «{n}»" for clave, r in respuestas.items() for n in faltan(CONTRATO[clave].da, r)]
    assert not malas, f"\nSi es a propósito, corrige su línea en tests/{ARCHIVO.name}:\n" + "\n".join(malas)
    assert len(respuestas) >= 30


@pytest.mark.parametrize("da,respuesta,esperado", [
    ("a b", {"a": 1, "b": None}, []), ("a b", {"a": 1, "b": 2, "nuevo": 3}, []), ("a b", {"a": 1, "c": 2}, ["b"]), ("a b", [{"a": 1, "b": 2}], ["a", "b"]),
    ("[].a [].b", [{"a": 1, "b": 2}, {"a": 1, "b": 2, "nuevo": 3}], []), ("[].a [].b", [{"a": 1, "b": 2}, {"a": 1}], ["[].b"]), ("[].a", [], ["[].a"]), ("a", None, ["a"]),
], ids=["igual", "agrega", "renombra", "otra_forma", "lista_agrega", "lista_quita", "lista_vacia", "sin_respuesta"])
def test_solo_importa_lo_que_falta(da, respuesta, esperado):
    assert faltan(frozenset(da.split()), respuesta) == esperado


# ------------------------------------------------------------------ los números de dinero, a cualquier profundidad
def _americano(d: float) -> int:
    """El momio americano más cercano a una cuota decimal; a la mitad, el de mayor número."""
    return math.floor((d - 1) * 100 + 0.5) if d >= 2 else -math.floor(100 / (d - 1) + 0.5)


def _justa(p: str):
    return lambda x: 1 / x[p]


def _justa_con_devolucion(x: dict) -> float:
    return (1 - x["p_push"]) / x["p_modelo"]


BOLETO = {"momio_justo": _justa("p"), "cuota_justa": _justa("p"), "pago_por_unidad_justo": lambda x: 0.93 / x["p"], "cuota_equilibrio_neta": lambda x: 1 / (0.93 * x["p"]),
          "cuota_min_mostrar": None, "momio_min": None}
DINERO = {                                                      # ruta → objeto → campo y cuánto tiene que dar (None: solo que venga)
    "/nba/semana": {"juegos[].prob": {"cuota_justa_local": _justa("gana_local"), "cuota_justa_visitante": _justa("gana_visitante")},
                    "juegos[].recomendadas[]": {"cuota_justa": _justa("p")}},
    "/nfl/semana": {"juegos[].mercados[]": {"cuota_justa": _justa_con_devolucion}, "juegos[].recomendadas[]": {"cuota_justa": _justa("p")}},
    "/tenis/semana": {"partidos[]": {"cuota_justa1": _justa("p_final"), "cuota_justa2": lambda x: 1 / (1 - x["p_final"]),
                                     "momio_americano1": lambda x: _americano(1 / x["p_final"]), "momio_americano2": lambda x: _americano(1 / (1 - x["p_final"]))}},
    "/mercados/{pid}": {"corners.total[]": {"cuota_justa_mas": _justa("mas")}, "jugadores[]": {"cuota_justa_anota": _justa("p_anota")}},
    "/parlays_usuario/2026-11-20": {"que_meter[]": BOLETO, "que_meter[].piernas[]": {"cuota_justa": _justa("p"), "cuota_min_mostrar": None, "momio_min": None}},
    "/pago_boleto?momio=%2B300&p=0.25": {"": {"pago_por_unidad": lambda x: 3.72, "ganancia_por_unidad": lambda x: 2.72, "ev_neto": lambda x: -0.07}},
}


def _de_nba(c, m) -> datetime:
    nba.actualizar(c, con_nba.FuenteFalsa(), main._servicio.cfg, con_nba.AHORA)
    return con_nba.AHORA


def _de_nfl(c, m) -> datetime:
    ahora = datetime(2026, 11, 11, 12, tzinfo=timezone.utc)
    nfl.actualizar(c, con_nfl.FuenteFalsa([]), main._servicio.cfg, ahora)
    return ahora


def _de_tenis(c, m) -> datetime:
    ahora = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
    tenis.actualizar(c, con_tenis.FuenteFalsa(ahora), main._servicio.cfg, ahora)
    return ahora


def _de_mercados(c, m) -> datetime:
    """Un goleador en el partido de `mundo_admin`; el modelo de córners lo pone `con_dinero`."""
    p = c.execute("SELECT local_id, inicio FROM partidos WHERE id = %s", (m["partido"],)).fetchone()
    j = c.execute("INSERT INTO jugadores (nombre, equipo_id) VALUES ('Goleador', %s) RETURNING id", (p["local_id"],)).fetchone()["id"]
    c.execute("""INSERT INTO jugador_produccion (jugador_id, equipo_id, temporada, fuente, minutos, partidos, xg, tiros)
                 VALUES (%s, %s, '2026-27', 'understat', 2400, 28, 14, 95)""", (j, p["local_id"]))
    return p["inicio"] - timedelta(hours=3)


SIEMBRA = {"/nba/semana": _de_nba, "/nfl/semana": _de_nfl, "/tenis/semana": _de_tenis, "/mercados/{pid}": _de_mercados, "/parlays_usuario/2026-11-20": _de_nba}


@pytest.fixture
def con_dinero(api_bd, mundo_admin, monkeypatch):  # noqa: F811
    """Pide una ruta como lector, con datos de ese deporte y el reloj en su fecha."""
    cli, c = api_bd
    cfg = main._servicio.cfg
    monkeypatch.setattr(main._servicio, "cfg", {**cfg, "parlays_usuario": {**cfg["parlays_usuario"], "que_meter": [2], "sonadoras": [], "p_min": 0.55}})
    equipos = c.execute("SELECT id FROM equipos").fetchall()
    corners = ModeloCorners(c=1.6, ventaja=0.1, ataque={e["id"]: 0.1 for e in equipos}, k=8.0)
    monkeypatch.setattr(mercados_extendidos, "modelo_corners", lambda *a: (corners, 0.0))

    def pide(ruta: str) -> dict:
        if ruta in SIEMBRA:
            ahora = SIEMBRA[ruta](c, mundo_admin)
            c.commit()
            monkeypatch.setattr(main._servicio, "reloj", lambda: ahora)
        r = cli.get(ruta.format(pid=mundo_admin["partido"]), headers=_h(acceso.crear_token(acceso.LECTOR, acceso.secreto(ADMIN, LECTOR, {}))))
        assert r.status_code == 200, r.text[:300]
        return r.json()
    return pide


def _objetos(x, camino: str) -> list[dict]:
    """Los de `camino` («juegos[].prob»), sin los que no vienen (un juego sin línea todavía no trae probabilidades)."""
    hay = [x]
    for parte in filter(None, camino.split(".")):
        hay = [o[parte.removesuffix("[]")] for o in hay if o.get(parte.removesuffix("[]")) is not None]
        if parte.endswith("[]"):
            hay = [o for lista in hay for o in lista]
    return hay


@pytest.mark.parametrize("ruta", DINERO)
def test_campos_de_dinero_presentes(con_dinero, ruta):
    r = con_dinero(ruta)
    for camino, campos in DINERO[ruta].items():
        objetos = _objetos(r, camino)
        assert objetos, f"{ruta}: la respuesta de prueba no trae ningún «{camino}»"
        for n, debe in campos.items():
            sin = [o for o in objetos if not isinstance(o.get(n), (int, float))]
            assert not sin, f"{ruta}: a «{camino}» le falta el campo de dinero «{n}» en {sin[0]}"
            if debe:
                assert [o[n] for o in objetos] == pytest.approx([debe(o) for o in objetos], rel=1e-9), f"{ruta}: «{camino}.{n}»"
