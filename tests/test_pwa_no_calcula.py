"""La PWA no calcula dinero (docs/arquitectura/08_pantallas.md, R8.2): solo multiplica el monto que escribe la persona por un número por unidad de la API.

`test_app_js_no_deriva_cuotas` revisa todo `web/app.js`: cada multiplicación y cada división tiene que ser un porcentaje para mostrar o estar en `CUENTAS`.
Una cuenta nueva la hace fallar: si es de dinero o de probabilidad, va en el servidor; si es de dibujo, se agrega a `CUENTAS`."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.js_plantillas import N, _Lector, _piezas

APP = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
PERMITIDOS = {"monto * x.pago_por_unidad_justo", "monto * pago.pago_por_unidad", "monto * pago.ganancia_por_unidad"}


DIBUJO = {"2 * Math.PI", "2 * Math.PI * r", "c * v", "(hi + lo) / 2", "i * (W - 12)", "i * (W - 12) / (n - 1)", "(v - lo) * (H - 12)", "(v - lo) * (H - 12) / (hi - lo)"}
FOTO = {"700 / img.width", "1100 / img.width", "img.width * k", "img.height * k", "(alto - TRAMO_SOLAPE) / (TRAMO_ALTO - TRAMO_SOLAPE)", "i * (TRAMO_ALTO - TRAMO_SOLAPE)",
        "y0 / k", "h / k"}
AVANCE = {"100 * hechas / et.length", "c.usado / c.limite"}
# Conteos y promedios de aciertos del Dashboard: no son dinero, pero también tienen que llegar hechos (objetivo). Solo se encoge.
PENDIENTES = {"conDato.reduce(…) / conDato.length", "m.aciertos_esperados / m.partidos", "c.pct_real * c.partidos"}
RELOJ = {"(Date.now(…) - t) / 60000", "min / 60", "min / 1440"}                   # la edad de un dato: minutos, horas y días
CUENTAS = PERMITIDOS | DIBUJO | FOTO | AVANCE | RELOJ | PENDIENTES
_DINERO = re.compile(r"cuota|momio|pago|ganancia|stake|just[ao]|monto|premio|cobr", re.I)


def _texto(e: N, dentro: bool = False) -> str:
    """La cuenta como se lee en el código, con paréntesis solo donde hacen falta."""
    if e.t == "bin":
        s = f"{_texto(e.izq, e.op not in '+-' and e.izq.t == 'bin' and e.izq.op in '+-')} {e.op} {_texto(e.der, True)}"
        return f"({s})" if dentro else s
    if e.t == "campo":
        return f"{_texto(e.de, True)}.{e.nombre}"
    if e.t == "llama":
        return f"{_texto(e.de, True)}(…)"
    return str(e.nombre if e.t == "id" else e.valor if e.t == "num" else f"«{e.t}»")


def cuentas_de_dinero(js: str) -> list[str]:
    """Las cuentas de `js` que no son un porcentaje para mostrar (`100 * algo`) ni están en `CUENTAS`; y las sumas y restas con una cuota o un monto."""
    malas, pila = [], [_Lector(_piezas(js)[0]).programa()]
    while pila:
        e = pila.pop()
        pila.extend(e.hijos())
        if e.t == "asigna" and e.op in ("*=", "/=", "**=", "%="):
            malas.append(f"línea {e.l}: {_texto(e.destino)} {e.op} …")
        elif e.t == "campo" and e.nombre in ("pow", "exp", "log") and _texto(e.de) == "Math":
            malas.append(f"línea {e.l}: {_texto(e)}")
        elif e.t == "bin" and e.op in ("*", "/", "%", "**", "-"):
            texto = _texto(e)
            porcentaje = e.op == "*" and e.izq.t == "num" and e.izq.valor == "100" and e.der.t in ("id", "campo", "llama")
            if texto not in CUENTAS and (_DINERO.search(texto) or e.op != "-" and not porcentaje):
                malas.append(f"línea {e.l}: {texto}")
    return malas


def test_app_js_no_deriva_cuotas():
    assert cuentas_de_dinero(APP) == []


@pytest.mark.parametrize("js", [
    "num(1 / x.mas);", "cuotaAm(1 / pf);", "const inversa = (p) => 1 / p;", "`justa ${num(1.0 / r.p)}`;", "a.reduce((x, k) => x * k.cuota, 1);", "a.reduce((x, k) => x * k.p, 1);",
    "Math.round((x - 1) * 100);", "Math.round(100 / (x - 1));", "let c = 1; c *= x.cuota;", "x.cuota - 1;", "monto * x.cuota;", "monto * pago.pago_por_unidad * 0.93;",
    "Math.pow(p, -1);", "p ** -1;", "100 * pago.ganancia_por_unidad;", "x.cuota_justa * 1.04;",
])
def test_una_cuenta_de_dinero_se_nota(js):
    assert cuentas_de_dinero(js)


@pytest.mark.parametrize("js", ["100 * x.ev;", "(100 * Number(x)).toFixed(d);", "monto * pago.pago_por_unidad;", "lista.length - 1;", "1 - x.p_final;", "b.p - a.p;"])
def test_dar_formato_no_es_una_cuenta_de_dinero(js):
    assert cuentas_de_dinero(js) == []


def _tramo(desde: str, hasta: str) -> str:
    i = APP.index(desde)
    return APP[i:APP.index(hasta, i)]


def _sin_comentarios(js: str) -> str:
    return re.sub(r"/\*.*?\*/|(?<=\s)//[^\n]*", "", js, flags=re.S)


VISTA = _sin_comentarios(_tramo("async function parlaysUsuario", "async function vMeter") + _tramo("function montarPago", "async function vNfl"))


def test_parlays_no_multiplica_cuotas():
    productos = {" ".join(m.split()) for m in re.findall(r"[\w.\])]+\s*\*\s*[\w.(]+", VISTA)}
    assert productos and productos <= PERMITIDOS, sorted(productos - PERMITIDOS)
    assert not re.search(r"\b1(\.0)?\s*/\s*[\w(]|\*=|/=|Math\.pow|\*\*", VISTA)
    assert not re.search(r"cuota_justa\s*[*/]|(cuota|momio)\w*\s*-\s*1\b", VISTA)


def test_parlays_rotula_lo_justo_y_pide_el_momio_de_la_casa():
    assert "Momio justo (no es lo que paga tu casa)" in VISTA and "Momio que te da ${esc(x.casa)}" in VISTA and "Ganancia neta" in VISTA
    assert "antes de impuestos" not in VISTA and "Draftea paga menos" not in VISTA
    assert "/pago_boleto?momio=${encodeURIComponent(" in VISTA                       # el «+» de +300 no puede viajar suelto
    assert "d.aviso_pago" in VISTA


def test_la_cabecera_de_los_boletos_no_promete():
    cab = _tramo("async function vBoletos", "async function vSonadoras")
    assert "seguro" not in cab and "tus ganadores" not in cab and "más probable" in cab
