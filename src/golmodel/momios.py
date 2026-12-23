"""Momios americanos (como los muestra Caliente: «−600», «+350») ↔ cuota decimal."""
from __future__ import annotations

import math
import re


def americano_a_decimal(a: float) -> float | None:
    """+350 → 4.50 · −600 → 1.1667. Fuera de ±100 no es un momio americano válido: None."""
    a = float(a)
    if a >= 100:
        return 1.0 + a / 100.0
    if a <= -100:
        return 1.0 + 100.0 / abs(a)
    return None


_DECIMAL = re.compile(r"(?:[0-9]{1,2}|[0-9]{1,3}(?:\.[0-9]{1,4}|,[0-9]{1,2}))x?", re.I)
_AMERICANO = re.compile(r"[+-][0-9]{3,5}")


def leer_momio(texto: str) -> float | None:
    """El momio que teclea una persona, como lo muestra su casa, en decimal: «4.00», «4,00» o «+300» → 4.0. None si no se entiende.
    «300» sin signo tampoco: puede ser +300 (paga 4.00) o 300.00."""
    t = texto.strip().replace("−", "-")
    if _AMERICANO.fullmatch(t):
        d = americano_a_decimal(float(t))
    else:
        d = float(t.rstrip("xX").replace(",", ".")) if _DECIMAL.fullmatch(t) else None
    return d if cuota_valida(d) else None


def cuota_valida(x) -> bool:
    """Cuota decimal utilizable: > 1 y < 1000. Algunas casas publican 1.00 con el mercado suspendido (Fanatics en la NFL tumbó
    la actualización entera por el CHECK cuota > 1)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return 1.0 < v < 1000.0


def decimal_a_americano(d: float) -> int | None:
    """4.50 → +350 · 1.1667 → −600: el más cercano, y a la mitad el de mayor número (3.125 → +213)."""
    d = float(d)
    if d <= 1.0:
        return None
    return math.floor((d - 1.0) * 100 + 0.5) if d >= 2.0 else -math.floor(100.0 / (d - 1.0) + 0.5)


def momio_minimo(d: float | None) -> tuple[float, int] | tuple[None, None]:
    """Cuota mínima como se muestra: (decimal con dos cifras, americano), los dos redondeados hacia el pago mayor para que quien los
    siga nunca acepte menos que `d`. 1.5032 → (1.51, −198), porque −199 paga 1.5025. (None, None) si no hay cuota mínima."""
    if d is None or not 1.0 < d < math.inf:
        return None, None
    ruido = 1e-7                                         # 2.12 calculado como 2.1200000000000001 sigue siendo 2.12
    decimal = math.ceil(d * 100 - ruido) / 100
    americano = math.ceil((d - 1.0) * 100 - ruido) if d >= 2.0 else -math.floor(100.0 / (d - 1.0) + ruido)
    return decimal, americano


def cuota_min_mostrada(cuota_min: float | None) -> dict[str, float | int | None]:
    """Los tres campos con los que viaja una cuota mínima: la exacta y las dos que pintan las pantallas, que no redondean."""
    decimal, americano = momio_minimo(cuota_min)
    return {"cuota_min": cuota_min, "cuota_min_mostrar": decimal, "momio_min": americano}
