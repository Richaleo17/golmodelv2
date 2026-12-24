"""Combinada de un solo partido (SGP): probabilidad real de varias selecciones de goles, córners y props."""
from __future__ import annotations

import math
from datetime import datetime

from golmodel import repositorio as repo
from golmodel.config import cargar_v3
from golmodel.integracion import mercados_extendidos
from golmodel.modelos.incertidumbre import FactorSamplerJerarquico
from golmodel.motor import dependencia_mercados as dm


class ErrorSGP(Exception):
    """Error mostrable al usuario. `codigo` = estado HTTP sugerido."""

    def __init__(self, mensaje: str, codigo: int = 422):
        super().__init__(mensaje)
        self.codigo = codigo


def probabilidad(conn, cfg: dict, partido_id: int, selecciones: list[str], ahora: datetime) -> dict:
    """La conjunta con su dependencia (motor/dependencia_mercados.py), la que daría la independencia y la de cada selección sola."""
    try:
        m = mercados_extendidos.mercados_partido(conn, partido_id, cfg, ahora)
    except KeyError:
        raise ErrorSGP("partido no encontrado", 404)
    if m["partido_ext"] is None:
        raise ErrorSGP(" ".join(m["avisos"]) or "sin predicción", 409)
    p = repo.inicio_y_estado(conn, partido_id)
    if repo.ya_empezo(p["inicio"], ahora, p["estado"]):
        raise ErrorSGP("Ese partido ya empezó: su combinada ya no se calcula.", 409)
    cfg_v3 = {**cargar_v3(), "mercados_extendidos": {**cfg["mercados_extendidos"], "spearman_goles_corners": m.get("spearman", 0.0)}}
    try:
        r, marg = dm.probabilidad_conjunta([m["partido_ext"]], [dm.PiernaExt(partido_id, x) for x in selecciones],
                                           FactorSamplerJerarquico(), cfg_v3, semilla=partido_id)
    except dm.SinDependenciaMedida:
        raise ErrorSGP("El resultado y los córners de un equipo no se pueden combinar en el mismo partido: todavía no se mide cuánto se afectan. "
                       "Con los córners totales sí se puede.")
    except ValueError:
        raise ErrorSGP("No se puede calcular esa combinación: revisa que cada selección sea del catálogo, tenga datos en este partido y no se repita.")
    return {"p_conjunta": r.p_media, "p_conservadora": r.p_conservadora, "p_independencia": r.p_independencia, "lift": r.lift if math.isfinite(r.lift) else None,
            "marginales": {k.split("|", 1)[1]: v for k, v in marg.items()}, "cuota_justa": (1 / r.p_media) if r.p_media > 0 else None}
