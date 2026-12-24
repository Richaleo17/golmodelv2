"""V2 → V3 en la ruta en vivo: sustituye la probabilidad de parlay por producto (`math.prod`, independencia) por la
probabilidad conjunta REAL de `motor/dependencia.py`, vía `motor/tickets.py` y el auditor `cerebro2/`.

Este módulo ORQUESTA, no calcula: lee candidatas (`integracion.candidatas`), llama a `tickets.generar_tickets` (que usa
`dependencia.py`) y a `cerebro2.riesgo.evaluar`, y devuelve la decisión. NO hay ninguna ruta de respaldo a independencia:
si `dependencia.py` o `tickets.py` fallan, el resultado es ABSTENCIÓN con el error registrado (nunca un ticket calculado
con el producto de probabilidades).

Mientras `dependencia.modo_ancho` diga `sombra`, la decisión se repite con la versión 2 de la conjunta (`motor/dependencia_v2.py`) y el resultado se guarda al
lado, en `payload.sombra_ancho`. No interviene en la decisión (docs/operacion.md §19).

`modo_experimental` sale de la config (hoy true: q, σ_g y c_seg sin validar con OOS real) y nunca se apaga aquí: el
candado `calibrado_con == 'oos_real'` vive en `tickets.py`.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime

from golmodel.backtest.calibracion_tickets import VersionCalibradorTickets
from golmodel.cerebro2 import persistencia, riesgo
from golmodel.cerebro2.benchmark_mercado import MercadoPierna
from golmodel.cerebro2.decision import Veredicto
from golmodel.config import hash_config
from golmodel.integracion import almacen_calibradores as almacen
from golmodel.integracion import beta as modo_beta
from golmodel.integracion.candidatas import ResultadoCandidatas, construir_candidatas
from golmodel.modelos.mercados import GRUPO_DE, GRUPOS
from golmodel.motor import dependencia_v2 as dv2
from golmodel.motor import tickets as tk
from golmodel.servicios.prediccion import vigente

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DecisionV3:
    dia: date
    ahora: datetime
    candidatas: ResultadoCandidatas
    salida: tk.SalidaTickets | None      # None solo si tickets/dependencia fallaron (ver `error`)
    veredicto: Veredicto | None          # None si hubo ABSTENCIÓN (no hay ticket que auditar)
    error: str | None                    # "Tipo: mensaje" si algo falló: la decisión es ABSTENCIÓN, nunca independencia
    beta: dict | None = None             # modo «Operativo (Beta)»: {'solicitado','efectivo',...} (ver integracion/beta.py); None si no se evaluó
    sombra: dict | None = None           # lo que daría la versión 2 (ver `comparar_ancho`); None si ya es la que decide

    @property
    def estado(self) -> str:
        """Estado FINAL para el usuario: el del auditor si hay ticket; si no, ABSTENCION."""
        if self.veredicto is not None:
            return self.veredicto.estado
        return "ABSTENCION"

    @property
    def ticket(self):
        return None if self.salida is None else self.salida.ticket


def version_provisional(cfg_v3: dict, ahora: datetime) -> VersionCalibradorTickets:
    """Versión SIN calibrar (config `calibracion_tickets.version_provisional`). Nunca 'sinteticos' ni 'oos_real'."""
    ct, vp = cfg_v3["calibracion_tickets"], cfg_v3["calibracion_tickets"]["version_provisional"]
    return VersionCalibradorTickets(
        datos_hasta=ahora, config_hash=hash_config(ct), n_draws=int(cfg_v3["dependencia"]["n_draws"]), semilla=0,
        metodo="provisional_sin_calibrar", segmentos_calibrados=[], segmentos_fallback=[],
        c_global=float(vp["c_global"]), sigma_liga=vp.get("sigma_liga", 0.0), sigma_g=float(vp.get("sigma_g", 0.0)),
        calibrado_con="no_calibrado")


def resolver_version(conn, ahora: datetime, cfg_v3: dict) -> VersionCalibradorTickets:
    """La última versión VÁLIDA del backtest OOS (oos_real + gates_ok, creada <= ahora) o, si no hay, la provisional (no_calibrado).
    Con la versión 2 activa, primero la que se ajustó para ella."""
    guardada = (almacen.cargar_ultima_en_sombra(conn, ahora) if dv2.activa(cfg_v3) else None) or almacen.cargar_ultima_valida(conn, ahora)
    return guardada[1] if guardada else version_provisional(cfg_v3, ahora)


def mercado_de_candidatas(conn, candidatas, ahora: datetime, cfg_v2: dict, cfg_v3: dict) -> dict:
    """{(partido_id, selecciones): MercadoPierna} con cuotas CRUDAS de las casas elegibles, as-of `ahora`, vigentes.
    Solo piernas simples de grupos exhaustivos: las demás quedan fuera y Cerebro 2 las marca `no_auditable` (no se inventa)."""
    casas = list(cfg_v3["cerebro2"]["consenso_mercado"]["casas_elegibles"])
    ids = sorted({c.partido_id for c in candidatas})
    if not ids:
        return {}
    filas = conn.execute("""
        SELECT DISTINCT ON (q.partido_id, q.casa_id, q.seleccion) q.partido_id, c.clave AS casa, q.seleccion, q.cuota,
               q.capturada_en, p.inicio
        FROM cuotas q JOIN casas_apuestas c ON c.id = q.casa_id JOIN partidos p ON p.id = q.partido_id
        WHERE q.partido_id = ANY(%s) AND q.tipo IN ('apertura','actual') AND q.capturada_en <= %s AND c.clave = ANY(%s)
        ORDER BY q.partido_id, q.casa_id, q.seleccion, q.capturada_en DESC, q.id DESC""", (ids, ahora, casas)).fetchall()
    por_partido: dict[int, dict[str, dict[str, float]]] = {}
    for f in filas:
        if vigente(f["capturada_en"], f["inicio"], ahora, cfg_v2):
            por_partido.setdefault(f["partido_id"], {}).setdefault(f["casa"], {})[f["seleccion"]] = float(f["cuota"])
    out = {}
    for c in candidatas:
        if len(c.selecciones) != 1 or GRUPO_DE.get(c.selecciones[0]) not in GRUPOS:
            continue
        grupo = set(GRUPOS[GRUPO_DE[c.selecciones[0]]])
        cuotas = {casa: {s: q for s, q in d.items() if s in grupo} for casa, d in por_partido.get(c.partido_id, {}).items()}
        out[(c.partido_id, tuple(c.selecciones))] = MercadoPierna(cuotas_por_casa=cuotas, casas_esperadas=tuple(casas))
    return out


def decidir(candidatas, mercado: dict, version_cal: VersionCalibradorTickets, cfg_v3: dict, *, semilla: int,
            ahora: datetime, cache=None, en_sombra: bool = False) -> tuple[tk.SalidaTickets | None, Veredicto | None, str | None]:
    """Núcleo puro (sin BD): tickets.py (con dependencia.py) → Cerebro 2. Cualquier fallo ⇒ (None, None, error): ABSTENCIÓN.
    `en_sombra` solo cambia lo que dice el log si falla: el ticket del día no se toca."""
    try:
        modo, cfg_tickets, _ = modo_beta.resolver(cfg_v3, version_cal)          # sin Beta: modo_experimental de la config, cfg intacta
        salida = tk.generar_tickets(list(candidatas), version_cal, cfg_tickets,
                                    modo_experimental=modo, semilla=semilla,
                                    ahora=ahora, cache=cache)
    except Exception as e:                       # noqa: BLE001 — fail-closed: NO se cae a independencia
        log.error("%s: %s: %s", "la comparación en sombra del ancho falló; el ticket del día no cambia" if en_sombra
                  else "tickets/dependencia fallaron; ABSTENCIÓN (sin respaldo a independencia)", type(e).__name__, e)
        return None, None, f"{type(e).__name__}: {e}"
    if salida.ticket is None:
        return salida, None, None
    return salida, riesgo.evaluar(salida, mercado, cfg_v3), None


def version_en_sombra(conn, ahora: datetime, version_hoy: VersionCalibradorTickets) -> VersionCalibradorTickets:
    """La que se ajustó para la versión 2 de la conjunta. Mientras no haya una, la de hoy: la comparación mide solo el cambio de cálculo."""
    guardada = almacen.cargar_ultima_en_sombra(conn, ahora)
    return guardada[1] if guardada else version_hoy


def anotar_sombra(que: str, **datos) -> None:
    """Boletos y soñadoras no se guardan en la base; su comparación queda en el log, en una línea."""
    log.warning("sombra_ancho %s %s", que, json.dumps(datos))


def comparar_ancho(conn, candidatas, mercado: dict, salida: tk.SalidaTickets | None, version_hoy: VersionCalibradorTickets, cfg_v3: dict, *, semilla: int,
                   ahora: datetime) -> dict | None:
    """La misma decisión con la versión 2 de la conjunta, para guardarla junto a la de hoy: el ticket que saldría y, por pierna, la cota de cada una.
    None si la versión 2 ya es la que decide. Un fallo aquí queda escrito y no toca la decisión de hoy."""
    if dv2.activa(cfg_v3):
        return None
    try:
        cfg = dv2.en_activo(cfg_v3)
        version = version_en_sombra(conn, ahora, version_hoy)
        minimo = cfg["dependencia"]["peso_min"]
        con_peso = [c for c in candidatas if min(c.peso_efectivo_local, c.peso_efectivo_visitante) >= minimo]
        nueva, veredicto, error = decidir(con_peso, mercado, version, cfg, semilla=semilla, ahora=ahora, en_sombra=True)
        if nueva is None:
            return {"error": error}
        antes, despues = ({} if s is None else s.diagnostico["cotas"] for s in (salida, nueva))
        t = nueva.ticket
        datos = {"version_dependencia": nueva.auditoria.version_dependencia, "version_incertidumbre": nueva.auditoria.version_incertidumbre,
                "version_calibracion_tickets": nueva.auditoria.version_calibracion_tickets, "c_global": version.c_global, "c_global_hoy": version_hoy.c_global,
                "sin_peso_efectivo": sorted({c.partido_id for c in candidatas} - {c.partido_id for c in con_peso}),
                "estado": "ABSTENCION" if veredicto is None else veredicto.estado, "motivo": nueva.auditoria.motivo_abstencion,
                "n_piernas_elegibles": nueva.auditoria.n_piernas_elegibles,
                "ticket": None if t is None else {k: getattr(t, k) for k in ("tipo", "n", "p_media", "p_conservadora", "cuota_combinada", "ev_cons", "ic_rel", "lift", "stake_u")}
                | {"piernas": [[p.partido_id, list(p.selecciones)] for p in t.piernas]},
                "piernas": [{"partido_id": c.partido_id, "selecciones": list(c.selecciones), "cuota": c.cuota, "p": (antes.get(k) or despues.get(k))[0],
                             "p_conservadora_hoy": antes[k][1] if k in antes else None, "p_conservadora": despues[k][1] if k in despues else None}
                            for c in candidatas if (k := (c.partido_id, tuple(c.selecciones))) in antes or k in despues]}
        return json.loads(json.dumps(datos, allow_nan=False))                    # lo que la base no pueda guardar falla aquí, no al guardar la decisión de hoy
    except Exception as e:                       # noqa: BLE001 — la comparación nunca tira la decisión que se muestra
        log.error("la comparación en sombra del ancho falló; el ticket del día no cambia: %s: %s", type(e).__name__, e)
        return {"error": f"{type(e).__name__}: {e}"}


def generar_decision_v3(conn, dia: date, ahora: datetime, cfg_v2: dict, cfg_v3: dict, *, version_cal=None,
                        semilla: int | None = None, registro_calibradores: dict | None = None, cache=None,
                        viejas: set[int] | None = None) -> DecisionV3:
    """Lee la BD as-of `ahora`, genera el ticket del día con probabilidad conjunta real y lo audita (Cerebro 2).
    Determinista: mismo estado de BD + mismos argumentos ⇒ misma decisión."""
    cands = construir_candidatas(conn, dia, ahora, cfg_v2, cfg_v3, registro_calibradores, viejas)
    version_cal = version_cal or resolver_version(conn, ahora, cfg_v3)
    semilla = int(dia.strftime("%Y%m%d")) if semilla is None else int(semilla)
    mercado = mercado_de_candidatas(conn, cands.candidatas, ahora, cfg_v2, cfg_v3)
    salida, veredicto, error = decidir(cands.candidatas, mercado, version_cal, cfg_v3, semilla=semilla, ahora=ahora, cache=cache)
    sombra = comparar_ancho(conn, cands.candidatas, mercado, salida, version_cal, cfg_v3, semilla=semilla, ahora=ahora)
    return DecisionV3(dia, ahora, cands, salida, veredicto, error, modo_beta.resolver(cfg_v3, version_cal)[2], sombra)


def persistir(conn, d: DecisionV3, exposicion: dict | None = None, en_juego: list[int] | None = None) -> dict:
    """Guarda en auditoria_decisiones / evaluaciones_riesgo (migración 004). Falla en voz alta si no está aplicada.
    `exposicion` (solo de un ticket apostable): el stake que le tocó dentro del tope diario y su nota (`prediccion._lugar_en_el_tope`).
    `en_juego` (solo si el día ya tuvo un ticket con stake): los ids de las decisiones cuyos tickets siguen en el tope después de esta."""
    ids = {}
    if d.salida is not None:
        extra = {"dia": d.dia.isoformat()}
        if d.beta and d.beta.get("solicitado"):                  # sello BETA + banner en auditoria_decisiones.payload (también si no surtió efecto: queda el motivo)
            extra["beta"] = d.beta
        if d.sombra is not None:
            extra["sombra_ancho"] = d.sombra
        if exposicion is not None:
            extra["exposicion"] = exposicion
        if en_juego is not None:
            extra["en_juego"] = en_juego
        ids["tickets"] = persistencia.guardar_decision_tickets(conn, d.salida, payload_extra=extra)
        if d.veredicto is not None:
            ids["cerebro2"] = persistencia.guardar_veredicto(conn, d.veredicto)
    return ids
