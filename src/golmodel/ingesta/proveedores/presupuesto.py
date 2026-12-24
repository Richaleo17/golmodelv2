"""Presupuesto de requests/créditos por proveedor. La cuenta es la de la base (R17): la comparten todos los procesos y aquí solo hay una copia al día."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from golmodel import db, repositorio as repo
from golmodel.ingesta.proveedores.base import SinPresupuesto

# Con lo que se anota el final de una petición: lo que costó, el estado HTTP y lo que el proveedor dice que queda.
Anotar = Callable[[int, int | None, int | None], None]


# Por periodo, las columnas de `repositorio.consumo_actual`: lo gastado, lo que el proveedor dice que queda y lo que salió y no contestó. En «dia_local»
# (Anthropic) no hay contador del proveedor que aclare qué cobró: todo lo que salió cuenta hasta el otro día, y no hay peticiones de prueba.
CUENTAS = {"dia": ("hoy_utc", "reportado_hoy", "mudas_hoy"), "mes": ("mes_utc", "reportado_mes", "mudas_mes"), "dia_local": ("hoy_local", None, None)}


@dataclass
class Presupuesto:
    nombre: str
    limite: int                 # por periodo
    periodo: str                # una de las claves de CUENTAS
    reserva: int = 0            # unidades que solo puede usar el snapshot de cierre
    usado: int = 0              # sale de llamadas_api (`sincronizar`)
    restante_reportado: int | None = None   # lo que dice el proveedor en sus headers
    negadas: int = 0            # peticiones que no salieron porque no cabían
    a_ciegas: int = 0           # lo que gastaron los cierres y los demás procesos todavía no pueden ver en la cuenta
    sin_respuesta: int = 0      # la parte de `usado` que salió y nadie contestó, desde la última vez que el proveedor contestó
    vuelta: object = field(default_factory=object, repr=False, compare=False)        # hace de corrida fuera de una: cambia con cada `sincronizar`
    ya_pregunto: object = None  # la corrida (o la vuelta) que ya hizo una petición y no obtuvo nada útil

    @property
    def restante(self) -> int:
        propio = self.limite - self.usado
        # Si el proveedor reporta su propio contador, gana el más pesimista.
        if self.restante_reportado is not None:
            return min(propio, self.restante_reportado)
        return propio

    def _corrida(self) -> object:
        return repo.EJECUCION_ACTUAL.get() or self.vuelta

    def _cabe(self, costo: int, para_cierre: bool) -> bool:
        return costo <= (self.restante if para_cierre else self.restante - self.reserva)

    def puede_gastar(self, costo: int, *, para_cierre: bool = False) -> bool:
        """Lo general cabe antes de la reserva. Si no cabe solo por lo que el proveedor no contestó, cada corrida puede hacerle una petición de prueba:
        si nadie le pregunta, nunca se sabe que volvió."""
        prueba = not para_cierre and self.ya_pregunto != self._corrida() and self._cabe(costo - self.sin_respuesta, False)
        return self._cabe(costo, para_cierre) or prueba

    def exigir(self, costo: int, *, para_cierre: bool = False) -> None:
        if not self.puede_gastar(costo, para_cierre=para_cierre):
            raise self._negar(f"costo {costo}, quedan {self.restante}" + ("" if para_cierre else f" y {self.reserva} son de los cierres"))

    def _exigir_a_ciegas(self, costo: int) -> None:
        """Entre una mirada a la cuenta y la siguiente, los cierres gastan a lo más su reserva, y nunca más de lo que quedaba en la última. Cabe en el
        plan porque nadie más la toca: lo general se detiene antes de ella, y los cierres los toma un solo proceso a la vez."""
        self.exigir(costo, para_cierre=True)
        if self.a_ciegas + costo > self.reserva:
            raise self._negar(f"costo {costo}; sin ver la cuenta ya se usaron {self.a_ciegas} de los {self.reserva} de los cierres")
        self.a_ciegas += costo

    def _negar(self, motivo: str) -> SinPresupuesto:
        self.negadas += 1
        return SinPresupuesto(self.nombre, motivo)

    def registrar(self, costo: int, restante_reportado: int | None = None) -> None:
        """Lo gastado. Mientras el proveedor no diga cuánto queda, se le descuenta a lo último que dijo."""
        self.usado += costo
        if restante_reportado is not None:
            self.restante_reportado = restante_reportado
        elif self.restante_reportado is not None:
            self.restante_reportado -= costo

    def _contesto(self) -> None:
        """Contestó (`repositorio.contesto`) o dijo cuánto queda: lo que antes no contestó deja de contar. Si lo cobró, su contador ya lo trae descontado."""
        self.registrar(-self.sin_respuesta)
        self.sin_respuesta = 0

    def apartar(self, registrar: Callable[..., None], endpoint: str, costo: int, *, para_cierre: bool = False) -> Anotar:
        """Aparta lo que va a costar una petición antes de hacerla y devuelve con qué anotar lo que costó de verdad. `SinPresupuesto` si no cabe: la
        petición no se hace. Si `registrar` es el de la base, se aparta ahí, con la cuenta de todos los procesos; sin base no se gasta.

        Con la base viva y la cuenta ocupada, lo general espera a otra corrida; un cierre no puede: sale contra su reserva (`_exigir_a_ciegas`) y se
        anota al terminar.

        Una petición de prueba (`puede_gastar`) se aparta con 0 y así se queda si no trae nada útil: no les quita nada a los cierres."""
        fila, ciego, apartado = None, False, costo

        def exigir() -> int:
            self.exigir(costo, para_cierre=para_cierre)
            return costo if self._cabe(costo, para_cierre) else 0
        if costo and isinstance(registrar, repo.RegistradorApi):
            def revisar(consumo: dict) -> int:
                poner_al_dia(self, consumo)
                return exigir()
            fallo = ""
            try:
                fila = registrar.apartar(self.nombre, endpoint, costo, revisar)
                apartado = fila.costo
            except psycopg.Error as e:
                fallo, ciego = type(e).__name__, para_cierre and (isinstance(e, db.LA_CORTO_LA_BASE) or registrar.contesta())
            if ciego:
                self._exigir_a_ciegas(costo)
            elif fallo:
                error = self._negar(f"no se pudo ver en la base lo ya gastado ({fallo})")
                error.sin_cuenta = True
                raise error
        elif costo:
            apartado = exigir()
        self.registrar(apartado)

        def anotar(real: int, status: int | None, restante: int | None) -> None:
            util = restante is not None or repo.contesto(status)
            if apartado < costo and not util:
                real = 0
            if util:
                self._contesto()
            elif status is not None:
                self.ya_pregunto = self._corrida()
            self.sin_respuesta += real if status == 0 else 0
            self.registrar(real - apartado, restante)
            self.a_ciegas += real - costo if ciego else 0
            registrar(self.nombre, endpoint, real, status, restante, *([fila] if fila else []))
        return anotar


def poner_al_dia(p: Presupuesto, consumo: dict) -> None:
    """La cuenta de `repositorio.consumo_actual`. Lo que el proveedor dijo que quedaba en otro periodo no dice nada de este."""
    gastado, reportado, mudas = CUENTAS[p.periodo]
    p.usado = int(consumo[gastado] or 0)                     # NULL: sin consumo en el periodo
    p.restante_reportado = consumo.get(reportado)
    p.a_ciegas = int(consumo.get("en_cola") or 0)
    p.sin_respuesta = int(consumo.get(mudas) or 0)


def sincronizar(presupuestos: dict[str, Presupuesto], conn, registrador: repo.RegistradorApi | None = None) -> None:
    """Los presupuestos en memoria arrancan con lo ya gastado hoy/este mes: `llamadas_api` y lo que el registrador tiene sin escribir."""
    consumo = repo.consumo_actual(conn, registrador) if registrador else repo.consumo_actual(conn)
    for proveedor, c in consumo.items():
        if p := presupuestos.get(proveedor):
            poner_al_dia(p, c)
            p.vuelta = object()
