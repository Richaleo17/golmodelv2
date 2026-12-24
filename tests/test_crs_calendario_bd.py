"""Fatiga del CRS con el calendario propio: `partidos` de todas las competiciones de cada equipo, hasta lo que se guarda en `predicciones`."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from golmodel import repositorio as repo
from golmodel.backtest.sintetico import calendario
from golmodel.config import cargar
from golmodel.ingesta.normalizacion import ResolverEquipos
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.proveedores import api_football
from golmodel.ingesta.proveedores.cadena import Cadena, Eslabon, Interruptor
from golmodel.ingesta.tipos import Capacidad
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios import prediccion

from tests.mundo_multiliga import Falso
from tests.test_fase_partidos_bd import _equipos, _jugar, base, bd  # noqa: F401 (fixtures)

CFG = cargar()
AHORA = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)               # viernes; se predice el partido de liga del sábado
INICIO = AHORA + timedelta(hours=29)
HORA, DIA = timedelta(hours=1), timedelta(days=1)


def _version(bd, ahora):
    return bd.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash,
                                                       codigo_version)
                         VALUES ('produccion', 'semanal', %s, 0, '{}', '{}', 'h', 'v') RETURNING id""", (ahora,)).fetchone()["id"]


def _partido(bd, liga, local, visitante, inicio, estado="finalizado"):
    goles = (1, 0) if estado == "finalizado" else (None, None)
    return bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                      (liga["id"], repo.temporada_de(liga, inicio) if not liga["solo_mercado"] else "mercado", inicio, local, visitante,
                       estado, *goles)).fetchone()["id"]


def _predecir(bd, pid, ahora=AHORA, lambdas=(1.9, 0.9), cfg=CFG):
    """La fila que guarda `construir` con un modelo fijo (por defecto, favorito el local)."""
    p = bd.execute("""SELECT p.*, l.codigo AS liga, l.solo_mercado, el.nombre AS local, ev.nombre AS visitante FROM partidos p
                      JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
                      WHERE p.id = %s""", (pid,)).fetchone()
    pesos = {str(p["local_id"]): 20.0, str(p["visitante_id"]): 20.0}
    modelo = SimpleNamespace(peso_efectivo=pesos, rho=-0.05, matriz=lambda *a, gmax=10, **k: matriz_marcadores(*lambdas, -0.05, gmax))
    ctx = prediccion.construir(bd, cfg, modelo, _version(bd, ahora), {}, p, repo.historial(bd, hasta=ahora), ahora)
    return bd.execute("SELECT * FROM predicciones WHERE id = %s", (ctx.prediccion_id,)).fetchone()


REVISION = {"competiciones": 1, "partidos": 1, "cuotas": 9, "creditos": 2, "avisos": [], "resultados": 0}


def _revisar_copas(bd, desde, hasta=AHORA, cada=DIA, **resumen):
    """Revisiones completas de las competiciones de The Odds API, como las guarda la etapa de cuotas de cada actualización."""
    ej = bd.execute("INSERT INTO ejecuciones (tipo, estado) VALUES ('actualizar_todo', 'ok') RETURNING id").fetchone()["id"]
    k = 0
    while desde + k * cada <= hasta:
        bd.execute("""INSERT INTO ejecucion_etapas (ejecucion_id, orden, etapa, estado, iniciada_en, resumen) VALUES (%s, %s, 'cuotas', 'ok', %s, %s)""",
                   (ej, k, desde + k * cada, Jsonb({"cuotas": 0, "avisos": [], "mercado": REVISION | resumen})))
        k += 1


def _mundo(bd, codigo):
    liga, (a, b, c, d) = _equipos(bd, codigo, 4)
    copa = repo.asegurar_liga_mercado(bd, "soccer_uefa_champs_league", "Champions League")
    return SimpleNamespace(bd=bd, liga=liga, copa=copa, a=a, b=b, c=c, d=d, pid=_partido(bd, liga, a, b, INICIO, "programado"))


@pytest.fixture()
def mundo(bd):                                                                                # noqa: F811
    """Liga cuyas copas sigue el sistema (LL), revisadas a diario. El partido del sábado (a contra b) y una competición europea."""
    _revisar_copas(bd, INICIO - 8 * DIA)
    return _mundo(bd, "LL")


@pytest.fixture()
def con_copas_sin_seguir(bd):                                                                 # noqa: F811
    """EPL: las mismas revisiones, pero la FA Cup y la Copa de la Liga no entran al sistema."""
    _revisar_copas(bd, INICIO - 8 * DIA)
    return _mundo(bd, "EPL")


def _fatiga(m, **kw):
    f = _predecir(m.bd, m.pid, **kw)["cr_scores"]["fatiga"]
    return f["disponible"], f["activado"], f["puntos"]


CANSADO, DESCANSADO, SIN_MEDIR = (True, True, 20), (True, False, 0), (False, False, 0)


def test_cuenta_los_partidos_de_todas_las_competiciones(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    assert _fatiga(m) == DESCANSADO                                                            # solo la liga, hace una semana
    _partido(m.bd, m.copa, m.a, m.d, INICIO - 70 * HORA)
    fila = _predecir(m.bd, m.pid)
    f = fila["cr_scores"]["fatiga"]
    assert (f["activado"], f["puntos"], f["valor"]) == (True, 20, 70.0) and "Champions League" in f["detalle"]   # copa: aun de local
    assert fila["crs_favorito"] == "local" and fila["crs_version"] == CFG["crs"]["version"] == "crs_v3"


def test_previo_de_liga_en_casa_no_cansa_y_de_visita_si(mundo):
    m = mundo
    pid = _partido(m.bd, m.liga, m.a, m.c, INICIO - 70 * HORA)
    assert _fatiga(m) == DESCANSADO
    m.bd.execute("UPDATE partidos SET local_id = %s, visitante_id = %s WHERE id = %s", (m.c, m.a, pid))
    assert _fatiga(m) == CANSADO


def test_un_favorito_sin_partido_en_diez_dias_esta_descansado(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.c, m.a, INICIO - 15 * DIA)
    f = _predecir(m.bd, m.pid)["cr_scores"]["fatiga"]
    assert (f["disponible"], f["activado"], f["puntos"], f["valor"]) == (True, False, 0, 360.0)


def test_sin_calendario_conocido_la_fatiga_no_se_mide(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.b, m.c, INICIO - 6 * DIA)                                         # el del rival no sirve
    assert _fatiga(m) == SIN_MEDIR
    dias = CFG["crs"]["umbrales"]["fatiga"]["dias_calendario"]
    _partido(m.bd, m.liga, m.a, m.d, INICIO - (dias + 1) * DIA)                                # lo último que se sabe es de otra temporada
    assert _fatiga(m) == SIN_MEDIR
    _partido(m.bd, m.liga, m.a, m.c, INICIO - (dias - 1) * DIA)
    assert _fatiga(m) == DESCANSADO


def test_se_mide_al_favorito_aunque_no_se_conozca_el_calendario_del_rival(mundo):
    m = mundo
    _partido(m.bd, m.copa, m.d, m.b, INICIO - 70 * HORA)
    assert _fatiga(m) == SIN_MEDIR
    assert _fatiga(m, lambdas=(0.9, 1.9)) == CANSADO                                           # ahora el favorito es el visitante


def test_nada_posterior_al_momento_de_la_prediccion_suma_fatiga(mundo):
    """El partido europeo se juega después de predecir: la fatiga no lo cuenta como jugado ni da por descansado al equipo."""
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    antes = INICIO - 71 * HORA
    copa = _partido(m.bd, m.copa, m.d, m.a, INICIO - 70 * HORA, "programado")
    assert _fatiga(m, ahora=antes) == SIN_MEDIR
    m.bd.execute("UPDATE partidos SET estado = 'finalizado', goles_local = 0, goles_visitante = 3 WHERE id = %s", (copa,))
    assert _fatiga(m, ahora=antes) == SIN_MEDIR                                                # aunque la fila ya tenga resultado
    assert _fatiga(m) == CANSADO
    _partido(m.bd, m.copa, m.a, m.d, INICIO + 3 * DIA, "programado")                           # lo de después del partido no importa
    assert _fatiga(m) == CANSADO


def test_el_marcador_del_partido_previo_no_cambia_la_fatiga(mundo):
    m = mundo
    pid = _partido(m.bd, m.copa, m.d, m.a, INICIO - 60 * HORA)
    una = _predecir(m.bd, m.pid)["cr_scores"]["fatiga"]
    m.bd.execute("UPDATE partidos SET goles_local = 5, goles_visitante = 5 WHERE id = %s", (pid,))
    assert _predecir(m.bd, m.pid)["cr_scores"]["fatiga"] == una


def test_un_partido_previo_sin_confirmar_deja_la_fatiga_sin_medir(mundo):
    """La hora ya pasó y no se sabe si se jugó. Solo estorba si, de haberse jugado, cambiaría la respuesta."""
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 8 * DIA)
    pid = _partido(m.bd, m.copa, m.d, m.a, INICIO - 60 * HORA, "programado")
    assert _fatiga(m) == SIN_MEDIR
    m.bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (INICIO - 5 * DIA, pid))
    assert _fatiga(m) == DESCANSADO
    m.bd.execute("UPDATE partidos SET inicio = %s, estado = 'en_juego' WHERE id = %s", (INICIO - 60 * HORA, pid))
    assert _fatiga(m) == CANSADO


@pytest.mark.parametrize("estado", ["pospuesto", "cancelado", "abandonado"])
def test_un_partido_que_no_se_jugo_no_cansa(mundo, estado):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _partido(m.bd, m.copa, m.d, m.a, INICIO - 60 * HORA, estado)
    assert _fatiga(m) == DESCANSADO


def test_la_fecha_tentativa_del_mismo_partido_no_es_otro_partido(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _partido(m.bd, m.liga, m.a, m.b, INICIO - 48 * HORA, "programado")
    assert _fatiga(m) == DESCANSADO


def test_el_calendario_de_otra_fuente_completa_al_propio(mundo):
    """Las copas que no están en `partidos` entran por `calendario_equipos`, con las mismas reglas."""
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)

    def anotar(inicio, competicion="FA Cup"):
        m.bd.execute("""INSERT INTO calendario_equipos (equipo_id, inicio, competicion, es_liga, es_local, fuente)
                        VALUES (%s, %s, %s, false, true, 'api_football')""", (m.a, inicio, competicion))
    anotar(INICIO - 5 * timedelta(minutes=1), "liga")                                          # el propio partido, con otra hora
    assert _fatiga(m) == DESCANSADO
    anotar(INICIO - 65 * HORA)
    assert _fatiga(m) == CANSADO
    assert _fatiga(m, ahora=INICIO - 66 * HORA) == SIN_MEDIR


def test_las_predicciones_anteriores_no_cambian(mundo):
    m = mundo
    primera = _predecir(m.bd, m.pid)
    _partido(m.bd, m.copa, m.d, m.a, INICIO - 60 * HORA)
    assert _predecir(m.bd, m.pid)["cr_scores"]["fatiga"]["disponible"] and not primera["cr_scores"]["fatiga"]["disponible"]
    assert m.bd.execute("SELECT * FROM predicciones WHERE id = %s", (primera["id"],)).fetchone() == primera


# ------------------------------------------------------------------ descansado solo si se conocen todas sus competiciones

def _anotar(bd, equipo, inicio, competicion="Copa de la Liga", fuente="api_football", capturado=None):
    bd.execute("""INSERT INTO calendario_equipos (equipo_id, inicio, competicion, es_liga, es_local, fuente, capturado_en)
                  VALUES (%s, %s, %s, false, false, %s, %s)""", (equipo, inicio, competicion, fuente, capturado or inicio + 12 * HORA))


def _cubrir(bd, horas, fuente="api_football"):
    """Días cuyo calendario de todas las competiciones ya se descargó: los de esas horas antes del partido."""
    for d in {(INICIO - h * HORA).date() for h in horas}:
        bd.execute("INSERT INTO calendario_cobertura (dia, fuente) VALUES (%s, %s)", (d, fuente))


def test_con_copas_que_no_se_siguen_no_se_da_por_descansado(con_copas_sin_seguir):
    m = con_copas_sin_seguir
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    f = _predecir(m.bd, m.pid)
    assert _fatiga(m) == SIN_MEDIR and not f["crs_completo"]
    assert "FA Cup" in f["cr_scores"]["fatiga"]["detalle"] and "Copa de la Liga" in f["cr_scores"]["fatiga"]["detalle"]
    _partido(m.bd, m.copa, m.d, m.a, INICIO - 70 * HORA)                                       # un partido conocido sí la activa
    assert _fatiga(m) == CANSADO


def test_un_partido_conocido_dentro_del_plazo_decide_aunque_haya_copas_sin_seguir(con_copas_sin_seguir):
    """En 72 horas no cabe otro partido entre ese y el que se predice: el previo se conoce."""
    m = con_copas_sin_seguir
    pid = _partido(m.bd, m.liga, m.a, m.c, INICIO - 70 * HORA)
    assert _fatiga(m) == DESCANSADO
    m.bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (INICIO - 72 * HORA, pid))
    assert _fatiga(m) == SIN_MEDIR


def test_una_copa_que_no_se_sigue_no_quita_el_veto(bd, monkeypatch):                          # noqa: F811
    """Divergencia, brecha y fragilidad activas (60 puntos) y motivación en 0. Sin saber de copas, 60 de 80; cansado, 80 de 100."""
    monkeypatch.setattr(prediccion, "probs_mercado", lambda *a: ({"1X2:1": 0.62, "1X2:X": 0.22, "1X2:2": 0.16}, set(), {}))
    _revisar_copas(bd, INICIO - 8 * DIA)
    pids = {}
    for codigo in ("EPL", "LL"):
        liga, ids = _equipos(bd, codigo, 20)
        for k in range(1, 7):
            pid = _partido(bd, liga, ids[0], ids[1 + k], INICIO - 7 * k * DIA)
            bd.execute("UPDATE partidos SET xg_local = 0.9, xg_visitante = 1.9, fuente_xg = 'understat' WHERE id = %s", (pid,))
        for k in range(8, 20, 2):
            _partido(bd, liga, ids[k], ids[k + 1], INICIO - 8 * DIA)
        pids[codigo] = (_partido(bd, liga, ids[0], ids[1], INICIO, "programado"), ids[0])

    def crs(codigo):
        f = _predecir(bd, pids[codigo][0], lambdas=(1.45, 1.1))
        return f["crs_total"], f["crs_veto"], f["crs_maximo_disponible"]
    assert crs("EPL") == (75, True, 80)
    assert crs("LL") == (60, False, 100)                                                      # aquí sí se sabe que descansó
    for _, equipo in pids.values():
        _anotar(bd, equipo, INICIO - 66 * HORA)
    assert crs("EPL") == crs("LL") == (80, True, 100)


def test_la_descarga_del_calendario_completo_permite_dar_por_descansado(con_copas_sin_seguir):
    m = con_copas_sin_seguir
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _cubrir(m.bd, range(24, 49))
    _anotar(m.bd, m.a, INICIO - 7 * DIA, "liga")
    assert _fatiga(m) == SIN_MEDIR                                                             # falta el primer día del plazo
    m.bd.execute("DELETE FROM calendario_cobertura")
    _cubrir(m.bd, range(24, 73))
    assert _fatiga(m) == DESCANSADO
    m.bd.execute("DELETE FROM calendario_equipos")                                             # esa fuente nunca ha traído a este equipo
    assert _fatiga(m) == SIN_MEDIR


@pytest.mark.parametrize("falla", ["sin revisiones", "con avisos", "hueco de cinco días", "revisión a medias"])
def test_las_copas_que_si_se_siguen_necesitan_revisiones_completas(bd, falla):                # noqa: F811
    """Sin una revisión que alcance cada día del plazo pudo haber una copa que nadie vio."""
    m = _mundo(bd, "LL")
    _partido(bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    if falla == "con avisos":
        _revisar_copas(bd, INICIO - 8 * DIA, avisos=["Tope de 60 créditos: faltan Copa del Rey y siguientes."])
    elif falla == "hueco de cinco días":
        _revisar_copas(bd, INICIO - 8 * DIA, INICIO - 6 * DIA)
        _revisar_copas(bd, AHORA - HORA)
    elif falla == "revisión a medias":
        _revisar_copas(bd, INICIO - 8 * DIA)
        bd.execute("UPDATE ejecucion_etapas SET resumen = resumen #- '{mercado,resultados}'")
    assert _fatiga(m) == SIN_MEDIR
    _revisar_copas(bd, INICIO - 5 * DIA, cada=3 * DIA)                                          # cada una alcanza tres días más
    assert _fatiga(m) == DESCANSADO


AJENAS = ["soccer_turkey_super_league", "soccer_argentina_primera_division", "soccer_efl_champ", "soccer_conmebol_copa_libertadores",
          "soccer_concacaf_leagues_cup", "soccer_uefa_champs_league_women", "soccer_germany_dfb_pokal"]
PROPIAS = ["soccer_spain_copa_del_rey", "soccer_uefa_champs_league", "soccer_uefa_europa_conference_league", "soccer_uefa_champs_league_qualification"]


@pytest.mark.parametrize("faltan, esperado", [([k], DESCANSADO) for k in AJENAS] + [(AJENAS, DESCANSADO), ([], DESCANSADO)]
                         + [([k], SIN_MEDIR) for k in PROPIAS] + [([*AJENAS, PROPIAS[0]], SIN_MEDIR)])
def test_solo_cuentan_las_copas_de_la_liga(bd, faltan, esperado):                              # noqa: F811
    """La Liga: que ocho días no se vea una liga turca no cambia lo que se sabe de sus clubes; que no se vea la Copa del Rey, sí."""
    m = _mundo(bd, "LL")
    _partido(bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _revisar_copas(bd, INICIO - 8 * DIA, sin_revisar=faltan, avisos=[f"{k}: ErrorTransitorio" for k in faltan], con_error={k: "x" for k in faltan[:1]})
    assert _fatiga(m) == esperado


def test_una_revision_de_antes_que_no_dice_que_falto_se_sigue_descartando(bd):                 # noqa: F811
    m = _mundo(bd, "LL")
    _partido(bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _revisar_copas(bd, INICIO - 8 * DIA, avisos=["Super League - Turquía: ErrorTransitorio"])
    assert _fatiga(m) == SIN_MEDIR
    bd.execute("UPDATE ejecucion_etapas SET resumen = jsonb_set(jsonb_set(resumen, '{mercado,avisos}', '[]'), '{mercado,con_error}', '{\"X\": \"sin créditos\"}')")
    assert _fatiga(m) == SIN_MEDIR


def test_una_revision_posterior_a_la_prediccion_no_la_respalda(bd):                          # noqa: F811
    m = _mundo(bd, "LL")
    _partido(bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    antes = AHORA - DIA
    _revisar_copas(bd, AHORA - 4 * DIA, AHORA - 4 * DIA)                                        # alcanza hasta el inicio del viernes
    _revisar_copas(bd, antes + 5 * HORA, antes + 5 * HORA)
    assert _fatiga(m, ahora=antes) == SIN_MEDIR
    assert _fatiga(m) == DESCANSADO


def test_una_copa_desactivada_deja_de_estar_cubierta(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    assert _fatiga(m) == DESCANSADO
    repo.asegurar_liga_mercado(m.bd, "soccer_spain_copa_del_rey", "Copa del Rey")
    assert _fatiga(m) == DESCANSADO
    m.bd.execute("UPDATE ligas SET activa = false WHERE codigo = 'MK:soccer_spain_copa_del_rey'")
    assert _fatiga(m) == SIN_MEDIR


# ------------------------------------------------------------------ solo cuentan los partidos del propio club

@pytest.mark.parametrize("clave, titulo", [("soccer_uefa_champs_league_women", "UEFA Women's Champions League"),
                                           ("soccer_conmebol_copa_libertadores", "Copa Libertadores")])
@pytest.mark.parametrize("estado", ["finalizado", "programado"])
def test_los_partidos_de_otro_equipo_con_el_mismo_nombre_no_cuentan(mundo, clave, titulo, estado):
    """The Odds API llama igual al club femenil y a los homónimos de otro continente: ni cansan ni estorban para medir."""
    m = mundo
    otra = repo.asegurar_liga_mercado(m.bd, clave, titulo)
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    ajeno = _partido(m.bd, otra, m.a, m.d, INICIO - 66 * HORA, estado)
    assert _fatiga(m) == DESCANSADO
    _partido(m.bd, m.copa, m.d, m.a, INICIO - 70 * HORA)
    assert _fatiga(m) == CANSADO                                                               # el propio sigue contando
    m.bd.execute("DELETE FROM partidos WHERE id = %s", (ajeno,))
    assert _fatiga(m) == CANSADO


def test_en_la_liga_femenil_solo_cuentan_competiciones_femeniles(bd):                         # noqa: F811
    m = _mundo(bd, "MXF")
    _partido(bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _partido(bd, repo.asegurar_liga_mercado(bd, "soccer_concacaf_leagues_cup", "Leagues Cup"), m.d, m.a, INICIO - 66 * HORA)
    assert _fatiga(m) == SIN_MEDIR
    _partido(bd, repo.asegurar_liga_mercado(bd, "soccer_concacaf_champions_cup_women", "Concacaf W Champions Cup"), m.d, m.a, INICIO - 66 * HORA)
    assert _fatiga(m) == CANSADO


def test_una_competicion_nueva_del_club_si_cansa(mundo):
    """Una clave que no está en la lista de nadie no se descarta: es un partido conocido del equipo."""
    m = mundo
    _partido(m.bd, repo.asegurar_liga_mercado(m.bd, "soccer_spain_supercopa", "Supercopa"), m.d, m.a, INICIO - 70 * HORA)
    assert _fatiga(m) == CANSADO


# ------------------------------------------------------------------ calendario de otra fuente: solo lo que consta que se jugó

@pytest.mark.parametrize("estado", ["pospuesto", "cancelado"])
def test_el_estado_guardado_del_partido_manda_sobre_el_calendario_de_otra_fuente(mundo, estado):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _partido(m.bd, m.liga, m.c, m.a, INICIO - 60 * HORA, estado)
    _anotar(m.bd, m.a, INICIO - 60 * HORA, "liga")
    assert _fatiga(m) == DESCANSADO


def test_un_partido_anotado_antes_de_jugarse_queda_por_confirmar(mundo):
    m = mundo
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    _anotar(m.bd, m.a, INICIO - 60 * HORA, capturado=INICIO - 80 * HORA)
    assert _fatiga(m) == SIN_MEDIR
    m.bd.execute("UPDATE calendario_equipos SET capturado_en = %s", (INICIO - 50 * HORA,))
    assert _fatiga(m) == CANSADO


def _fixture_api(inicio, estado, equipo="LL 00"):
    return {"fixture": {"id": 1, "date": inicio.isoformat(), "status": {"short": estado}}, "league": {"id": 143, "name": "Copa del Rey"},
            "teams": {"home": {"name": "Otro"}, "away": {"name": equipo}}}


def _descargar_calendario(bd, respuesta, ahora=AHORA):
    prov = Falso("api_football", {Capacidad.CALENDARIO}, lambda s: api_football.parse_calendario({"response": respuesta}))
    prov.vacio_valido = frozenset({Capacidad.CALENDARIO})
    p = Pipeline(CFG, {Capacidad.CALENDARIO: Cadena(Capacidad.CALENDARIO, [Eslabon(prov)], interruptor=Interruptor())})
    return p._calendario(Estado(bd, CFG, ahora, ResolverEquipos(bd), repo.ligas(bd)))


def test_la_descarga_confirma_lo_jugado_y_no_lo_aplazado(mundo):
    m = mundo
    m.bd.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, 'api_football', 'LL 00')", (m.a,))
    _partido(m.bd, m.liga, m.a, m.c, INICIO - 7 * DIA)
    jugado, aplazado = INICIO - 71 * HORA, INICIO - 60 * HORA
    for ini in (jugado, aplazado):
        _anotar(m.bd, m.a, ini, "Copa del Rey", capturado=ini - DIA)                            # bajados la víspera
    assert _fatiga(m) == SIN_MEDIR
    _descargar_calendario(m.bd, [_fixture_api(jugado, "FT"), _fixture_api(aplazado, "PST")])
    c = {r["inicio"]: r["capturado_en"] for r in m.bd.execute("SELECT inicio, capturado_en FROM calendario_equipos")}
    assert c[jugado] > jugado and c[aplazado] == aplazado - DIA                                  # solo se confirma lo que se jugó
    m.bd.execute("DELETE FROM calendario_equipos")
    _descargar_calendario(m.bd, [_fixture_api(aplazado, "PST")])
    assert m.bd.execute("SELECT count(*) AS n FROM calendario_equipos").fetchone()["n"] == 0


def test_una_descarga_vacia_no_cuenta_como_calendario_conocido(mundo):
    """Seis días sin un solo partido en el mundo no es un calendario: es una respuesta sin datos."""
    m = mundo
    _descargar_calendario(m.bd, [])
    assert m.bd.execute("SELECT count(*) AS n FROM calendario_cobertura").fetchone()["n"] == 0
    _descargar_calendario(m.bd, [_fixture_api(AHORA - 3 * DIA, "FT")])
    assert m.bd.execute("SELECT count(*) AS n FROM calendario_cobertura").fetchone()["n"] == 6


# ------------------------------------------------------------------ cuántos partidos se quedan sin CRS

CON_TABLA = {"EPL": 20, "LL": 20, "SA": 20, "L1": 18, "POR": 18, "BR1": 20, "MX1": 18}
CON_XG = ("EPL", "LL", "SA", "L1", "POR")


def test_en_ligas_con_calendario_pocos_partidos_se_quedan_sin_crs(bd, monkeypatch):          # noqa: F811
    """Una jornada de 7 ligas tras 10 jugadas: xG solo donde lo hay, cuotas para todos y un parejo por liga (sin favorito no hay CRS).
    BR1 no tiene xG y juega copas que no entran al sistema: con 2 señales medidas se queda sin CRS, y así debe decirse."""
    _revisar_copas(bd, INICIO - 8 * DIA)
    pids, parejos = {}, set()
    for codigo, n in CON_TABLA.items():
        liga, ids = _equipos(bd, codigo, n)
        _jugar(bd, liga, ids, 10, INICIO - 7 * DIA)
        if codigo in CON_XG:
            bd.execute("UPDATE partidos SET xg_local = 1.5, xg_visitante = 1.1, fuente_xg = 'understat' WHERE liga_id = %s", (liga["id"],))
        for k, (a, b) in enumerate(calendario(ids)[10]):
            pid = _partido(bd, liga, a, b, INICIO, "programado")
            pids[pid] = codigo
            if k == 0:
                parejos.add(pid)
    actual = {}
    monkeypatch.setattr(prediccion, "probs_mercado", lambda *a: (
        {"1X2:1": 0.36, "1X2:X": 0.30, "1X2:2": 0.34} if actual["pid"] in parejos else {"1X2:1": 0.60, "1X2:X": 0.23, "1X2:2": 0.17}, set(), {}))
    sin_crs, disponibles = Counter(), Counter()
    for pid, codigo in pids.items():
        actual["pid"] = pid
        f = _predecir(bd, pid)
        assert (f["crs_alerta"] == "INSUFICIENTE") == (pid in parejos or codigo == "BR1"), codigo
        sin_crs[codigo] += f["crs_alerta"] == "INSUFICIENTE"
        disponibles[codigo] = max(disponibles[codigo], sum(f["cr_scores"][k]["disponible"] for k in CFG["crs"]["pesos"]))
    assert sum(sin_crs.values()) / len(pids) < 0.30
    assert disponibles == {"LL": 5, "EPL": 4, "SA": 4, "L1": 4, "POR": 4, "MX1": 3, "BR1": 2}
