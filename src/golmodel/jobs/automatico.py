"""Actualizaciones automáticas (plan de pago de The Odds API, 2026-11-18).

Antes las cuotas solo se renovaban al pulsar «Actualizar datos» (en pantalla: «Cuotas: hace 276 min»). El mercado es la señal
más precisa que tenemos (α global = 0: el mercado le gana al modelo en log loss), así que tomar decisiones con cuotas viejas
era la mayor fuente de error evitable. Este hilo corre dentro de la API (mismo proceso y mismo candado que el botón):

* Una vez al día, a `todo_hora` (hora CDMX): «actualizar_todo» (resultados, modelo, lesiones, cuotas, picks, Dashboard).
  Después, NFL y tenis si están activos. Lo que falle se repite a los `reintento_min`, hasta `reintentos_max` veces, y solo eso; las cuotas y los
  deportes de paga no se repiten, porque ya pudieron gastar sus créditos.
* La calibración semanal, que tarda una hora, va sola a `semanal_hora`: con la completa dejaba esperando a las cuotas y las previas.
* Durante el día (entre `hora_inicio` y `hora_fin`): «solo_cuotas» cada `cuotas_cada_min`, o cada `cuotas_cerca_min` si
  algún partido empieza en las próximas `horas_cerca` horas.
* «solo_alineaciones» cada `alineaciones_cada_min` mientras haya un partido que empieza en `alineaciones_ventana_min` sin alineación
  guardada (salen ~1 h antes). Fuente: ESPN (ligas y competiciones mapeadas en proveedores/espn.py) o API-Football si el partido tiene id.
* «previa_partido» al cruzar `previa.minutos_antes` (50) antes de cada horario de partidos (también fuera de `hora_inicio`-`hora_fin`):
  alineaciones → cuotas de los partidos que empiezan pronto → recálculo. Una previa cubre los partidos de los `agrupar_min` siguientes.
* Nunca si ya hay una actualización en curso (del usuario o del job), y nunca si el presupuesto de créditos no alcanza
  (el pipeline lo revisa en cada proveedor).

Cada vuelta empieza por cerrar las corridas cuyo proceso murió. Eso no es una falla (casi siempre es un despliegue): la corrida se relanza en esa
misma vuelta y sigue donde iba. Solo una vez: si vuelve a morir cuenta como intento, para que un proceso que se cae siempre en lo mismo no gaste
sin fin.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import datetime, time as dtime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import psycopg

from golmodel import db, repositorio as repo
from golmodel.ingesta.pipeline import ETAPAS
from golmodel.jobs import deportes, trabajos
from golmodel.servicios import modelo

log = logging.getLogger("golmodel.automatico")
SEMANAL = "calibracion_semanal"             # lo que contesta `decidir`; en `ejecuciones` es una «actualizar_todo» con solo el reajuste


def _hora(txt: str) -> dtime:
    h, m = (int(x) for x in str(txt).split(":"))
    return dtime(h, m)


def _hoy_a_las(cfg: dict, ahora: datetime, hora: str) -> datetime:
    zona = ZoneInfo(cfg["zona_horaria"])
    return datetime.combine(ahora.astimezone(zona).date(), _hora(hora), tzinfo=zona)


def _hora_completa(cfg: dict, ahora: datetime) -> datetime:
    return _hoy_a_las(cfg, ahora, (cfg.get("auto") or {}).get("todo_hora", "07:10"))


def _intentos(corridas: list[dict], etapa: str | None = None) -> list[dict]:
    """Las que cuentan como intento (de esa etapa): todas menos la que murió con su proceso, salvo que la anterior también haya muerto."""
    murio = [c["murio"] if etapa is None else c["etapas"].get(etapa) == "interrumpida" for c in corridas]
    return [c for k, c in enumerate(corridas) if not murio[k] or k and murio[k - 1]]


def _debe_esperar(corridas: list[dict], a: dict, ahora: datetime) -> bool:
    """¿La última acaba de terminar? Sin la espera, la que falla se repetía cada minuto. La que murió con su proceso no espera."""
    espera = timedelta(minutes=float(a.get("reintento_min", 15)))
    return bool(corridas) and corridas[-1] in _intentos(corridas) and ahora - corridas[-1]["terminada_en"] < espera


def _toca_alineaciones(conn, a: dict, ahora: datetime) -> bool:
    """¿Hay un partido que empieza en la ventana (por defecto 90 min) sin alineación guardada, con id de API-Football y sin intento reciente?
    Las alineaciones salen ~1 h antes: a las 07:10 (la actualización completa) todavía no existen. Sin ids de API-Football (plan gratis sin
    temporada actual) esto nunca se cumple y no cuesta nada."""
    from golmodel.ingesta.proveedores.espn import CLAVES_MERCADO_ESPN, LIGAS_ESPN
    cada = float(a.get("alineaciones_cada_min", 10))
    ventana = float(a.get("alineaciones_ventana_min", 100))
    pendiente = conn.execute("""
        SELECT 1 FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE l.activa AND p.estado = 'programado'
          AND (p.api_football_id IS NOT NULL OR l.codigo = ANY(%s) OR l.odds_api_sport_key = ANY(%s))
          AND p.inicio > %s AND p.inicio < %s
          AND NOT EXISTS (SELECT 1 FROM alineaciones x WHERE x.partido_id = p.id AND x.confirmada)
        LIMIT 1""", (list(LIGAS_ESPN), list(CLAVES_MERCADO_ESPN), ahora, ahora + timedelta(minutes=ventana))).fetchone()
    if not pendiente:
        return False
    reciente = conn.execute("""SELECT 1 FROM ejecuciones WHERE tipo = 'solo_alineaciones' AND iniciada_en > %s LIMIT 1""",
                            (ahora - timedelta(minutes=cada),)).fetchone()
    return reciente is None


def _toca_previa(conn, pv: dict, ahora: datetime) -> bool:
    """¿Hay un partido que empieza entre `minutos_min` y `minutos_antes` desde ahora sin una previa lanzada para su horario?
    Cubierto = ya hubo un intento (con cualquier resultado: un fallo no se reintenta en bucle) desde inicio − minutos_antes − agrupar_min."""
    antes = timedelta(minutes=float(pv.get("minutos_antes", 50)))
    minimo = timedelta(minutes=float(pv.get("minutos_min", 15)))
    agrupar = timedelta(minutes=float(pv.get("agrupar_min", 10)))
    inicios = [f["inicio"] for f in conn.execute("""
        SELECT DISTINCT p.inicio FROM partidos p JOIN ligas l ON l.id = p.liga_id
        WHERE l.activa AND p.estado = 'programado' AND p.inicio > %s AND p.inicio <= %s""", (ahora + minimo, ahora + antes))]
    if not inicios:
        return False
    previas = _intentos(repo.corridas(conn, ["previa_partido"], min(inicios) - antes - agrupar))
    return any(all(c["iniciada_en"] < i - antes - agrupar for c in previas) for i in inicios)


def _pidio_todas(c: dict) -> bool:
    """¿Esa corrida llegó a pedir las cuotas de todas las ligas? Una sin etapas vale por su estado."""
    if c["tipo"] == "previa_partido":
        return c["general"]
    return c["etapas"].get("cuotas", "sin_empezar") != "sin_empezar" if c["etapas"] else c["estado"] != "error"


def ultima_general_cuotas(conn) -> datetime | None:
    """Última consulta GENERAL de cuotas (todas las ligas): solo_cuotas, actualizar_todo o una previa que hizo la general. Cuenta aunque haya fallado:
    pudo gastar sus créditos, y repetirla antes de su turno los gastaría otra vez."""
    pidieron = [c for c in repo.corridas(conn, ("solo_cuotas", "actualizar_todo", "previa_partido")) if _pidio_todas(c)]
    return max((c["iniciada_en"] for c in _intentos(pidieron, "cuotas")), default=None)


def _partido_cerca(conn, a: dict, ahora: datetime) -> bool:
    return conn.execute("""SELECT 1 FROM partidos WHERE estado = 'programado' AND inicio > %s AND inicio < %s LIMIT 1""",
                        (ahora, ahora + timedelta(hours=float(a.get("horas_cerca", 3))))).fetchone() is not None


def cadencia_cuotas(conn, a: dict, ahora: datetime) -> timedelta:
    """Cada cuánto toca la consulta general: `cuotas_cerca_min` si algún partido empieza en `horas_cerca` horas, si no `cuotas_cada_min`."""
    return timedelta(minutes=float(a["cuotas_cerca_min" if _partido_cerca(conn, a, ahora) else "cuotas_cada_min"]))


def _completas_de_hoy(conn, cfg: dict, ahora: datetime) -> list[dict]:
    return repo.corridas(conn, ["actualizar_todo"], _hora_completa(cfg, ahora))


def etapas_por_hacer(conn, cfg: dict, ahora: datetime) -> list[str]:
    """Lo que ninguna completa de hoy terminó; nada si ya se repitió `reintentos_max` veces. Las cuotas, solo si hoy nadie ha hecho la consulta general. La
    liquidación va detrás de los resultados: sin ellos no liquidó nada."""
    hoy = _completas_de_hoy(conn, cfg, ahora)
    if len(_intentos(hoy)) > int((cfg.get("auto") or {}).get("reintentos_max", 3)) or any(not c["etapas"] and c["estado"] != "error" for c in hoy):
        return []
    hechas = {etapa for c in hoy for etapa, como in c["etapas"].items() if como == "hecha"}
    if "resultados_xg" not in hechas:
        hechas.discard("liquidacion_clv")
    ultima = ultima_general_cuotas(conn)
    if ultima is not None and ultima >= _hora_completa(cfg, ahora):
        hechas.add("cuotas")
    return [e for e in ETAPAS["actualizar_todo"] if e not in hechas]


def viene_la_completa(conn, cfg: dict, ahora: datetime) -> bool:
    """¿La completa de hoy va a pedir las cuotas y le falta menos de `previa.adelantar_general_min`, o ya le tocaba? Entonces nadie más hace la
    consulta general: serían dos seguidas."""
    adelanto = timedelta(minutes=float(((cfg.get("auto") or {}).get("previa") or {}).get("adelantar_general_min", 60)))
    return ahora >= _hora_completa(cfg, ahora) - adelanto and "cuotas" in etapas_por_hacer(conn, cfg, ahora)


def _toca_semanal(conn, cfg: dict, ahora: datetime) -> bool:
    """¿Ya pasaron `calibracion_semanal_dias` y es de madrugada? Un intento por noche. Si a la completa o a un partido les faltan menos de
    `horas_cerca`, espera a la noche siguiente, pero solo una. La primera de todas la hace la completa."""
    a = cfg["auto"]
    desde, completa = _hoy_a_las(cfg, ahora, a.get("semanal_hora", "02:00")), _hora_completa(cfg, ahora)
    if not desde <= ahora < completa:
        return False
    dias, cada = modelo.dias_sin_calibrar(conn, ahora, ZoneInfo(cfg["zona_horaria"])), cfg["modelo"]["calibracion_semanal_dias"]
    if dias is None or dias < cada or _intentos(repo.corridas(conn, ["actualizar_todo"], desde)):
        return False
    return dias > cada or completa - ahora >= timedelta(hours=float(a.get("horas_cerca", 3))) and not _partido_cerca(conn, a, ahora)


def decidir(conn, cfg: dict, ahora: datetime) -> str | None:
    """Qué actualización toca ahora (o None). Pura respecto a la BD: no lanza nada."""
    a = cfg.get("auto") or {}
    if not a.get("activo"):
        return None
    if conn.execute("SELECT 1 FROM ejecuciones WHERE estado = 'en_curso' AND iniciada_en > %s AND tipo = ANY(%s) LIMIT 1",
                    (ahora - timedelta(hours=3), list(db.TIPOS_FUTBOL))).fetchone():
        return None
    zona = ZoneInfo(cfg["zona_horaria"])
    local = ahora.astimezone(zona)
    pv = a.get("previa") or {}
    if pv.get("activo") and _toca_previa(conn, pv, ahora):       # antes de la ventana horaria: los partidos de las 6:00 también la llevan
        return "previa_partido"
    if _toca_semanal(conn, cfg, ahora):
        return SEMANAL
    if not (_hora(a.get("hora_inicio", "07:00")) <= local.time() <= _hora(a.get("hora_fin", "23:30"))):
        return None
    if ahora >= _hora_completa(cfg, ahora) and etapas_por_hacer(conn, cfg, ahora) \
            and not _debe_esperar(_completas_de_hoy(conn, cfg, ahora), a, ahora):
        return "actualizar_todo"
    if a.get("alineaciones", True) and _toca_alineaciones(conn, a, ahora):
        return "solo_alineaciones"
    ultima = ultima_general_cuotas(conn)
    if (ultima is None or ahora - ultima >= cadencia_cuotas(conn, a, ahora)) and not viene_la_completa(conn, cfg, ahora) \
            and not _debe_esperar(repo.corridas(conn, ["solo_cuotas"], limite=2), a, ahora):
        return "solo_cuotas"
    return None


def _correr(s, tipo: str, fn: Callable[[psycopg.Connection], dict | None]) -> None:
    """Un trabajo de los que siguen al fútbol. Si falla o ya lo corre alguien más, los otros siguen."""
    try:
        if trabajos.correr(s, tipo, fn) is None:
            log.warning("auto: %s no corrió: ya hay uno en curso", tipo)
    except Exception:                                       # noqa: BLE001
        log.exception("auto: %s falló", tipo)


def _otros_deportes(s) -> None:
    """NFL y tenis gastan créditos: van una vez por completa, aunque la completa se reintente o la haya lanzado también otro contenedor."""
    with contextlib.closing(db.conectar(s.dsn)) as conn:
        hoy = _completas_de_hoy(conn, s.cfg, s.reloj())
        ya = {t for t in ("nfl", "tenis") if hoy and _intentos(repo.corridas(conn, [t], hoy[0]["iniciada_en"]))}
    if (s.cfg.get("nfl") or {}).get("activo") and "nfl" not in ya:
        _correr(s, "nfl", partial(deportes.nfl, s))
    if (s.cfg.get("tenis") or {}).get("activo") and "tenis" not in ya:
        _correr(s, "tenis", partial(deportes.tenis, s))


def _tenis_calendario(s) -> None:
    """Tenis sin The Odds API (ESPN + LiveScore, gratis): resultados y partidos nuevos con cada actualización de cuotas. Los momios de
    tenis (con créditos) siguen solo en la diaria."""
    if (s.cfg.get("tenis") or {}).get("activo"):
        _correr(s, "tenis_calendario", partial(deportes.tenis_calendario, s))


def _nba(s) -> None:
    """NBA (ESPN, gratis): calendario, líneas, resultados y lesiones. Se corre con cada actualización porque las líneas y las bajas se mueven."""
    if (s.cfg.get("nba") or {}).get("activo"):
        _correr(s, "nba", partial(deportes.nba, s))


def _registrar_parlays(s, tipo: str) -> None:
    """Guarda lo que muestra hoy la sección de parlays (después de la completa y de cada previa) para medir su efectividad."""
    from golmodel.servicios import parlays_usuario

    def registrar(conn) -> dict:
        ahora = s.reloj()
        return {"registrados": parlays_usuario.registrar(conn, s.cfg, ahora.astimezone(ZoneInfo(s.cfg["zona_horaria"])).date(), ahora, tipo)}
    _correr(s, "parlays_registro", registrar)


@repo.late_como(repo.AUTO)
def un_paso(s) -> str | None:
    """Revisa y, si toca, corre UNA actualización (bloqueante). Devuelve lo que corrió. Da señal de vida al empezar y con cada etapa."""
    if s.registrador:
        s.registrador.vaciar()                              # lo que un corte de la base dejó sin anotar
    ahora = s.reloj()
    with contextlib.closing(db.conectar(s.dsn)) as conn:
        repo.latido(conn, repo.AUTO)
        if n := repo.cerrar_huerfanas(conn):
            log.warning("auto: %s sin terminar: su proceso murió", n)
        conn.commit()
        tipo = decidir(conn, s.cfg, ahora)
        if tipo is None:
            return None
        como = {}
        if tipo == SEMANAL:
            como = {"etapas": ["reajuste_modelo"], "semanal": True}
        elif tipo == "actualizar_todo":
            como = {"etapas": etapas_por_hacer(conn, s.cfg, ahora), "semanal": False}
        s.sincronizar_presupuestos(conn)
        conn.commit()
    try:                                                    # el log va en warning: el nivel que Render muestra con la config de uvicorn
        estado = trabajos.correr_futbol(s, "actualizar_todo" if tipo == SEMANAL else tipo, **como, toca=lambda c: decidir(c, s.cfg, ahora) == tipo,
                                        al_empezar=lambda eid: log.warning("auto: %s (ejecución %s)", tipo, eid))
    except db.Ocupado as e:
        log.warning("auto: %s no corrió: %s", tipo, e)
        return None
    except Exception:                                       # noqa: BLE001 — el siguiente ciclo ve cómo quedó y si toca repetirlo
        log.exception("auto: %s falló", tipo)
        return tipo
    if estado == "error":
        return tipo
    if tipo == "actualizar_todo" and (s.cfg.get("auto") or {}).get("otros_deportes", True):
        _otros_deportes(s)
    if tipo in ("actualizar_todo", "previa_partido"):
        _registrar_parlays(s, tipo)
    if tipo in ("actualizar_todo", "solo_cuotas") and (s.cfg.get("auto") or {}).get("otros_deportes", True):
        _nba(s)
    if tipo == "solo_cuotas" and (s.cfg.get("auto") or {}).get("otros_deportes", True):
        _tenis_calendario(s)
    return tipo


def _corre_aqui() -> bool:
    """Solo en Render (variable RENDER que pone la plataforma) o con GOLMODEL_AUTO=1; nunca en pruebas."""
    return bool(os.environ.get("RENDER") or os.environ.get("GOLMODEL_AUTO") == "1") and os.environ.get("GOLMODEL_AUTO") != "0"


def vigilados() -> tuple[str, ...]:
    """Los procesos de los que esta instalación espera señal de vida: donde no corre el automático, solo el de cierre."""
    return repo.PROCESOS if _corre_aqui() else (repo.CIERRE,)


def arrancar(servicio: Callable[[], object]) -> threading.Thread | None:
    """Hilo de fondo, donde le toca (`_corre_aqui`). `servicio()` da el del proceso; si no se pudo construir (la base no contestaba), se vuelve a
    pedir en cada vuelta. Con `auto.activo` apagado, el hilo no lanza nada."""
    if not _corre_aqui():
        return None

    def bucle():
        time.sleep(90)                                      # deja que la API termine de arrancar
        while True:
            try:
                un_paso(servicio())
            except Exception:                               # noqa: BLE001
                log.exception("auto: ciclo falló")
            time.sleep(60)
    t = threading.Thread(target=bucle, name="golmodel-auto", daemon=True)
    t.start()
    return t
