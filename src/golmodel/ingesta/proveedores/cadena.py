"""Cadenas de proveedores con respaldo automático.

Regla central de precisión: un sustituto se usa automáticamente solo si
entrega el MISMO dato (`equivalente=True`). Si no es equivalente, el
resultado sale con Calidad.DEGRADADA y avisos. Esa calidad solo la lee quien
guarda el dato: un marcador DEGRADADA queda sin confirmar y un horario
DEGRADADA no mueve el que ya estaba; en cuotas solo queda en el resumen de la
etapa. El motor de valor no la lee: decide el umbral con las cuotas guardadas
(si está la casa de referencia) y con α. Para xG, la cadena ni siquiera se
puede construir con proveedores de otra familia de xG: mezclar modelos de xG
distintos sesga los ratings sin que se note.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from golmodel.ingesta.proveedores.base import (
    ErrorFormato,
    ErrorPermanente,
    ErrorPlan,
    ErrorProveedor,
    Incompletos,
    Proveedor,
    SinPresupuesto,
    no_se_entendio,
)
from golmodel.ingesta.proveedores.presupuesto import Presupuesto
from golmodel.ingesta.tipos import Calidad, Capacidad, Solicitud, adaptar_nombres

log = logging.getLogger(__name__)

# Un validador revisa los datos y devuelve avisos; si alguno empieza con
# "DEGRADA:", el resultado baja a Calidad.DEGRADADA.
Validador = Callable[[list[Any]], list[str]]


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


# Lo que se le pidió a un proveedor: qué dato, de qué liga y, si es de unos partidos, sus identificadores.
Ambito = tuple[str, str, str]


def _ambito(proveedor: str, s: Solicitud) -> Ambito:
    """Los partidos y sus marcadores son la misma consulta: la que no sirvió para unos no se vuelve a pagar para los otros."""
    cap = Capacidad.FIXTURES if s.capacidad is Capacidad.RESULTADOS else s.capacidad
    return cap.value, s.liga, s.ids_partido.get(proveedor, "")


def _solo_lo_pedido(error: ErrorProveedor) -> bool:
    """¿Falló lo que se pidió (404, formato), y no el proveedor?"""
    return isinstance(error, ErrorPermanente) and not isinstance(error, ErrorPlan)


@dataclass
class Interruptor:
    """Freno por proveedor. Las fallas de red seguidas y los errores de plan o de llave pausan al proveedor completo; otro error permanente (404,
    formato) solo pausa lo que se pidió (`Ambito`), y poco: una respuesta rara no deja a una liga un día sin datos."""

    fallos_para_abrir: int = 3
    espera_transitorio: timedelta = timedelta(minutes=15)
    espera_permanente: timedelta = timedelta(hours=24)
    reloj: Callable[[], datetime] = _ahora
    _fallos: dict[str, int] = field(default_factory=dict)
    _abierto_hasta: dict[str, datetime] = field(default_factory=dict)
    _motivo: dict[str, str] = field(default_factory=dict)
    _pausas: dict[tuple[str, Ambito], tuple[datetime, str]] = field(default_factory=dict)      # hasta cuándo y por qué
    _de_plan: set[str] = field(default_factory=set)         # en pausa porque el plan o la llave no alcanzan

    def disponible(self, proveedor: str, ambito: Ambito | None = None) -> bool:
        ahora = self.reloj()
        hasta, pausa = self._abierto_hasta.get(proveedor), self._pausas.get((proveedor, ambito)) if ambito else None
        return (hasta is None or ahora >= hasta) and (pausa is None or ahora >= pausa[0])

    def por_plan(self, proveedor: str) -> bool:
        return proveedor in self._de_plan and not self.disponible(proveedor)

    def exito(self, proveedor: str, ambito: Ambito | None = None) -> None:
        self._fallos.pop(proveedor, None)
        self._abierto_hasta.pop(proveedor, None)
        if ambito:
            self._pausas.pop((proveedor, ambito), None)

    def falla(self, proveedor: str, error: ErrorProveedor, ambito: Ambito | None = None) -> None:
        if ambito and _solo_lo_pedido(error):
            ahora = self.reloj()
            self._pausas = {k: v for k, v in self._pausas.items() if ahora < v[0]}             # las vencidas no se acumulan
            self._pausas[(proveedor, ambito)] = ahora + self.espera_transitorio, str(error)
            return
        self._motivo[proveedor] = str(error)
        self._de_plan.discard(proveedor)
        if isinstance(error, ErrorPermanente):
            self._de_plan.add(proveedor)
            self._abierto_hasta[proveedor] = self.reloj() + self.espera_permanente
            return
        n = self._fallos.get(proveedor, 0) + 1
        self._fallos[proveedor] = n
        if n >= self.fallos_para_abrir:
            self._abierto_hasta[proveedor] = self.reloj() + self.espera_transitorio
            del self._fallos[proveedor]                     # al terminar la pausa se cuenta de nuevo

    def estado(self) -> dict[str, dict]:
        """Lo que está en pausa: hasta cuándo y por qué (último error). «odds_api», o «odds_api (cuotas EPL)» si solo es eso."""
        ahora = self.reloj()
        parciales = {f"{p} ({cap} {liga})": {"hasta": h.isoformat(), "motivo": m} for (p, (cap, liga, _)), (h, m) in self._pausas.items() if ahora < h}
        return parciales | {p: {"hasta": h.isoformat(), "motivo": self._motivo.get(p, "")}
                            for p, h in self._abierto_hasta.items() if ahora < h}


@dataclass(frozen=True)
class Eslabon:
    proveedor: Proveedor
    equivalente: bool = True        # ¿entrega el mismo dato que el principal?
    nota: str = ""                  # se muestra en la UI cuando se usa


@dataclass
class Intento:
    proveedor: str
    resultado: str                  # 'ok','vacio','error','omitido_liga','omitido_interruptor','sin_presupuesto'
    detalle: str = ""
    formato: bool = False           # contestó, pero no se entendió
    plan: bool = False              # el plan o la llave no alcanzan: repetirlo hoy no sirve


@dataclass
class ResultadoCadena:
    capacidad: Capacidad
    datos: list[Any]
    calidad: Calidad
    proveedor: str | None
    intentos: list[Intento]
    avisos: list[str]

    @property
    def requiere_manual(self) -> bool:
        return self.calidad is Calidad.SIN_DATOS

    @property
    def mal_formada(self) -> bool:
        """No hay datos porque una respuesta no se entendió. No es lo mismo que «no hay»: hay que revisar el parser."""
        return self.calidad is Calidad.SIN_DATOS and any(i.formato for i in self.intentos)

    @property
    def sin_respuesta(self) -> bool:
        """No hay datos y nadie contestó: todos fallaron, están en pausa o sin presupuesto. Si uno dijo «no hay», eso es una respuesta."""
        como = {i.resultado for i in self.intentos} - {"omitido_liga"}
        return self.calidad is Calidad.SIN_DATOS and bool(como) and "vacio" not in como

    @property
    def por_plan(self) -> bool:
        """Nadie contestó, y solo porque el plan o la llave no alcanzan."""
        return self.sin_respuesta and all(i.plan for i in self.intentos if i.resultado != "omitido_liga")

    @property
    def falla(self) -> str | None:
        """Por qué no se sabe lo que se pidió. None si se obtuvo o si contestaron que no hay."""
        return "no se entendió la respuesta de su proveedor" if self.mal_formada else "ningún proveedor contestó" if self.sin_respuesta else None


class Cadena:
    def __init__(
        self,
        capacidad: Capacidad,
        eslabones: Sequence[Eslabon],
        *,
        interruptor: Interruptor,
        presupuestos: dict[str, Presupuesto] | None = None,
        validador: Validador | None = None,
        familia_xg: str | None = None,
    ):
        if not eslabones:
            raise ValueError("Una cadena necesita al menos un proveedor")
        for e in eslabones:
            if capacidad not in e.proveedor.capacidades:
                raise ValueError(f"{e.proveedor.nombre} no ofrece {capacidad.value}")
        if capacidad in (Capacidad.XG, Capacidad.XG_JUGADORES):
            if familia_xg is None:
                raise ValueError("Una cadena de xG debe declarar la familia_xg del modelo")
            ajenos = [e.proveedor.nombre for e in eslabones if e.proveedor.familia_xg != familia_xg]
            if ajenos:
                raise ValueError(
                    f"Proveedores {ajenos} no son de la familia de xG '{familia_xg}'. "
                    "Mezclar familias de xG sesga los ratings; cambiar de familia exige "
                    "reingerir el histórico y recalibrar (ver docs/proveedores.md)."
                )
        self.capacidad = capacidad
        self.eslabones = list(eslabones)
        self.interruptor = interruptor
        self.presupuestos = presupuestos or {}
        self.validador = validador

    def costo_estimado(self, solicitud: Solicitud) -> dict[str, int]:
        """Costo del primer proveedor que se intentaría (lo que muestra la UI antes del botón)."""
        for e in self.eslabones:
            p = e.proveedor
            if p.cubre(solicitud) and self.interruptor.disponible(p.nombre, _ambito(p.nombre, solicitud)):
                return {p.presupuesto: p.costo_estimado(solicitud)} if p.presupuesto else {}
        return {}

    def obtener(self, solicitud: Solicitud, *, menos: Collection[str] = ()) -> ResultadoCadena:
        """menos: proveedores que acaban de fallar con esta misma consulta y no se vuelven a pagar."""
        if solicitud.capacidad is not self.capacidad:
            raise ValueError(f"Solicitud de {solicitud.capacidad} en cadena de {self.capacidad}")
        intentos: list[Intento] = []
        avisos: list[str] = []
        for i, e in enumerate(self.eslabones):
            p, ambito = e.proveedor, _ambito(e.proveedor.nombre, solicitud)
            if not p.cubre(solicitud):
                intentos.append(Intento(p.nombre, "omitido_liga"))
                continue
            if p.nombre in menos or not self.interruptor.disponible(p.nombre, ambito):
                intentos.append(Intento(p.nombre, "omitido_interruptor", plan=self.interruptor.por_plan(p.nombre)))
                continue
            pres = self.presupuestos.get(p.presupuesto) if p.presupuesto else None
            costo = p.costo_estimado(solicitud)
            if pres is not None and not pres.puede_gastar(costo, para_cierre=solicitud.para_cierre):
                intentos.append(Intento(p.nombre, "sin_presupuesto", f"costo {costo}, quedan {pres.restante}"))
                continue
            try:
                crudos = p.obtener(solicitud)
                datos = adaptar_nombres(solicitud.liga, crudos)
            except SinPresupuesto as err:
                intentos.append(Intento(p.nombre, "sin_presupuesto", str(err)))
                continue
            except Exception as e_:                         # noqa: BLE001 — una respuesta que el parser no esperaba también pasa al respaldo
                err = e_ if isinstance(e_, ErrorProveedor) else no_se_entendio(p.nombre, e_)
                if not (solicitud.para_cierre and _solo_lo_pedido(err)):      # un cierre tiene minutos y su propio tope de intentos: la pausa lo perdía
                    self.interruptor.falla(p.nombre, err, ambito)
                intentos.append(Intento(p.nombre, "error", str(err), formato=isinstance(err, ErrorFormato), plan=isinstance(err, ErrorPlan)))
                log.warning("Proveedor %s falló para %s: %s", p.nombre, self.capacidad.value, err)
                continue
            self.interruptor.exito(p.nombre, ambito)
            if isinstance(crudos, Incompletos):
                avisos.append(crudos.aviso)
            if not datos and self.capacidad not in p.vacio_valido:
                intentos.append(Intento(p.nombre, "vacio"))
                continue
            intentos.append(Intento(p.nombre, "ok", f"{len(datos)} registros"))

            calidad = Calidad.DEGRADADA if not e.equivalente else Calidad.OPTIMA if i == 0 else Calidad.SUSTITUTO_EQUIVALENTE
            if i > 0:
                avisos.append(f"Se usó {p.nombre} como respaldo. {e.nota}".strip())
            if self.validador:
                for aviso in self.validador(datos):
                    if aviso.startswith("DEGRADA:"):
                        calidad = Calidad.DEGRADADA
                        aviso = aviso.removeprefix("DEGRADA:").strip()
                    avisos.append(aviso)
            return ResultadoCadena(self.capacidad, datos, calidad, p.nombre, intentos, avisos)

        avisos.append(f"Ningún proveedor entregó {self.capacidad.value} para {solicitud.liga}.")
        return ResultadoCadena(self.capacidad, [], Calidad.SIN_DATOS, None, intentos, avisos)


def validador_casa_referencia(casa_referencia: str) -> Validador:
    """Para cuotas: si falta la casa de referencia, p_mercado será un consenso y no la referencia."""

    def _validar(datos: list[Any]) -> list[str]:
        casas = {getattr(c, "casa", None) for c in datos}
        if casa_referencia not in casas:
            return [f"DEGRADA: sin cuotas de {casa_referencia}; p_mercado = mediana sin margen "
                    "de las casas disponibles y α queda como no calibrado."]
        return []

    return _validar
