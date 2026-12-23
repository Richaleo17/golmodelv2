"""Lo propio de cada despliegue en `config/casas.yaml`: su perfil de impuestos (ADR 0016) y la casa donde apuesta (ADR 0009)."""
from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from golmodel import casas, config
from golmodel.casas import VARIABLE_CASA, VARIABLE_CASAS, VARIABLE_IMPUESTOS, PerfilImpuestos, hash_reglas, perfil_activo, perfil_impuestos
from golmodel.config import cargar, cargar_casas, hash_config

RAIZ = Path(__file__).resolve().parents[1]
CASAS = cargar_casas()
MX = perfil_impuestos(CASAS, {})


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


@pytest.mark.parametrize("contenido, dice", [
    (b"impuestos: [sin cerrar\n", "YAML"),
    (b"impuestos_por_defecto: mx_cdmx\n\timpuestos: {}\n", "YAML"),
    ("impuestos_por_defecto: méxico\nimpuestos: {}\n".encode("latin-1"), "UTF-8"),
    (b"impuestos_por_defecto: 7\nimpuestos: {}\n", "impuestos_por_defecto"),
    (b"impuestos_por_defecto: [mx_cdmx]\nimpuestos: {}\n", "impuestos_por_defecto"),
    (b"impuestos_por_defecto: true\nimpuestos: {}\n", "impuestos_por_defecto"),
])
def test_un_archivo_que_no_se_puede_leer_dice_cual_es_y_que_tiene(tmp_path, contenido, dice):
    ruta = tmp_path / "casas.yaml"
    ruta.write_bytes(contenido)
    with pytest.raises(ValueError) as e:
        cargar_casas(ruta)
    assert "casas.yaml" in str(e.value) and dice in str(e.value)


_PERFIL = "{retenciones: {isr: 0.01}, base: pago_bruto, base_estado: verificada, push: sin_retencion, parlay: una_vez_por_boleto}"


@pytest.mark.parametrize("texto, clave, linea", [
    (f"impuestos_por_defecto: a\nimpuestos:\n  a: {_PERFIL}\n  b: {_PERFIL}\n  a: {_PERFIL}\n", "a", 5),
    (f"impuestos_por_defecto: a\nimpuestos:\n  a: {_PERFIL}\n  'a': {_PERFIL}\n", "a", 4),
    ("impuestos_por_defecto: a\nimpuestos:\n  a:\n    retenciones:\n      isr: 0.01\n      isr: 0.06\n", "isr", 6),
    (f"impuestos_por_defecto: a\nimpuestos_por_defecto: b\nimpuestos:\n  a: {_PERFIL}\n  b: {_PERFIL}\n", "impuestos_por_defecto", 2),
])
def test_una_clave_repetida_no_carga(tmp_path, texto, clave, linea):
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(texto, encoding="utf-8")
    with pytest.raises(ValueError) as e:
        cargar_casas(ruta)
    assert "casas.yaml" in str(e.value) and f"'{clave}' está repetida" in str(e.value) and f"línea {linea}" in str(e.value)


def test_la_misma_clave_en_dos_perfiles_no_es_repetida(tmp_path):
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(f"impuestos_por_defecto: a\nimpuestos:\n  a: &a {_PERFIL}\n  b: {_PERFIL}\n  c: *a\n", encoding="utf-8")
    assert perfil_impuestos(cargar_casas(ruta), {VARIABLE_IMPUESTOS: "c"}).tasa == 0.01


@pytest.mark.parametrize("nombre, dice", [("9", "9"), ("1.5", "1.5"), ("true", "True"), ("null", "None")])
@pytest.mark.parametrize("env", [{}, {VARIABLE_IMPUESTOS: "9"}])
def test_un_perfil_sin_nombre_de_texto_lo_dice(tmp_path, nombre, dice, env):
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(f"impuestos_por_defecto: a\nimpuestos:\n  a: {_PERFIL}\n  {nombre}: {_PERFIL}\n", encoding="utf-8")
    with pytest.raises(ValueError) as e:
        perfil_impuestos(cargar_casas(ruta), env)
    assert "casas.yaml" in str(e.value) and f"perfil {dice} " in str(e.value) and "comillas" in str(e.value)


# ------------------------------------------------------------------ el perfil activo del despliegue

def _otro_archivo(tmp_path, monkeypatch) -> None:
    """Un casas.yaml con un segundo perfil: 1 % sobre la ganancia."""
    texto = config.RUTA_CASAS.read_text(encoding="utf-8")
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(texto + """
  otro_lugar:
    retenciones: {isr: 0.01}
    base: ganancia
    base_estado: verificada
    push: sin_retencion
    parlay: una_vez_por_boleto
""", encoding="utf-8")
    monkeypatch.setattr(config, "RUTA_CASAS", ruta)


def test_el_perfil_activo_sale_del_archivo_y_de_la_variable(tmp_path, monkeypatch):
    monkeypatch.delenv(VARIABLE_IMPUESTOS, raising=False)
    assert perfil_activo() == MX
    _otro_archivo(tmp_path, monkeypatch)
    assert perfil_activo() == MX
    monkeypatch.setenv(VARIABLE_IMPUESTOS, "otro_lugar")
    assert (perfil_activo().nombre, perfil_activo().tasa, perfil_activo().base) == ("otro_lugar", 0.01, "ganancia")
    monkeypatch.setenv(VARIABLE_IMPUESTOS, "no_existe")
    with pytest.raises(ValueError, match=VARIABLE_IMPUESTOS):
        perfil_activo()


@pytest.mark.parametrize("valor", [None, "", "mx_cdmx", "mx_cdxm"])
def test_un_perfil_que_no_existe_detiene_el_arranque(valor):
    """La app (`uvicorn golmodel.api.main:app`) no carga con un perfil desconocido y dice cuál es; sin la variable arranca."""
    env = {k: v for k, v in os.environ.items() if k != VARIABLE_IMPUESTOS} | {"PYTHONPATH": str(RAIZ / "src")}
    if valor is not None:
        env[VARIABLE_IMPUESTOS] = valor
    r = subprocess.run([sys.executable, "-c", "import golmodel.api.main"], cwd=RAIZ, env=env, capture_output=True, text=True, timeout=120)
    if valor == "mx_cdxm":
        assert r.returncode != 0
        assert re.search(r"ValueError: GOLMODEL_IMPUESTOS='mx_cdxm' no es un perfil de config/casas\.yaml\. Hay: mx_cdmx", r.stderr), r.stderr
    else:
        assert r.returncode == 0, r.stderr


def test_la_variable_esta_en_el_ejemplo_con_su_explicacion():
    lineas = (RAIZ / ".env.example").read_text(encoding="utf-8").splitlines()
    i = lineas.index(f"{VARIABLE_IMPUESTOS}=")
    assert lineas[i - 1].startswith("#") and any(x.startswith(f"# {VARIABLE_IMPUESTOS}:") and "mx_cdmx" in x for x in lineas[:i])


# ------------------------------------------------------------------ huellas

def test_el_perfil_entra_en_la_huella_de_las_reglas():
    """Dos perfiles que retienen distinto son reglas distintas; el nombre y si la base ya se comprobó no cambian ninguna cuenta."""
    cfg = cargar()
    mx = hash_reglas(cfg, MX)
    assert re.fullmatch(r"[0-9a-f]{16}", mx) and mx == hash_reglas(cargar(), MX) != hash_config(cfg)
    otros = [PerfilImpuestos("mx_cdmx", (("isr", 0.01),), "pago_bruto", "sin_resolver"),
             PerfilImpuestos("mx_cdmx", (("isr", 0.01), ("local", 0.06)), "ganancia", "sin_resolver")]
    assert len({mx, *(hash_reglas(cfg, x) for x in otros)}) == 3
    assert hash_reglas(cfg, PerfilImpuestos("otro", (("todo", 0.07),), "pago_bruto", "verificada")) == mx
    otra = copy.deepcopy(cfg)
    otra["valor"]["umbral_edge"] = 0.05
    assert hash_reglas(otra, MX) != mx


@pytest.mark.parametrize("base", ["pago_bruto", "ganancia"])
def test_sin_impuestos_las_reglas_son_las_de_siempre(base):
    cfg = cargar()
    assert hash_reglas(cfg, PerfilImpuestos("sin", (("isr", 0.0),), base, "verificada")) == hash_config(cfg)


# ------------------------------------------------------------------ el catálogo de casas y la casa del despliegue

APOSTABLES = ("caliente", "draftea", "codere_mx")


def _con_casa(clave: str = "caliente", **cambios) -> dict:
    """El archivo del repo con cambios en una casa; `reglas` cambia solo las que se den. Un valor `...` borra la clave."""
    cfg = copy.deepcopy(CASAS)
    casa = cfg["casas"][clave]
    reglas = cambios.pop("reglas", {})
    for donde, nuevos in ((casa, cambios), (casa.get("reglas"), reglas)):
        for k, v in nuevos.items():
            if v is ...:
                del donde[k]
            else:
                donde[k] = v
    return cfg


def _poner(monkeypatch, casa: str = "", habilitadas: str = "") -> None:
    monkeypatch.setenv(VARIABLE_CASA, casa)
    monkeypatch.setenv(VARIABLE_CASAS, habilitadas)


def test_sin_variable_no_adivina_casa(monkeypatch):
    for env in ({}, {VARIABLE_CASA: ""}, {"OTRA": "caliente"}, {VARIABLE_CASAS: "caliente"}):
        activa = casas.casa_activa(CASAS, env)
        assert activa.clave == "manual" and activa.identificada is False
        assert activa.resumen() == {"casa_activa": "casa sin identificar", "casa_identificada": False}
    assert casas.habilitadas(CASAS, {}) == ()
    monkeypatch.delenv(VARIABLE_CASA, raising=False)
    monkeypatch.delenv(VARIABLE_CASAS, raising=False)
    assert casas.casa_del_despliegue().identificada is False


@pytest.mark.parametrize("clave, nombre", [("caliente", "Caliente"), ("draftea", "Draftea"), ("codere_mx", "Codere")])
def test_la_variable_elige_la_casa_del_despliegue(monkeypatch, clave, nombre):
    _poner(monkeypatch, clave)
    activa = casas.casa_del_despliegue()
    assert (activa.clave, activa.nombre, activa.identificada) == (clave, nombre, True)
    assert activa.resumen() == {"casa_activa": nombre, "casa_identificada": True}


@pytest.mark.parametrize("clave", ["calient", "Caliente", " caliente", " ", "pinnacle", "manual", "bet365"])
def test_una_casa_donde_no_se_apuesta_no_se_puede_elegir(clave):
    """Tampoco la de referencia (ADR 0009) ni la fila sin casa: `manual` no dice cuál es."""
    with pytest.raises(ValueError) as e:
        casas.casa_activa(CASAS, {VARIABLE_CASA: clave})
    assert VARIABLE_CASA in str(e.value) and repr(clave) in str(e.value) and all(c in str(e.value) for c in APOSTABLES)


def test_habilitadas_son_las_de_la_variable_o_solo_la_activa():
    assert casas.habilitadas(CASAS, {VARIABLE_CASA: "draftea"}) == ("draftea",)
    assert casas.habilitadas(CASAS, {VARIABLE_CASA: "draftea", VARIABLE_CASAS: "caliente, draftea,caliente"}) == ("caliente", "draftea")
    assert casas.habilitadas(CASAS, {VARIABLE_CASAS: "caliente"}) == ("caliente",)
    for mal in ("caliente,", "caliente;draftea", "caliente,pinnacle", "caliente,manual"):
        with pytest.raises(ValueError, match=VARIABLE_CASAS):
            casas.habilitadas(CASAS, {VARIABLE_CASAS: mal})
    with pytest.raises(ValueError, match=f"{VARIABLE_CASA}='draftea'.*{VARIABLE_CASAS}"):
        casas.habilitadas(CASAS, {VARIABLE_CASA: "draftea", VARIABLE_CASAS: "caliente"})


@pytest.mark.parametrize("casa, habilitadas, falla", [
    (None, None, None), ("", "", None), ("draftea", "", None), ("draftea", "caliente,draftea", None),
    ("calient", "", r"ValueError: GOLMODEL_CASA='calient' no es una casa .*Hay: caliente, draftea, codere_mx"),
    ("draftea", "caliente", r"ValueError: GOLMODEL_CASA='draftea' no está en GOLMODEL_CASAS"),
])
def test_casa_desconocida_falla_al_arrancar(casa, habilitadas, falla):
    """La app (`uvicorn golmodel.api.main:app`) no carga con una casa que no existe y dice cuál es; sin las variables arranca igual."""
    env = {k: v for k, v in os.environ.items() if k not in (VARIABLE_CASA, VARIABLE_CASAS)} | {"PYTHONPATH": str(RAIZ / "src")}
    env |= {k: v for k, v in ((VARIABLE_CASA, casa), (VARIABLE_CASAS, habilitadas)) if v is not None}
    r = subprocess.run([sys.executable, "-c", "import golmodel.api.main"], cwd=RAIZ, env=env, capture_output=True, text=True, timeout=120)
    if falla:
        assert r.returncode != 0 and re.search(falla, r.stderr), r.stderr
    else:
        assert r.returncode == 0, r.stderr


def test_es_ejecucion_no_depende_del_literal_manual():
    assert all(casas.es_ejecucion(c) is True for c in (*APOSTABLES, "manual"))
    assert all(casas.es_ejecucion(c) is False for c in ("pinnacle", "bet365", "promedio", "Caliente", ""))


def test_la_casa_de_referencia_no_es_de_ejecucion():
    """La referencia del catálogo es la que usa el modelo, y ahí no se apuesta (ADR 0009)."""
    referencias = [k for k, d in CASAS["casas"].items() if d["rol"] == "referencia"]
    assert referencias == [cargar()["mercado"]["casa_referencia"].lower()]
    assert not any(map(casas.es_ejecucion, referencias))


def test_las_reglas_son_las_que_publica_cada_casa():
    caliente, draftea = casas.reglas("caliente"), casas.reglas("draftea")
    assert (caliente["aplazado_horas"], draftea["aplazado_horas"]) == (24, 48)
    assert caliente["cuartos_de_gol"] == "mitades" and caliente["pierna_anulada"] == "momio_1"
    assert draftea["abandonado_anula"] == "no_decididas" and draftea["total_exacto"] == "devolucion"
    assert caliente["prorroga_cuenta"] is False and draftea["prorroga_cuenta"] is False


@pytest.mark.parametrize("pedir", [lambda r, k: r[k], lambda r, k: r.get(k), lambda r, k: r.get(k, 48), lambda r, k: dict(r)])
def test_un_dato_que_no_se_encontro_no_se_inventa(pedir):
    """`null` en el archivo es «no encontrado»: quien lo pide recibe un error con la casa y el dato, nunca un vacío ni un valor de reserva."""
    with pytest.raises(casas.DatoNoEncontrado, match="Draftea.*cuartos_de_gol"):
        pedir(casas.reglas("draftea"), "cuartos_de_gol")


def test_el_formato_del_momio_sale_del_catalogo_o_falla(tmp_path, monkeypatch):
    for clave in APOSTABLES:
        with pytest.raises(casas.DatoNoEncontrado, match="formato_momio"):
            casas.formato_momio(clave)
    texto = config.RUTA_CASAS.read_text(encoding="utf-8")
    ruta = tmp_path / "casas.yaml"
    ruta.write_text(texto.replace("formato_momio: null", "formato_momio: americano", 1), encoding="utf-8")
    monkeypatch.setattr(config, "RUTA_CASAS", ruta)
    assert casas.formato_momio("caliente") == "americano"


@pytest.mark.parametrize("clave", ["manual", "pinnacle", "bet365"])
def test_sin_casa_identificada_no_hay_reglas(clave):
    for pedir in (casas.reglas, casas.formato_momio):
        with pytest.raises(ValueError, match=repr(clave)):
            pedir(clave)


@pytest.mark.parametrize("cfg, falta", [
    (_con_casa(nombre=""), "nombre"),
    (_con_casa(nombre=...), "nombre"),
    (_con_casa(rol="ambos"), "rol"),
    (_con_casa(formato_momio="americana"), "formato_momio"),
    (_con_casa(formato_momio=...), "formato_momio"),                            # no encontrado se escribe null: no se omite
    (_con_casa(reglas={"aplazado_horas": ...}), "aplazado_horas"),
    (_con_casa(reglas={"aplazado_horas": 0}), "aplazado_horas"),
    (_con_casa(reglas={"aplazado_horas": True}), "aplazado_horas"),
    (_con_casa(reglas={"aplazado_horas": "24"}), "aplazado_horas"),
    (_con_casa(reglas={"prorroga_cuenta": 0}), "prorroga_cuenta"),
    (_con_casa(reglas={"cuartos_de_gol": "mitad"}), "cuartos_de_gol"),
    (_con_casa(reglas={"cuartos": "mitades"}), "cuartos"),                      # clave que nadie lee
    (_con_casa(nota="x"), "nota"),
    (_con_casa("pinnacle", formato_momio="decimal"), "formato_momio"),          # la referencia no lleva datos de apuesta
])
def test_una_casa_mal_escrita_no_carga(cfg, falta):
    with pytest.raises(ValueError) as e:
        casas.casa_activa(cfg, {})
    assert "config/casas.yaml" in str(e.value) and falta in str(e.value)


@pytest.mark.parametrize("casas_, dice", [(..., "casas"), ({}, "casas"), ([], "casas"), ({"manual": CASAS["casas"]["caliente"]}, "manual"),
                                          ({7: CASAS["casas"]["caliente"]}, "7"), ({"Caliente": CASAS["casas"]["caliente"]}, "Caliente"),
                                          ({"caliente": None}, "caliente")])
def test_un_catalogo_mal_escrito_no_carga(casas_, dice):
    cfg = {k: v for k, v in CASAS.items() if k != "casas"} | ({} if casas_ is ... else {"casas": casas_})
    with pytest.raises(ValueError) as e:
        casas.casa_activa(cfg, {})
    assert "config/casas.yaml" in str(e.value) and dice in str(e.value)


def test_hash_del_modelo_no_depende_de_la_casa(monkeypatch):
    """La casa no cambia ninguna probabilidad. Tampoco cambia todavía ninguna regla de decisión."""
    _poner(monkeypatch)
    antes = hash_config(cargar()), hash_reglas(cargar(), perfil_activo())
    for clave in APOSTABLES:
        _poner(monkeypatch, clave, ",".join(APOSTABLES))
        assert (hash_config(cargar()), hash_reglas(cargar(), perfil_activo())) == antes
    assert "casas" not in cargar()


@pytest.mark.parametrize("variable", [VARIABLE_CASA, VARIABLE_CASAS])
def test_las_variables_de_la_casa_estan_en_el_ejemplo(variable):
    lineas = (RAIZ / ".env.example").read_text(encoding="utf-8").splitlines()
    i = lineas.index(f"{variable}=")
    assert any(x.startswith(f"# {variable}:") and "vac" in x for x in lineas[:i])
