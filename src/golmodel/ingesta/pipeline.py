"""Botones de actualización: etapas en orden, una falla no detiene las demás.

"Actualizar datos": resultados+xG+calendario -> liquidación y CLV -> reajuste (semanal si
pasaron >= 7 días) -> lesiones -> alineaciones -> cuotas -> recálculo Módulo 1 y 2.
"Actualizar solo cuotas": cuotas -> recálculo.   "Actualizar alineaciones": alineaciones -> recálculo.
"""
from __future__ import annotations

import contextlib
import logging
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg

from golmodel.ingesta.competiciones import elegir_competiciones
from golmodel import db, repositorio as repo
from golmodel.ingesta import estadisticas as est_partido
from golmodel.ingesta import historico_api
from golmodel.ingesta.normalizacion import ResolverEquipos, registrar_temporada
from golmodel.ingesta.proveedores.base import SinPresupuesto
from golmodel.ingesta.proveedores.cadena import Cadena, ResultadoCadena
from golmodel.ingesta.proveedores.football_data_csv import FootballDataCsv
from golmodel.ingesta.tipos import PartidoExterno, Calidad, Capacidad, Solicitud
from golmodel.modelos.contexto import emparejar_jugador
from golmodel.servicios import liquidacion, modelo as svc_modelo, prediccion

log = logging.getLogger(__name__)

ETAPAS = {
    "actualizar_todo": ["resultados_xg", "liquidacion_clv", "reajuste_modelo", "lesiones", "alineaciones",
                        "cuotas", "recalculo_modulos"],
    "solo_cuotas": ["cuotas", "recalculo_modulos"],
    # Sin recalcular: las alineaciones solo avisan en el panel (no cambian ninguna probabilidad) y el job las pide cada 10 min; recalcular
    # cada vez llenaría `predicciones` (inmutables) de filas idénticas.
    "solo_alineaciones": ["alineaciones"],
    "recalcular": ["recalculo_modulos"],          # con las cuotas ya guardadas: 0 consultas a APIs
    # Previa (job, ~50 min antes de cada horario): alineaciones ya publicadas → cuotas SOLO de los partidos que empiezan pronto (el mercado
    # ya descuenta la alineación) → recálculo. Es la que deja «Qué meter», Boletos y el Diario con la información más fresca.
    "previa_partido": ["alineaciones", "cuotas", "recalculo_modulos"],
}


DIAS_SCORES = 3                                   # lo más atrás que llega /scores de The Odds API
SIN_CREDITOS = "sin presupuesto"                  # por qué no se consultó una competición
DIAS_RESULTADOS = 7                               # lo más atrás que piden resultados las consultas normales
MARCADORES = "marcadores de "                     # y la clave de la competición: así se anota en `con_error` que fallaron sus marcadores


def ahora_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Estado:
    conn: object
    cfg: dict
    ahora: datetime
    resolver: ResolverEquipos
    ligas: dict
    modelo: tuple | None = None
    resumen: dict = field(default_factory=dict)
    tipo: str | None = None                       # tipo de la ejecución en curso (la previa limita las cuotas a los partidos próximos)
    semanal: bool | None = None                   # ¿el reajuste calibra? None: si ya toca
    sin_cuotas: bool = False                      # la etapa de cuotas de esta corrida falló, o no trajo ninguna y había de qué pedir
    al_guardar: list[Callable[[], None]] = field(default_factory=list)      # lo que se anota fuera de la base cuando la etapa ya quedó guardada

    @property
    def zona(self) -> ZoneInfo:
        return ZoneInfo(self.cfg["zona_horaria"])

    def hoy(self) -> date:
        return self.ahora.astimezone(self.zona).date()

    def dias(self) -> list[date]:
        return [self.hoy() + timedelta(days=k) for k in self.cfg["recalculo"]["dias"]]


@contextlib.contextmanager
def por_separado(st: Estado, con_error: dict[str, str], clave: str) -> Iterator[None]:
    """Lo de adentro se guarda completo o se deshace solo, y lo demás sigue; la falla queda en `con_error`. Quien confirma es la etapa.
    Si lo que falla es la base (`db.CORTES`, o ya no hay conexión), el error sale y termina la etapa: no tiene caso seguir pagando consultas."""
    try:
        st.conn.execute("SELECT 1")                               # abre la transacción de la etapa si nadie lo ha hecho: sin ella, esto confirmaría solo
        with st.conn.transaction():
            yield
    except psycopg.OperationalError:
        raise
    except Exception as e:                                        # noqa: BLE001
        if st.conn.closed:
            raise
        log.exception("%s falló: se deshace solo eso", clave)
        con_error[clave] = type(e).__name__
        if st.resolver is not None:
            st.resolver = ResolverEquipos(st.conn)                # el anterior recuerda equipos y nombres que se deshicieron


def _anotar(res: dict, clave: str, consultas: Iterable[ResultadoCadena]) -> None:
    """`clave` queda en `hechas` si se contestó lo que se pidió, aunque sea que no hay; si no, en `con_error`."""
    fallas = sorted((not r.mal_formada, r.falla) for r in consultas if r.falla)
    if fallas:
        res["con_error"][clave] = fallas[0][1]
    else:
        res["hechas"].append(clave)


def _por_pedir(res: dict, partidos: Iterable[dict]) -> Iterator[tuple[dict, str]]:
    """Los partidos con id de API-Football que no están ya en `hechas`, cada uno con su clave en el resumen: no se vuelven a pagar."""
    return ((p, clave) for p in partidos if p["api_football_id"] and (clave := f"{p['liga']} #{p['id']}") not in res["hechas"])


def _anotar_partido(res: dict, clave: str, r: ResultadoCadena | None) -> bool:
    """Lo mismo, de un partido y con sus avisos; lo que el plan no cubre solo se avisa, porque repetirlo hoy no sirve. False si lo suyo se deshizo:
    no se cuenta."""
    if clave in res["con_error"]:
        return False
    if r is not None:
        if not r.por_plan:
            _anotar(res, clave, [r])
        if r.falla or r.datos:                                    # que todavía no haya alineación no es un aviso
            res["avisos"] += [a for a in r.avisos if a not in res["avisos"]]
    return True


def _parcial(con_error: dict[str, str]) -> str:
    return f"parcial: falló {', '.join(f'{clave} ({motivo})' for clave, motivo in con_error.items())}; lo demás quedó guardado"


@contextlib.contextmanager
def _xg_aparte(st: Estado, avisos: list[str], clave: str) -> Iterator[None]:
    """El xG no se lleva lo demás de su etapa ni le quita el «ok», porque tiene sustituto: si la base lo rechaza, se deshace solo y se avisa."""
    fallas: dict[str, str] = {}
    with por_separado(st, fallas, clave):
        yield
    avisos += [f"{k}: {v}" for k, v in fallas.items()]


def _avisar_xg(avisos: list[str], r: ResultadoCadena | None) -> list[str]:
    """Sin xG la etapa sigue «ok», porque lo sustituye el xG por tiros; pero queda dicho quién falló y por qué."""
    if r is None:
        return []
    avisos += r.avisos
    return [f"{i.proveedor}: {i.resultado} {i.detalle}".strip() for i in r.intentos] if r.calidad is Calidad.SIN_DATOS else []


def _sumar_mercado(res: dict) -> None:
    """Pasa a la etapa de cuotas lo que falló en las competiciones y el aviso de resultados pendientes."""
    res.setdefault("con_error", {}).update(res["mercado"].get("con_error") or {})
    if n := (res["mercado"].get("resultados") or {}).get("pendientes"):
        res["avisos"].append("1 partido de «solo mercado» ya jugado sigue sin resultado." if n == 1 else
                             f"{n} partidos de «solo mercado» ya jugados siguen sin resultado.")


def _fallo_en_cuotas(res: dict) -> bool:
    """¿Alguna liga o competición se quedó sin sus cuotas por una falla? La de los marcadores es otra consulta."""
    return any(not clave.startswith(MARCADORES) for clave in res["con_error"])


class Pipeline:
    def __init__(self, cfg: dict, cadenas: dict[Capacidad, Cadena], *, dsn: str | None = None,
                 reloj: Callable[[], datetime] = ahora_utc, registrador=None, espn=None, fotmob=None):
        self.cfg, self.cadenas, self.dsn, self.reloj = cfg, cadenas, dsn, reloj
        self.registrador = registrador
        self.espn = espn                                          # FuenteESPN (None en pruebas: sin red)
        self.fotmob = fotmob                                      # FuenteFotMob: lesiones y sanciones reales

    def _http_football_data(self):
        """Cliente HTTP de football-data.co.uk (el del proveedor de CSV de la cadena), o None si no está."""
        csv = self._archivos_football_data()
        return None if csv is None else csv.http

    def _archivos_football_data(self) -> FootballDataCsv | None:
        """El proveedor de los CSV de football-data.co.uk, si la cadena lo trae."""
        return next((e.proveedor for cad in self.cadenas.values() for e in getattr(cad, "eslabones", [])
                     if getattr(e.proveedor, "nombre", "") == "football_data_csv"), None)

    def _proveedor_mercado(self):
        """El proveedor de The Odds API (si la cadena lo trae) para las competiciones solo-mercado."""
        for cad in self.cadenas.values():
            for e in getattr(cad, "eslabones", []):
                if hasattr(e.proveedor, "deportes_futbol"):
                    return e.proveedor
        return None

    def _exigir_creditos(self, costo: int) -> None:
        """`SinPresupuesto` si otra consulta de The Odds API ya no cabe fuera de la reserva de los cierres."""
        for cad in self.cadenas.values():
            if pres := (getattr(cad, "presupuestos", None) or {}).get("odds_api"):
                return pres.exigir(costo)

    # -------------------------------------------------------------- costo
    def costo_estimado(self, tipo: str, etapas: list[str] | None = None) -> dict[str, int]:
        conn = db.conectar(self.dsn)
        try:
            ahora = self.reloj()
            hoy = ahora.astimezone(ZoneInfo(self.cfg["zona_horaria"])).date()
            dias = [hoy + timedelta(days=k) for k in self.cfg["recalculo"]["dias"]]
            partidos = repo.partidos_de_dias(conn, dias)
            con_id = sum(1 for p in partidos if p["api_football_id"])
            cerca = sum(1 for p in partidos if p["api_football_id"] and p["inicio"] - ahora < timedelta(hours=2))
            total: dict[str, int] = defaultdict(int)

            def sumar(cap, n=1, **kw):
                cad = self.cadenas.get(cap)
                if cad:
                    for k, v in cad.costo_estimado(Solicitud(cap, kw.pop("liga", "EPL"), **kw)).items():
                        total[k] += v * n
            ligas = self.cfg["ligas_activas"]
            etapas = ETAPAS[tipo] if etapas is None else etapas
            if "resultados_xg" in etapas:
                for l in ligas:
                    sumar(Capacidad.FIXTURES, liga=l)
                sumar(Capacidad.CALENDARIO, desde=ahora.date() - timedelta(days=4), hasta=ahora.date() + timedelta(days=1))
            if "lesiones" in etapas:
                sumar(Capacidad.LESIONES, con_id)
            if "alineaciones" in etapas:
                sumar(Capacidad.ALINEACIONES, cerca)
            if "cuotas" in etapas:
                if tipo == "previa_partido" and not self._previa_hace_general(conn, ahora):
                    partidos = self._partidos_previa(partidos, ahora)
                for l in sorted({p["liga"] for p in partidos if not p.get("solo_mercado")}):   # solo ligas con partidos próximos
                    sumar(Capacidad.CUOTAS, liga=l)
                cm = self.cfg.get("competiciones_mercado") or {}
                con_mercado = tipo != "previa_partido" or any(p.get("solo_mercado") for p in partidos)
                if cm.get("activo") and self._proveedor_mercado() is not None and tipo != "snapshot_cierre" and con_mercado:
                    total["odds_api"] += int(cm["max_creditos_por_actualizacion"]) + int(cm["max_creditos_resultados"])   # cota superior
            return dict(total)
        finally:
            conn.close()

    # -------------------------------------------------------------- ejecución
    def ejecutar(self, tipo: str, *, ejecucion_id: int | None = None, conn=None, etapas: list[str] | None = None, semanal: bool | None = None) -> int:
        """`conn` ya tiene el candado del fútbol y `ejecucion_id` es su fila (`jobs/trabajos.py::correr_futbol`); sin ellos se ponen aquí. Todo va en la
        conexión del candado: si se corta, la corrida se detiene con ella en vez de seguir sin candado al lado de otra."""
        etapas = ETAPAS[tipo] if etapas is None else etapas
        with db.bloqueo(self.dsn) if conn is None else contextlib.nullcontext(conn) as conn:
            if ejecucion_id is None:
                with conn.transaction():
                    ejecucion_id = repo.nueva_ejecucion(conn, tipo, etapas, self.costo_estimado(tipo, etapas))
            conn.autocommit = False
            try:
                repo.EJECUCION_ACTUAL.set(ejecucion_id)
                st = Estado(conn, self.cfg, self.reloj(), ResolverEquipos(conn), repo.ligas(conn))
                st.tipo, st.semanal = tipo, semanal
                for nombre in etapas:
                    repo.etapa(conn, ejecucion_id, nombre, "en_curso")
                    conn.commit()
                    st.al_guardar.clear()
                    st.sin_cuotas |= nombre == "cuotas"           # hasta que traiga alguna
                    try:
                        resumen = getattr(self, f"_etapa_{nombre}")(st) or {}
                        conn.commit()
                        if nombre == "cuotas":
                            st.sin_cuotas = not resumen.get("sin_partidos") and not any(r.get(k) for r in (resumen, resumen.get("mercado") or {}) for k in ("cuotas", "en_vivo"))
                        for anotar in st.al_guardar:
                            anotar()
                        if con_error := resumen.get("con_error"):         # a medias no cuenta como hecha, aunque lo que salió bien ya se guardó
                            repo.etapa(conn, ejecucion_id, nombre, "error", error=_parcial(con_error), resumen=resumen)
                        else:
                            repo.etapa(conn, ejecucion_id, nombre, "omitida" if resumen.get("omitida") else "ok", resumen=resumen)
                    except Exception as e:  # una etapa que falla no detiene las demás
                        conn.rollback()
                        st.resolver = ResolverEquipos(conn)
                        log.exception("Etapa %s falló", nombre)
                        repo.etapa(conn, ejecucion_id, nombre, "error", error=f"{type(e).__name__}: {e}",
                                   resumen={"traza": traceback.format_exc()[-2000:]})
                    conn.commit()
                repo.cerrar_ejecucion(conn, ejecucion_id)
                conn.commit()
            except Exception:
                with contextlib.suppress(psycopg.Error):
                    conn.rollback()
                self._cerrar_a_medias(ejecucion_id, repo.marcar_interrumpida if conn.closed else repo.marcar_error)
                raise
            finally:
                repo.EJECUCION_ACTUAL.set(None)
        return ejecucion_id

    def _cerrar_a_medias(self, ejecucion_id: int, marcar: Callable) -> None:
        """Con otra conexión: la de la corrida pudo cortarse. Sin base queda «en curso», y la cierra quien revise después que nadie tiene su candado."""
        try:
            with contextlib.closing(db.conectar(self.dsn, sentencia_s=10)) as c:
                marcar(c, ejecucion_id)
                c.commit()
        except psycopg.Error:
            log.exception("No se pudo cerrar la ejecución %s", ejecucion_id)

    def _obtener(self, cap: Capacidad, sol: Solicitud, **kw):
        cad = self.cadenas.get(cap)
        return None if cad is None else cad.obtener(sol, **kw)

    # -------------------------------------------------------------- etapas
    def _hechas_hoy(self, st: Estado, etapa: str) -> set[str]:
        """Lo que ya salió bien en las completas de hoy que quedaron a medias, si esta es del automático: su reintento solo repite lo que falta.
        Quien pulsa el botón lo pide todo otra vez."""
        from golmodel.jobs import automatico as au
        return {r["clave"] for r in st.conn.execute("""
            SELECT DISTINCT h.clave FROM ejecuciones esta JOIN ejecuciones e ON e.tipo = esta.tipo AND e.id <> esta.id AND e.iniciada_en >= %s
            JOIN ejecucion_etapas t ON t.ejecucion_id = e.id AND t.etapa = %s AND t.estado = 'error'
            CROSS JOIN LATERAL jsonb_array_elements_text(t.resumen -> 'hechas') AS h(clave)
            WHERE esta.id = %s AND esta.tipo = 'actualizar_todo' AND esta.disparada_por = 'job'
        """, (au._hora_completa(self.cfg, st.ahora), etapa, repo.EJECUCION_ACTUAL.get()))}

    def _etapa_resultados_xg(self, st: Estado) -> dict:
        ya, hoy = self._hechas_hoy(st, "resultados_xg"), st.hoy()
        res = {"partidos": Counter(), "sin_resolver": 0, "xg": Counter(), "avisos": [], "con_error": {}, "hechas": sorted(ya)}
        motivos = self._llenar_huecos(st, res)
        for codigo in self.cfg["ligas_activas"]:
            if codigo in ya:
                continue
            liga = st.ligas.get(codigo)
            if liga is None:
                res["avisos"].append(f"La liga {codigo} no existe en la base: reinicia la API para aplicar las "
                                     "migraciones (docker compose up -d --build).")
                continue
            suyo = {"partidos": Counter(), "sin_resolver": 0, "xg": Counter(), "historico_api": {}, "estadisticas": {}}
            consultas: list[ResultadoCadena] = []
            al_guardar: list[Callable[[], None]] = []
            with por_separado(st, res["con_error"], codigo):
                temporada = repo.temporada_de(liga, st.ahora)
                # Ligas sin CSV de football-data (Liga MX Femenil): sin histórico, se carga por temporada desde las APIs.
                # Cuesta una consulta por temporada: el reintento del automático no lo repite.
                hist = None if (historico := f"histórico {codigo}") in ya else historico_api.autocargar(
                    st.conn, self.cadenas.get(Capacidad.RESULTADOS), liga, self.cfg["historico"]["temporadas"], hoy, st.resolver, al_guardar=al_guardar.append)
                if hist is not None:
                    suyo["historico_api"] = hist["temporadas"]
                    res["avisos"] += hist["avisos"]
                # Córners/tiros/árbitro (mercados nuevos): tabla aparte, no toca los partidos ni el modelo de goles.
                stats = est_partido.autocargar(st.conn, self._http_football_data(), self.cfg, liga, hoy, st.ahora, al_guardar=al_guardar.append)
                if stats is not None:
                    suyo["estadisticas"] = {k: stats[k] for k in ("guardadas", "sin_partido", "archivos")}
                    res["avisos"] += stats["avisos"]
                for cap in (Capacidad.FIXTURES, Capacidad.RESULTADOS):
                    r = self._obtener(cap, Solicitud(cap, codigo, temporada=temporada, desde=hoy - timedelta(days=DIAS_RESULTADOS), hasta=hoy + timedelta(days=7)),
                                      menos={i.proveedor for x in consultas for i in x.intentos if i.resultado == "error"})
                    if r is None:
                        continue
                    consultas.append(r)
                    res["avisos"] += r.avisos
                    eq = r.calidad is not Calidad.DEGRADADA
                    for ext in r.datos:
                        lid = st.resolver.resolver(r.proveedor, ext.local, liga["id"])
                        vid = st.resolver.resolver(r.proveedor, ext.visitante, liga["id"])
                        if lid is None or vid is None:
                            suyo["sin_resolver"] += 1
                            continue
                        _, accion = repo.upsert_partido(st.conn, liga, ext, lid, vid, equivalente=eq,
                                                        jornadas=self.cfg["crs"]["jornadas"].get(codigo))
                        suyo["partidos"][accion] += 1
                    if cap is Capacidad.FIXTURES and r.calidad is Calidad.OPTIMA:
                        break           # el principal ya trae resultados; RESULTADOS solo si hubo respaldo
                if liga["usa_xg"]:
                    xg: Counter = Counter()
                    with _xg_aparte(st, res["avisos"], f"xG {codigo}"):
                        r = self._obtener(Capacidad.XG, Solicitud(Capacidad.XG, codigo, temporada=temporada))
                        suyo["intentos_xg"] = _avisar_xg(res["avisos"], r)
                        for x in (r.datos if r else []):
                            lid = st.resolver.resolver(r.proveedor, x.local, liga["id"])
                            vid = st.resolver.resolver(r.proveedor, x.visitante, liga["id"])
                            p = repo.buscar_partido(st.conn, liga["id"], lid, vid, x.inicio) if lid and vid else None
                            if p is None:
                                xg["sin_partido"] += 1
                                continue
                            xg[repo.set_xg(st.conn, p["id"], x.xg_local, x.xg_visitante, x.familia_xg)] += 1
                        suyo["xg"] = xg
            if codigo in res["con_error"]:                            # lo que se deshizo no se cuenta ni gasta su intento del día
                continue
            st.al_guardar += al_guardar
            for k in ("partidos", "sin_resolver", "xg"):
                res[k] += suyo[k]
            for k in ("historico_api", "estadisticas", "intentos_xg"):
                if suyo.get(k):
                    res.setdefault(k, {})[codigo] = suyo[k]
            if hist is not None:
                res["hechas"].append(historico)
            _anotar(res, codigo, consultas)
        res["calendario"] = {"estado": "ya se guardó en otra corrida de hoy" if "calendario" in ya else "falló"}
        if "calendario" not in ya:                                    # cuesta una consulta por día de la ventana
            with por_separado(st, res["con_error"], "calendario"):
                res["calendario"] = self._calendario(st)
            if falla := res["calendario"].pop("falla", None):
                res["con_error"]["calendario"] = falla
            elif "registros" in res["calendario"]:
                res["hechas"].append("calendario")
        res["espn"] = self._calendario_espn(st, forzar=True)          # Liguilla, fechas tentativas y resultados que football-data no trae
        if quedan := repo.huecos(st.conn, self.cfg, st.ahora):        # por qué siguen fuera del modelo: lo dice la cobertura por liga
            res["huecos_pendientes"] = {c: motivos.get(c, "No se pudo leer el archivo de la temporada de football-data.") for c in quedan}
        return res

    def _llenar_huecos(self, st: Estado, res: dict) -> dict[str, str]:
        """Las consultas de resultados miran `DIAS_RESULTADOS` atrás. A una liga que estuvo en pausa se le llena lo anterior con los archivos de temporada de
        football-data, que son gratis: completo, o nada. Mientras le falte, no entra al modelo (`servicios/modelo.py::reajustar`).
        Devuelve {liga: por qué no se cerró}."""
        csv: FootballDataCsv | None = self._archivos_football_data()
        motivos: dict[str, str] = {}
        for codigo in repo.huecos(st.conn, self.cfg, st.ahora) if csv is not None else ():
            clave = f"resultados que faltan {codigo}"
            with por_separado(st, res["con_error"], clave):
                suyo: dict = {"avisos": []}                           # si algo falla se deshace todo: tampoco se cuenta
                falla, espera = self._llenar_hueco(st, suyo, csv, codigo)
                res["avisos"] += suyo["avisos"]
                if "partidos" in suyo:
                    res.setdefault("huecos", {})[codigo] = suyo["partidos"]
                if falla:
                    res["con_error"][clave] = falla
                if falla or espera:
                    motivos[codigo] = falla or espera
        return motivos

    def _llenar_hueco(self, st: Estado, suyo: dict, csv: FootballDataCsv, codigo: str) -> tuple[str | None, str | None]:
        """(qué impidió llenarlo o comprobarlo, qué falta esperar). No da el hueco por cerrado si el archivo trae un nombre que nadie reconoce (crearía un
        equipo repetido) o si se quedó atrás: los partidos que siguen pueden no estar ni en la base, y nadie sabría que faltan. Un partido viejo que ni el
        archivo ni ESPN tienen en su fecha no es un resultado que falte: queda como aplazado y se avisa cuál es."""
        from golmodel.servicios import calendario_espn
        liga, tope = st.ligas[codigo], self.cfg["modelo"]["hueco"]["partidos"]
        viejos = [p for p in repo.viejos_sin_marcador(st.conn, self.cfg, st.ahora) if p["codigo"] == codigo]
        temporadas = {repo.temporada_de(liga, x) for x in (st.ahora, *(p["inicio"] for p in viejos))}
        jugados = [p for t in sorted(temporadas) for p in csv.obtener(Solicitud(Capacidad.RESULTADOS, codigo, temporada=t))]
        if not jugados:
            return "El archivo de la temporada de football-data viene vacío.", None
        ids = {n: st.resolver.resolver(csv.nombre, n, liga["id"]) for n in sorted({n for p in jugados for n in (p.local, p.visitante)})}
        if nuevos := [n for n, eid in ids.items() if eid is None]:
            return f"El archivo de football-data trae equipos que no se reconocen: {', '.join(nuevos)}. Di cuáles son en «Nombres por revisar».", None
        hasta = max(p.inicio for p in jugados)
        llega = f"El archivo de football-data llega hasta el {hasta.astimezone(st.zona):%d/%m}"
        if hasta.astimezone(st.zona).date() < (normales := st.hoy() - timedelta(days=DIAS_RESULTADOS)):
            try:
                despues = None if self.espn is None else calendario_espn.jugados_despues(self.espn, codigo, hasta, normales, tope)
            except Exception:                                     # noqa: BLE001 — sin ESPN no se sabe
                log.warning("ESPN no contestó qué se jugó después del archivo de %s", codigo, exc_info=True)
                despues = None
            if despues is None:
                return f"{llega} y no se pudo comprobar con ESPN si después se jugó algo más.", None
            if despues > tope:
                return f"{llega} y después ya se jugaron más partidos. Se vuelve a pedir en la siguiente actualización completa.", None
            if despues:
                suyo["avisos"].append(f"{codigo}: {llega[0].lower()}{llega[1:]} y después se jugaron {despues} que no están.")
        suyo["partidos"] = cargar_historico(st.conn, codigo, pd.DataFrame(jugados), equipos=ids)["partidos"]

        def quedan(de: Iterable[int]) -> list[dict]:
            return [p for p in repo.viejos_sin_marcador(st.conn, self.cfg, st.ahora) if p["id"] in de]

        def lista(ps: list[dict]) -> str:
            return ", ".join(f"{p['local']}-{p['visitante']} ({p['inicio'].astimezone(st.zona):%d/%m})" for p in ps)
        ultimo: dict[int, datetime] = {}
        for p in jugados:
            for n in (p.local, p.visitante):
                ultimo[ids[n]] = max(p.inicio, ultimo.get(ids[n], p.inicio))
        cruces = {(repo.temporada_de(liga, p.inicio), ids[p.local], ids[p.visitante]) for p in jugados}
        # El archivo ya pasó por ahí: es de una temporada terminada, o tiene ese cruce en otra fecha, o algo posterior de los dos equipos
        faltan, actual = quedan({p["id"] for p in viejos}), repo.temporada_de(liga, st.ahora)
        pasados = [p for p in faltan if (t := repo.temporada_de(liga, p["inicio"])) != actual or (t, p["local_id"], p["visitante_id"]) in cruces
                   or all(e in ultimo and ultimo[e] > p["inicio"] + repo.TOLERANCIA_EMPAREJAR for e in (p["local_id"], p["visitante_id"]))]
        if pasados:
            if self.espn is None or not calendario_espn.cerrar_viejos(st.conn, self.espn, self.cfg, st.ahora, pasados):
                return (f"El archivo de football-data no trae {lista(pasados)} y no se pudo comprobar con ESPN si se jugaron. Se vuelve a intentar en la "
                        "siguiente actualización completa; si sigue igual, hay que corregirlos a mano."), None
            if aplazados := quedan({p["id"] for p in pasados}):
                for p in aplazados:
                    repo.marcar_estado(st.conn, p["id"], "pospuesto")
                suyo["avisos"].append(f"{codigo}: ni football-data ni ESPN tienen en su fecha {lista(aplazados)}. Cada uno queda como aplazado y ya no cuenta "
                                     "como resultado que falta; si alguno sí se jugó, hay que corregirlo a mano.")
        esperan = quedan({p["id"] for p in viejos})
        return None, None if not esperan else f"{llega} y todavía no trae {lista(esperan)}. Se vuelve a pedir en la siguiente actualización completa."

    def _calendario_espn(self, st: Estado, *, forzar: bool = False) -> dict | None:
        """Calendario y resultados con ESPN (servicios/calendario_espn.py). Opcional: un fallo no tumba la etapa."""
        if self.espn is None or not (self.cfg.get("calendario_espn") or {}).get("activo", True):
            return None
        from golmodel.servicios import calendario_espn
        try:
            with st.conn.transaction():
                return calendario_espn.conciliar(st.conn, self.espn, self.cfg, st.ahora, forzar=forzar)
        except Exception as e:                                    # noqa: BLE001
            log.warning("calendario ESPN falló", exc_info=True)
            return {"error": f"{type(e).__name__}: {e}"[:200]}

    def _calendario(self, st: Estado) -> dict:
        d0 = st.ahora.date() - timedelta(days=4)
        d1 = st.ahora.date() + timedelta(days=1)
        r = self._obtener(Capacidad.CALENDARIO, Solicitud(Capacidad.CALENDARIO, "EPL", desde=d0, hasta=d1))
        if r is None or not r.datos:                          # seis días sin un partido en el mundo no son un calendario
            return {"falla": None if r is None or r.por_plan else r.falla, "estado": "sin datos: la fatiga del CRS usa solo los partidos ya guardados"}
        ids_liga = {str(l["api_football_id"]) for l in st.ligas.values() if l["api_football_id"]}
        n = 0
        for c in r.datos:
            eid = st.resolver._alias.get((r.proveedor, c.equipo))
            if eid is None:
                continue            # equipo fuera de nuestras ligas: no interesa
            st.conn.execute("""INSERT INTO calendario_equipos (equipo_id, inicio, competicion, es_liga, es_local, fuente)
                               VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (equipo_id, inicio) DO UPDATE SET capturado_en = now()""",
                            (eid, c.inicio, c.competicion, c.id_competicion_externa in ids_liga, c.es_local, r.proveedor))
            n += 1
        d = d0
        while d <= d1:
            st.conn.execute("""INSERT INTO calendario_cobertura (dia, fuente) VALUES (%s, %s)
                               ON CONFLICT (dia) DO UPDATE SET capturado_en = now()""", (d, r.proveedor))
            d += timedelta(days=1)
        return {"registros": n}

    def _etapa_liquidacion_clv(self, st: Estado) -> dict:
        return liquidacion.liquidar(st.conn, self.cfg, st.ahora)

    def _etapa_reajuste_modelo(self, st: Estado) -> dict:
        dias = svc_modelo.dias_sin_calibrar(st.conn, st.ahora, st.zona)
        semanal = dias is None or (dias >= self.cfg["modelo"]["calibracion_semanal_dias"] if st.semanal is None else st.semanal)
        cuotas_pre = pd.DataFrame(st.conn.execute("""
            SELECT q.partido_id, q.seleccion, q.cuota::float8 AS cuota FROM cuotas q
            JOIN casas_apuestas c ON c.id = q.casa_id
            WHERE q.tipo = 'prepartido' AND c.clave = %s
        """, (self.cfg["mercado"]["casa_referencia"].lower(),)).fetchall(), columns=["partido_id", "seleccion", "cuota"])
        vid, modelo, hp = svc_modelo.reajustar(st.conn, self.cfg, st.ahora, semanal=semanal, cuotas_pre=cuotas_pre)
        st.modelo = (vid, modelo, hp)
        return {"version_id": vid, "tipo": "semanal" if semanal else "diario", "n_partidos": modelo.n_partidos,
                "xi": hp["xi"], "vida_media_dias": round(modelo.vida_media_dias, 1), "w_xg": hp["w_xg"],
                "rho": round(modelo.rho, 4), "calibrado": hp.get("calibrado", False),
                "alpha": hp.get("alpha", {}), "motivo": hp.get("motivo")}

    def _etapa_lesiones(self, st: Estado) -> dict:
        res = {"bajas": 0, "partidos": 0, "sin_datos": 0, "produccion_jugadores": 0, "avisos": [], "con_error": {},
               "hechas": sorted(self._hechas_hoy(st, "lesiones"))}
        prod, c = {}, self.cfg["contexto"]
        # Understat da el total de la temporada por liga: quien cambió de liga sigue en la lista de la que dejó, con los mismos minutos. Lo leído se
        # recuerda en el resumen, aparte del club que se muestra; si se pierde, es como la primera carga. Por liga y jugador: su club como viene escrito,
        # sus minutos, `desde` (la corrida a partir de la que pudo sumarlos; 0 si no se sabe) y `hasta` (la primera que los vio). Con minutos en dos
        # ligas, la suya es donde los sumó después: su `desde` no es anterior al `hasta` de la otra.
        temporadas = {x: repo.temporada_de(st.ligas[x], st.ahora) for x in c["ligas_con_ajuste"] if x in self.cfg["ligas_activas"]}
        previa = st.conn.execute("""
            SELECT t.resumen -> 'xg_leidas' AS xg, (SELECT count(*) FROM ejecucion_etapas x WHERE x.etapa = 'lesiones' AND x.id > t.id) AS despues
            FROM ejecucion_etapas t WHERE t.etapa = 'lesiones' AND t.resumen #> '{xg_leidas,ligas}' IS NOT NULL ORDER BY t.id DESC LIMIT 1""").fetchone()
        xg = previa["xg"] if previa else {"corrida": 0, "ligas": {}, "liga_de": {}}
        corrida = xg["corrida"] + max(1, previa["despues"] if previa else 1)     # también cuentan las que se cayeron sin guardar lo leído
        ligas: dict[str, dict] = {}
        for codigo, temporada in temporadas.items():
            m = xg["ligas"].get(codigo)
            if m is None or m["temporada"] != temporada:          # sin memoria de la liga: lo guardado dice quién tiene minutos en ella, no desde cuándo
                filas = st.conn.execute("""
                    SELECT j.understat_id, e.nombre, p.minutos FROM jugador_produccion p JOIN jugadores j ON j.id = p.jugador_id
                    JOIN equipos e ON e.id = p.equipo_id JOIN equipo_temporada t ON t.equipo_id = p.equipo_id AND t.temporada = p.temporada
                    WHERE p.fuente = 'understat' AND p.temporada = %s AND t.liga_id = %s ORDER BY p.minutos""", (temporada, st.ligas[codigo]["id"]))
                m = {"temporada": temporada, "corrida": 0, "filas": {f["understat_id"]: [f["nombre"], f["minutos"], 0, corrida] for f in filas}}
            ligas[codigo] = m
        # liga_de: jugador -> la suya, si está en más de una y se sabe. No sirve la de otra temporada ni la de una liga que ya no se lee.
        liga_de = {u: x for u, x in xg["liga_de"].items() if x in ligas and u in ligas[x]["filas"]}
        res["xg_leidas"] = {"corrida": corrida, "ligas": ligas, "liga_de": liga_de}
        todas = all(m["corrida"] for m in ligas.values())         # si alguna nunca se ha leído, estar en una sola no dice que sea la suya
        antes: dict[str, str | None] = {}                         # jugador -> la liga que se le conocía
        for codigo, m in ligas.items():
            for u in m["filas"]:
                antes[u] = liga_de.get(u) if u in antes else codigo if todas else None
        clubes_hoy: dict[str, dict[str, int | None]] = {}         # liga que sí se leyó -> jugador -> club (None: no se reconoce)

        for codigo, temporada in temporadas.items():
            suya: dict = {}
            m, filas, clubes = ligas[codigo], {}, {}
            with _xg_aparte(st, res["avisos"], f"xG de jugadores {codigo}"):
                r = self._obtener(Capacidad.XG_JUGADORES, Solicitud(Capacidad.XG_JUGADORES, codigo, temporada=temporada))
                if intentos := _avisar_xg(res["avisos"], r):
                    res.setdefault("intentos_xg", {})[codigo] = intentos
                for j in (r.datos if r else []):
                    u = j.id_externo
                    if (fila := m["filas"].get(u)) is None:       # aparece: si la liga ya se había leído, viene de la otra. Entre dos corridas nadie va y vuelve
                        visto = [m["corrida"] and m["corrida"] + 1, corrida]
                    else:
                        visto = [m["corrida"], corrida] if j.minutos > fila[1] else fila[2:]
                    filas[u] = [j.equipo, j.minutos, *visto]
                    clubes[u] = eid = st.resolver.resolver(r.proveedor, j.equipo.split(",")[-1].strip(), st.ligas[codigo]["id"])
                    if eid is None:
                        continue
                    jid = st.conn.execute("""
                        INSERT INTO jugadores (nombre, understat_id) VALUES (%s, %s)
                        ON CONFLICT (understat_id) DO UPDATE SET nombre = EXCLUDED.nombre
                        RETURNING id""", (j.jugador, u)).fetchone()["id"]
                    st.conn.execute("""
                        INSERT INTO jugador_produccion (jugador_id, equipo_id, temporada, fuente, minutos, xg, xa, partidos, tiros)
                        VALUES (%s, %s, %s, 'understat', %s, %s, %s, %s, %s)
                        ON CONFLICT (jugador_id, equipo_id, temporada, fuente)
                        DO UPDATE SET minutos = EXCLUDED.minutos, xg = EXCLUDED.xg, xa = EXCLUDED.xa,
                                      partidos = COALESCE(EXCLUDED.partidos, jugador_produccion.partidos),
                                      tiros = COALESCE(EXCLUDED.tiros, jugador_produccion.tiros)""",
                                    (jid, eid, temporada, j.minutos, j.xg, j.xa, getattr(j, "partidos", None), getattr(j, "tiros", None)))
                    suya.setdefault((eid, temporada), []).append((j.jugador, j.minutos, j.xg, j.xa))
                prod.update(suya)
                res["produccion_jugadores"] += sum(len(x) for x in suya.values())
                if filas:                                         # una lista vacía no dice quién falta: es como no haberla leído
                    m["filas"].update(filas)                      # quien hoy no viene se sigue recordando
                    m["corrida"], clubes_hoy[codigo] = corrida, clubes
        with _xg_aparte(st, res["avisos"], "club actual de los jugadores"):
            club_de: dict[str, int | None] = {}
            for u in dict.fromkeys(u for clubes in clubes_hoy.values() for u in clubes):
                en = {x: m["filas"][u] for x, m in ligas.items() if u in m["filas"]}
                if len(en) == 1:
                    if (eid := clubes_hoy[next(iter(en))][u]) is not None:
                        club_de[u] = eid
                    continue
                liga = antes.get(u)                               # si hoy no se leyó una de las suyas, sigue en la que se le conocía
                if en.keys() <= clubes_hoy.keys():
                    despues = [x for x in en if all(en[x][2] >= en[y][3] for y in en if y != x)]
                    liga = despues[0] if len(despues) == 1 else None
                liga_de.pop(u, None)
                club_de[u] = None
                if liga:
                    liga_de[u] = liga
                    club_de[u] = (clubes_hoy[liga][u] if u in clubes_hoy.get(liga, {}) else
                                  st.resolver.resolver("understat", en[liga][0].split(",")[-1].strip(), st.ligas[liga]["id"]))
            st.conn.execute("""UPDATE jugadores j SET equipo_id = x.club FROM unnest(%s::text[], %s::int[]) AS x(u, club)
                               WHERE j.understat_id = x.u AND j.equipo_id IS DISTINCT FROM x.club""", (list(club_de), list(club_de.values())))
        for p, clave in _por_pedir(res, repo.partidos_de_dias(st.conn, st.dias())):
            r = n = None
            with por_separado(st, res["con_error"], clave):
                r = self._obtener(Capacidad.LESIONES, Solicitud(Capacidad.LESIONES, p["liga"],
                                                                ids_partido={"api_football": str(p["api_football_id"])}))
                if r is not None and r.calidad is not Calidad.SIN_DATOS:
                    llego, n = self.reloj(), 0
                    st.conn.execute("UPDATE contexto_lesiones SET vigente = false WHERE partido_id = %s", (p["id"],))
                    for b in r.datos:
                        eid = st.resolver.resolver(r.proveedor, b.equipo, p["liga_id"])
                        if eid not in (p["local_id"], p["visitante_id"]):
                            continue
                        part = None
                        jugadores = prod.get((eid, p["temporada"]), [])
                        total = sum(x[2] + x[3] for x in jugadores)
                        nombre = emparejar_jugador(b.jugador, [x[0] for x in jugadores], c["similitud_min_jugador"])
                        if nombre and total > 0:
                            x = next(x for x in jugadores if x[0] == nombre)
                            part = (x[2] + x[3]) / total
                        st.conn.execute("""
                            INSERT INTO contexto_lesiones (partido_id, equipo_id, jugador_nombre, tipo, motivo, fuente,
                                capturado_en, participacion, base_participacion)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                                        (p["id"], eid, b.jugador, b.tipo, b.motivo, r.proveedor, llego, part,
                                         "xg_xa" if part is not None else None))
                        n += 1
            if _anotar_partido(res, clave, r):
                res["sin_datos" if n is None else "partidos"] += 1
                res["bajas"] += n or 0
        return res

    def _etapa_alineaciones(self, st: Estado) -> dict:
        res = {"partidos": 0, "jugadores": 0, "avisos": [], "con_error": {}, "hechas": sorted(self._hechas_hoy(st, "alineaciones"))}
        cerca = [p for p in repo.partidos_de_dias(st.conn, st.dias()) if p["inicio"] - st.ahora <= timedelta(hours=2)]
        for p, clave in _por_pedir(res, cerca):
            r = n = None
            with por_separado(st, res["con_error"], clave):
                r = self._obtener(Capacidad.ALINEACIONES, Solicitud(Capacidad.ALINEACIONES, p["liga"],
                                                                    ids_partido={"api_football": str(p["api_football_id"])}))
                if r is not None and r.datos:
                    llego, n = self.reloj(), 0
                    for a in r.datos:
                        eid = st.resolver.resolver(r.proveedor, a.equipo, p["liga_id"])
                        if eid not in (p["local_id"], p["visitante_id"]):
                            continue
                        st.conn.execute("""INSERT INTO alineaciones (partido_id, equipo_id, jugador_nombre, titular, confirmada,
                                           fuente, capturada_en) VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                        (p["id"], eid, a.jugador, a.titular, a.confirmada, r.proveedor, llego))
                        n += 1
            if _anotar_partido(res, clave, r) and n is not None:
                res["partidos"] += 1
                res["jugadores"] += n
        res["nota"] = "las alineaciones se guardan y avisan en el panel (titulares habituales ausentes); no modifican las probabilidades"
        cal = self._calendario_espn(st)                               # cada `calendario_espn.refresco_h` (el job pasa cada 10 min)
        if cal is not None:
            res["calendario_espn"] = cal
        a = (self.cfg.get("alineaciones") or {}).get("espn") or {}
        if self.espn is not None and a.get("activo", True):
            from golmodel.servicios import alineaciones as _al
            with por_separado(st, res["con_error"], "ESPN"):      # que no conteste no llega aquí: lo cuenta en `errores`
                res["espn"] = _al.sincronizar(st.conn, self.espn, st.ahora, ventana_min=float(a.get("ventana_min", 100)),
                                              horizonte_h=float(a.get("horizonte_h", 36)))
                res["con_error"].update({f"ESPN {clave}": motivo for clave, motivo in res["espn"].pop("rechazados").items()})
        f = (self.cfg.get("alineaciones") or {}).get("fotmob") or {}
        if self.fotmob is not None and f.get("activo", True):
            from golmodel.servicios import alineaciones as _al
            with por_separado(st, res["con_error"], "FotMob"):
                res["fotmob"] = _al.sincronizar_fotmob(st.conn, self.fotmob, st.ahora, horizonte_h=float(f.get("horizonte_h", 48)),
                                                       refresco_min=float(f.get("refresco_min", 180)),
                                                       refresco_cerca_min=float(f.get("refresco_cerca_min", 30)), reloj=self.reloj)
                res["con_error"].update({f"FotMob {clave}": motivo for clave, motivo in res["fotmob"].pop("rechazados").items()})
        return res

    def _partidos_previa(self, partidos: list[dict], ahora: datetime) -> list[dict]:
        """Partidos que empiezan dentro de `auto.previa.horizonte_cuotas_min` (los únicos cuyas cuotas pide la previa)."""
        pv = (self.cfg.get("auto") or {}).get("previa") or {}
        hasta = ahora + timedelta(minutes=float(pv.get("horizonte_cuotas_min", 120)))
        return [p for p in partidos if ahora < p["inicio"] <= hasta]

    def _previa_hace_general(self, conn, ahora: datetime) -> bool:
        """¿A la consulta general de cuotas le faltan menos de `auto.previa.adelantar_general_min`? Entonces la previa la hace ella
        (todas las ligas) y cuenta como general: una sola consulta en vez de la previa + la general unos minutos después."""
        from golmodel.jobs import automatico as au
        a = self.cfg.get("auto") or {}
        adelanto = (a.get("previa") or {}).get("adelantar_general_min")
        if adelanto is None or au.viene_la_completa(conn, self.cfg, ahora):
            return False
        ultima = au.ultima_general_cuotas(conn)
        return ultima is None or ahora - ultima >= au.cadencia_cuotas(conn, a, ahora) - timedelta(minutes=float(adelanto))

    def _ventana(self, st: Estado) -> tuple[date, datetime]:
        """El último día que se consulta (el último que muestra la app) y el instante en que termina, en la zona de la app."""
        hasta = st.hoy() + timedelta(days=max(self.cfg["recalculo"]["dias"]))
        return hasta, datetime.combine(hasta + timedelta(days=1), datetime.min.time(), ZoneInfo(self.cfg["zona_horaria"]))

    def _etapa_cuotas(self, st: Estado, *, tipo: str = "actual", cap: Capacidad = Capacidad.CUOTAS,
                      partidos: list[dict] | None = None, _general: bool = False) -> dict:
        if partidos is None and not _general and st.tipo == "previa_partido" and cap is Capacidad.CUOTAS and tipo == "actual":
            if self._previa_hace_general(st.conn, st.ahora):
                res = self._etapa_cuotas(st, _general=True)
                res["completa"] = True                            # automatico.ultima_general_cuotas la cuenta como general
                return res
            proximos = self._partidos_previa(repo.partidos_de_dias(st.conn, st.dias()), st.ahora)
            res = self._etapa_cuotas(st, partidos=[p for p in proximos if not p.get("solo_mercado")])
            if any(p.get("solo_mercado") for p in proximos):     # Champions y demás competiciones solo-mercado
                res["mercado"] = self._competiciones_mercado(st)
                _sumar_mercado(res)
            res["partidos_previa"] = len(proximos)
            if not proximos and not _fallo_en_cuotas(res) and not repo.hay_por_jugar(st.conn, st.dias(), self.reloj()):
                res["sin_partidos"] = True
            return res
        res = {"cuotas": 0, "en_vivo": 0, "sin_partido": 0, "avisos": [], "calidad": {}, "con_error": {}}      # en_vivo: precios de partidos ya empezados, no se guardan
        if cap not in self.cadenas and (self.cfg.get("cadenas") or {}).get(cap.value):
            res["con_error"][cap.value] = "ningún proveedor de la lista tiene llave"
        hoy, (hasta, fin) = st.hoy(), self._ventana(st)
        ligas_obj = {p["liga"] for p in (partidos if partidos is not None else repo.partidos_de_dias(st.conn, st.dias()))
                     if not p.get("solo_mercado")}
        quedan = partidos is None and repo.hay_por_jugar(st.conn, st.dias(), self.reloj())
        if not ligas_obj and partidos is None:
            res["avisos"].append("Sin partidos programados en los próximos días: no se consultaron cuotas "
                                 "(así no se gastan créditos).")
        ids_nuevos: dict[int, str] = {}                           # se fijan al final: hacerlo aparta el partido hasta que termina la etapa
        for codigo in sorted(ligas_obj):
            suyo = {"cuotas": 0, "en_vivo": 0, "sin_partido": 0}
            ids_suyos: dict[int, str] = {}
            liga = st.ligas[codigo]
            with por_separado(st, res["con_error"], codigo):
                ids = ",".join(p["odds_api_id"] for p in partidos or [] if p.get("odds_api_id")) or None
                sol = Solicitud(cap, codigo, temporada=repo.temporada_de(liga, st.ahora), desde=hoy, hasta=hasta, fin=fin,
                                ids_partido={"odds_api": ids} if ids else {}, para_cierre=cap is Capacidad.CUOTAS_CIERRE)
                r = self._obtener(cap, sol)
                if r is None:
                    continue
                res["avisos"] += r.avisos
                grupos: dict = defaultdict(list)
                for q in r.datos:
                    if not q.local and q.id_partido_externo and r.proveedor == "api_football":
                        p = st.conn.execute("SELECT * FROM partidos WHERE api_football_id = %s",
                                            (int(q.id_partido_externo),)).fetchone()
                    else:
                        lid = st.resolver.resolver(r.proveedor, q.local, liga["id"])
                        vid = st.resolver.resolver(r.proveedor, q.visitante, liga["id"])
                        p = repo.buscar_partido(st.conn, liga["id"], lid, vid, q.inicio or st.ahora) if lid and vid else None
                    if p is None:
                        suyo["sin_partido"] += 1
                        detalle = res.setdefault("sin_partido_detalle", [])
                        resumen = f"{codigo}: {q.local} vs {q.visitante}"
                        if len(detalle) < 30 and resumen not in detalle:
                            detalle.append(resumen)                         # visible en el resumen de la etapa: qué eventos no encontraron su partido
                        continue
                    if q.id_partido_externo and r.proveedor == "odds_api" and not p["odds_api_id"]:
                        ids_suyos.setdefault(p["id"], q.id_partido_externo)
                    if tipo == "actual" and repo.ya_empezo(p["inicio"], q.capturada_en, p["estado"]):
                        suyo["en_vivo"] += 1
                        continue
                    grupos[(p["id"], q.casa, q.capturada_en)].append((q.seleccion, q.cuota))
                for (pid, casa, capt), filas in grupos.items():
                    repo.insertar_cuotas(st.conn, pid, repo.casa_id(st.conn, casa), filas, tipo, r.proveedor, capt)
                    suyo["cuotas"] += len(filas)
            if codigo in res["con_error"]:                        # lo que se deshizo no se cuenta
                continue
            for k, n in suyo.items():
                res[k] += n
            ids_nuevos.update(ids_suyos)
            res["calidad"][codigo] = r.calidad.value
            if r.calidad is Calidad.SIN_DATOS and r.falla:
                res["con_error"][codigo] = r.falla
        if partidos is None and tipo == "actual" and cap is Capacidad.CUOTAS:
            res["mercado"] = self._competiciones_mercado(st)
            _sumar_mercado(res)
            mk = res["mercado"]
            if not (quedan or mk["por_jugar"] or mk["avisos"] or _fallo_en_cuotas(res)):
                res["sin_partidos"] = True                        # ya no quedaba ninguno por empezar: que no haya cuotas nuevas no es un atraso
        if quedan := repo.fijar_ids_externos(st.conn, "odds_api", ids_nuevos, self.cfg["db"]["limites"]["candado_s"]):
            res["ids_pendientes"] = quedan                        # otra sesión tenía ocupado un partido: se fijan en la siguiente
        return res

    def _competiciones_mercado(self, st: Estado) -> dict:
        """Competiciones SIN modelo propio (Champions, selecciones…): partidos y cuotas desde The Odds API.
        Descubrimiento y calendario son gratis; solo se piden cuotas (2 créditos) de las que tienen partidos. Las que el proveedor no contestó van por
        su nombre en `sin_respuesta`: no ponen la etapa en error, y la alerta de cuotas las nombra (`servicios/frescura.py`). Las que no se pudieron pagar
        van en `con_error`, que sí la pone. En `sin_revisar` va la clave de cada una a la que le faltó algo, sea por lo que sea: de ahí se sabe a qué
        ligas les falta ver una copa (`servicios/prediccion.py::_copas_a_la_vista`)."""
        cm = self.cfg.get("competiciones_mercado") or {}
        prov = self._proveedor_mercado()
        res = {"competiciones": 0, "partidos": 0, "cuotas": 0, "en_vivo": 0, "creditos": 0, "por_jugar": 0, "avisos": [], "con_error": {}, "sin_respuesta": [],
               "sin_revisar": []}
        if not cm.get("activo") or prov is None:
            return res
        try:
            deportes = prov.deportes_futbol()
        except Exception as e:                                   # noqa: BLE001 — opcional: no tumba la etapa
            res["avisos"].append(f"Competiciones extra: no se pudo listar deportes ({type(e).__name__}).")
            res["sin_respuesta"].append("todas las competiciones sin modelo propio")
            return res
        modeladas = {v for v in getattr(prov, "ligas_claves", {}).values()}   # tras listar: incluye las descubiertas
        elegidos = elegir_competiciones(deportes, modeladas, cm)          # orden de prioridad = orden de los patrones (Champions primero)
        _, fin = self._ventana(st)
        costo_por = len(getattr(prov, "regiones", [1])) * len(getattr(prov, "mercados", [1, 2]))
        tope = int(cm["max_creditos_por_actualizacion"])
        cache: dict = {}
        faltan: set[str] = set()
        for i, d in enumerate(elegidos):
            try:
                if not (eventos := prov.eventos_deporte(d["key"], fin)):
                    continue                                      # sin partidos en la ventana: no gasta créditos
                res["por_jugar"] += sum(not repo.ya_empezo(e.inicio, self.reloj()) for e in eventos)
                if res["creditos"] + costo_por > tope:
                    res["avisos"].append(f"Tope de {tope} créditos: faltan {d.get('title', d['key'])} y siguientes.")
                    faltan |= {x["key"] for x in elegidos[i:]}
                    break
                self._exigir_creditos(costo_por)
                cuotas = prov.cuotas_deporte(d["key"], fin)
            except SinPresupuesto:
                res["con_error"][d.get("title") or d["key"]] = SIN_CREDITOS
                faltan.add(d["key"])
                continue
            except Exception as e:                                # noqa: BLE001 — una competición no tumba las demás
                res["avisos"].append(f"{d.get('title', d['key'])}: {type(e).__name__}")
                res["sin_respuesta"].append(d.get("title") or d["key"])
                faltan.add(d["key"])
                continue
            res["creditos"] += costo_por
            suyo = {"competiciones": 1, "partidos": 0, "cuotas": 0, "en_vivo": 0}
            with por_separado(st, res["con_error"], d["key"]):
                self._guardar_competicion(st, d, cuotas, suyo, cache)
            if d["key"] in res["con_error"]:
                cache.clear()                                     # puede traer equipos que se deshicieron
                faltan.add(d["key"])
                continue
            for k, n in suyo.items():
                res[k] += n
        res["resultados"] = self._resultados_selecciones(st, prov, deportes, cm, cache, res["con_error"])
        res["sin_revisar"] = sorted(faltan | {c.removeprefix(MARCADORES) for c in res["con_error"] if c.startswith(MARCADORES)})
        return res

    def _guardar_competicion(self, st: Estado, d: dict, cuotas: list, suyo: dict, cache: dict) -> None:
        """Partidos y cuotas de una competición. suyo: sus cuentas; solo valen si queda guardada."""
        liga = repo.asegurar_liga_mercado(st.conn, d["key"], d.get("title") or d["key"])
        vistos: set[int] = set()
        grupos: dict = defaultdict(list)
        for q in cuotas:
            lid = repo.equipo_mercado(st.conn, liga["id"], q.local, cache)
            vid = repo.equipo_mercado(st.conn, liga["id"], q.visitante, cache)
            pid, accion = repo.upsert_partido(st.conn, liga, PartidoExterno(
                "odds_api", liga["codigo"], q.inicio, q.local, q.visitante, "programado", id_externo=q.id_partido_externo),
                lid, vid)
            if pid not in vistos:
                vistos.add(pid)
                suyo["partidos"] += 1
            grupos[(pid, q.casa, q.capturada_en)].append((q.seleccion, q.cuota))
        partidos = {p["id"]: p for p in st.conn.execute("SELECT id, inicio, estado FROM partidos WHERE id = ANY(%s)", (list(vistos),))}
        for (pid, casa, capt), filas in grupos.items():
            if repo.ya_empezo(partidos[pid]["inicio"], capt, partidos[pid]["estado"]):
                suyo["en_vivo"] += len(filas)
                continue
            repo.insertar_cuotas(st.conn, pid, repo.casa_id(st.conn, casa), filas, "actual", "odds_api", capt)
            suyo["cuotas"] += len(filas)

    def _resultados_selecciones(self, st: Estado, prov, deportes: list[dict], cm: dict, cache: dict, con_error: dict[str, str]) -> dict:
        """Marcadores de /scores (2 créditos por consulta, con su propio tope) de las competiciones «solo mercado» con partidos jugados sin
        resultado y de las de SELECCIONES activas. Una competición que cerró su fase deja de salir en `deportes`: si tiene pendientes se
        consulta igual. /scores solo trae los últimos `DIAS_SCORES` días: lo más viejo no se paga aquí, lo busca `calendario_espn` donde ESPN
        cubre la competición.

        sin_consultar: claves con pendientes por las que no se preguntó (por viejos, por el tope o por presupuesto)."""
        from golmodel.servicios.pronostico_selecciones import PATRONES_SELECCIONES

        def de_selecciones(clave: str) -> bool:
            return any(x in clave.lower() for x in PATRONES_SELECCIONES)

        def pendientes() -> list[dict]:
            return repo.jugados_sin_resultado(st.conn, st.ahora - timedelta(hours=2), solo_mercado=True)

        tope = int(cm["max_creditos_resultados"])
        titulos = {d["key"]: d.get("title") or d["key"] for d in deportes}
        por_cerrar = {p["clave"] for p in pendientes() if p["clave"] and p["inicio"] > st.ahora - timedelta(days=DIAS_SCORES)}
        relevantes = por_cerrar | {k for k in titulos if de_selecciones(k) and "women" not in k.lower()}
        gastado, consultadas = 0, set()
        res = {"guardados": 0, "pendientes": 0, "sin_consultar": [], "errores": []}
        for k in sorted(relevantes, key=lambda k: (k not in por_cerrar, not de_selecciones(k), k)):
            if gastado + 2 > tope:
                break
            gastado += 2                                          # también si falla: el proveedor pudo cobrarla
            consultadas.add(k)
            try:
                self._exigir_creditos(2)
                partidos = prov.resultados_deporte(k, DIAS_SCORES)
            except SinPresupuesto:                                # las que faltan tampoco se van a poder pagar
                consultadas.discard(k)
                con_error[MARCADORES + k] = SIN_CREDITOS
                break
            except Exception as e:                                # noqa: BLE001 — opcional: una competición no tumba las demás
                res["errores"].append(f"{k}: {type(e).__name__}")
                continue
            if not partidos:
                continue
            guardados, fallos = 0, {}
            with por_separado(st, fallos, k):
                liga = repo.asegurar_liga_mercado(st.conn, k, titulos.get(k, k))
                for p in partidos:
                    lid = repo.equipo_mercado(st.conn, liga["id"], p.local, cache)
                    vid = repo.equipo_mercado(st.conn, liga["id"], p.visitante, cache)
                    _, accion = repo.upsert_partido(st.conn, liga, p, lid, vid)
                    guardados += accion in ("resultado", "nuevo")
            if fallos:                                            # sus cuotas pudieron guardarse: lo que se deshizo son los marcadores
                con_error[MARCADORES + k] = fallos[k]
                continue
            res["guardados"] += guardados
        quedan = pendientes()
        res["pendientes"] = len(quedan)
        res["sin_consultar"] = sorted({p["clave"] or p["codigo"] for p in quedan} - consultadas)
        return res

    def _cierre_dashboard(self, st: Estado) -> int | str:
        """Guarda lo que mostró la app y si se cumplió (dashboard_registro), desde dashboard.desde (arranque de la app).
        Idempotente; un error aquí no tumba el recálculo (savepoint)."""
        from datetime import date as _date

        from golmodel.servicios import aciertos
        cd = self.cfg.get("dashboard") or {}
        hoy = st.hoy()
        desde = _date.fromisoformat(str(cd["desde"])) if cd.get("desde") else hoy - timedelta(days=int(cd.get("dias", 60)))
        try:
            with st.conn.transaction():
                n = aciertos.registrar(st.conn, desde, hoy)
        except Exception as e:                                    # noqa: BLE001
            return f"error: {type(e).__name__}"
        try:                                                      # laboratorio por KPI: re-ajusta cada subrama con el histórico nuevo
            from golmodel.servicios import calibracion_kpi
            with st.conn.transaction():
                calibracion_kpi.correr(st.conn, self.cfg)
        except Exception:                                         # noqa: BLE001
            pass
        return n

    def _etapa_recalculo_modulos(self, st: Estado) -> dict:
        if st.sin_cuotas and st.tipo in ("solo_cuotas", "previa_partido"):       # solo venían por cuotas: saldrían las mismas predicciones otra vez
            return {"omitida": "sin cuotas nuevas", "avisos": ["No se recalculó: la consulta no trajo cuotas nuevas y siguen las predicciones anteriores."]}
        if st.modelo is None:
            cargado = svc_modelo.cargar_modelo(st.conn)
            if cargado is None:
                raise RuntimeError("No hay versión del modelo: ejecuta 'Actualizar datos' primero")
            st.modelo = cargado
        vid, modelo, hp = st.modelo
        ahora = self.reloj()                      # la hora de decidir, no la del arranque: bajar los datos tarda, y un partido puede empezar mientras
        edad = ahora - modelo.datos_hasta
        r = prediccion.recalcular(st.conn, self.cfg, modelo, vid, hp, st.dias(), ahora)
        r["dashboard_registrados"] = self._cierre_dashboard(st)
        if edad > timedelta(days=self.cfg["frescura"]["modelo_max_dias"]):
            r["avisos"].append(f"Modelo con {edad.days} días sin reajuste")
        return r


# ------------------------------------------------------------------ histórico

def cargar_historico(conn, liga_codigo: str, partidos: pd.DataFrame, cuotas: pd.DataFrame | None = None,
                     fuente: str = "football_data_csv", equipos: dict[str, int] | None = None) -> dict:
    """Carga partidos (y cuotas) de football-data como fuente canónica de equipos. `equipos`: {nombre: id} de todos los que vienen, si ya se
    resolvieron; así no da de alta a ninguno."""
    liga = repo.ligas(conn)[liga_codigo]
    n = {"partidos": 0, "cuotas": 0}
    ids = {}
    from golmodel.ingesta.tipos import PartidoExterno
    for r in partidos.itertuples(index=False):
        inicio = r.inicio.to_pydatetime() if hasattr(r.inicio, "to_pydatetime") else r.inicio
        temp = repo.temporada_de(liga, inicio)
        if equipos is None:
            lid = repo.equipo_canonico(conn, r.local, liga["pais"], liga["id"], temp, fuente)
            vid = repo.equipo_canonico(conn, r.visitante, liga["pais"], liga["id"], temp, fuente)
        else:
            lid, vid = equipos[r.local], equipos[r.visitante]
            for eid in (lid, vid):
                registrar_temporada(conn, eid, liga["id"], temp)
        fin = pd.notna(r.goles_local)
        ext = PartidoExterno(fuente, liga_codigo, inicio, r.local, r.visitante,
                             "finalizado" if fin else "programado",
                             goles_local=int(r.goles_local) if fin else None,
                             goles_visitante=int(r.goles_visitante) if fin else None)
        pid, _ = repo.upsert_partido(conn, liga, ext, lid, vid, equivalente=True)
        if hasattr(r, "xg_local") and pd.notna(getattr(r, "xg_local")):
            repo.set_xg(conn, pid, float(r.xg_local), float(r.xg_visitante), "understat")
        ids[(r.local, r.visitante, inicio)] = pid
        n["partidos"] += 1
    repo.marcar_ascendidos(conn, liga["id"])
    if cuotas is not None and not cuotas.empty:
        for (loc, vis, ini, casa, tipo, capt), d in cuotas.groupby(
                ["local", "visitante", "inicio", "casa", "tipo", "capturada_en"]):
            pid = ids.get((loc, vis, ini.to_pydatetime() if hasattr(ini, "to_pydatetime") else ini))
            if pid is None:
                continue
            repo.insertar_cuotas(conn, pid, repo.casa_id(conn, casa), list(zip(d["seleccion"], d["cuota"])),
                                 tipo, fuente, capt)
            n["cuotas"] += len(d)
    return n
