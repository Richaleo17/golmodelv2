"""R24 · Toda clave que el código lee existe en el YAML, toda clave del YAML tiene lector, y un valor por defecto escrito en el código es el del YAML."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from golmodel import config
from golmodel.config import RUTA_DEFECTO, RUTA_V3, cargar, cargar_v3
from tests.lector_claves import Codigo, Nodo

RAIZ = Path(__file__).resolve().parents[1]
YAML = {"config": yaml.safe_load(RUTA_DEFECTO.read_text(encoding="utf-8")), "v3": yaml.safe_load(RUTA_V3.read_text(encoding="utf-8"))}
ESQUEMAS = {"config": config.ESQUEMA, "v3": config.ESQUEMA_V3}
RAICES = {"cargar": "config", "config": "config", "cargar_v3": "v3", "cargar_casas": "casas"}
FALTA = object()
UNIDAD = ("bankroll", "unidad_pct_banca")      # se escribe en config.yaml; `cargar_v3` la agrega a V3 al cargar

# Módulos cuyo `cfg` es el de v3_umbrales.yaml, para las funciones a las que nadie les pasa la configuración a la vista. En los demás es config.yaml.
CFG_ES_V3 = {"golmodel.cerebro2.metacalibracion", "golmodel.modelos.calibracion_mercado", "golmodel.modelos.incertidumbre", "golmodel.motor.dependencia"}

# Hojas sin lector en el código. La lista solo se encoge, y cada una cita su ADR.
SIN_LECTOR = {
    "config: crs.ajuste_favorito.criterio_activacion":
        "ADR 0015: es la prueba registrada antes de correrla; tests/test_fase4.py exige que diga lo mismo que docs/v3_umbrales_prerregistro.md",
}


def _sin_llamador(modulo: str, parametro: str) -> str | None:
    return {"cfg": "v3" if modulo in CFG_ES_V3 else "config", "cfg_v2": "config", "cfg_v3": "v3", "cfg3": "v3"}.get(parametro)


def _claves(n: Nodo) -> list[str] | None:
    """Las claves de una sección según el esquema; None si es una hoja (un valor, una lista o un mapa de nombres libres)."""
    regla = ESQUEMAS.get(n.archivo)
    for clave in n.ruta:
        if not isinstance(regla, dict):
            return None
        regla = regla.get(clave, regla.get(f"{clave}?"))
    return [k.rstrip("?") for k in regla] if isinstance(regla, dict) else None


def _valor(n: Nodo):
    v = YAML["config" if n.ruta == UNIDAD else n.archivo]
    for clave in n.ruta:
        if not isinstance(v, dict) or clave not in v:
            return FALTA
        v = v[clave]
    return v


def _hojas(archivo: str, valor, ruta=()):
    n = Nodo(archivo, ruta)
    if _claves(n) is None or not isinstance(valor, dict):
        yield n
        return
    for clave, v in valor.items():
        yield from _hojas(archivo, v, (*ruta, clave))


def _nombre(n: Nodo) -> str:
    return f"{n.archivo}: {'.'.join(n.ruta)}"


@pytest.fixture(scope="module")
def codigo() -> Codigo:
    return Codigo(RAIZ, ("src", "scripts", "ui"), RAICES, _sin_llamador, _claves)


def test_toda_clave_leida_existe(codigo):
    faltan = {f"{_nombre(x.nodo)} · {x.donde}:{x.linea}" for x in codigo.lecturas if _valor(x.nodo) is FALTA}
    assert not faltan, "el código lee claves que no están en el YAML:\n" + "\n".join(sorted(faltan))


def test_toda_hoja_tiene_lector(codigo):
    leidas = {x.nodo for x in codigo.lecturas}
    sin = {_nombre(n) for a in YAML for n in _hojas(a, YAML[a]) if n not in leidas}
    assert sin == set(SIN_LECTOR), "claves que nadie lee: bórralas del YAML y del esquema, o conéctalas. Una de SIN_LECTOR que ya se lee sale de la lista"
    assert all("ADR " in motivo for motivo in SIN_LECTOR.values())


def test_defaults_iguales_al_yaml(codigo):
    def igual(a, b):
        return list(a) == list(b) if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) else a == b
    distintos = set()
    for x in codigo.lecturas:
        en_yaml = _valor(x.nodo)
        if not x.literal or x.defecto is None or en_yaml is FALTA or _claves(x.nodo) is not None:
            continue
        en_codigo = codigo.constante(x.donde, x.defecto)
        if en_codigo is not None and not igual(en_codigo, en_yaml):
            distintos.add(f"{_nombre(x.nodo)}: YAML {en_yaml!r}, código {en_codigo!r} · {x.donde}:{x.linea}")
    assert not distintos, "valores por defecto distintos a los del YAML:\n" + "\n".join(sorted(distintos))


def test_unidad_unica():
    """La banca: cada regla vive en un solo archivo. La de los parlays, en v3_umbrales.yaml; la unidad, en config.yaml, y V3 la toma de ahí."""
    sencillas, parlays = set(YAML["config"]["bankroll"]), set(YAML["v3"]["bankroll"])
    assert not sencillas & parlays
    assert {"kelly_fraccion_parlay", "stake_max_parlay_u"} == parlays and "unidad_pct_banca" in sencillas
    assert cargar_v3()["bankroll"]["unidad_pct_banca"] == cargar()["bankroll"]["unidad_pct_banca"]


# ------------------------------------------------------------------ el rastreador ve lo que debe
def _codigo_de(tmp_path, texto: str) -> Codigo:
    (tmp_path / "src/golmodel").mkdir(parents=True)
    (tmp_path / "src/golmodel/x.py").write_text(texto, encoding="utf-8")
    return Codigo(tmp_path, ("src",), RAICES, _sin_llamador, _claves)


@pytest.mark.parametrize("cuerpo, clave", [
    ('def f(cfg):\n    return cfg["valor"]["umbral_edge"]', "valor.umbral_edge"),
    ('def f(cfg):\n    c = cfg.get("valor") or {}\n    return c.get("umbral_edge", 0.04)', "valor.umbral_edge"),
    ('from golmodel.config import cargar\ndef g(x):\n    return x["umbral_edge"]\ndef f():\n    return g(cargar()["valor"])', "valor.umbral_edge"),
    ('from golmodel.config import cargar\nclass A:\n    def __init__(self):\n        self.reglas = cargar()\n    def f(self):\n'
     '        return self.reglas["valor"]["umbral_edge"]', "valor.umbral_edge"),
    ('def f(cfg):\n    return [cfg["bankroll"][k] for k in ("unidad_pct_banca", "no_existe")]', "bankroll.no_existe"),
    ('def f(cfg, x):\n    return cfg["cadenas"][x]', "cadenas.xg"),
    ('def f(cfg):\n    a, b = cfg["valor"], cfg["frescura"]\n    return b["cuotas_max_min"]', "frescura.cuotas_max_min")])
def test_el_rastreador_sigue_la_configuracion(tmp_path, cuerpo, clave):
    assert Nodo("config", tuple(clave.split("."))) in {x.nodo for x in _codigo_de(tmp_path, cuerpo).lecturas}


def test_el_rastreador_no_cuenta_lo_que_no_es_leer(tmp_path):
    """Pasar una sección completa, guardarla o escribir en ella no es leer sus claves."""
    c = _codigo_de(tmp_path, 'import json\ndef f(cfg):\n    json.dumps(cfg["valor"])\n    cfg["valor"]["umbral_edge"] = 1\n    return repr(cfg["valor"].items())')
    assert {x.nodo.ruta for x in c.lecturas} == {("valor",)}


def test_el_rastreador_ve_los_dos_estilos_de_valor_por_defecto(tmp_path):
    c = _codigo_de(tmp_path, 'M = (1, 2)\ndef f(cfg):\n    c = cfg["parlays_usuario"]\n    return c.get("p_min", 0.5), c.get("que_meter") or M')
    vistos = {x.nodo.ruta[-1]: c.constante(x.donde, x.defecto) for x in c.lecturas if x.defecto is not None}
    assert vistos == {"p_min": 0.5, "que_meter": (1, 2)}
