"""Contrato de la API: qué rutas hay, quién entra a cada una y qué campos recibe. Lo guardado está en `tests/api_contrato.txt`, una línea por ruta.

Agregar un campo opcional no rompe nada. Quitar o cambiar una ruta o un campo, o volver obligatorio uno, sí: el mensaje dice cuál, y si el cambio es a
propósito se corrige su línea. Aquí ninguna petición llega a ejecutar la ruta. Los campos de las respuestas los mide `tests/test_api_contrato_bd.py`."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NamedTuple

import psycopg
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.openapi.utils import get_openapi
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import BaseModel

from golmodel import acceso, db, diag
from golmodel.api import main
from golmodel.servicios import vistas

ARCHIVO = Path(__file__).with_name("api_contrato.txt")
QUIEN = ("publica", "lector", "admin")
CAMBIAN = ("POST", "PUT", "PATCH", "DELETE")
CLAVE_ADMIN, CLAVE_LECTOR = "clave-admin-1", "clave-lector-2"


class Linea(NamedTuple):
    quien: str
    pide: dict[str, tuple[frozenset, bool]]                     # campo → (tipos que acepta, obligatorio)
    da: frozenset                                               # campos de la respuesta


def leer(texto: str) -> dict[str, Linea]:
    salida: dict[str, Linea] = {}
    for renglon in texto.splitlines():
        if not renglon.strip() or renglon.startswith("#"):
            continue
        clave, quien, pide, da = ([p.strip() for p in renglon.split(" · ")] + ["", "", ""])[:4]
        clave = " ".join(clave.split())
        assert quien in QUIEN, f"{clave}: falta decir quién entra ({', '.join(QUIEN)})"
        assert clave not in salida, f"{clave}: está dos veces en {ARCHIVO.name}"
        campos = {}
        for c in pide.split() if pide != "-" else ():
            nombre, _, tipos = c.partition(":")
            campos[nombre] = (frozenset(tipos.rstrip("!").split("|")), tipos.endswith("!"))
        salida[clave] = Linea(quien, campos, frozenset(da.split()))
    return salida


def _campos(esquema: dict, modelos: dict, nombre: str, obligatorio: bool) -> dict[str, tuple[frozenset, bool]]:
    """Un campo con sus tipos y, si es un objeto o una lista de objetos, también los de adentro: `legs[].cuota`."""
    tipos, dentro = set(), {}
    for op in esquema.get("anyOf", [esquema]):
        lista = op.get("type") == "array"
        ref = (op.get("items", {}) if lista else op).get("$ref")
        de_que = op.get("items", {}).get("type") if lista else None
        tipos.add(op.get("type", "object" if ref else "any") + (f"({de_que})" if de_que else ""))                            # `array(string)`
        if ref:
            dentro |= _del_modelo(ref, modelos, f"{nombre}{'[]' if lista else ''}.")
    return {nombre: (frozenset(tipos), obligatorio), **dentro}


def _del_modelo(ref: str, modelos: dict, prefijo: str = "") -> dict[str, tuple[frozenset, bool]]:
    modelo, salida = modelos[ref.rsplit("/", 1)[-1]], {}
    for nombre, esquema in modelo.get("properties", {}).items():
        salida |= _campos(esquema, modelos, prefijo + nombre, nombre in modelo.get("required", ()))
    return salida


def medir(app: FastAPI) -> dict[str, dict[str, tuple[frozenset, bool]]]:
    """«MÉTODO /ruta» → lo que recibe hoy. Lo montado (la PWA) sale como «MONTADO /app»."""
    doc = get_openapi(title="x", version="x", routes=app.routes)
    modelos, salida = doc.get("components", {}).get("schemas", {}), {}
    for r in iter_route_contexts(app.routes):
        metodos = set(getattr(r.original_route, "methods", None) or {"MONTADO"})
        for m in sorted(metodos - ({"HEAD"} if "GET" in metodos else set())):
            clave = f"{m} {r.path}"
            assert clave not in salida, f"{clave}: declarada dos veces; solo contesta la primera"
            op, campos = doc["paths"].get(r.path, {}).get(m.lower(), {}), {}
            for p in op.get("parameters", []):
                campos |= _campos(p["schema"], modelos, p["name"], p["required"])
            cuerpo = next(iter(op.get("requestBody", {}).get("content", {}).values()), {}).get("schema")
            if cuerpo:
                campos |= _del_modelo(cuerpo["$ref"], modelos) if "$ref" in cuerpo else _campos(cuerpo, modelos, "cuerpo", True)
            salida[clave] = campos
    return salida


def escribir(clave: str, campos: dict[str, tuple[frozenset, bool]]) -> str:
    """La línea que declara una ruta nueva; falta cambiar QUIEN."""
    pide = " ".join(f"{n}:{'|'.join(sorted(t))}{'!' if o else ''}" for n, (t, o) in campos.items())
    return f"{clave} · QUIEN" + (f" · {pide}" if pide else "")


def diferencias(guardado: dict[str, Linea], hoy: dict[str, dict]) -> list[str]:
    malas = [f"{c}: ya no existe" for c in guardado if c not in hoy]
    for clave, campos in hoy.items():
        if clave not in guardado:
            malas.append(f"{clave}: ruta nueva; agrega su línea a tests/{ARCHIVO.name}: {escribir(clave, campos)}")
            continue
        pide = guardado[clave].pide
        for n, (tipos, _) in pide.items():
            if n not in campos:
                malas.append(f"{clave}: ya no recibe el campo «{n}»")
            elif "any" not in campos[n][0] and tipos - campos[n][0]:
                malas.append(f"{clave}: el campo «{n}» ya no acepta {'|'.join(sorted(tipos))}, sino {'|'.join(sorted(campos[n][0]))}")
        for n, (_, obligatorio) in campos.items():
            padre = n.rpartition(".")[0].removesuffix("[]")
            if obligatorio and not pide.get(n, (None, False))[1] and (not padre or padre in pide):       # dentro de un campo nuevo opcional no obliga a nadie
                malas.append(f"{clave}: el campo «{n}» ahora es obligatorio")
    return malas


CONTRATO = leer(ARCHIVO.read_text(encoding="utf-8"))


def test_rutas_y_metodos_no_cambian():
    malas = diferencias(CONTRATO, medir(main.app))
    assert not malas, "\n" + "\n".join(malas)


# ------------------------------------------------------------------ quién entra
LLEGO = 418                                                     # la petición pasó el candado y llegó a la ruta


@pytest.fixture
def pedir(monkeypatch):
    """`pedir(rol, método, ruta)` → la respuesta. Con contraseñas puestas; si la petición pasa el candado, se detiene antes de la base."""
    for v in ("APP_SECRET", "RENDER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("APP_PASSWORD", CLAVE_ADMIN)
    monkeypatch.setenv("APP_VIEWER_PASSWORD", CLAVE_LECTOR)
    monkeypatch.setenv("UI_BIND", "0.0.0.0")

    class ControlMudo:
        def latido(self, *a, **k):
            pass
        anotar = latido

    def llego():
        raise HTTPException(LLEGO)
    monkeypatch.setattr(main, "control", ControlMudo)
    monkeypatch.setattr(main.app, "dependency_overrides", {main.servicio: llego, main.conexion: llego})
    cli = TestClient(main.app, raise_server_exceptions=False, follow_redirects=False)
    secreto = acceso.secreto(CLAVE_ADMIN, CLAVE_LECTOR, {})

    def hacer(rol, metodo, ruta):
        h = {"Authorization": f"Bearer {acceso.crear_token(rol, secreto)}"} if rol else {}
        return cli.request(metodo, re.sub(r"{[^}]+}", "1", ruta), headers=h)
    return hacer


def _rutas(*quienes) -> list[tuple[str, str]]:
    """(método, ruta) de las rutas de HOY, estén o no en el archivo: una sin declarar se trata como de solo administrador."""
    claves = [c for c in medir(main.app) if (CONTRATO[c].quien if c in CONTRATO else "admin") in quienes]
    return [("GET" if m == "MONTADO" else m, r + "/" * (m == "MONTADO")) for m, r in (c.split(" ", 1) for c in claves)]


def test_toda_ruta_exige_token(pedir):
    abiertas = [f"{m} {r}: contestó {s} sin sesión" for m, r in _rutas("lector", "admin") if (s := pedir(None, m, r).status_code) != 401]
    assert not abiertas, "\n" + "\n".join(abiertas)
    cerradas = [f"{m} {r}: es pública y pidió sesión" for m, r in _rutas("publica") if pedir(None, m, r).status_code in (401, 403)]
    assert not cerradas, "\n" + "\n".join(cerradas)


def test_lector_no_modifica(pedir):
    """Todo lo que no sea consultar da 403, también con un método que la ruta no declara."""
    pasan = [f"{m} {r}: contestó {s} al lector" for r in sorted({r for _, r in _rutas("lector", "admin")}) for m in CAMBIAN
             if (s := pedir(acceso.LECTOR, m, r).status_code) != 403]
    assert not pasan, "\n" + "\n".join(pasan)
    de_lector = [c for c, l in CONTRATO.items() if l.quien == "lector" and not c.startswith("GET ")]
    assert de_lector == [], "el lector solo consulta"


def test_cada_consulta_es_de_quien_dice_el_contrato(pedir):
    malas = [f"{m} {r}: contestó {s} al lector y en el contrato es de {q}" for q in ("lector", "admin") for m, r in _rutas(q)
             if ((s := pedir(acceso.LECTOR, m, r).status_code) == 403) != (q == "admin")]
    malas += [f"{m} {r}: contestó {s} al administrador" for m, r in _rutas("lector", "admin") if (s := pedir(acceso.ADMIN, m, r).status_code) in (401, 403)]
    assert not malas, "\n" + "\n".join(malas)


# ------------------------------------------------------------------ primero queda guardado y después se responde
class Falsa:
    """Una conexión que anota lo que le hacen. `commit` puede fallar."""

    def __init__(self, pasos: list, falla: Exception | None = None):
        self.pasos, self.falla = pasos, falla

    def commit(self):
        self.pasos.append("confirma")
        if self.falla:
            raise self.falla

    def close(self):
        self.pasos.append("cierra")


@pytest.fixture
def pasos(monkeypatch):
    """`pasos(respuesta, falla)` → (lo que ocurrió en orden, la respuesta de `GET /conflictos`)."""
    def hacer(respuesta=(), falla=None):
        hechos: list[str] = []
        monkeypatch.setattr(main, "_servicio", SimpleNamespace(dsn=None))
        monkeypatch.setattr(db, "conectar", lambda *a, **kw: Falsa(hechos, falla))
        monkeypatch.setattr(vistas, "conflictos", lambda conn: hechos.append("ruta") or respuesta)

        async def app(scope, receive, send):
            async def enviar(m):
                if m["type"] == "http.response.start":
                    hechos.append(f"responde {m['status']}")
                await send(m)
            await main.app(scope, receive, enviar)
        return hechos, TestClient(app, raise_server_exceptions=False).get("/conflictos")
    for v in ("APP_PASSWORD", "APP_VIEWER_PASSWORD", "RENDER"):
        monkeypatch.delenv(v, raising=False)
    return hacer


def test_la_respuesta_llega_despues_del_commit(pasos):
    hechos, r = pasos([])
    assert hechos == ["ruta", "confirma", "cierra", "responde 200"] and r.json() == []


@pytest.mark.parametrize("falla,codigo", [(psycopg.OperationalError("texto interno"), 500), (db.SinRespuesta("texto interno"), 503)])
def test_si_no_se_pudo_confirmar_la_persona_recibe_el_error(pasos, falla, codigo):
    hechos, r = pasos([], falla)
    assert hechos == ["ruta", "confirma", "cierra", f"responde {codigo}"]
    assert r.status_code == codigo and r.json()["detail"] and "texto interno" not in r.text


def test_si_la_respuesta_no_se_puede_armar_no_se_confirma(pasos):
    hechos, r = pasos({"p": float("nan")})
    assert hechos == ["ruta", "cierra", "responde 500"] and r.status_code == 500


@pytest.mark.parametrize("app,conexion", [(main.app, main.conexion), (diag.app, diag.conexion)], ids=["api", "diag"])
def test_ninguna_ruta_responde_antes_de_cerrar_su_conexion(app, conexion):
    usan = {r.path: d.scope for r in iter_route_contexts(app.routes) for d in getattr(getattr(r.original_route, "dependant", None), "dependencies", ())
            if d.call is conexion}
    assert len(usan) > 5 and set(usan.values()) == {"function"}


# ------------------------------------------------------------------ la propia prueba: qué avisa y qué deja pasar
class Pierna(BaseModel):
    id: int
    cuota: float | None = None


class Boleto(BaseModel):
    legs: list[Pierna]
    monto: float | None = None


GUARDADA = """# comentario
POST /boleto · admin · legs:array! legs[].id:integer! legs[].cuota:number|null monto:number|null
GET /dia/{fecha} · lector · fecha:string! dias:integer
"""


def _app(cuerpo=Boleto, dias=int, otra=None, metodo="GET") -> FastAPI:
    app = FastAPI(openapi_url=None)

    def boleto(b, conn=Depends(lambda: None)):
        ...

    def dia(fecha, dias=7, nuevo=""):
        ...
    boleto.__annotations__, dia.__annotations__ = {"b": cuerpo}, {"fecha": str, "dias": dias, "nuevo": str}
    app.post("/boleto")(boleto)
    app.api_route("/dia/{fecha}", methods=[metodo])(dia)
    if otra:
        app.get(otra)(lambda q, n=1: None)
    return app


def _avisos(app) -> list[str]:
    return diferencias(leer(GUARDADA), medir(app))


class ConOpcionales(Boleto):
    nota: str | None = None
    extra: Pierna | None = None                                 # lo obligatorio de adentro no obliga a quien no lo manda


class SinMonto(BaseModel):
    legs: list[Pierna]


class PiernaTexto(Pierna):
    id: str


class ConPiernaTexto(Boleto):
    legs: list[PiernaTexto]


class MontoObligatorio(Boleto):
    monto: float | None


class NuevoObligatorio(Boleto):
    casa: Literal["a", "b"]


@pytest.mark.parametrize("app", [_app(), _app(cuerpo=ConOpcionales), _app(dias=int | None)], ids=["igual", "opcionales", "acepta_mas"])
def test_agregar_no_rompe(app):
    assert _avisos(app) == []


@pytest.mark.parametrize("app,aviso", [
    (_app(cuerpo=SinMonto), "POST /boleto: ya no recibe el campo «monto»"),
    (_app(cuerpo=ConPiernaTexto), "POST /boleto: el campo «legs[].id» ya no acepta integer, sino string"),
    (_app(cuerpo=MontoObligatorio), "POST /boleto: el campo «monto» ahora es obligatorio"),
    (_app(cuerpo=NuevoObligatorio), "POST /boleto: el campo «casa» ahora es obligatorio"),
    (_app(dias=str), "GET /dia/{fecha}: el campo «dias» ya no acepta integer, sino string"),
], ids=["quitado", "otro_tipo", "obligatorio", "nuevo_obligatorio", "otro_tipo_consulta"])
def test_el_aviso_dice_la_ruta_y_el_campo(app, aviso):
    assert _avisos(app) == [aviso]


def test_cambiar_el_metodo_se_nota():
    malas = _avisos(_app(metodo="PUT"))
    assert len(malas) == 2 and malas[0] == "GET /dia/{fecha}: ya no existe" and malas[1].startswith("PUT /dia/{fecha}: ruta nueva")


def test_una_ruta_nueva_se_declara_con_la_linea_del_aviso():
    app = _app(otra="/nueva/{q}")
    (aviso,) = _avisos(app)
    linea = aviso.split(".txt: ")[1]
    assert linea.startswith("GET /nueva/{q} · QUIEN · ")
    assert diferencias(leer(GUARDADA + linea.replace("QUIEN", "lector")), medir(app)) == []


def test_una_ruta_repetida_se_nota():
    app = _app(otra="/dia/{fecha}")
    with pytest.raises(AssertionError, match="declarada dos veces"):
        medir(app)
