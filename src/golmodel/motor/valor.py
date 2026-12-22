"""Valor esperado y umbrales según la calidad del dato.

Con dinero se decide con lo neto (ADR 0016): `ev_neto` y `cuota_minima` reciben el perfil de impuestos. `ev` y `ev_con_push` son la
aritmética sin impuestos.

Cuanto menos confiable es la probabilidad (α sin calibrar, casa de
referencia sustituta, SGP), más alto es el umbral para declarar valor.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from golmodel.casas import PerfilImpuestos


def cuota_neta(cuota: float, perfil: PerfilImpuestos) -> float:
    """Lo que se cobra por unidad apostada si gana, ya sin impuestos: 1.50 → 1.395 con 7 % sobre el pago bruto. Es la ÚNICA
    conversión de bruta a neta. En un parlay recibe la cuota del boleto completo: el impuesto se aplica una vez, no por pierna.
    Puede quedar en 1 o menos (una cuota de 1.05): entonces ni ganando se recupera lo apostado."""
    if not 1.0 < cuota < math.inf:
        raise ValueError(f"cuota={cuota} inválida")
    return cuota * perfil.factor if perfil.base == "pago_bruto" else 1.0 + (cuota - 1.0) * perfil.factor


def cuota_bruta(neta: float, perfil: PerfilImpuestos) -> float:
    """La cuota que tiene que publicar la casa para cobrar `neta`. Es la ÚNICA inversa de `cuota_neta`."""
    if not 0.0 < neta < math.inf:
        raise ValueError(f"cuota neta={neta} inválida")
    return neta / perfil.factor if perfil.base == "pago_bruto" else 1.0 + (neta - 1.0) / perfil.factor


def ganancia_neta(cuota: float, perfil: PerfilImpuestos) -> float:
    """Lo que se gana por unidad si sale: lo que se cobra menos lo apostado. A 4.00 con 7 % sobre el pago bruto, 2.72. En un parlay, la
    cuota del boleto completo. Negativa cuando ni ganando se recupera lo apostado."""
    return cuota_neta(cuota, perfil) - 1.0


def ev_neto(p_gana: float, cuota: float, perfil: PerfilImpuestos, *, p_pierde: float | None = None) -> float:
    """EV después de impuestos con la cuota BRUTA de la casa: p_gana·(neta − 1) − p_pierde. Lo que no gana ni pierde se devuelve sin
    retención. En una línea de cuarto, medio push cuenta como media apuesta ganada o perdida: p_gana = gana entera + media/2.
    Sin `p_pierde` no hay devolución posible."""
    pierde = 1.0 - p_gana if p_pierde is None else p_pierde
    if not (0.0 <= p_gana <= 1.0 and -1e-9 <= pierde <= 1.0 and p_gana + pierde <= 1.0 + 1e-9):
        raise ValueError(f"p_gana={p_gana}, p_pierde={p_pierde} inválidas")
    neta = cuota_neta(cuota, perfil)
    return p_gana * neta - 1.0 if p_pierde is None else ev_con_push(p_gana, pierde, neta)


def ev(p: float, cuota: float) -> float:
    if not 0.0 <= p <= 1.0 or cuota <= 1.0:
        raise ValueError(f"p={p}, cuota={cuota} inválidos")
    return p * cuota - 1.0


def cuota_justa(p: float) -> float | None:
    return None if p <= 0 else 1.0 / p


def ev_con_push(p_gana: float, p_pierde: float, cuota: float) -> float:
    """En push se devuelve la apuesta: EV = p_g·(cuota − 1) − p_p."""
    return p_gana * (cuota - 1.0) - p_pierde


def cuota_justa_con_push(p_gana: float, p_pierde: float) -> float | None:
    """Cuota con EV = 0: 1 + p_pierde / p_gana."""
    return None if p_gana <= 0 else 1.0 + p_pierde / p_gana


def cuota_minima(p: float, umbral: float, *, perfil: PerfilImpuestos, p_pierde: float | None = None) -> float | None:
    """La cuota BRUTA que tiene que publicar la casa para que el EV neto alcance el umbral. La neta es 1 + (umbral + p_pierde) / p; sin
    `p_pierde` no hay devolución posible y es (1 + umbral) / p. Exacta: para mostrarla se redondea hacia arriba con
    `momios.momio_minimo`."""
    if p <= 0:
        return None
    return cuota_bruta((1.0 + umbral) / p if p_pierde is None else 1.0 + (umbral + p_pierde) / p, perfil)


@dataclass(frozen=True)
class Umbral:
    valor: float
    razones: tuple[str, ...]


def umbral_efectivo(cfg: dict, *, sgp: bool = False, sgp_con_mercado: bool = True,
                    alpha_calibrado: bool = True, referencia_sustituta: bool = False) -> Umbral:
    v, m = cfg["valor"], cfg["mercado"]
    if sgp:
        base = v["umbral_edge_sgp"] if sgp_con_mercado else v["umbral_edge_sgp_sin_mercado"]
        razones = ["SGP" if sgp_con_mercado else "SGP sin matriz de mercado"]
    else:
        base, razones = v["umbral_edge"], []
    if not alpha_calibrado:
        base += m["umbral_extra_no_calibrado"]
        razones.append("α no calibrado")
    if referencia_sustituta:
        base += m["umbral_extra_referencia_sustituta"]
        razones.append("sin casa de referencia")
    return Umbral(round(base, 6), tuple(razones))


def umbral_sin_mercado(cfg: dict) -> Umbral:
    """El de una probabilidad que sale solo de un modelo (primer gol, córners, tarjetas o un partido sin cuotas): todos los recargos."""
    return umbral_efectivo(cfg, alpha_calibrado=False, referencia_sustituta=True)


def p_suficiente(cfg: dict, p: float) -> bool:
    """¿La probabilidad de decisión llega al mínimo para declarar valor? Regla única de picks, panel y detalle."""
    return p >= cfg["sugerencias"]["valor_p_min"]


def clasificar(ev_: float, umbral: Umbral, *, p_ok: bool = True) -> str:
    """`p_ok`: resultado de `p_suficiente`. Con poca probabilidad no hay valor, por alto que sea el EV."""
    if not p_ok:
        return "sin_valor"
    if ev_ >= umbral.valor:
        return "valor"          # verde
    if ev_ > 0:
        return "marginal"       # gris
    return "sin_valor"
