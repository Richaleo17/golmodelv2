"""Lo propio de cada despliegue: su perfil de impuestos (ADR 0016) y la casa donde apuesta (ADR 0009). Los datos, en `config/casas.yaml`.

**Impuestos.** El archivo trae los perfiles y cuál vale por defecto; el despliegue elige otro con la variable GOLMODEL_IMPUESTOS. Aquí se
valida y se elige; las cuentas están en `motor/valor.py` y `motor/bankroll.py`. Cada servicio pide `perfil_activo()` al entrar y lo pasa
hacia abajo como parámetro.

**Casas.** El archivo trae el catálogo; el despliegue elige la suya con GOLMODEL_CASA y, si usa varias, las enumera en GOLMODEL_CASAS. Sin
GOLMODEL_CASA no se adivina: la casa activa es la fila `manual`, «sin identificar». Elegir una todavía no cambia ninguna cuenta ni dónde se
guarda una captura; solo lo dice `/estado`.

El archivo y las variables los lee `config.py`.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from golmodel import config

VARIABLE_IMPUESTOS = "GOLMODEL_IMPUESTOS"
OPCIONES = {"base": ("pago_bruto", "ganancia"), "base_estado": ("sin_resolver", "verificada"),
            "push": ("sin_retencion",), "parlay": ("una_vez_por_boleto",)}

VARIABLE_CASA, VARIABLE_CASAS = "GOLMODEL_CASA", "GOLMODEL_CASAS"
FILA_MANUAL = "manual"      # clave de la fila donde se guarda lo que captura la persona. No dice qué casa es. Solo se escribe aquí (R30)
HORAS = "un número entero de horas, 1 o más"
REGLAS: dict[str, tuple | str] = {          # lo que puede decir cada regla de una casa, además de null
    "prorroga_cuenta": (True, False), "aplazado_horas": HORAS, "abandonado_horas": HORAS, "abandonado_anula": ("todas", "no_decididas"),
    "handicap_exacto": ("devolucion",), "total_exacto": ("devolucion",), "cuartos_de_gol": ("mitades",), "pierna_anulada": ("momio_1",)}
FORMATOS_MOMIO = ("americano", "decimal")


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


# ------------------------------------------------------------------ casas

class DatoNoEncontrado(LookupError):
    """El catálogo no tiene ese dato de la casa (`null`)."""

    def __init__(self, casa: Casa, dato: str):
        super().__init__(f"{casa.nombre}: no se encontró {dato} (en config/casas.yaml es null)")


@dataclass(frozen=True)
class Casa:
    clave: str
    nombre: str
    rol: str                                            # "ejecucion": ahí se apuesta · "referencia": de ahí sale la p de mercado
    formato_momio: str | None = None
    reglas: tuple[tuple[str, Any], ...] = ()

    @property
    def identificada(self) -> bool:
        return self.clave != FILA_MANUAL

    def resumen(self) -> dict[str, Any]:
        """Lo que `/estado` dice de la casa activa."""
        return {"casa_activa": self.nombre, "casa_identificada": self.identificada}


SIN_IDENTIFICAR = Casa(FILA_MANUAL, "casa sin identificar", "ejecucion")


class Reglas(Mapping):
    """Las reglas de una casa. Pedir una que no se encontró lanza DatoNoEncontrado, también con `.get`: nadie la sustituye sin darse cuenta."""

    def __init__(self, casa: Casa):
        self._casa, self._datos = casa, dict(casa.reglas)

    def __getitem__(self, clave: str) -> Any:
        if (v := self._datos[clave]) is None:
            raise DatoNoEncontrado(self._casa, clave)
        return v

    def __iter__(self):
        return iter(self._datos)

    def __len__(self) -> int:
        return len(self._datos)


def _casa(clave: Any, datos: Any) -> Casa:
    def error(que: str) -> ValueError:
        return ValueError(f"config/casas.yaml, casa {clave!r}: {que}")

    def cerrado(donde: str, d: Any, claves: set[str]) -> None:
        if not isinstance(d, dict):
            raise error(f"{donde} debe ser una lista de claves con su valor")
        if mal := set(d) ^ claves:
            raise error(f"{donde}: sobra o falta {', '.join(sorted(map(str, mal)))}. Un dato que no se encontró se escribe null")

    def revisar(que: str, v: Any, validas: tuple | str) -> None:
        bien = type(v) is int and v >= 1 if validas is HORAS else any(v is x or type(v) is str and v == x for x in validas)
        if v is not None and not bien:
            raise error(f"{que} debe ser {validas if validas is HORAS else ' o '.join(map(str, validas))}, o null si no se encontró")

    if not isinstance(clave, str) or not re.fullmatch(r"[a-z0-9_]+", clave) or clave == FILA_MANUAL:
        raise error(f"la clave va en minúsculas, números y guion bajo, y no puede ser {FILA_MANUAL}")
    rol = datos.get("rol") if isinstance(datos, dict) else None
    if rol not in ("ejecucion", "referencia"):
        raise error("es una lista de claves con su valor, y rol debe ser ejecucion o referencia")
    apostable = rol == "ejecucion"
    cerrado("sus datos", datos, {"nombre", "rol", *(("formato_momio", "reglas") if apostable else ())})
    if not isinstance(datos["nombre"], str) or not datos["nombre"].strip():
        raise error("nombre debe ser el texto con el que se ve en pantalla")
    if not apostable:
        return Casa(clave, datos["nombre"], rol)
    cerrado("reglas", datos["reglas"], set(REGLAS))
    revisar("formato_momio", datos["formato_momio"], FORMATOS_MOMIO)
    for k, v in datos["reglas"].items():
        revisar(k, v, REGLAS[k])
    return Casa(clave, datos["nombre"], rol, datos["formato_momio"], tuple(datos["reglas"].items()))


def _de_ejecucion(cfg: dict[str, Any]) -> dict[str, Casa]:
    """Las casas donde se puede apostar. Revisa el catálogo entero: una mal escrita no carga aunque nadie la haya elegido."""
    datos = cfg.get("casas")
    if not isinstance(datos, dict) or not datos:
        raise ValueError("config/casas.yaml: falta la sección casas, con al menos una")
    return {c.clave: c for c in [_casa(k, d) for k, d in datos.items()] if c.rol == "ejecucion"}


def _elegir(casas: dict[str, Casa], clave: str, quien: str) -> Casa:
    if clave not in casas:
        raise ValueError(f"{quien} no es una casa de config/casas.yaml donde se pueda apostar. Hay: {', '.join(casas)}")
    return casas[clave]


def casa_activa(cfg: dict[str, Any], env: Mapping[str, str]) -> Casa:
    """La casa donde apuesta el despliegue. `cfg`: lo que devuelve `config.cargar_casas`. Sin variable (o vacía), SIN_IDENTIFICAR. ValueError si se
    pide una que no existe o que es la de referencia."""
    casas, clave = _de_ejecucion(cfg), env.get(VARIABLE_CASA)
    return _elegir(casas, clave, f"{VARIABLE_CASA}={clave!r}") if clave else SIN_IDENTIFICAR


def habilitadas(cfg: dict[str, Any], env: Mapping[str, str]) -> tuple[str, ...]:
    """Las claves de las casas que usa el despliegue, separadas por comas en GOLMODEL_CASAS. Sin ella, solo la activa; ninguna si no está identificada."""
    activa, lista = casa_activa(cfg, env), env.get(VARIABLE_CASAS)
    if not lista:
        return (activa.clave,) if activa.identificada else ()
    casas = _de_ejecucion(cfg)
    claves = tuple(dict.fromkeys(_elegir(casas, c.strip(), f"{VARIABLE_CASAS}={lista!r}: {c.strip()!r}").clave for c in lista.split(",")))
    if activa.identificada and activa.clave not in claves:
        raise ValueError(f"{VARIABLE_CASA}={activa.clave!r} no está en {VARIABLE_CASAS}={lista!r}: agrégala ahí o deja vacía {VARIABLE_CASAS}")
    return claves


def _entorno() -> dict[str, str]:
    return {VARIABLE_CASA: config.casa_elegida(), VARIABLE_CASAS: config.casas_elegidas()}


def casa_del_despliegue() -> Casa:
    """La activa de este despliegue. Como `perfil_activo`, no se guarda en memoria."""
    return casa_activa(config.cargar_casas(config.RUTA_CASAS), _entorno())


def es_ejecucion(clave: str) -> bool:
    """¿Con esa clave se guarda el precio de una casa donde se apuesta? Las del catálogo con ese rol y la fila de captura."""
    return clave == FILA_MANUAL or clave in _de_ejecucion(config.cargar_casas(config.RUTA_CASAS))


def _del_catalogo(clave: str) -> Casa:
    return _elegir(_de_ejecucion(config.cargar_casas(config.RUTA_CASAS)), clave, repr(clave))


def reglas(clave: str) -> Reglas:
    """Con qué reglas liquida una casa. ValueError si no es una del catálogo donde se apuesta."""
    return Reglas(_del_catalogo(clave))


def formato_momio(clave: str) -> str:
    """En qué formato publica sus momios. DatoNoEncontrado si no se sabe."""
    casa = _del_catalogo(clave)
    if casa.formato_momio is None:
        raise DatoNoEncontrado(casa, "formato_momio")
    return casa.formato_momio


# Al importar: un perfil o una casa que no existe detiene el arranque, no la primera consulta.
perfil_activo()
habilitadas(config.cargar_casas(config.RUTA_CASAS), _entorno())
