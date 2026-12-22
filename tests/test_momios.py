"""Una cuota mínima se redondea hacia arriba: el número que se muestra nunca paga menos que el que hace falta."""
from __future__ import annotations

import pytest

from golmodel.momios import americano_a_decimal, cuota_min_mostrada, momio_minimo


def test_momio_minimo_redondea_hacia_arriba():
    assert momio_minimo(1.5032) == (1.51, -198)             # −199 paga 1.5025
    assert momio_minimo(2.005) == (2.01, 101)               # +100 paga 2.00
    assert momio_minimo(1.9999) == (2.0, -100)


@pytest.mark.parametrize("cuota, esperado", [(1.50, (1.50, -200)), (2.0, (2.0, 100)), (2.12, (2.12, 112)), (4.5, (4.5, 350)),
                                             (1.0 + 1 / 6, (1.17, -600)), (1.06 / 0.5, (2.12, 112))])
def test_lo_que_ya_es_exacto_no_sube(cuota, esperado):
    """El ruido del punto flotante no agrega un centavo."""
    assert momio_minimo(cuota) == esperado


def test_ni_el_decimal_ni_el_americano_pagan_menos():
    for k in range(10100, 120000, 7):
        d = k / 10000
        decimal, americano = momio_minimo(d)
        assert decimal >= d - 1e-9 and decimal - d < 0.01 + 1e-9
        assert americano_a_decimal(americano) >= d - 1e-9
        assert americano == 100 or americano_a_decimal(americano - 1) < d + 1e-9   # y es el que menos paga de los que alcanzan


@pytest.mark.parametrize("cuota", [None, 1.0, 0.5, float("nan"), float("inf")])
def test_sin_cuota_minima_no_hay_momio(cuota):
    assert momio_minimo(cuota) == (None, None)


def test_los_tres_campos_salen_juntos():
    assert cuota_min_mostrada(1.5032) == {"cuota_min": 1.5032, "cuota_min_mostrar": 1.51, "momio_min": -198}
    assert cuota_min_mostrada(None) == {"cuota_min": None, "cuota_min_mostrar": None, "momio_min": None}
