"""Contrato de la API, con base: los campos que trae la respuesta de cada ruta, contra la última columna de `tests/api_contrato.txt`.

Mira el primer nivel de la respuesta. Un campo nuevo no rompe nada; si falta uno, el mensaje dice la ruta y el campo."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from golmodel import acceso
from golmodel.api import main
from tests.test_api_contrato import ARCHIVO, CONTRATO
from tests.test_api_limites import adm, datos  # noqa: F401
from tests.test_usuarios import casos, luis, mundo_admin  # noqa: F401
from tests.test_usuarios_acceso import ADMIN, LECTOR, _h, api_bd  # noqa: F401


CALCULOS = {                                                    # no cambian nada, así que no están en `casos`
    "/sgp/probabilidad": lambda pid: {"partido_id": pid, "selecciones": ["1X2:1"]},
    "/boleto/analizar": lambda pid: {"legs": [{"partido_id": pid, "seleccion": "1X2:1", "cuota": 2.1}]},
}
PREGUNTAS = {"/pago_boleto": {"momio": "4.00", "p": 0.25}}          # consultas con parámetros obligatorios


@pytest.fixture
def respuestas(api_bd, casos, adm, mundo_admin, monkeypatch):  # noqa: F811
    """«MÉTODO /ruta» → el JSON, de las que declaran campos de respuesta. Las consultas, con el rol que dice el contrato."""
    _, c = api_bd
    eid = c.execute("INSERT INTO ejecuciones (tipo, estado, terminada_en) VALUES ('recalcular', 'ok', now()) RETURNING id").fetchone()["id"]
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
