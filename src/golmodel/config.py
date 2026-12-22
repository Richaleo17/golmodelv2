"""Carga y valida config/config.yaml. Cada versión de modelo guarda su hash."""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
from collections.abc import Callable
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

RUTA_DEFECTO = Path(__file__).resolve().parents[2] / "config" / "config.yaml"
RUTA_V3 = Path(__file__).resolve().parents[2] / "config" / "v3_umbrales.yaml"
RUTA_CASAS = Path(__file__).resolve().parents[2] / "config" / "casas.yaml"
SECCIONES_V3 = ("modo_experimental", "cerebro2", "umbrales_provisionales", "tickets", "dependencia", "calibracion_tickets",
                "calibracion_mercado")      # (ligas_femeniles/backtest_oos/sonadoras: documentadas y probadas, pero opcionales para cargar)


# ════════════════════════════════════════════════════════
# 1. El esquema: qué claves hay en cada archivo, de qué tipo y en qué rango.
#    Un `dict` es una sección con sus claves cerradas: una clave que no esté aquí no carga. Con `?` al final la clave puede faltar: nadie la
#    lee todavía, el código la lee y el archivo no la trae, o es una sección opcional de V3 (Beta, soñadoras, backtest). Las demás son
#    obligatorias.
#    Al agregar o borrar una clave en el YAML se agrega o se borra aquí.
# ════════════════════════════════════════════════════════
class Regla(NamedTuple):
    pide: str                                          # termina la frase «debe ser …»
    vale: Callable[[Any], bool]
    arregla: Callable[[Any], Any] = lambda v: v


class Lista(NamedTuple):
    de: Any
    minimo: int = 1


class Mapa(NamedTuple):
    """Sección con nombres libres (ligas, torneos, superficies): se revisa cada valor."""
    de: Any


def _num(minimo: float | None = None, maximo: float | None = None, *, sobre: float | None = None, entero: bool = False, nulo: bool = False,
         nota: str = "") -> Regla:
    """Número entre `minimo` y `maximo`, incluidos; `sobre` = estrictamente mayor. Ni texto, ni true/false, ni infinito."""
    def vale(v: Any) -> bool:
        if v is None:
            return nulo
        return (type(v) is int or not entero and type(v) is float and math.isfinite(v)) and (minimo is None or v >= minimo) \
            and (maximo is None or v <= maximo) and (sobre is None or v > sobre)
    limites = [f"mayor que {sobre}" if sobre is not None else "", f"de {minimo} o más" if minimo is not None else "",
               f"de {maximo} o menos" if maximo is not None else ""]
    partes = ["un entero" if entero else "un número", " y ".join(x for x in limites if x), "o null" if nulo else "", nota]
    return Regla(" ".join(x for x in partes if x), vale)


def _uno_de(*opciones: str) -> Regla:
    return Regla("uno de estos textos: " + ", ".join(opciones), lambda v: isinstance(v, str) and v in opciones)


def _es_zona(v: Any) -> bool:
    try:
        return isinstance(v, str) and bool(v) and bool(ZoneInfo(v))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False


def _es_fecha(v: Any) -> bool:
    try:
        return isinstance(v, str) and date.fromisoformat(v).isoformat() == v
    except ValueError:
        return False


SINO = Regla("un booleano explícito: true o false, sin comillas", lambda v: type(v) is bool)
TEXTO = Regla("texto no vacío", lambda v: isinstance(v, str) and bool(v.strip()))
HORA = Regla('una hora entre comillas, como "07:10"', lambda v: isinstance(v, str) and bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v)))
FECHA = Regla('una fecha entre comillas, como "2026-11-06"', _es_fecha)
ZONA = Regla("una zona horaria que exista, como America/Mexico_City", _es_zona)
CASA = Regla(TEXTO.pide, TEXTO.vale, lambda v: v.strip().lower())      # la clave de una casa se compara siempre en minúsculas
MODO = _uno_de("sombra", "activo")
NUM, PROB, CAMBIO = _num(), _num(0, 1), _num(-1, 1)                    # cualquiera · probabilidad o fracción · cambio relativo
POSITIVO, NO_NEG = _num(sobre=0), _num(0)
CUENTA, CUENTA0 = _num(1, entero=True), _num(0, entero=True)           # enteros: desde 1 · desde 0
CUOTA = _num(sobre=1)

# Los topes de las invariantes 4, 5 y 10 (docs/arquitectura/07_decision.md). Subir uno es cambiar una promesa del producto: se decide primero en
# docs/decisiones.md y se cambia aquí y en tests/test_config.py.
_PROMESA = "(tope del producto: docs/decisiones.md, 2026-12-22)"
KELLY_SIMPLE, KELLY_PARLAY = (_num(sobre=0, maximo=x, nota=_PROMESA) for x in (0.25, 0.10))
STAKE_SIMPLE, STAKE_PARLAY, EXPOSICION = (_num(sobre=0, maximo=x, nota=_PROMESA) for x in (2.0, 0.5, 5.0))
MIN_CASAS = _num(3, entero=True, nota=_PROMESA)
RESERVA_MAX = 0.30                                                     # parte del plan de cada llave que se puede apartar
UNIDAD = _num(sobre=0, maximo=0.05)                                    # 1u, como fracción de la banca

_COPA = {"nombre": TEXTO, "clave?": TEXTO, "meses?": Lista(_num(1, 12, entero=True))}
_PAR = {"propio": CAMBIO, "rival": CAMBIO}

ESQUEMA: dict[str, Any] = {
    "zona_horaria": ZONA,
    "ligas_activas": Lista(TEXTO), "ligas_excluidas": Lista(TEXTO, 0), "ligas_excluidas_patrones": Lista(TEXTO, 0),
    "historico": {"temporadas": CUENTA},
    "fuentes": {
        "api_football": {"plan?": TEXTO, "limite_diario": CUENTA, "reserva_diaria": CUENTA},
        "odds_api": {"plan?": TEXTO, "creditos_mensuales": CUENTA, "reserva_cierres": CUENTA, "regiones": Lista(TEXTO), "mercados": Lista(TEXTO)},
        "understat": {"min_segundos_entre_requests": NO_NEG},
        "football_data?": {"usar_cierre_como_respaldo?": SINO},
        "football_data_org?": {"plan?": TEXTO}, "thesportsdb?": {"plan?": TEXTO}},
    "cadenas": {c: Lista(TEXTO, 0) for c in ("fixtures", "resultados", "xg", "xg_jugadores", "lesiones", "alineaciones", "cuotas",
                                             "cuotas_cierre", "calendario")},
    "frescura": {"cuotas_max_min": POSITIVO, "cuotas_max_min_cerca": POSITIVO, "horas_cerca_inicio": NO_NEG, "modelo_max_dias": POSITIVO},
    "cierre": {"minutos_antes": POSITIVO, "solo_partidos_con_picks": SINO, "reintentos": CUENTA},
    "elo_clubes": {"activo": SINO, "min_partidos": CUENTA0, "min_partidos_liga": CUENTA0, "frac_validacion": _num(sobre=0, maximo=0.9),
                   "mejora_min": NO_NEG, "parametros": {"k": POSITIVO, "hfa_inicial": NUM, "hfa_memoria": POSITIVO, "inicial": POSITIVO,
                                                        "regresion_temporada": PROB}},
    "auto": {"activo": SINO, "todo_hora": HORA, "hora_inicio": HORA, "hora_fin": HORA, "cuotas_cada_min": POSITIVO, "cuotas_cerca_min": POSITIVO,
             "horas_cerca": NO_NEG, "otros_deportes": SINO, "alineaciones": SINO, "alineaciones_cada_min": POSITIVO,
             "alineaciones_ventana_min": POSITIVO,
             "previa": {"activo": SINO, "minutos_antes": POSITIVO, "minutos_min": NO_NEG, "agrupar_min": NO_NEG, "horizonte_cuotas_min": POSITIVO,
                        "adelantar_general_min": NO_NEG}},
    "modelo": {"familia_xg": TEXTO, "goles_max": CUENTA, "calibracion_semanal_dias": POSITIVO, "decaimiento_xi_inicial": NO_NEG, "w_xg_inicial": PROB,
               "xg_tiros": {"activo": SINO, "coef_arco": NUM, "coef_fuera": NUM}, "l2_lambda_inicial": NO_NEG,
               "prior_ascendidos": _uno_de("ninguno", "promedio_historico"), "l2_ascendidos": NO_NEG, "rho_limites": Lista(CAMBIO, 2),
               "rho_prior": {"media": CAMBIO, "desviacion": POSITIVO}, "rejilla_calibracion": {"xi": Lista(NO_NEG), "w_xg": Lista(PROB)}},
    "contexto": {"tope_ajuste_lambda": _num(-1, 0), "minutos_min_jugador": NO_NEG, "ligas_con_ajuste": Lista(TEXTO, 0), "factor_reemplazo": PROB,
                 "tipos_con_ajuste": Lista(TEXTO, 0), "similitud_min_jugador": PROB},
    # Con dict(…) porque R30 cuenta como «casa fija» todo archivo que escriba entre comillas la clave de la casa de ejecución. Aquí no se elige
    # ninguna casa: solo se declara la clave. `casa_referencia` no se pasa a minúsculas: lo hace quien la lee, y cambiarla movería la huella.
    "mercado": dict(metodo_devig=_uno_de("shin", "potencia"), casa_referencia=TEXTO, casa_ejecucion=CASA, casa_manual_nombre=TEXTO,
                    alpha_por_defecto=PROB, factor_alpha_no_calibrado=PROB, umbral_extra_no_calibrado=PROB,
                    umbral_extra_referencia_sustituta=_num(0.02, 1, nota=_PROMESA), min_casas_consenso=MIN_CASAS),
    "crs": {
        "version": TEXTO,
        "pesos": {k: NO_NEG for k in ("divergencia_xpts", "brecha_probabilidad", "fatiga", "motivacion", "fragilidad_defensiva")},
        "umbrales": {"divergencia_xpts": {"partidos": CUENTA, "puntos": NO_NEG}, "brecha_probabilidad": PROB,
                     "fatiga": {"horas_descanso": POSITIVO, "solo_si_previo_copa_o_fuera": SINO, "dias_calendario": POSITIVO},
                     "motivacion": {"puntos_lucha": NO_NEG}, "fragilidad_defensiva": {"partidos": CUENTA, "xga": NO_NEG}},
        "min_prob_favorito": PROB, "min_parametros_disponibles": _num(1, 5, entero=True),
        "alerta": {"alta": _num(0, 100), "media": _num(sobre=0, maximo=100)},
        "veto": {"umbral": _num(sobre=0, maximo=100), "aplica_simples": SINO, "selecciones": Lista(TEXTO)},
        "ajuste_favorito": {"modo": MODO, "reduccion_lambda": PROB, "criterio_activacion?": TEXTO,
                            "criterio_propuesto?": {"crs_min": _num(0, 100), "n_min": CUENTA}},
        "jornadas": Mapa(_num(1, entero=True, nulo=True)),
        "copas": {"vigente_hasta": FECHA, "europeas?": Lista(_COPA), "ligas": Mapa(Lista(_COPA, 0))},
        "objetivos": Mapa(Lista({"tipo": _uno_de("titulo", "clasificacion", "playoff", "descenso"), "ultima_posicion": CUENTA}, 0))},
    "sugerencias": {"p_segura": PROB, "p_equilibrada": PROB, "confianza_min_segura": _num(0, 10), "cuota_justa_minima": _num(1), "valor_p_min": PROB,
                    "valor_ev_sospechoso": NO_NEG, "max_por_partido": CUENTA, "max_mejores": CUENTA,
                    "rompe": {"caida_modelo_vs_mercado": PROB, "empate_alto": PROB, "confianza_max": _num(0, 10), "peso_bajo": NO_NEG}},
    "competiciones_mercado": {"activo": SINO, "max_creditos_por_actualizacion": CUENTA0, "max_creditos_resultados": CUENTA0,
                              "patrones": Lista(TEXTO, 0), "excluir": Lista(TEXTO, 0),
                              "femeniles": Lista({"nombre": TEXTO, "todos": Lista(Lista(TEXTO))}, 0)},
    "corners": {"ligas": Lista(TEXTO, 0), "decaimiento_xi": NO_NEG, "l2": NO_NEG, "l2_arbitro": NO_NEG, "min_partidos_arbitro": CUENTA0,
                "min_partidos_liga": CUENTA0, "lineas_total": Lista(POSITIVO), "lineas_equipo": Lista(POSITIVO)},
    "tarjetas": {"activo": SINO, "ligas": Lista(TEXTO, 0), "decaimiento_xi": NO_NEG, "l2": NO_NEG, "l2_arbitro": NO_NEG,
                 "min_partidos_arbitro": CUENTA0, "min_partidos_liga": CUENTA0, "lineas_total": Lista(POSITIVO)},
    "props": {"ligas": Lista(TEXTO, 0), "minutos_min_temporada": NO_NEG, "minutos_titular": _num(0, 90), "minutos_suplente": _num(0, 90),
              "tasa_al_arco": PROB, "factor_rival_limites": Lista(POSITIVO, 2), "max_jugadores_por_equipo": CUENTA, "tiros_minimos": Lista(CUENTA)},
    "mercados_extendidos": {"sorteos_parametros": CUENTA, "sorteos_partido": CUENTA, "spearman_goles_corners": CAMBIO, "rho_tiros_goles": CAMBIO},
    "nfl": {
        "activo": SINO, "temporadas_historico": CUENTA, "peso_modelo": PROB, "dias?": CUENTA, "umbral_edge": _num(sobre=0, maximo=1),
        "casas_preferidas": Lista(CASA), "aviso": TEXTO,
        "cuotas": {"sport_key": TEXTO, "regiones": Lista(TEXTO), "mercados": Lista(TEXTO)},
        "epa": {"activo": SINO, "temporadas": CUENTA0},
        "simulacion": {"activo": SINO, "simulaciones": CUENTA, "ruido_puntos": NO_NEG},
        "modelo": {"elo_inicial": POSITIVO, "elo_media": POSITIVO, "k_elo": POSITIVO, "mov": SINO, "k_playoffs_mult": NO_NEG, "hfa_elo": NUM,
                   "hfa_adaptativa": SINO, "hfa_memoria_juegos": POSITIVO, "hfa_puntos": NUM, "elo_por_punto": POSITIVO, "regresion_temporada": PROB,
                   "epa_n0_jugadas": NO_NEG, "jugadas_por_partido": POSITIVO, "peso_epa": PROB, "puntos_n0": NO_NEG, "decaimiento_por_juego": PROB,
                   "sigma_margen": POSITIVO, "sigma_total": POSITIVO, "min_juegos_sigma": CUENTA,
                   "qb_suplente": {"activo": SINO, "delta_elo": NUM, "ventana": CUENTA, "min_habitual": CUENTA}}},
    "tenis": {
        "activo": SINO, "circuitos": Lista(_uno_de("atp", "wta")), "temporadas_historico": CUENTA0,
        "fuente_historico": _uno_de("sackmann", "tennis_data"), "espn": SINO, "espn_reprocesar_dias": CUENTA0,
        "challenger": {"activo": SINO, "temporadas": CUENTA0, "livescore": SINO, "competencias": Lista(TEXTO, 0)},
        "dias": CUENTA, "peso_modelo": PROB, "min_partidos_modelo": CUENTA0, "aviso": TEXTO,
        "cuotas": {"regiones": Lista(TEXTO), "casas_preferidas": Lista(CASA), "max_torneos": CUENTA0},
        "superficies": Mapa(_uno_de("Clay", "Grass", "Hard")),
        "modelo": {"elo_inicial": POSITIVO, "k0": POSITIVO, "k_offset": NO_NEG, "k_shape": NO_NEG, "w_superficie": {"atp": PROB, "wta": PROB},
                   "escala": POSITIVO, "ajuste_cinco_sets": SINO}},
    "valor": {k: _num(sobre=0, maximo=1) for k in ("umbral_edge", "umbral_edge_sgp", "umbral_edge_sgp_sin_mercado")},
    "parlays": {"bloques_min": _num(3, 5, entero=True), "bloques_max": _num(3, 5, entero=True), "p_min_bloque?": PROB, "cuota_min_bloque": CUOTA,
                "cuota_max_bloque": CUOTA, "p_min_parlay?": PROB, "max_selecciones_sgp?": CUENTA, "redundancia_ratio": PROB, "top_n_partidos?": CUENTA,
                "alternativas?": CUENTA0},
    "bankroll": {"unidad_pct_banca": UNIDAD, "kelly_fraccion_simple": KELLY_SIMPLE, "kelly_fraccion_parlay?": KELLY_PARLAY,
                 "stake_max_simple_u": STAKE_SIMPLE, "stake_max_parlay_u?": STAKE_PARLAY, "exposicion_diaria_max_u": EXPOSICION,
                 "max_simples_con_stake_por_partido": CUENTA, "banca_inicial?": POSITIVO},
    "liquidacion": {"dias_espera_cierre_csv": CUENTA0},
    "recalculo": {"dias": Lista(CUENTA0)},
    "normalizacion": {"similitud_min": PROB, "margen_min": PROB},
    "operacion": {"picks_min_paper": CUENTA, "criterio_go?": TEXTO},
    "acceso": {"proxies_confiables": _num(0, 10, entero=True, nulo=True)},
    "usuarios": {"codigo_dias": _num(1, 365, entero=True)},
    "selecciones_modelo": {"activo": SINO, "url_historico": TEXTO, "anos_historial": CUENTA, "decaimiento_xi": NO_NEG, "tope_goles": CUENTA,
                           "l2": NO_NEG, "rho": CAMBIO, "pesos_torneo": Mapa(NO_NEG), "alpha": PROB, "peso_min": NO_NEG},
    "factores_partido": {
        "activo": SINO, "aplicar_sobre_mercado": PROB, "escala_clubes": PROB, "aplicar_clubes": SINO, "tope_total": PROB,
        "altitud": {"umbral_m": NO_NEG, "por_1000m_propio": CAMBIO, "por_1000m_rival": CAMBIO, "tope": PROB},
        "clima": {"umbral_delta_c": NO_NEG, "por_grado": CAMBIO, "tope": PROB, "calor_c": NUM, "calor_ambos": CAMBIO, "frio_c": NUM,
                  "frio_ambos": CAMBIO},
        "motivacion": {k: _PAR for k in ("necesita_ganar", "le_sirve_empate", "nada_en_juego", "amistoso")},
        "bajas": {"tope": PROB, "peso": {"estrella": NO_NEG, "titular": NO_NEG, "rotacion": NO_NEG},
                  "roles": {k: _PAR for k in ("delantero", "extremo", "medio", "lateral", "defensa", "portero")}},
        "ambiente": {"local": CAMBIO, "visitante": CAMBIO}},
    "parlays_usuario": {
        "dias": CUENTA, "que_meter": Lista(CUENTA), "sonadoras": Lista(CUENTA), "p_min": PROB, "p_max": PROB, "jugadas": Lista(TEXTO),
        "cerebro2": {"activo": SINO, "aviso_pp": PROB, "veto_pp": PROB, "frescura_aviso_h": POSITIVO}, "confianza_min": _num(0, 10),
        "incluir_nfl": SINO, "incluir_tenis": SINO, "incluir_nba": SINO,
        "boletos?": Lista({"titulo": TEXTO, "p_min": PROB, "p_max": PROB}), "boleto_piernas?": CUENTA},
    "dashboard": {"dias": CUENTA, "desde": FECHA, "linea_base": Mapa(PROB)},
    "calibracion_kpi": {"modo": MODO, "min_n": CUENTA, "frac_prueba": _num(sobre=0, maximo=0.9), "l2": NO_NEG, "mejora_min": NO_NEG, "z": NO_NEG},
    "calendario_espn": {"activo": SINO, "dias_atras": CUENTA0, "dias_atras_solo_mercado": _num(0, 30, entero=True), "dias_adelante": CUENTA0,
                        "ventana_dias": CUENTA0, "refresco_h": NO_NEG},
    "alineaciones": {"espn": {"activo": SINO, "ventana_min": POSITIVO, "horizonte_h": POSITIVO},
                     "fotmob": {"activo": SINO, "horizonte_h": POSITIVO, "refresco_min": NO_NEG, "refresco_cerca_min": NO_NEG}},
    "nba": {"activo": SINO, "dias": CUENTA, "max_jugadores": CUENTA0},
    "api": {"max_cuerpo_kb": {"general": CUENTA, "boleto": CUENTA}},
}

ESQUEMA_V3: dict[str, Any] = {
    "modo_experimental": SINO,
    "modo_operativo_beta?": {"activo": SINO, "kelly_fraccion_parlay": KELLY_PARLAY, "sello": TEXTO, "banner": TEXTO},
    "cerebro2": {
        "consenso_mercado": {"casas_elegibles": Lista(CASA), "metodo_devig": _uno_de("power", "shin"), "agregacion?": TEXTO,
                             "renormalizar_grupo?": SINO, "n_min": MIN_CASAS},
        "umbrales": {"ev_cons_aviso_margen": NO_NEG, "crs_aviso_desde": _num(0, 100), "ic_aviso_frac": PROB, "frescura_aviso_horas": POSITIVO,
                     "frescura_abstencion_horas": POSITIVO, "timeout_s": POSITIVO},
        "metacalibracion": {"n_min": CUENTA, "estados_aprobados": Lista(TEXTO), "bootstrap_ic": PROB, "bootstrap_n": CUENTA,
                            "bootstrap_semilla": CUENTA0, "wilson_z": POSITIVO}},
    "devig_c1?": {"casa_referencia?": TEXTO, "metodo?": TEXTO},
    "umbrales_provisionales": {"q_conservador?": PROB, "sigma_g?": NO_NEG, "k_piernas_por_liga": CUENTA, "lift_max": _num(1), "ic_max_rel": POSITIVO,
                               "umbral_ev_cons_ticket": PROB, "d_mm_edge_max_pp": PROB, "d_mm_rechazo_pp": PROB, "js_degradar_bits": PROB,
                               "tasa_rechazos_correctos_min?": PROB, "viabilidad_min_tickets?": CUENTA0, "viabilidad_por_dias?": CUENTA},
    "bankroll": {"kelly_fraccion_simple": KELLY_SIMPLE, "kelly_fraccion_parlay": KELLY_PARLAY, "unidad_pct_banca": UNIDAD,
                 "stake_max_parlay_u": STAKE_PARLAY},
    "tickets": {"tamano_alta_min": CUENTA, "tamano_alta_max": CUENTA, "tamano_reducido_min": _num(2, entero=True), "top_n_piernas": CUENTA,
                "max_cestas_evaluadas": CUENTA, "p_min_pierna": PROB, "crs_max_pierna": _num(0, 100), "max_edad_horas": POSITIVO,
                "ev_cons_pierna_min": CAMBIO, "cache_max_entradas": CUENTA0},
    "dependencia": {"n_draws": CUENTA, "percentil_conservador": PROB, "ic": Lista(PROB, 2)},
    "calibracion_tickets": {
        "q": PROB, "delta_cobertura": PROB, "gate_bins": CUENTA, "gate_n_min_bin": CUENTA, "n_min_cestas_segmento": CUENTA, "n0?": NO_NEG,
        "n_draws": CUENTA, "presupuesto_min_por_temporada_liga?": NO_NEG, "calibrado_con?": _uno_de("no_calibrado", "sinteticos", "oos_real"),
        "sigma_g?": NO_NEG, "sigma_liga?": (NO_NEG, Mapa(NO_NEG)),
        "cestas_historicas": {"paso_dias": CUENTA, "n_cestas_por_dia": CUENTA, "estratos_ancho": _num(sobre=0, maximo=1), "sobremuestreo": CUENTA,
                              "mezcla_alta_p": PROB, "exponente_alta_p": NO_NEG},
        "version_provisional": {"c_global": POSITIVO, "sigma_liga": (NO_NEG, Mapa(NO_NEG)), "sigma_g": NO_NEG}},
    "incertidumbre?": {"n0?": NO_NEG, "n_min_segmento?": CUENTA, "q?": PROB, "delta_cobertura?": PROB, "gate_bins?": CUENTA, "gate_n_min_bin?": CUENTA},
    "sonadoras?": {"p_min_pierna": PROB, "crs_max": _num(0, 100), "n_min": CUENTA, "n_max": CUENTA, "cuota_objetivo": CUOTA,
                   "stake_pct_banca": UNIDAD, "stake_max_u": STAKE_PARLAY},
    "ligas_femeniles?": {"nombres?": Lista(TEXTO, 0), "modo?": TEXTO, "techo_estado?": TEXTO, "entran_al_backtest?": SINO,
                         "con_modelo_propio?": Lista({"nombre": TEXTO, "codigo": TEXTO, "desde": FECHA, "techo_estado": TEXTO,
                                                      "entran_al_backtest": SINO, "motivo": TEXTO}, 0)},
    "sonadoras_analiticas?": {"p_min_pierna": PROB, "cuota_min_pierna": CUOTA, "n_max_piernas": CUENTA, "max_por_partido": CUENTA, "ancho_haz": CUENTA,
                              "max_evaluadas": CUENTA, "sorteos_cribado": Lista(CUENTA, 2), "alternativas": CUENTA0, "umbral_ev_valor": CAMBIO,
                              "cuota_max_permitida": CUOTA, "stake_pct_banca": UNIDAD, "rango_por_defecto": Lista(CUOTA, 2)},
    "backtest_oos?": {
        "n_folds": CUENTA, "embargo_dias": CUENTA0, "min_cestas_entrenamiento": CUENTA, "folds_min_validos?": CUENTA, "casa": CASA,
        "min_buckets_poblados": CUENTA,
        "prueba_calibracion_media": {"p_media_minima": PROB, "n_grupos": CUENTA, "min_cestas_por_grupo": CUENTA, "min_eventos_esperados_por_grupo": NO_NEG,
                                     "nivel_intervalo": PROB, "min_grupos_dentro": CUENTA0, "control_negativo_factores": Lista(POSITIVO, 0),
                                     "z_grosero": POSITIVO},
        "prueba_sobredispersion": {"min_partidos_por_grupo": CUENTA, "min_grupos": CUENTA, "alfa": PROB, "n_simulaciones_nulo": CUENTA,
                                   "r_latente_objetivo": PROB, "potencia_min": PROB, "n_simulaciones_potencia": CUENTA},
        "protocolo_sigma_g": {"grid": Lista(NO_NEG, 0), "min_cestas_entre_ligas": CUENTA0, "min_dias_cobertura": CUENTA0, "reduccion_logloss_min": NO_NEG,
                              "ic_nivel": PROB, "bootstrap_n": CUENTA, "folds_estables_min": CUENTA0}},
    "validacion?": {"cobertura_min_buckets?": CUENTA, "cobertura_min_neff_bucket?": CUENTA, "cobertura_min_neff_total?": CUENTA,
                    "tickets_min_validacion?": CUENTA, "discriminacion_min_por_lado?": CUENTA, "bootstrap_ic?": PROB, "wilson_ic?": PROB},
    "calibracion_mercado": {"n_min_platt": CUENTA, "n_min_isotonica": CUENTA, "margen_logloss": NO_NEG, "n0": NO_NEG, "rangos_cuota": Lista(CUOTA),
                            "gate_bins": CUENTA, "gate_n_min_bin": CUENTA, "gate_z": POSITIVO, "gate_fraccion_bins_ok": PROB, "gate_k_ece": POSITIVO},
}


# ════════════════════════════════════════════════════════
# 2. La revisión
# ════════════════════════════════════════════════════════
def _revisar(valor: Any, regla: Any, ruta: str, fallas: list[str]) -> Any:
    """`valor` contra su regla. Anota en `fallas` qué clave está mal y qué hacer; devuelve el valor, con las casas en minúsculas."""
    if type(regla) is tuple:                               # cualquiera de las dos formas: escalar o por nombre
        regla = regla[isinstance(valor, dict)]
    if isinstance(regla, Regla):
        if not regla.vale(valor):
            coma = " Usa punto decimal, no coma." if isinstance(valor, str) and re.fullmatch(r"\s*-?\d+,\d+\s*", valor) else ""
            fallas.append(f"{ruta}: vale {repr(valor)[:80]} y debe ser {regla.pide}.{coma}")
            return valor
        return regla.arregla(valor)
    if isinstance(regla, Lista):
        if not isinstance(valor, list) or len(valor) < regla.minimo:
            fallas.append(f"{ruta}: debe ser una lista entre corchetes" + (f" con {regla.minimo} o más elementos." if regla.minimo else "."))
            return valor
        return [_revisar(x, regla.de, f"{ruta}[{i}]", fallas) for i, x in enumerate(valor)]
    if not isinstance(valor, dict):
        fallas.append(f"{ruta}: debe ser una sección con sus claves debajo.")
        return valor
    if isinstance(regla, Mapa):
        return {k: _revisar(v, regla.de, f"{ruta}.{k}", fallas) for k, v in valor.items()}
    pre = f"{ruta}." if ruta else ""
    conocidas = {k.rstrip("?"): r for k, r in regla.items()}
    fallas += [f"{pre}{k}: falta. Agrégala con su valor." for k in regla if not k.endswith("?") and k not in valor]
    out = {}
    for k, v in valor.items():
        if k in conocidas:
            v = _revisar(v, conocidas[k], f"{pre}{k}", fallas)
        else:
            parecida = difflib.get_close_matches(str(k), conocidas, n=1)
            fallas.append(f"{pre}{k}: clave desconocida" + (f"; ¿quisiste decir '{parecida[0]}'?" if parecida else ".")
                          + " Corrígela o bórrala; si es nueva, agrégala al esquema de src/golmodel/config.py.")
        out[k] = v
    return out


def _sin_claves_repetidas(nodo: yaml.Node | None, archivo: str) -> None:
    """YAML se queda con la última de dos claves iguales sin avisar. Aquí es un error, con su línea."""
    if isinstance(nodo, yaml.MappingNode):
        vistas = set()
        for clave, valor in nodo.value:
            if isinstance(clave, yaml.ScalarNode):
                if (clave.tag, clave.value) in vistas:
                    raise ValueError(f"{archivo}: la clave '{clave.value}' está repetida (línea {clave.start_mark.line + 1}). Deja una sola.")
                vistas.add((clave.tag, clave.value))
            _sin_claves_repetidas(valor, archivo)
    elif isinstance(nodo, yaml.SequenceNode):
        for x in nodo.value:
            _sin_claves_repetidas(x, archivo)


def _leer_yaml(ruta: Path | str, archivo: str) -> Any:
    try:
        lector = yaml.SafeLoader(Path(ruta).read_text(encoding="utf-8"))
        try:
            nodo = lector.get_single_node()
            _sin_claves_repetidas(nodo, archivo)
            return None if nodo is None else lector.construct_document(nodo)
        finally:
            lector.dispose()
    except UnicodeDecodeError as e:
        raise ValueError(f"{archivo} no está guardado en UTF-8: {e}") from e
    except yaml.YAMLError as e:
        raise ValueError(f"{archivo} no es un YAML válido: {e}") from e


def _exigir(archivo: str, fallas: list[str]) -> None:
    if fallas:
        raise ValueError(f"{archivo} no se puede cargar. Corrige:\n- " + "\n- ".join(fallas))


def _cargar(ruta: Path | str, archivo: str, esquema: dict[str, Any]) -> dict[str, Any]:
    cfg, fallas = _leer_yaml(ruta, archivo), []
    if not isinstance(cfg, dict):
        raise ValueError(f"{archivo} está vacío o no es una configuración: debe traer sus secciones con sus claves")
    cfg = _revisar(cfg, esquema, "", fallas)
    _exigir(archivo, fallas)
    return cfg


def cargar(ruta: Path | str = RUTA_DEFECTO) -> dict[str, Any]:
    """Carga config/config.yaml y lo revisa contra ESQUEMA. ValueError, con todas las fallas juntas, si algo no cuadra."""
    archivo = "config/config.yaml"
    cfg = _cargar(ruta, archivo, ESQUEMA)
    v, p, c, pu = (cfg[k] for k in ("valor", "parlays", "crs", "parlays_usuario"))
    af, oa = cfg["fuentes"]["api_football"], cfg["fuentes"]["odds_api"]
    cruzadas = sorted(set(cfg["ligas_activas"]) & set(cfg["ligas_excluidas"]))
    rho = cfg["modelo"]["rho_limites"]
    _exigir(archivo, [falla for falla, mal in (
        ("valor.umbral_edge: se requiere umbral_edge <= umbral_edge_sgp <= umbral_edge_sgp_sin_mercado.",
         not v["umbral_edge"] <= v["umbral_edge_sgp"] <= v["umbral_edge_sgp_sin_mercado"]),
        ("parlays.bloques_min: no puede pasar de parlays.bloques_max.", p["bloques_min"] > p["bloques_max"]),
        ("parlays.cuota_min_bloque: debe ser menor que parlays.cuota_max_bloque.", p["cuota_min_bloque"] >= p["cuota_max_bloque"]),
        ("crs.pesos: los 5 parámetros deben sumar 100.", sum(c["pesos"].values()) != 100),
        ("crs.alerta.media: se requiere alerta.media <= alerta.alta <= veto.umbral.",
         not c["alerta"]["media"] <= c["alerta"]["alta"] <= c["veto"]["umbral"]),
        (f"ligas_excluidas: {', '.join(cruzadas)} también está en ligas_activas. Déjala en una sola lista.", bool(cruzadas)),
        ("modelo.rho_limites: son dos números, el menor primero.", len(rho) != 2 or rho[0] >= rho[1]),
        ("parlays_usuario.p_min: debe ser menor que parlays_usuario.p_max.", pu["p_min"] >= pu["p_max"]),
        *((f"fuentes.{clave}: la reserva no puede pasar del {RESERVA_MAX:.0%} del plan ({plan}) {_PROMESA}.", reserva > RESERVA_MAX * plan)
          for clave, reserva, plan in (("api_football.reserva_diaria", af["reserva_diaria"], af["limite_diario"]),
                                       ("odds_api.reserva_cierres", oa["reserva_cierres"], oa["creditos_mensuales"])))) if mal])
    return cfg


def cargar_v3(ruta: Path | str = RUTA_V3) -> dict[str, Any]:
    """Carga config/v3_umbrales.yaml (política PROVISIONAL de V3) y lo revisa contra ESQUEMA_V3."""
    archivo = "config/v3_umbrales.yaml"
    cfg = _cargar(ruta, archivo, ESQUEMA_V3)
    t, u, r = cfg["tickets"], cfg["umbrales_provisionales"], cfg["cerebro2"]["umbrales"]
    _exigir(archivo, [falla for falla, mal in (
        ("tickets.tamano_alta_min: se requiere tamano_reducido_min <= tamano_alta_min <= tamano_alta_max.",
         not t["tamano_reducido_min"] <= t["tamano_alta_min"] <= t["tamano_alta_max"]),
        ("umbrales_provisionales.d_mm_edge_max_pp: no puede pasar de d_mm_rechazo_pp.", u["d_mm_edge_max_pp"] > u["d_mm_rechazo_pp"]),
        ("cerebro2.umbrales.frescura_aviso_horas: no puede pasar de frescura_abstencion_horas.",
         r["frescura_aviso_horas"] > r["frescura_abstencion_horas"])) if mal])
    return cfg


def cargar_casas(ruta: Path | str = RUTA_CASAS) -> dict[str, Any]:
    """Carga config/casas.yaml. Va aparte de `cargar`: no entra a la huella del modelo. Cada perfil lo valida casas.py."""
    cfg = _leer_yaml(ruta, "casas.yaml")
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
