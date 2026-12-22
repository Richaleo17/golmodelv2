"""Perfil de impuestos de cada despliegue (`config/casas.yaml`, ADR 0016).

El archivo trae los perfiles y cuál vale por defecto; el despliegue elige otro con la variable GOLMODEL_IMPUESTOS. Aquí se
valida y se elige; las cuentas están en `motor/valor.py` y `motor/bankroll.py`. El archivo y la variable los lee `config.py`.
Cada servicio pide `perfil_activo()` al entrar y lo pasa hacia abajo como parámetro.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from golmodel import config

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

    def resumen(self) -> dict[str, Any]:
        """Lo que `/estado` dice del perfil activo."""
        return {"perfil": self.nombre, "tasa": self.tasa, "base": self.base, "base_estado": self.base_estado}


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
    for n in cfg["impuestos"]:
        if not isinstance(n, str):
            raise ValueError(f"config/casas.yaml: el nombre del perfil {n!r} debe ser texto; si es un número, escríbelo entre comillas")
    perfiles = {n: _perfil(n, d) for n, d in cfg["impuestos"].items()}
    defecto = cfg["impuestos_por_defecto"]
    if defecto not in perfiles:
        raise ValueError(f"config/casas.yaml: impuestos_por_defecto={defecto!r} no está entre los perfiles ({', '.join(perfiles)})")
    nombre = env.get(VARIABLE_IMPUESTOS) or defecto
    if nombre not in perfiles:
        raise ValueError(f"{VARIABLE_IMPUESTOS}={nombre!r} no es un perfil de config/casas.yaml. Hay: {', '.join(perfiles)}")
    return perfiles[nombre]


def perfil_activo() -> PerfilImpuestos:
    """El de este despliegue. No se guarda en memoria: cuesta leer un archivo chico y así vale siempre lo que está puesto."""
    return perfil_impuestos(config.cargar_casas(config.RUTA_CASAS), {VARIABLE_IMPUESTOS: config.impuestos_elegidos()})


def hash_reglas(cfg: dict[str, Any], perfil: PerfilImpuestos) -> str:
    """Huella de las reglas de decisión: la configuración y lo que retiene el perfil. La del modelo es `hash_config(cfg)`, sin él: el
    impuesto no cambia ninguna probabilidad (ADR 0016). Sin retención las dos son la misma, porque se decide igual."""
    if perfil.tasa == 0:
        return config.hash_config(cfg)
    return config.hash_config({"config": cfg, "impuestos": {"base": perfil.base, "tasa": perfil.tasa}})


perfil_activo()          # al importar: un perfil que no existe detiene el arranque, no la primera consulta
