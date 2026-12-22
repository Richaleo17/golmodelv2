"""Perfil de impuestos del despliegue: `config/casas.yaml` y la variable GOLMODEL_IMPUESTOS (ADR 0016)."""
from __future__ import annotations

import copy

import pytest

from golmodel.casas import VARIABLE_IMPUESTOS, perfil_impuestos
from golmodel.config import cargar, cargar_casas, hash_config

CASAS = cargar_casas()


def _con(**cambios) -> dict:
    """El archivo del repo con cambios en su perfil por defecto. Un valor `...` borra la clave."""
    cfg = copy.deepcopy(CASAS)
    perfil = cfg["impuestos"]["mx_cdmx"]
    for k, v in cambios.items():
        if v is ...:
            del perfil[k]
        else:
            perfil[k] = v
    return cfg


def test_sin_variable_usa_el_perfil_por_defecto_del_repo():
    for env in ({}, {VARIABLE_IMPUESTOS: ""}, {"OTRA": "x"}):
        p = perfil_impuestos(CASAS, env)
        assert (p.nombre, p.base, p.base_estado) == ("mx_cdmx", "pago_bruto", "sin_resolver")
        assert p.tasa == 0.07 and p.factor == 0.93
        assert dict(p.retenciones) == {"isr": 0.01, "local": 0.06}


def test_la_variable_elige_otro_perfil_del_archivo():
    cfg = copy.deepcopy(CASAS)
    cfg["impuestos"]["otro_lugar"] = _con(retenciones={"isr": 0.01}, base_estado="verificada")["impuestos"]["mx_cdmx"]
    p = perfil_impuestos(cfg, {VARIABLE_IMPUESTOS: "otro_lugar"})
    assert (p.nombre, p.tasa, p.base_estado) == ("otro_lugar", 0.01, "verificada")
    assert perfil_impuestos(cfg, {}).nombre == "mx_cdmx"


@pytest.mark.parametrize("nombre", ["mx_cdxm", "MX_CDMX", " mx_cdmx", "ninguno", "0", " "])
def test_perfil_desconocido_falla_al_cargar(nombre):
    with pytest.raises(ValueError) as e:
        perfil_impuestos(CASAS, {VARIABLE_IMPUESTOS: nombre})
    assert VARIABLE_IMPUESTOS in str(e.value) and repr(nombre) in str(e.value) and "mx_cdmx" in str(e.value)


def test_el_perfil_por_defecto_tiene_que_existir():
    with pytest.raises(ValueError, match="impuestos_por_defecto"):
        perfil_impuestos(CASAS | {"impuestos_por_defecto": "no_esta"}, {})


@pytest.mark.parametrize("cambios, falta", [
    ({"retenciones": {}}, "retenciones"),
    ({"retenciones": ...}, "retenciones"),
    ({"retenciones": {"isr": "1%"}}, "retenciones"),
    ({"retenciones": {"isr": True}}, "retenciones"),
    ({"retenciones": {"isr": float("nan")}}, "retenciones"),
    ({"retenciones": {"isr": -0.01, "local": 0.08}}, "retenciones"),
    ({"retenciones": {"isr": 1, "local": 6}}, "retenciones"),                   # tanto por ciento en vez de fracción
    ({"base": "pago"}, "base"),
    ({"base_estado": "quizá"}, "base_estado"),
    ({"push": "con_retencion"}, "push"),
    ({"parlay": "por_pierna"}, "parlay"),
    ({"parlay": ...}, "parlay"),
    ({"retencion": 0.07}, "retencion"),                                         # clave que nadie lee
])
def test_perfil_mal_escrito_no_carga(cambios, falta):
    with pytest.raises(ValueError) as e:
        perfil_impuestos(_con(**cambios), {})
    assert "mx_cdmx" in str(e.value) and falta in str(e.value)


@pytest.mark.parametrize("texto", ["", "impuestos_por_defecto: mx_cdmx\n", "impuestos: {}\n", "- lista\n",
                                   "impuestos_por_defecto: mx_cdmx\nimpuestos: []\n"])
def test_archivo_incompleto_no_carga(tmp_path, texto):
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(texto, encoding="utf-8")
    with pytest.raises(ValueError, match="casas.yaml"):
        cargar_casas(ruta)


def test_el_perfil_queda_fuera_de_la_huella_del_modelo(monkeypatch):
    """No cambia ninguna probabilidad: ni el archivo ni la variable entran a la configuración que firma cada versión."""
    antes = hash_config(cargar())
    monkeypatch.setenv(VARIABLE_IMPUESTOS, "otro_lugar")
    assert hash_config(cargar()) == antes and not {"casas", "impuestos", "impuestos_por_defecto"} & set(cargar())
