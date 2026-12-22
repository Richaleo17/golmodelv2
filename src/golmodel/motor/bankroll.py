"""Gestión de banca: Kelly fraccional, topes y exposición diaria.

[Literatura] Kelly (1956): f* = (b·p − q) / b, b = cuota − 1.
Con push (AH entero): maximizar p_g·log(1+f·b) + p_p·log(1−f) da
f* = (b·p_g − p_p) / (b·(p_g + p_p)).
[Diseño] Fracciones, topes y límite diario vienen de config.yaml.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from golmodel.casas import PerfilImpuestos
from golmodel.motor.valor import cuota_neta


def _validar(cuota: float, *probabilidades: float) -> None:
    """ValueError si la cuota no es finita y mayor que 1 o si una probabilidad no está en (0, 1). Un dato así no dice que falte valor
    (eso es f* <= 0): dice que no se puede calcular, y quien llama decide qué hacer. Con NaN las dos comparaciones son falsas."""
    if not 1.0 < cuota < math.inf:
        raise ValueError(f"cuota={cuota} inválida")
    if not all(0.0 < p < 1.0 for p in probabilidades):
        raise ValueError(f"probabilidad fuera de (0, 1): {probabilidades}")


def kelly(p: float, cuota: float) -> float:
    _validar(cuota, p)
    b = cuota - 1.0
    return (b * p - (1.0 - p)) / b


def kelly_push(p_gana: float, p_pierde: float, cuota: float) -> float:
    _validar(cuota, p_gana, p_pierde)
    if p_gana + p_pierde > 1.0 + 1e-9:
        raise ValueError(f"p_gana + p_pierde = {p_gana + p_pierde} pasa de 1")
    b = cuota - 1.0
    return (b * p_gana - p_pierde) / (b * (p_gana + p_pierde))


def kelly_neto(p_gana: float, cuota: float, perfil: PerfilImpuestos, *, p_pierde: float | None = None) -> float:
    """f* con lo que de verdad se cobra. Recibe la cuota BRUTA de la casa. 0 si ni ganando se recupera lo apostado (cuota neta de 1 o
    menos): el dato es válido, pero no hay apuesta. ValueError si la cuota o las probabilidades no son válidas."""
    probabilidades = (p_gana,) if p_pierde is None else (p_gana, p_pierde)
    _validar(cuota, *probabilidades)
    if sum(probabilidades) > 1.0 + 1e-9:
        raise ValueError(f"p_gana + p_pierde = {sum(probabilidades)} pasa de 1")
    neta = cuota_neta(cuota, perfil)
    if neta <= 1.0:
        return 0.0
    return kelly(p_gana, neta) if p_pierde is None else kelly_push(p_gana, p_pierde, neta)


def log_crecimiento(p: float, cuota: float, f: float) -> float:
    """E[log(1 + retorno)] apostando la fracción f de la banca."""
    if f <= 0:
        return 0.0
    if f >= 1:
        return -math.inf
    return p * math.log1p(f * (cuota - 1.0)) + (1.0 - p) * math.log1p(-f)


def log_crecimiento_push(p_gana: float, p_pierde: float, cuota: float, f: float) -> float:
    if f <= 0:
        return 0.0
    return p_gana * math.log1p(f * (cuota - 1.0)) + p_pierde * math.log1p(-f)


def log_crecimiento_neto(p_gana: float, cuota: float, f: float, perfil: PerfilImpuestos, *, p_pierde: float | None = None) -> float:
    """El crecimiento con lo que de verdad se cobra. Recibe la cuota BRUTA de la casa, como `kelly_neto`."""
    neta = cuota_neta(cuota, perfil)
    return log_crecimiento(p_gana, neta, f) if p_pierde is None else log_crecimiento_push(p_gana, p_pierde, neta, f)


def stake_u(f_estrella: float, *, fraccion: float, max_u: float, unidad_pct: float) -> float:
    """Stake en unidades (1u = unidad_pct de la banca). 0 si f* <= 0; ValueError si f* no es un número finito."""
    if not math.isfinite(f_estrella):
        raise ValueError(f"f*={f_estrella} inválida")
    if f_estrella <= 0:
        return 0.0
    return round(min(fraccion * f_estrella / unidad_pct, max_u), 3)


@dataclass
class Apuesta:
    id: str
    tipo: str                       # 'simple' | 'parlay'
    partidos: frozenset[int]
    stake_u: float
    log_crec: float                 # con el stake propuesto
    stake_final_u: float = 0.0
    nota: str = ""
    entera: bool = False            # no se recorta: cabe completa o queda sin stake


@dataclass
class Asignacion:
    apuestas: list[Apuesta]
    exposicion_u: float
    excluidas: list[Apuesta] = field(default_factory=list)


def asignar_exposicion(apuestas: list[Apuesta], *, max_diaria_u: float,
                       max_simples_por_partido: int = 1) -> Asignacion:
    """Llena el límite diario en orden de crecimiento logarítmico; la última se recorta, salvo una `entera`, que cabe completa o no entra.

    Simples y parlays comparten el límite. Un partido que aparece en varias
    apuestas cuenta en cada una (exposición correlacionada).

    El límite se lleva en milésimas de unidad, como se guarda el stake: ninguna apuesta se acepta con stake 0. Sin un límite
    que sea un número, o con un stake que no lo sea, no se asigna nada.
    """
    max_diaria_u = round(max_diaria_u, 3) if math.isfinite(max_diaria_u) else 0.0
    restante = max_diaria_u
    simples_por_partido: dict[int, int] = {}
    aceptadas, excluidas = [], []
    validas = []
    for a in apuestas:
        if math.isfinite(a.stake_u) and not math.isnan(a.log_crec):
            validas.append(a)
        else:
            a.nota = "stake no válido"
            excluidas.append(a)
    for a in sorted(validas, key=lambda x: x.log_crec, reverse=True):
        if round(a.stake_u, 3) <= 0:
            a.nota = "sin stake (f* <= 0)"
            excluidas.append(a)
            continue
        if a.tipo == "simple":
            (pid,) = tuple(a.partidos)
            if simples_por_partido.get(pid, 0) >= max_simples_por_partido:
                a.nota = "ya hay una simple con stake en este partido"
                excluidas.append(a)
                continue
        if restante <= 0:
            a.nota = "límite diario alcanzado"
            excluidas.append(a)
            continue
        if a.entera and round(a.stake_u, 3) > restante:
            a.nota = f"no cabe en el límite diario ({a.stake_u} > {restante})"
            excluidas.append(a)
            continue
        a.stake_final_u = round(min(a.stake_u, restante), 3)
        if a.stake_final_u < a.stake_u:
            a.nota = f"recortada por límite diario ({a.stake_u} -> {a.stake_final_u})"
        restante = round(restante - a.stake_final_u, 3)
        if a.tipo == "simple":
            simples_por_partido[pid] = simples_por_partido.get(pid, 0) + 1
        aceptadas.append(a)
    return Asignacion(aceptadas, round(max_diaria_u - restante, 3), excluidas)
