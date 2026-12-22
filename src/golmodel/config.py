"""Carga y valida config/config.yaml. Cada versión de modelo guarda su hash."""
from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

RUTA_DEFECTO = Path(__file__).resolve().parents[2] / "config" / "config.yaml"
RUTA_V3 = Path(__file__).resolve().parents[2] / "config" / "v3_umbrales.yaml"
RUTA_CASAS = Path(__file__).resolve().parents[2] / "config" / "casas.yaml"
SECCIONES_V3 = ("modo_experimental", "cerebro2", "umbrales_provisionales", "tickets", "dependencia", "calibracion_tickets",
                "calibracion_mercado")      # (ligas_femeniles/backtest_oos/sonadoras: documentadas y probadas, pero opcionales para cargar)

SECCIONES = ("zona_horaria", "ligas_activas", "fuentes", "cadenas", "frescura", "cierre", "modelo",
             "contexto", "mercado", "crs", "sugerencias", "valor", "parlays", "bankroll", "operacion", "acceso", "usuarios")


def cargar(ruta: Path | str = RUTA_DEFECTO) -> dict[str, Any]:
    cfg = yaml.safe_load(Path(ruta).read_text(encoding="utf-8"))
    faltan = [s for s in SECCIONES if s not in cfg]
    if faltan:
        raise ValueError(f"config.yaml incompleto, faltan secciones: {faltan}")
    v, p = cfg["valor"], cfg["parlays"]
    if not 0 < v["umbral_edge"] <= v["umbral_edge_sgp"] <= v["umbral_edge_sgp_sin_mercado"]:
        raise ValueError("Se requiere 0 < umbral_edge <= umbral_edge_sgp <= umbral_edge_sgp_sin_mercado")
    if not 3 <= p["bloques_min"] <= p["bloques_max"] <= 5:
        raise ValueError("bloques de parlay deben estar entre 3 y 5")
    if not 1 < p["cuota_min_bloque"] < p["cuota_max_bloque"]:
        raise ValueError("rango de cuotas por bloque inválido")
    c = cfg["crs"]
    if set(c["pesos"]) != {"divergencia_xpts", "brecha_probabilidad", "fatiga", "motivacion",
                           "fragilidad_defensiva"} or sum(c["pesos"].values()) != 100:
        raise ValueError("crs.pesos: deben ser los 5 parámetros y sumar 100")
    if c["ajuste_favorito"]["modo"] not in ("sombra", "activo"):
        raise ValueError("crs.ajuste_favorito.modo debe ser 'sombra' o 'activo'")
    if any(j is not None and (type(j) is not int or j <= 0) for j in c["jornadas"].values()):
        raise ValueError("crs.jornadas: cada liga lleva un entero mayor que 0, o null si no hay dato")
    n = cfg["acceso"]["proxies_confiables"]
    if n is not None and (type(n) is not int or not 0 <= n <= 10):
        raise ValueError("acceso.proxies_confiables debe ser un entero de 0 a 10, o null si aún no se mide")
    d = cfg["usuarios"].get("codigo_dias")
    if type(d) is not int or not 1 <= d <= 365:
        raise ValueError("usuarios.codigo_dias debe ser un entero de 1 a 365")
    return cfg


def cargar_v3(ruta: Path | str = RUTA_V3) -> dict[str, Any]:
    """Carga config/v3_umbrales.yaml (política PROVISIONAL de V3). Falla si falta una sección o la bandera no es bool."""
    cfg = yaml.safe_load(Path(ruta).read_text(encoding="utf-8"))
    faltan = [k for k in SECCIONES_V3 if k not in cfg]
    if faltan:
        raise ValueError(f"v3_umbrales.yaml incompleto, faltan secciones: {faltan}")
    if not isinstance(cfg["modo_experimental"], bool):
        raise ValueError("modo_experimental debe ser un booleano explícito")
    if "modo_operativo_beta" in cfg:                                    # opcional; si está, se valida estricto (nada de truthiness)
        b = cfg["modo_operativo_beta"]
        if not isinstance(b, dict) or not isinstance(b.get("activo"), bool):
            raise ValueError("modo_operativo_beta.activo debe ser un booleano explícito")
        f = b.get("kelly_fraccion_parlay")
        if isinstance(f, bool) or not isinstance(f, (int, float)) or not 0 < f <= 0.25:
            raise ValueError("modo_operativo_beta.kelly_fraccion_parlay debe estar en (0, 0.25]")
        if not isinstance(b.get("sello"), str) or not b["sello"] or not isinstance(b.get("banner"), str) or not b["banner"]:
            raise ValueError("modo_operativo_beta.sello y .banner deben ser texto no vacío")
    return cfg


def _sin_claves_repetidas(nodo: yaml.Node | None) -> None:
    """YAML se queda con la última de dos claves iguales sin avisar. Aquí es un error, con su línea."""
    if isinstance(nodo, yaml.MappingNode):
        vistas = set()
        for clave, valor in nodo.value:
            if isinstance(clave, yaml.ScalarNode):
                if (clave.tag, clave.value) in vistas:
                    raise ValueError(f"casas.yaml: la clave '{clave.value}' está repetida (línea {clave.start_mark.line + 1})")
                vistas.add((clave.tag, clave.value))
            _sin_claves_repetidas(valor)
    elif isinstance(nodo, yaml.SequenceNode):
        for x in nodo.value:
            _sin_claves_repetidas(x)


def cargar_casas(ruta: Path | str = RUTA_CASAS) -> dict[str, Any]:
    """Carga config/casas.yaml. Va aparte de `cargar`: no entra a la huella del modelo. Cada perfil lo valida casas.py."""
    try:
        texto = Path(ruta).read_text(encoding="utf-8")
        cfg = yaml.safe_load(texto)
        _sin_claves_repetidas(yaml.compose(texto, Loader=yaml.SafeLoader))
    except UnicodeDecodeError as e:
        raise ValueError(f"casas.yaml no está guardado en UTF-8: {e}") from e
    except yaml.YAMLError as e:
        raise ValueError(f"casas.yaml no es un YAML válido: {e}") from e
    if not isinstance(cfg, dict) or not cfg.get("impuestos_por_defecto") or not isinstance(cfg.get("impuestos"), dict):
        raise ValueError("casas.yaml incompleto: debe traer impuestos_por_defecto e impuestos")
    if not isinstance(cfg["impuestos_por_defecto"], str):
        raise ValueError(f"casas.yaml: impuestos_por_defecto={cfg['impuestos_por_defecto']!r} debe ser el nombre de un perfil, en texto")
    return cfg


def impuestos_elegidos() -> str:
    """El perfil de impuestos que pide este despliegue; vacío, el del repo. Lo valida casas.py."""
    return os.environ.get("GOLMODEL_IMPUESTOS", "")


def hash_config(cfg: dict[str, Any]) -> str:
    canon = json.dumps(cfg, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


@lru_cache(maxsize=1)
def config() -> dict[str, Any]:
    return cargar()
