"""La PWA no calcula dinero (docs/arquitectura/08_pantallas.md, R8.2): solo multiplica el monto que escribe la persona por un número por unidad de la API.

Revisa la vista de parlays (Boletos de 7, Qué meter y Soñadoras). Las demás vistas todavía tienen cuentas pendientes."""
from __future__ import annotations

import re
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
PERMITIDOS = {"monto * x.pago_por_unidad_justo", "monto * pago.pago_por_unidad", "monto * pago.ganancia_por_unidad"}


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
