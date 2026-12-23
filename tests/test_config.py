"""`config.cargar` y `config.cargar_v3` revisan todo al cargar: claves, tipos, rangos y topes. El mensaje dice archivo, clave y qué hacer."""
from __future__ import annotations

import copy
import re

import pytest
import yaml

from golmodel import config
from golmodel.config import RUTA_DEFECTO, RUTA_V3, cargar, cargar_v3, hash_config

BASE, V3 = (yaml.safe_load(r.read_text(encoding="utf-8")) for r in (RUTA_DEFECTO, RUTA_V3))
FALTA = object()


def _con(base: dict, tmp_path, *cambios):
    """Un YAML igual a `base` salvo los cambios (ruta con puntos, valor); FALTA quita la clave."""
    cfg = copy.deepcopy(base)
    for ruta, valor in cambios:
        *padres, clave = ruta.split(".")
        d = cfg
        for p in padres:
            d = d[p]
        if valor is FALTA:
            del d[clave]
        else:
            d[clave] = valor
    f = tmp_path / "x.yaml"
    f.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return f


def _texto(tmp_path, patron: str, nuevo: str, ruta=RUTA_DEFECTO):
    texto, n = re.subn(patron, nuevo, ruta.read_text(encoding="utf-8"), count=1, flags=re.M)
    assert n == 1
    f = tmp_path / "x.yaml"
    f.write_text(texto, encoding="utf-8")
    return f


# ------------------------------------------------------------------ lo que hay hoy
def test_la_configuracion_del_repo_carga_igual_que_el_archivo():
    """Validar no cambia ningún valor ni la huella que guarda cada versión del modelo. A V3 solo se le agrega la unidad, que se escribe en config.yaml."""
    v3 = copy.deepcopy(V3)
    v3["bankroll"]["unidad_pct_banca"] = BASE["bankroll"]["unidad_pct_banca"]
    assert cargar() == BASE and cargar_v3() == v3
    assert hash_config(cargar()) == hash_config(BASE) and hash_config(cargar_v3()) == hash_config(v3)


# ------------------------------------------------------------------ promesas de dinero
@pytest.mark.parametrize("clave, tope, pasado", [
    ("bankroll.kelly_fraccion_simple", 0.25, 0.26), ("bankroll.stake_max_simple_u", 2.0, 2.1), ("bankroll.exposicion_diaria_max_u", 5.0, 5.1),
    ("bankroll.unidad_pct_banca", 0.05, 0.051),
    ("mercado.min_casas_consenso", 3, 2), ("mercado.umbral_extra_referencia_sustituta", 0.02, 0.01),
    ("fuentes.api_football.reserva_diaria", 30, 31), ("fuentes.odds_api.reserva_cierres", 6000, 6001)])
def test_promesas_de_dinero_tienen_techo(tmp_path, clave, tope, pasado):
    cargar(_con(BASE, tmp_path, (clave, tope)))
    with pytest.raises(ValueError, match=rf"config/config\.yaml(?s:.*){re.escape(clave)}"):
        cargar(_con(BASE, tmp_path, (clave, pasado)))


@pytest.mark.parametrize("clave, tope, pasado", [
    ("bankroll.kelly_fraccion_parlay", 0.10, 0.11), ("bankroll.stake_max_parlay_u", 0.5, 0.6),
    ("modo_operativo_beta.kelly_fraccion_parlay", 0.10, 0.11), ("sonadoras.stake_max_u", 0.5, 0.6), ("sonadoras.stake_pct_banca", 0.05, 0.051),
    ("sonadoras_analiticas.stake_pct_banca", 0.05, 0.051), ("cerebro2.consenso_mercado.n_min", 3, 2),
    ("dependencia.percentil_conservador", 0.5, 0.51)])
def test_promesas_de_dinero_tienen_techo_en_los_umbrales_v3(tmp_path, clave, tope, pasado):
    cargar_v3(_con(V3, tmp_path, (clave, tope)))
    with pytest.raises(ValueError, match=rf"config/v3_umbrales\.yaml(?s:.*){re.escape(clave)}"):
        cargar_v3(_con(V3, tmp_path, (clave, pasado)))


@pytest.mark.parametrize("cargador, base, clave, valor", [
    (cargar, BASE, "bankroll.kelly_fraccion_parlay", 0.10), (cargar, BASE, "bankroll.stake_max_parlay_u", 0.5),
    (cargar_v3, V3, "bankroll.kelly_fraccion_simple", 0.25), (cargar_v3, V3, "bankroll.unidad_pct_banca", 0.01)])
def test_una_regla_de_la_banca_en_el_otro_archivo_no_carga(tmp_path, cargador, base, clave, valor):
    """Cada regla de la banca se escribe en un solo archivo: la copia en el otro es un error, aunque diga lo mismo."""
    with pytest.raises(ValueError, match=rf"{re.escape(clave)}: clave desconocida"):
        cargador(_con(base, tmp_path, (clave, valor)))


@pytest.mark.parametrize("clave, valor", [
    ("bankroll.kelly_fraccion_simple", 0), ("bankroll.kelly_fraccion_simple", -0.25), ("bankroll.kelly_fraccion_simple", True),
    ("bankroll.stake_max_simple_u", float("nan")), ("bankroll.unidad_pct_banca", 0), ("bankroll.unidad_pct_banca", 1),
    ("crs.ajuste_favorito.modo", "encendido"), ("crs.ajuste_favorito.modo", True),
    ("dashboard.desde", "2026-13-01"), ("dashboard.desde", "6-nov-2026"), ("crs.pesos.fatiga", 21), ("crs.pesos.fatiga", 19),
    ("bankroll.exposicion_diaria_max_u", float("inf")), ("mercado.metodo_devig", "multiplicativo"), ("mercado.alpha_por_defecto", 1.5),
    ("mercado.min_casas_consenso", 3.5), ("mercado.casa_ejecucion", " "), ("crs.veto.umbral", 700), ("crs.alerta.media", 80),
    ("cierre.minutos_antes", -30), ("ligas_activas", "EPL"), ("ligas_activas", []), ("ligas_excluidas", ["EPL"]),
    ("zona_horaria", "America/Mexico"), ("zona_horaria", ""), ("auto.todo_hora", 430), ("auto.todo_hora", "25:00"), ("auto.activo", "si"),
    ("bankroll", None), ("bankroll", [1]), ("parlays_usuario.p_min", 0.95), ("modelo.rho_limites", [0.2, -0.2]), ("valor.umbral_edge", 0.9)])
def test_un_tipo_o_un_rango_imposible_no_carga(tmp_path, clave, valor):
    with pytest.raises(ValueError, match=re.escape("crs.pesos" if clave.startswith("crs.pesos") else clave)):
        cargar(_con(BASE, tmp_path, (clave, valor)))


@pytest.mark.parametrize("clave, valor, nombrada", [
    ("tickets.tamano_alta_min", 9, "tickets.tamano_alta_min"), ("tickets.tamano_alta_max", 4, "tickets.tamano_alta_min"),
    ("tickets.tamano_reducido_min", 6, "tickets.tamano_alta_min"), ("tickets.tamano_reducido_min", 1, "tickets.tamano_reducido_min"),
    ("umbrales_provisionales.d_mm_edge_max_pp", 0.21, "umbrales_provisionales.d_mm_edge_max_pp"),
    ("umbrales_provisionales.d_mm_rechazo_pp", 0.09, "umbrales_provisionales.d_mm_edge_max_pp"),
    ("cerebro2.umbrales.frescura_aviso_horas", 25, "cerebro2.umbrales.frescura_aviso_horas"),
    ("cerebro2.umbrales.frescura_abstencion_horas", 5, "cerebro2.umbrales.frescura_aviso_horas"),
    ("dependencia.ic", [0.975, 0.025], "dependencia.ic"), ("dependencia.ic", [0.5, 0.5], "dependencia.ic"),
    ("dependencia.ic", [0.025, 0.5, 0.975], "dependencia.ic"), ("dependencia.ic", [0.025], "dependencia.ic"),
    ("dependencia.percentil_conservador", -0.1, "dependencia.percentil_conservador"),
    ("sonadoras.stake_pct_banca", 0, "sonadoras.stake_pct_banca"), ("sonadoras_analiticas.stake_pct_banca", 0, "sonadoras_analiticas.stake_pct_banca")])
def test_un_rango_o_un_orden_imposible_no_carga_en_los_umbrales_v3(tmp_path, clave, valor, nombrada):
    with pytest.raises(ValueError, match=rf"config/v3_umbrales\.yaml(?s:.*)\n- {re.escape(nombrada)}: "):
        cargar_v3(_con(V3, tmp_path, (clave, valor)))


def test_los_limites_que_se_tocan_si_cargan(tmp_path):
    """Los órdenes admiten la igualdad; solo el intervalo de `dependencia.ic` no puede ser un punto."""
    cargar_v3(_con(V3, tmp_path, ("tickets.tamano_alta_min", 8), ("tickets.tamano_reducido_min", 8), ("umbrales_provisionales.d_mm_edge_max_pp", 0.20),
                   ("cerebro2.umbrales.frescura_aviso_horas", 24)))
    cargar(_con(BASE, tmp_path, ("crs.pesos.fatiga", 15), ("crs.pesos.motivacion", 25), ("crs.ajuste_favorito.modo", "activo"),
                ("dashboard.desde", "2026-12-01")))


# ------------------------------------------------------------------ claves
@pytest.mark.parametrize("mala, buena", [("autos", "auto"), ("bankroll.kelly_fraccion_simpel", "kelly_fraccion_simple"),
                                         ("parlays_usuario.cerebro2.veto_p", "veto_pp")])
def test_clave_desconocida_falla(tmp_path, mala, buena):
    """Aunque la clave buena también esté: la que nadie conoce es un error y se sugiere la más parecida."""
    with pytest.raises(ValueError, match=rf"{re.escape(mala)}: (?s:.*)¿quisiste decir '{buena}'\?"):
        cargar(_con(BASE, tmp_path, (mala, 1)))


def test_clave_desconocida_falla_en_los_umbrales_v3(tmp_path):
    with pytest.raises(ValueError, match=r"tickets\.p_min_piernas: (?s:.*)¿quisiste decir 'p_min_pierna'\?"):
        cargar_v3(_con(V3, tmp_path, ("tickets.p_min_piernas", 0.7)))


@pytest.mark.parametrize("clave", ["auto", "parlays_usuario.p_min", "bankroll.kelly_fraccion_simple", "crs.veto.umbral", "nfl.modelo.k_elo"])
def test_si_falta_una_clave_que_se_usa_no_carga(tmp_path, clave):
    with pytest.raises(ValueError, match=rf"config/config\.yaml(?s:.*){re.escape(clave)}: falta"):
        cargar(_con(BASE, tmp_path, (clave, FALTA)))


@pytest.mark.parametrize("clave, valor", [("bankroll.banca_inicial", 10000), ("operacion.criterio_go", "x"), ("fuentes.odds_api.plan", "free"),
                                          ("parlays", {"p_min_parlay": 0.15}), ("normalizacion", {"similitud_min": 0.90, "margen_min": 0.08})])
def test_una_clave_que_nadie_lee_ya_no_se_admite(tmp_path, clave, valor):
    """Se borraron porque cambiarlas no hacía nada. Si alguien las vuelve a escribir, el archivo no carga."""
    with pytest.raises(ValueError, match=rf"{re.escape(clave)}: clave desconocida"):
        cargar(_con(BASE, tmp_path, (clave, valor)))


def test_los_valores_que_antes_solo_estaban_en_el_codigo_se_cambian_en_el_archivo(tmp_path):
    boletos = [{"titulo": "Boleto", "p_min": 0.7, "p_max": 0.9}]
    assert cargar(_con(BASE, tmp_path, ("parlays_usuario.boletos", boletos)))["parlays_usuario"]["boletos"] == boletos
    v3 = cargar_v3(_con(V3, tmp_path, ("incertidumbre.n0", 100), ("calibracion_tickets.sigma_liga", {"EPL": 0.1})))
    assert v3["incertidumbre"]["n0"] == 100 and v3["calibracion_tickets"]["sigma_liga"] == {"EPL": 0.1}


def test_todas_las_fallas_salen_juntas(tmp_path):
    with pytest.raises(ValueError) as e:
        cargar(_con(BASE, tmp_path, ("autos", 1), ("valor.umbral_edge", "0,04"), ("bankroll.stake_max_simple_u", FALTA)))
    assert all(x in str(e.value) for x in ("config/config.yaml", "autos", "valor.umbral_edge", "bankroll.stake_max_simple_u"))


@pytest.mark.parametrize("texto", ["", "- a\n- b\n", "hola", "a: [1\n"])
def test_un_archivo_que_no_es_una_configuracion_lo_dice(tmp_path, texto):
    f = tmp_path / "x.yaml"
    f.write_text(texto, encoding="utf-8")
    for cargador, nombre in ((cargar, "config.yaml"), (cargar_v3, "v3_umbrales.yaml")):
        with pytest.raises(ValueError, match=re.escape(nombre)):
            cargador(f)


# ------------------------------------------------------------------ lo que YAML acepta sin avisar
def test_clave_repetida_falla(tmp_path):
    with pytest.raises(ValueError, match=r"config/config\.yaml: la clave 'stake_max_simple_u' está repetida \(línea \d+\)"):
        cargar(_texto(tmp_path, r"^(  stake_max_simple_u: .*)$", r"\1\n  stake_max_simple_u: 1.0"))
    f = tmp_path / "y.yaml"
    f.write_text(RUTA_DEFECTO.read_text(encoding="utf-8") + "\nbankroll:\n  kelly_fraccion_simple: 0.1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="'bankroll' está repetida"):
        cargar(f)
    with pytest.raises(ValueError, match=r"config/v3_umbrales\.yaml: la clave 'p_min_pierna' está repetida"):
        cargar_v3(_texto(tmp_path, r"^(  p_min_pierna: .*)$", r"\1\n  p_min_pierna: 0.5", RUTA_V3))


@pytest.mark.parametrize("clave", ["kelly_fraccion_simple", "umbral_edge", "stake_max_simple_u"])
def test_coma_decimal_falla(tmp_path, clave):
    with pytest.raises(ValueError, match=rf"{clave}(?s:.*)punto decimal"):
        cargar(_texto(tmp_path, rf"^  {clave}: [\d.]+", f"  {clave}: 0,25"))


@pytest.mark.parametrize("clave, dentro, fuera", [("tau_max", 3.0, 3.1), ("tau_max", 0.1, 0), ("peso_min", 0, -1), ("s_base", 1.0, 1.1), ("s_base", 0, -0.1),
                                                  ("modo_ancho", "activo", "encendido"), ("tau_max", 1, FALTA)])
def test_la_incertidumbre_de_los_tickets_tiene_rango(tmp_path, clave, dentro, fuera):
    cargar_v3(_con(V3, tmp_path, (f"dependencia.{clave}", dentro)))
    with pytest.raises(ValueError, match=rf"config/v3_umbrales\.yaml(?s:.*)dependencia\.{clave}"):
        cargar_v3(_con(V3, tmp_path, (f"dependencia.{clave}", fuera)))


# ------------------------------------------------------------------ casas
def test_casa_se_normaliza_a_minusculas(tmp_path):
    cfg = cargar(_con(BASE, tmp_path, ("mercado.casa_ejecucion", " Pinnacle "), ("nfl.casas_preferidas", ["DraftKings"]),
                      ("tenis.cuotas.casas_preferidas", ["Pinnacle"])))
    assert cfg["mercado"]["casa_ejecucion"] == "pinnacle"
    assert cfg["nfl"]["casas_preferidas"] == ["draftkings"] and cfg["tenis"]["cuotas"]["casas_preferidas"] == ["pinnacle"]
    v3 = cargar_v3(_con(V3, tmp_path, ("cerebro2.consenso_mercado.casas_elegibles", ["Pinnacle", "Bet365", "Betway"])))
    assert v3["cerebro2"]["consenso_mercado"]["casas_elegibles"] == ["pinnacle", "bet365", "betway"]


def test_el_nombre_de_la_casa_en_pantalla_no_se_toca():
    assert cargar()["mercado"]["casa_manual_nombre"] == BASE["mercado"]["casa_manual_nombre"]


# ------------------------------------------------------------------ el esquema sigue al archivo
def test_las_variables_de_entorno_no_entran_a_la_validacion(monkeypatch):
    """Los secretos e interruptores del despliegue no son configuración del archivo: tenerlos o no tenerlos no cambia la carga."""
    for v in ("APP_SECRET", "APP_PASSWORD", "ODDS_API_KEY", "GOLMODEL_AUTO", "RENDER"):
        monkeypatch.setenv(v, "x")
    assert cargar() == BASE
    for v in ("APP_SECRET", "APP_PASSWORD", "ODDS_API_KEY", "GOLMODEL_AUTO", "RENDER"):
        monkeypatch.delenv(v)
    assert cargar() == BASE


def test_el_esquema_no_admite_claves_que_el_archivo_ya_no_trae():
    """Quien borra una clave del YAML la borra también del esquema."""
    def sobran(esquema, valor, ruta=""):
        if isinstance(esquema, dict):
            for clave, regla in esquema.items():
                nombre = clave.rstrip("?")
                if nombre not in valor:
                    yield ruta + nombre
                else:
                    yield from sobran(regla, valor[nombre], f"{ruta}{nombre}.")
    assert not set(sobran(config.ESQUEMA, BASE)) and not set(sobran(config.ESQUEMA_V3, V3))
