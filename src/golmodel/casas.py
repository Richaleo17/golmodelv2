"""Perfil de impuestos de cada despliegue (`config/casas.yaml`, ADR 0016).

El archivo trae los perfiles y cuál vale por defecto; el despliegue elige otro con la variable GOLMODEL_IMPUESTOS. Aquí se
valida y se elige; las cuentas están en `motor/valor.py` y `motor/bankroll.py`. No lee archivos ni el entorno: los recibe.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

VARIABLE_IMPUESTOS = "GOLMODEL_IMPUESTOS"
OPCIONES = {"base": ("pago_bruto", "ganancia"), "base_estado": ("sin_resolver", "verificada"),
            "push": ("sin_retencion",), "parlay": ("una_vez_por_boleto",)}


@dataclass(frozen=True)
class PerfilImpuestos:
    """Lo que retiene la casa al cobrar. `base`: sobre qué se calcula. `base_estado`: si ya se comprobó con un boleto cobrado."""
    nombre: str
    retenciones: tuple[tuple[str, float], ...]
    base: str
    base_estado: str

    @property
    def tasa(self) -> float:
        return round(sum(t for _, t in self.retenciones), 12)

    @property
    def factor(self) -> float:
        """Parte de la base que queda después de la retención."""
        return round(1.0 - self.tasa, 12)


def _perfil(nombre: str, datos: Any) -> PerfilImpuestos:
    def error(que: str) -> ValueError:
        return ValueError(f"config/casas.yaml, perfil de impuestos '{nombre}': {que}")
    if not isinstance(datos, dict):
        raise error("debe ser una lista de claves con su valor")
    if sobran := set(datos) - {"retenciones", *OPCIONES}:
        raise error(f"claves desconocidas: {', '.join(sorted(map(str, sobran)))}")
    r = datos.get("retenciones")
    if not isinstance(r, dict) or not r or any(isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t < 1
                                               for t in r.values()) or not math.fsum(r.values()) < 1:
        raise error("retenciones debe traer al menos una, en fracción (0.01 es 1 %), y sumar menos de 1")
    for clave, validas in OPCIONES.items():
        if datos.get(clave) not in validas:
            raise error(f"{clave} debe ser {' o '.join(validas)}")
    return PerfilImpuestos(nombre, tuple((str(k), float(t)) for k, t in r.items()), datos["base"], datos["base_estado"])


def perfil_impuestos(cfg: dict[str, Any], env: Mapping[str, str]) -> PerfilImpuestos:
    """Perfil activo. `cfg`: lo que devuelve `config.cargar_casas`. Sin variable (o vacía) vale el del repo. ValueError si se pide
    uno que no existe o si alguno del archivo está mal escrito: nunca se sigue «sin impuestos» en silencio."""
    perfiles = {n: _perfil(n, d) for n, d in cfg["impuestos"].items()}
    defecto = cfg["impuestos_por_defecto"]
    if defecto not in perfiles:
        raise ValueError(f"config/casas.yaml: impuestos_por_defecto={defecto!r} no está entre los perfiles ({', '.join(perfiles)})")
    nombre = env.get(VARIABLE_IMPUESTOS) or defecto
    if nombre not in perfiles:
        raise ValueError(f"{VARIABLE_IMPUESTOS}={nombre!r} no es un perfil de config/casas.yaml. Hay: {', '.join(perfiles)}")
    return perfiles[nombre]
