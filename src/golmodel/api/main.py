"""API FastAPI de golmodelv2.

    uvicorn golmodel.api.main:app --port 8000
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
from pathlib import Path
from collections.abc import Callable, Iterator
from datetime import date, datetime, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field

from golmodel import acceso, db, limites, migraciones, repositorio as repo, usuarios
from golmodel.api import lector, rutas, seguridad
from golmodel.config import cargar, cargar_v3, config
from golmodel.ingesta.pipeline import ETAPAS, Pipeline
from golmodel.ingesta.proveedores.cadena import Interruptor
from golmodel.ingesta.proveedores.registro import construir_cadenas, construir_presupuestos, construir_proveedores
from golmodel.modelos.mercados import CONDICIONES
from golmodel.servicios import boleto, captura, catalogo, sugerencias, vistas


class Servicio:
    """Estado compartido de la app (inyectable en pruebas)."""

    def __init__(self, cfg: dict | None = None, cadenas: dict | None = None, dsn: str | None = None,
                 reloj=lambda: datetime.now(timezone.utc)):
        self.cfg = cfg or cargar()
        self.dsn = dsn
        self.reloj = reloj
        self.interruptor = Interruptor()
        self.registrador = None
        if cadenas is None:
            self.registrador = repo.registrador_api(dsn)
            provs = construir_proveedores(self.cfg, dict(os.environ), registrar=self.registrador)
            self.presupuestos = construir_presupuestos(self.cfg)
            cadenas = construir_cadenas(self.cfg, provs, self.presupuestos, self.interruptor)
        espn = None
        if self.registrador is not None:                          # construcción real; las pruebas inyectan proveedores simulados y no usan la red
            from golmodel.ingesta.proveedores.espn import FuenteESPN
            from golmodel.ingesta.proveedores.fotmob import FuenteFotMob
            espn = FuenteESPN(registrar=self.registrador)
            fotmob = FuenteFotMob(registrar=self.registrador)
        else:
            fotmob = None
        self.pipeline = Pipeline(self.cfg, cadenas, dsn=dsn, reloj=reloj, registrador=self.registrador, espn=espn, fotmob=fotmob)
        self._revisar_base()

    def _revisar_base(self) -> None:
        """La base ya llega al día (scripts/iniciar_nube.py): esto lo comprueba y, si alguien arrancó la API sin pasar por ahí, aplica lo que falte.
        Una migración que falla lanza `migraciones.Fallo` y no hay Servicio: la API no trabaja con un esquema a medias."""
        log = logging.getLogger(__name__)
        try:
            c = db.conectar(self.dsn)
        except psycopg.Error as e:
            log.warning("La base no responde: no se revisaron las migraciones (%s)", type(e).__name__)
            return
        with contextlib.closing(c):
            migraciones.aplicar(c)
            if self.registrador is None:           # las pruebas inyectan proveedores simulados
                return
            try:
                repo.sincronizar_ligas(c, self.cfg)
                for nombre, dup, liga in repo.reparar_duplicados_mercado(c):
                    log.warning("Equipo duplicado fundido: %s (%s → %s)", nombre, dup, liga)
                c.commit()
            except psycopg.Error as e:
                log.warning("No se pudieron sincronizar las ligas ni fundir los equipos duplicados: %s", e)

    def sincronizar_presupuestos(self, conn) -> None:
        """El presupuesto en memoria arranca con lo ya gastado hoy/este mes (llamadas_api)."""
        for prov, c in repo.consumo_actual(conn).items():
            p = getattr(self, "presupuestos", {}).get(prov)
            if p:
                p.usado = int((c["hoy_utc"] if p.periodo == "dia" else c["mes_utc"]) or 0)      # NULL (sin consumo hoy/este mes) = 0; antes `or 0` solo cubría el mes
                p.restante_reportado = c["restante_reportado"]


app = FastAPI(title="golmodelv2", version="0.1.0")
app.router.route_class = limites.Ruta                           # antes de declarar rutas: revisan lo que reciben. Un APIRouter lleva la misma clase (limites.py)
_servicio: Servicio | None = None
RUTA_WEB = Path(__file__).resolve().parents[3] / "web"          # la PWA estática (celular); en Docker: /app/web
# Cabeceras de /app y todo lo que cuelga de ahí. La política dice de dónde puede cargar cosas la PWA: un origen nuevo en web/ se agrega también aquí
# (tests/test_pwa.py lo compara). Los estilos en línea se admiten solo como atributo `style` (barras y colores); los navegadores que no conocen
# `style-src-elem` usan `style-src`. `blob:` es la foto del boleto mientras se prepara. El resto (API, service worker, manifiesto) es del mismo origen.
CABECERAS_WEB = {
    "Cache-Control": "no-cache",                                # revalidar siempre: nunca un app.js viejo tras desplegar
    "Content-Security-Policy": "; ".join((
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "style-src-elem 'self' https://fonts.googleapis.com",
        "font-src https://fonts.gstatic.com",
        "img-src 'self' blob: https://a.espncdn.com https://flagcdn.com",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'")),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

app.add_exception_handler(RequestValidationError, limites.error_validacion)
app.add_exception_handler(Exception, limites.error_interno)
_KB = config()["api"]["max_cuerpo_kb"]
app.add_middleware(limites.LimiteCuerpo, general_kb=_KB["general"], por_ruta_kb={"/boleto/leer": _KB["boleto"]})   # antes de `proteger`: queda por dentro


@app.middleware("http")
async def proteger(request: Request, call_next):
    """Candado de TODA la API (contraseña con dos roles; ver api/seguridad.py). Sin APP_PASSWORD y solo en local queda abierta, como siempre."""
    status, detalle, rol = seguridad.decidir(request.method, request.url.path, request.headers.get("authorization"), os.environ)
    if status:
        return JSONResponse({"detail": detalle}, status_code=status)
    request.state.rol = rol
    ruta = request.url.path
    if not seguridad.es_publica(ruta) and seguridad.modo(os.environ) == "login":
        try:                                                                  # el registro de accesos nunca tumba una petición
            ident = seguridad.identidad(request.headers.get("authorization"), os.environ)
            if ident:
                r, uid = ident
                ip, disp = _ip(request), usuarios.dispositivo_corto(request.headers.get("user-agent"))
                ctl = control()
                if uid is not None:
                    motivo, nombre = ctl.motivo(uid, acceso.emitido_en(seguridad.token_de(request.headers.get("authorization"))))
                    if motivo:
                        ctl.anotar(nombre, "bloqueado" if motivo == "bloqueado" else "login_fallido", uid, ruta, ip, disp, cada=600)
                        return JSONResponse({"detail": seguridad.MENSAJE_PERSONA[motivo], "sesion": "cerrada"}, status_code=403)
                    ctl.latido(nombre, uid, ruta, ip, disp)
                else:
                    ctl.latido("admin" if r == acceso.ADMIN else "lector (compartido)", None, ruta, ip, disp)
        except Exception:                                                     # noqa: BLE001
            logging.getLogger(__name__).warning("acceso: falló el registro", exc_info=True)
    if not (ruta == "/app" or ruta.startswith("/app/")):
        return await call_next(request)
    try:
        respuesta = await call_next(request)
    except Exception as e:                                                    # noqa: BLE001 — un error también sale con sus cabeceras
        respuesta = await limites.error_interno(request, e)
    respuesta.headers.update(CABECERAS_WEB)
    return respuesta


_control: usuarios.Control | None = None


def _dsn() -> str | None:
    """DSN sin construir el Servicio (que arma proveedores y migra): el del servicio ya creado, o el del entorno (None)."""
    return _servicio.dsn if _servicio is not None else None


def control() -> usuarios.Control:
    global _control
    if _control is None or _control.dsn != _dsn():
        _control = usuarios.Control(_dsn())
    return _control


app.state.control = control                                      # para api/rutas/, que no importa este archivo


def _ip(request: Request) -> str:
    return seguridad.ip(request, os.environ)


def _anotar(request: Request, conn, accion: str, objeto: str, antes: dict | None = None, despues: dict | None = None) -> None:
    """Bitácora del administrador, en la transacción de la acción: si esto falla, la acción tampoco queda."""
    usuarios.anotar_accion(conn, accion, objeto, antes, despues, **seguridad.quien(request, os.environ))


class Login(BaseModel):
    clave: str = Field(max_length=200)


@app.get("/auth/estado")
def get_auth_estado():
    return {"modo": seguridad.modo(os.environ)}


@app.post("/auth/login")
def post_login(l: Login, request: Request):
    m = seguridad.modo(os.environ)
    if m == "abierto":
        return {"modo": m, "rol": acceso.ADMIN, "token": None}
    if m != "login":
        raise HTTPException(503, seguridad.MENSAJE_MODO[m])
    ip, disp = _ip(request), usuarios.dispositivo_corto(request.headers.get("user-agent"))
    intento = seguridad.limitador.reservar(acceso.sujeto_freno(ip, seguridad.proxies_confiables(os.environ)))
    if intento.espera > 0:
        s = int(intento.espera) + 1
        raise HTTPException(429, f"Demasiados intentos. Espera {s} s.", headers={"Retry-After": str(s)})
    admin, lector = acceso.claves_desde_env(os.environ)
    try:
        rol = acceso.verificar(l.clave, admin, lector)
        uid = nombre = emitido = None
        if rol is None and l.clave.strip():                   # ¿es el código personal de alguien?
            try:
                conn = db.conectar(_dsn())
                try:
                    persona = usuarios.entrar(conn, l.clave)
                finally:
                    conn.close()
            except Exception:                                  # noqa: BLE001
                logging.getLogger(__name__).warning("acceso: no se pudo revisar el código", exc_info=True)
                persona = None
            if persona and persona["bloqueado"]:
                seguridad.limitador.exito(intento)             # el código es suyo: no cuenta como fallo
                control().anotar(persona["nombre"], "bloqueado", persona["id"], "/auth/login", ip, disp)
                raise HTTPException(403, seguridad.MENSAJE_PERSONA["bloqueado"])
            if persona and persona["caducado"]:
                seguridad.limitador.exito(intento)             # igual: el código es suyo
                control().anotar(persona["nombre"], "login_fallido", persona["id"], "/auth/login", ip, disp)
                raise HTTPException(401, seguridad.MENSAJE_PERSONA["caducado"])
            if persona:
                rol, uid, nombre, emitido = acceso.LECTOR, persona["id"], persona["nombre"], persona["emitido"]
        if rol is not None:
            seguridad.limitador.exito(intento)
    finally:
        seguridad.limitador.fallo(intento)                     # todo lo que no terminó en acceso válido cuenta como fallo
    if rol is None:
        control().anotar("?", "login_fallido", None, "/auth/login", ip, disp)
        raise HTTPException(401, "Contraseña o código incorrecto.")
    if rol == acceso.ADMIN:
        seguridad.avisar_proxies(request.headers.getlist("x-forwarded-for"), os.environ)
    control().anotar(nombre or ("admin" if rol == acceso.ADMIN else "lector (compartido)"), "login", uid, "/auth/login", ip, disp)
    return {"modo": m, "rol": rol, "nombre": nombre, "dias": acceso.DIAS_TOKEN,
            "token": acceso.crear_token(rol, acceso.secreto(admin, lector, os.environ), ahora=emitido, uid=uid)}


class NuevaPersona(BaseModel):
    nombre: str = Field(max_length=80)
    nota: str | None = Field(default=None, max_length=200)


class Bloqueo(BaseModel):
    bloqueado: bool


@app.get("/", include_in_schema=False)
def raiz():
    return RedirectResponse("/app/")


@app.get("/_stcore/health", include_in_schema=False)
def salud_compatible():
    """Render revisa esta ruta (era la de Streamlit); se mantiene para que el cambio de arranque no rompa el despliegue."""
    return "ok"


@app.on_event("startup")
def _arrancar_automatico() -> None:
    """Actualizaciones automáticas (cuotas cada pocas horas y la completa diaria). Solo en Render o con GOLMODEL_AUTO=1."""
    from golmodel.jobs import automatico
    if os.environ.get("RENDER") or os.environ.get("GOLMODEL_AUTO") == "1":
        try:
            automatico.arrancar(servicio())
        except migraciones.Fallo:                                                # la base no quedó al día: uvicorn sale con error y no sirve
            raise
        except Exception as e:                                                   # noqa: BLE001 — la API sigue sin el hilo
            logging.getLogger(__name__).warning("No arrancó el job automático: %s", e)


def servicio() -> Servicio:
    global _servicio
    if _servicio is None:
        _servicio = Servicio()
    return _servicio


def conexion(s: Servicio = Depends(servicio)) -> Iterator[psycopg.Connection]:
    try:
        conn = db.conectar(s.dsn)
    except psycopg.OperationalError as e:
        texto = str(e)
        pista = ("La contraseña de la base de datos no coincide: POSTGRES_PASSWORD en .env debe ser la misma "
                 "que tenía la primera vez que levantaste Docker." if "password authentication failed" in texto
                 else "Revisa que el contenedor 'db' esté corriendo (docker compose ps).")
        logging.getLogger(__name__).warning("No se pudo conectar a la base de datos: %s", texto.strip())
        raise HTTPException(503, f"No se pudo conectar a la base de datos. {pista}")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


@app.get("/admin/usuarios")
def get_admin_usuarios(conn=Depends(conexion)):
    """Solo administrador (ver api/seguridad.py): personas con código propio, su última entrada y si están bloqueadas."""
    return {"usuarios": usuarios.listar(conn)}


@app.post("/admin/usuarios")
def post_admin_usuario(b: NuevaPersona, request: Request, conn=Depends(conexion)):
    """Crea una persona y devuelve su código UNA sola vez (en la base queda solo la huella)."""
    try:
        r = usuarios.crear(conn, b.nombre, b.nota, config()["usuarios"]["codigo_dias"])
    except ValueError as e:
        raise HTTPException(422, str(e))
    _anotar(request, conn, "usuario_alta", f"usuario:{r['id']}", None, {"nombre": r["nombre"], "codigo_caduca_en": r["codigo_caduca_en"]})
    return r


@app.post("/admin/usuarios/{uid}/bloquear")
def post_admin_bloquear(uid: int, b: Bloqueo, request: Request, conn=Depends(conexion)):
    """Bloquea o reactiva a una persona. Efecto inmediato en este servidor (la caché de estado se invalida)."""
    r = usuarios.bloquear(conn, uid, b.bloqueado)
    if r is None:
        raise HTTPException(404, "No existe esa persona.")
    antes = r.pop("antes")
    _anotar(request, conn, "usuario_bloqueado" if b.bloqueado else "usuario_reactivado", f"usuario:{uid}",
            {"nombre": r["nombre"], "bloqueado": antes}, {"nombre": r["nombre"], "bloqueado": r["bloqueado"]})
    conn.commit()
    control().invalidar(uid)
    return r


@app.get("/admin/accesos")
def get_admin_accesos(limite: int = 100, usuario_id: int | None = None, conn=Depends(conexion)):
    return {"accesos": usuarios.recientes(conn, limite, usuario_id)}


# Los parlays LEGADOS de V2 (los generaba motor/modulo2.py, eliminado el 2026-11-24) multiplicaban probabilidades asumiendo
# independencia entre partidos. Los que sigan guardados en parlays_sugeridos se sirven con este aviso. NO cambia la lógica.
ADVERTENCIA_INDEPENDENCIA = ("parlays generados bajo independencia; probabilidad conjunta sobreestimada. "
                             "Pendiente integración de V3.")   # solo para los parlays LEGADOS de V2 guardados en parlays_sugeridos


def _dia(fecha: str, s: Servicio) -> date:
    return limites.fecha_consultable(fecha, s.reloj().astimezone(ZoneInfo(s.cfg["zona_horaria"])).date())


def _para_rol(request: Request, dato: dict, vista: Callable[[dict], dict]) -> dict:
    """El administrador recibe `dato` completo; los demás, lo que deja pasar su `vista` (api/lector.py)."""
    return dato if request.state.rol == acceso.ADMIN else vista(dato)


@app.get("/salud")
def salud():
    return {"ok": True}


@app.get("/estado")
def get_estado(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    e = vistas.estado(conn, s.cfg, s.reloj(), s.interruptor.estado())
    # Solo si cada llave está presente (nunca su valor)
    e["llaves"] = {k: bool(os.environ.get(k, "").strip())
                   for k in ("API_FOOTBALL_KEY", "ODDS_API_KEY", "FOOTBALL_DATA_ORG_KEY", "ANTHROPIC_API_KEY")}
    return _para_rol(request, e, lector.estado)


@app.get("/costo/{tipo}")
def get_costo(tipo: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    if tipo not in ETAPAS:
        raise HTTPException(404, f"tipo desconocido; usa {list(ETAPAS)}")
    s.sincronizar_presupuestos(conn)
    return {"tipo": tipo, "etapas": ETAPAS[tipo], "costo_estimado": s.pipeline.costo_estimado(tipo)}


@app.post("/actualizar/{tipo}", status_code=202)
def post_actualizar(tipo: str, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    if tipo not in ETAPAS:
        raise HTTPException(404, f"tipo desconocido; usa {list(ETAPAS)}")
    s.sincronizar_presupuestos(conn)
    vistas.limpiar_huerfanas(conn)
    conn.commit()
    try:
        eid = repo.nueva_ejecucion(conn, tipo, ETAPAS[tipo], s.pipeline.costo_estimado(tipo))
        _anotar(request, conn, "actualizar", f"ejecucion:{eid}", None, {"tipo": tipo})
        conn.commit()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        raise HTTPException(409, "Ya hay una actualización en curso")

    def correr():
        try:
            s.pipeline.ejecutar(tipo, ejecucion_id=eid)
        except db.Ocupado:
            c = db.conectar(s.dsn)
            c.execute("UPDATE ejecuciones SET estado='error', terminada_en=now() WHERE id=%s", (eid,))
            c.commit()
            c.close()
    threading.Thread(target=correr, daemon=True).start()
    return {"ejecucion_id": eid}


@app.get("/ejecuciones/{eid}")
def get_ejecucion(eid: int, request: Request, conn=Depends(conexion)):
    e = vistas.ejecucion(conn, eid)
    if e is None:
        raise HTTPException(404, "ejecución no encontrada")
    return _para_rol(request, e, lector.ejecucion)


@app.get("/dia/{fecha}")
def get_dia(fecha: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    return vistas.dia(conn, s.cfg, _dia(fecha, s), s.reloj())


@app.get("/resumen/{fecha}")
def get_resumen(fecha: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    return {"texto": vistas.resumen_texto(conn, s.cfg, _dia(fecha, s), s.reloj())}


@app.get("/panel/{fecha}")
def get_panel(fecha: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Diario (probabilidades por partido) y Qué meter (jugadas, rompen parlays y el ticket V3 o la abstención).
    Ya no hay parlays por perfil, «más seguros» ni tickets de 5 equipos: se armaban bajo independencia (retirados 2026-11-09)."""
    pan = sugerencias.panel(conn, s.cfg, _dia(fecha, s), s.reloj())
    pan["texto"] = sugerencias.texto_panel(pan)
    return pan


@app.get("/parlays_usuario/{fecha}")
def get_parlays_usuario(fecha: str, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Qué meter (2-3 parlays de 3-5 partidos) y Soñadoras (2-3 de 6-10), piernas «Gana» o «PA(1)», hasta 3 días."""
    from golmodel.servicios import parlays_usuario
    return _para_rol(request, parlays_usuario.armar(conn, s.cfg, _dia(fecha, s), s.reloj()), lector.parlays)


@app.get("/dashboard")
def get_dashboard(dias: int = 60, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Dashboard de aprendizaje: % de acierto por KPI (Gana, PA(1), Ambos anotan, +1.5, +2.5, −3.5), cambio vs ayer y vs el inicio."""
    from golmodel.servicios import aciertos
    from datetime import date as _date
    cd = s.cfg.get("dashboard") or {}
    out = aciertos.dashboard(conn, _dia("hoy", s), max(7, min(dias, 365)),
                             desde=_date.fromisoformat(str(cd["desde"])) if cd.get("desde") else None)
    base = (s.cfg.get("dashboard") or {}).get("linea_base") or {}
    from golmodel.servicios import calibracion_kpi
    lab = calibracion_kpi.vigentes(conn)
    for k in out["kpis"]:
        k["laboratorio"] = {x: (str(v) if x == "creada_en" else v) for x, v in (lab.get(k["clave"]) or {}).items()} or None
        k["linea_base"] = base.get(k["clave"])
        k["vs_base"] = (k["pct"] - k["linea_base"]) if (k["pct"] is not None and k["linea_base"] is not None) else None
    return out


@app.post("/dashboard/cierre")
def post_dashboard_cierre(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Cierre manual (y relleno histórico): guarda lo que mostró la app desde dashboard.desde y si se cumplió."""
    from datetime import date as _date

    from golmodel.servicios import aciertos
    cd = s.cfg.get("dashboard") or {}
    hoy = _dia("hoy", s)
    desde = _date.fromisoformat(str(cd["desde"])) if cd.get("desde") else hoy
    n = aciertos.registrar(conn, desde, hoy)
    from golmodel.servicios import calibracion_kpi
    lab = calibracion_kpi.correr(conn, s.cfg)
    _anotar(request, conn, "cierre_dashboard", "dashboard", None, {"desde": str(desde), "hasta": str(hoy), "registrados": n})
    conn.commit()
    return {"registrados": n, "desde": str(desde), "hasta": str(hoy), "laboratorio": lab}


@app.get("/aciertos")
def get_aciertos(dias: int = 7, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Marcador de aciertos por mercado (Ganador 5/6, Ambos anotan 3/5…) de los últimos `dias`: decisión de la app vs mercado solo."""
    from datetime import timedelta

    from golmodel.servicios import aciertos
    hoy = _dia("hoy", s)
    return aciertos.marcador(conn, hoy - timedelta(days=max(1, min(dias, 120))), hoy)


@app.get("/parlays/{fecha}")
def get_parlays(fecha: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    filas = vistas.parlays(conn, _dia(fecha, s))
    for f in filas:          # la respuesta sigue siendo una LISTA (la UI la itera): el aviso va dentro de cada parlay
        if f.get("fuente") != "v3":          # el ticket V3 usa dependencia real y trae su propio aviso (calibración provisional)
            f["advertencia"] = ADVERTENCIA_INDEPENDENCIA
    return filas


@app.get("/sonadoras/{fecha}")
def get_sonadoras(fecha: str, stake_u: float | None = None, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """«Soñadoras» (alto riesgo, EV negativo): combinada de 10-15 selecciones con cuota > 100x y su probabilidad REAL (dependencia.py), auditada por
    Cerebro 2 (máximo CON_RESERVAS). Stake fijo simbólico o `stake_u` definido por el usuario (0 < x <= tope). Se calcula al pedirla; no se persiste.
    NO forma parte de la estrategia de inversión principal y no modifica el ticket del día."""
    from zoneinfo import ZoneInfo
    from golmodel.integracion import sonadoras as son
    try:
        cfg_v3 = cargar_v3()
    except FileNotFoundError:
        raise HTTPException(503, "config/v3_umbrales.yaml no disponible")
    d = _dia(fecha, s)
    try:
        dec = son.generar_sonadoras_dia(conn, d, s.reloj(), s.cfg, cfg_v3, stake_u=stake_u)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return son.presentar(conn, dec, ZoneInfo(s.cfg["zona_horaria"]))


@app.get("/mercados/{partido_id}")
def get_mercados(partido_id: int, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Córners (Binomial Negativa) y props de jugador (anota / tiros al arco) de un partido. Modelos PARALELOS a Dixon-Coles:
    usan sus λ pero no las cambian. Lo que no se puede calcular viene en `avisos`."""
    from golmodel.integracion import mercados_extendidos as mx
    try:
        out = mx.mercados_partido(conn, partido_id, s.cfg, s.reloj())
    except KeyError:
        raise HTTPException(404, "partido no encontrado")
    out.pop("partido_ext", None)
    return out


class SgpIn(BaseModel):
    partido_id: int
    selecciones: list[str] = Field(min_length=1, max_length=6)


@app.post("/sgp/probabilidad")
def post_sgp(body: SgpIn, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Probabilidad REAL de un SGP con goles, córners y props del mismo partido (cópula + reparto estructural; ver
    motor/dependencia_mercados.py). Devuelve la conjunta, la ingenua por independencia y el lift (>1 = se ayudan entre sí)."""
    from golmodel.integracion import mercados_extendidos as mx
    from golmodel.modelos.incertidumbre import FactorSamplerJerarquico
    from golmodel.motor import dependencia_mercados as dm
    try:
        m = mx.mercados_partido(conn, body.partido_id, s.cfg, s.reloj())
    except KeyError:
        raise HTTPException(404, "partido no encontrado")
    if m["partido_ext"] is None:
        raise HTTPException(409, " ".join(m["avisos"]) or "sin predicción")
    cfg = {**cargar_v3(), "mercados_extendidos": {**s.cfg["mercados_extendidos"], "spearman_goles_corners": m.get("spearman", 0.0)}}
    try:
        r, marg = dm.probabilidad_conjunta([m["partido_ext"]], [dm.PiernaExt(body.partido_id, x) for x in body.selecciones],
                                           FactorSamplerJerarquico(), cfg, semilla=body.partido_id)
    except ValueError:
        raise HTTPException(422, "No se puede calcular esa combinación: revisa que cada selección sea del catálogo, tenga datos en este partido y no se repita.")
    return {"p_conjunta": r.p_media, "p_conservadora": r.p_conservadora, "p_independencia": r.p_independencia, "lift": r.lift if math.isfinite(r.lift) else None,
            "marginales": {k.split("|", 1)[1]: v for k, v in marg.items()}, "cuota_justa": (1 / r.p_media) if r.p_media > 0 else None}


@app.get("/sonadoras_analiticas/{fecha}")
def get_sonadoras_analiticas(fecha: str, cuota_min: float | None = None, cuota_max: float | None = None,
                             s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """«Soñadoras analíticas»: el ticket MÁS PROBABLE cuya cuota cae en [cuota_min, cuota_max], mezclando goles, córners y props con la
    conjunta real. Etiqueta «De Valor (+EV)» o «Ticket de Entretenimiento». No usa Kelly ni pasa por Cerebro 2."""
    from golmodel.integracion import mercados_extendidos as mx
    cfg_v3 = cargar_v3()
    lo, hi = cfg_v3["sonadoras_analiticas"]["rango_por_defecto"]
    try:
        return mx.sonadoras_analiticas_dia(conn, _dia(fecha, s), s.reloj(), s.cfg, cfg_v3,
                                           cuota_min=float(cuota_min or lo), cuota_max=float(cuota_max or hi))
    except ValueError as e:
        raise HTTPException(422, str(e))


def _actualizacion(request: Request, a: dict) -> dict:
    """La última actualización de otro deporte, como la ve quien pregunta."""
    return _para_rol(request, {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in a.items()}, lector.actualizacion)


_NFL = {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}


@app.get("/nfl/semana")
def get_nfl_semana(request: Request, semana: int | None = Query(default=None, ge=1, le=25), s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """NFL: juegos por jugar de una semana (la más próxima por omisión) con moneyline, spread y totales (modelo Elo + EPA, Normal)
    frente a la cuota de una casa. `semanas` = las que quedan, para el filtro."""
    from golmodel.motor_nfl import servicio as nfl
    try:
        out = nfl.semana(conn, s.cfg, s.reloj(), semana)
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        raise HTTPException(503, "Faltan las tablas NFL: reinicia la API para aplicar la migración 007.")
    out["actualizacion"] = _actualizacion(request, _NFL)
    return out


@app.get("/nfl/dashboard")
def get_nfl_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Efectividad del modelo NFL (temporada actual vs Las Vegas, curva acumulada, cambio vs la semana anterior)."""
    from golmodel.motor_nfl import servicio as nfl
    try:
        return nfl.dashboard(conn, s.cfg, s.reloj())
    except psycopg.errors.UndefinedTable:
        conn.rollback()
        raise HTTPException(503, "Faltan las tablas NFL: reinicia la API para aplicar la migración 007.")


@app.post("/nfl/actualizar", status_code=202)
def post_nfl_actualizar(s: Servicio = Depends(servicio)):
    """Descarga calendario y marcadores (nflverse), EPA (play-by-play, solo lo que falta) y cuotas (The Odds API, ≈ 3 créditos).
    Corre en segundo plano; el avance se ve en GET /nfl/semana → actualizacion."""
    from golmodel.motor_nfl import servicio as nfl
    from golmodel.motor_nfl.datos import FuenteNFL
    if _NFL["estado"] == "en_curso":
        raise HTTPException(409, "Ya hay una actualización NFL en curso")
    _NFL.update(estado="en_curso", error=None, inicio=s.reloj())

    def correr():
        c = db.conectar(s.dsn)
        try:
            kw = {"registrar": s.registrador} if s.registrador else {}
            fuente = FuenteNFL(os.environ.get("ODDS_API_KEY"), s.cfg, **kw)
            _NFL.update(resumen=nfl.actualizar(c, fuente, s.cfg, s.reloj()), estado="ok")
        except Exception as e:                                                   # noqa: BLE001 — se muestra en la pestaña NFL
            c.rollback()
            _NFL.update(estado="error", error=f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            c.close()
    threading.Thread(target=correr, daemon=True).start()
    return {"estado": "en_curso"}


_TENIS = {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}


def _tablas_tenis(fn):
    try:
        return fn()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(503, "Faltan las tablas de tenis: reinicia la API para aplicar la migración 011.")


@app.get("/tenis/semana")
def get_tenis_semana(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Tenis: próximos partidos (Elo por superficie mezclado con el mercado), ranking Elo y efectividad de la temporada."""
    from golmodel.motor_tenis import servicio as tenis
    out = _tablas_tenis(lambda: tenis.semana(conn, s.cfg, s.reloj()))
    out["actualizacion"] = _actualizacion(request, _TENIS)
    return out


@app.get("/tenis/dashboard")
def get_tenis_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
    from golmodel.motor_tenis import servicio as tenis
    return _tablas_tenis(lambda: tenis.dashboard(conn, s.cfg, s.reloj()))


@app.post("/tenis/actualizar", status_code=202)
def post_tenis_actualizar(s: Servicio = Depends(servicio)):
    """Descarga resultados y momios de cierre (tennis-data.co.uk, solo lo que falta) y momios de los torneos activos
    (The Odds API, ≈ 1 crédito por torneo). Corre en segundo plano; el avance se ve en GET /tenis/semana → actualizacion."""
    from golmodel.motor_tenis import servicio as tenis
    from golmodel.motor_tenis.datos import FuenteTenis
    if _TENIS["estado"] == "en_curso":
        raise HTTPException(409, "Ya hay una actualización de tenis en curso")
    _TENIS.update(estado="en_curso", error=None, inicio=s.reloj())

    def correr():
        c = db.conectar(s.dsn)
        try:
            kw = {"registrar": s.registrador} if s.registrador else {}
            _TENIS.update(resumen=tenis.actualizar(c, FuenteTenis(os.environ.get("ODDS_API_KEY"), s.cfg, **kw), s.cfg, s.reloj()),
                          estado="ok")
        except Exception as e:                                                   # noqa: BLE001
            c.rollback()
            _TENIS.update(estado="error", error=f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            c.close()
    threading.Thread(target=correr, daemon=True).start()
    return {"estado": "en_curso"}


_NBA = {"estado": "inactivo", "resumen": None, "error": None, "inicio": None}


def _tablas_nba(fn):
    try:
        return fn()
    except psycopg.errors.UndefinedTable:
        raise HTTPException(503, "Faltan las tablas de la NBA: reinicia la API para aplicar la migración 016.")


@app.get("/nba/semana")
def get_nba_semana(request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """NBA «mercado primero»: próximos juegos con la línea de DraftKings, probabilidades (moneyline, spreads y totales alternativos),
    lesiones y descanso. El modelo propio no mejoró al mercado en el backtest, por eso no se usa."""
    from golmodel.motor_nba import servicio as nba
    out = _tablas_nba(lambda: nba.semana(conn, s.cfg, s.reloj()))
    out["actualizacion"] = _actualizacion(request, _NBA)
    return out


@app.get("/nba/dashboard")
def get_nba_dashboard(s: Servicio = Depends(servicio), conn=Depends(conexion)):
    from golmodel.motor_nba import servicio as nba
    return _tablas_nba(lambda: nba.dashboard(conn, s.cfg, s.reloj()))


@app.post("/nba/actualizar", status_code=202)
def post_nba_actualizar(s: Servicio = Depends(servicio)):
    """Descarga calendario, líneas, resultados, lesiones y promedios (ESPN, gratis). Corre en segundo plano."""
    from golmodel.motor_nba import servicio as nba
    from golmodel.motor_nba.datos import FuenteNBA
    if _NBA["estado"] == "en_curso":
        raise HTTPException(409, "Ya hay una actualización de NBA en curso")
    _NBA.update(estado="en_curso", error=None, inicio=s.reloj())

    def correr():
        c = db.conectar(s.dsn)
        try:
            kw = {"registrar": s.registrador} if s.registrador else {}
            r = nba.actualizar(c, FuenteNBA(**kw), s.cfg, s.reloj())
            c.commit()
            _NBA.update(resumen=r, estado="ok")
        except Exception as e:                                                   # noqa: BLE001
            c.rollback()
            _NBA.update(estado="error", error=f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            c.close()
    threading.Thread(target=correr, daemon=True).start()
    return {"estado": "en_curso"}


@app.get("/tickets/{fecha}")
def get_tickets(fecha: str, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Decisión V3 del día (tickets.py + dependencia.py + Cerebro 2): ticket propuesto o ABSTENCIÓN con su motivo.
    `null` si todavía no se generó (o si la migración 004 no está aplicada)."""
    return vistas.decision_v3(conn, _dia(fecha, s))


@app.get("/clv")
def get_clv(s: Servicio = Depends(servicio), conn=Depends(conexion)):
    return vistas.clv(conn, s.cfg)


def _cuota_guardable(c: float) -> float:
    if round(c, 3) <= 1.0:                  # la base guarda 3 decimales y exige cuota > 1
        raise ValueError("la cuota debe ser de al menos 1.001")
    return c


CuotaGuardable = Annotated[float, Field(gt=1.0, lt=1000, allow_inf_nan=False), AfterValidator(_cuota_guardable)]


class CuotaManual(BaseModel):
    partido_id: int
    seleccion: str
    seleccion_b: str | None = None          # si viene, es la cuota de un SGP
    cuota: CuotaGuardable


@app.post("/cuotas/manual", status_code=201)
def post_cuota_manual(c: CuotaManual, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    if c.seleccion not in CONDICIONES or (c.seleccion_b and c.seleccion_b not in CONDICIONES):
        raise HTTPException(422, "selección fuera de catálogo")
    if conn.execute("SELECT 1 FROM partidos WHERE id = %s", (c.partido_id,)).fetchone() is None:
        raise HTTPException(404, "partido no encontrado")
    casa = repo.casa_id(conn, "manual")
    ahora = s.reloj()
    if c.seleccion_b:
        a, b = sorted((c.seleccion, c.seleccion_b))
        if a == b:
            raise HTTPException(422, "un SGP necesita dos selecciones distintas")
        conn.execute("""INSERT INTO cuotas_sgp (partido_id, casa_id, seleccion_a, seleccion_b, cuota, fuente, capturada_en)
                        VALUES (%s, %s, %s, %s, %s, 'manual', %s)""", (c.partido_id, casa, a, b, c.cuota, ahora))
        _anotar(request, conn, "cuota_manual", f"partido:{c.partido_id}", None, {"selecciones": [a, b], "cuota": c.cuota, "capturada_en": ahora})
        return {"tipo": "sgp", "selecciones": [a, b], "cuota": c.cuota}
    repo.insertar_cuotas(conn, c.partido_id, casa, [(c.seleccion, c.cuota)], "actual", "manual", ahora)
    _anotar(request, conn, "cuota_manual", f"partido:{c.partido_id}", None, {"selecciones": [c.seleccion], "cuota": c.cuota, "capturada_en": ahora})
    return {"tipo": "simple", "seleccion": c.seleccion, "cuota": c.cuota,
            "nota": "Presiona «Recalcular con mis cuotas» para actualizar los picks."}


class ItemCuota(BaseModel):
    partido_id: int
    seleccion: str
    cuota: CuotaGuardable


class LoteCuotas(BaseModel):
    items: list[ItemCuota] = Field(min_length=1, max_length=300)


@app.post("/cuotas/manual/lote", status_code=201)
def post_cuotas_lote(lote: LoteCuotas, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Guarda muchas cuotas de tu casa de una vez (tabla del día)."""
    for it in lote.items:
        if it.seleccion not in CONDICIONES:
            raise HTTPException(422, "selección fuera de catálogo")
    ids = {it.partido_id for it in lote.items}
    hallados = {r["id"] for r in conn.execute("SELECT id FROM partidos WHERE id = ANY(%s) AND estado = 'programado'",
                                              (list(ids),))}
    if ids - hallados:
        raise HTTPException(404, f"partidos no encontrados o ya empezados: {sorted(ids - hallados)}")
    ahora = s.reloj()
    n = captura.guardar_lote(conn, [(i.partido_id, i.seleccion, i.cuota) for i in lote.items], ahora)
    _anotar(request, conn, "cuotas_manuales", "cuotas", None, {"guardadas": n, "partidos": sorted(ids), "capturada_en": ahora})
    return {"guardadas": n, "partidos": len(ids)}


class TextoCuotas(BaseModel):
    fecha: str
    texto: str = Field(max_length=20000)
    guardar: bool = False


@app.post("/cuotas/manual/texto")
def post_cuotas_texto(t: TextoCuotas, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Pega una lista de cuotas; con guardar=false solo muestra qué entendió (vista previa)."""
    ahora = s.reloj()
    lineas = captura.procesar_texto(conn, _dia(t.fecha, s), t.texto, guardar=t.guardar, ahora=ahora)
    if t.guardar and (ids := [l.partido_id for l in lineas if l.ok]):
        _anotar(request, conn, "cuotas_manuales", "cuotas", None, {"guardadas": sum(len(l.valores) for l in lineas if l.ok), "partidos": sorted(ids),
                                                                   "capturada_en": ahora})
    return {"lineas": [vars(l) for l in lineas], "guardadas": sum(l.ok for l in lineas) if t.guardar else 0}


# ------------------------------------------------------------------ boleto por captura (visión de Anthropic + modelo V3)
class LeerBoleto(BaseModel):
    """Una imagen (`imagen_base64`) o los TRAMOS consecutivos de una captura larga (`imagenes_base64`, con solapamiento)."""
    imagen_base64: str | None = Field(default=None, max_length=8_000_000)
    imagenes_base64: list[str] | None = Field(default=None, min_length=1, max_length=boleto.MAX_IMAGENES)
    media_type: str = "image/png"


class LegBoleto(BaseModel):
    partido_id: int
    seleccion: str
    cuota: float | None = Field(default=None, gt=1.0, lt=1000, allow_inf_nan=False)
    texto: str | None = Field(default=None, max_length=300)


class AnalizarBoleto(BaseModel):
    legs: list[LegBoleto] = Field(min_length=1, max_length=40)          # un boleto de Draftea llega a ~25 selecciones
    cuota_total: float | None = Field(default=None, gt=1.0, lt=100000, allow_inf_nan=False)
    monto: float | None = Field(default=None, gt=0, lt=10_000_000, allow_inf_nan=False)


@app.get("/catalogo/equipos")
def get_catalogo_equipos(q: str = "", limite: int = 60, conn=Depends(conexion)):
    """Catálogo de equipos: nombre canónico, cómo lo llama cada API, ligas y abreviaturas de 3 letras derivadas (para capturas de boletos)."""
    return catalogo.listar(conn, q=q, limite=limite)


@app.post("/catalogo/competiciones/revisar")
def post_revisar_competiciones(s: Servicio = Depends(servicio)):
    """Qué competiciones ofrece The Odds API frente a las reglas del proyecto (p. ej. si existe Liga MX Femenil y con qué clave).
    Usa GET /v4/sports, que NO consume créditos. Solo administrador (llama a un servicio externo con tu llave)."""
    from golmodel.ingesta import competiciones
    prov = s.pipeline._proveedor_mercado()
    if prov is None:
        raise HTTPException(503, "Falta la llave de The Odds API (ODDS_API_KEY): sin ella no se pueden revisar las competiciones.")
    try:
        deportes = prov.deportes_futbol()
    except Exception as e:                                                       # noqa: BLE001 — solo el tipo del error: la URL de la API lleva la llave
        raise HTTPException(502, f"No se pudo consultar The Odds API ({type(e).__name__}). Revisa la llave y vuelve a intentar.")
    modeladas = {v for v in getattr(prov, "ligas_claves", {}).values()}
    return competiciones.diagnostico(deportes, modeladas, s.cfg.get("competiciones_mercado") or {})


class AliasManual(BaseModel):
    equipo_id: int
    alias: str = Field(min_length=2, max_length=60)


@app.post("/catalogo/alias")
def post_catalogo_alias(a: AliasManual, request: Request, conn=Depends(conexion)):
    """Alias manual para un equipo (p. ej. la abreviatura exacta que usa tu casa, «BHA» → Brighton). Solo administrador (el lector no puede escribir)."""
    try:
        r = catalogo.agregar_alias(conn, a.equipo_id, a.alias)
    except catalogo.ErrorCatalogo as e:
        raise HTTPException(e.codigo, str(e))
    if r["nuevo"]:
        _anotar(request, conn, "alias_manual", f"equipo:{r['equipo_id']}", None, {"equipo": r["equipo"], "alias": r["alias"]})
    return r


@app.post("/boleto/leer")
def post_boleto_leer(b: LeerBoleto, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Lee la captura de un boleto (Anthropic) y la empareja con los partidos programados. Devuelve lo leído para que el usuario lo CONFIRME antes de analizar."""
    import base64
    crudas = b.imagenes_base64 if b.imagenes_base64 else ([b.imagen_base64] if b.imagen_base64 else [])
    if not crudas:
        raise HTTPException(422, "Falta la imagen del boleto.")
    if any(len(x) > 8_000_000 for x in crudas):
        raise HTTPException(422, "Un tramo de la imagen es demasiado grande (máx. ~6 MB por tramo).")
    try:
        imagenes = [base64.b64decode(x, validate=True) for x in crudas]
    except ValueError:                                                           # incluye binascii.Error
        raise HTTPException(422, "La imagen no llegó bien codificada.")
    try:
        lectura = boleto.leer_captura(imagenes, b.media_type)
    except boleto.ErrorBoleto as e:
        raise HTTPException(e.codigo, str(e))
    return {"lectura": lectura, **boleto.resolver(conn, s.reloj(), ZoneInfo(s.cfg["zona_horaria"]), lectura)}


@app.post("/boleto/analizar")
def post_boleto_analizar(a: AnalizarBoleto, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    """Probabilidad conjunta REAL (dependencia entre partidos, motor V3) del boleto confirmado, EV con su cuota total y qué pasa si quitas cada partido."""
    try:
        cfg_v3 = cargar_v3()
    except FileNotFoundError:
        raise HTTPException(503, "config/v3_umbrales.yaml no disponible")
    try:
        return boleto.analizar(conn, s.cfg, cfg_v3, s.reloj(), [g.model_dump() for g in a.legs], cuota_total=a.cuota_total, monto=a.monto)
    except boleto.ErrorBoleto as e:
        raise HTTPException(e.codigo, str(e))


class EventoPick(BaseModel):
    tipo: str = Field(pattern="^(apostado_real|descartado_usuario)$")
    cuota_real: float | None = Field(default=None, gt=1.0, allow_inf_nan=False)


@app.post("/picks/{pick_id}/evento", status_code=201)
def post_evento_pick(pick_id: int, e: EventoPick, request: Request, s: Servicio = Depends(servicio), conn=Depends(conexion)):
    from golmodel.servicios import prediccion
    try:
        prediccion.registrar_decision(conn, pick_id, e.tipo, e.cuota_real, s.reloj())
    except prediccion.ErrorPick as err:
        raise HTTPException(err.codigo, str(err))
    _anotar(request, conn, "pick_decision", f"pick:{pick_id}", None, {"tipo": e.tipo, "cuota_real": e.cuota_real})
    return {"ok": True}


@app.get("/alias/pendientes")
def get_alias(conn=Depends(conexion)):
    return conn.execute("""SELECT a.*, l.codigo AS liga, e.nombre AS sugerencia,
                                  NOT EXISTS (SELECT 1 FROM partidos p WHERE p.liga_id = a.liga_id
                                              AND p.estado = 'finalizado') AS liga_sin_historico
                           FROM alias_pendientes a
                           JOIN ligas l ON l.id = a.liga_id LEFT JOIN equipos e ON e.id = a.sugerencia_id
                           WHERE NOT a.resuelto ORDER BY l.codigo, a.veces DESC""").fetchall()


class ResolverAlias(BaseModel):
    equipo_id: int | None = None            # equipo existente
    crear_nuevo: bool = False               # equipo nuevo (p. ej. un ascendido)


@app.post("/alias/pendientes/{aid}")
def post_alias(aid: int, r: ResolverAlias, request: Request, conn=Depends(conexion)):
    a = conn.execute("SELECT a.*, l.pais FROM alias_pendientes a JOIN ligas l ON l.id = a.liga_id WHERE a.id = %s FOR UPDATE OF a",
                     (aid,)).fetchone()
    if a is None:
        raise HTTPException(404, "alias no encontrado")
    if (r.equipo_id is None) == (not r.crear_nuevo):
        raise HTTPException(422, "indica equipo_id o crear_nuevo, no ambos")
    eid = r.equipo_id
    if r.crear_nuevo and not conn.execute("SELECT 1 FROM partidos WHERE liga_id = %s AND estado = 'finalizado' LIMIT 1",
                                          (a["liga_id"],)).fetchone():
        raise HTTPException(409, "Esta liga aún no tiene histórico cargado: carga el histórico primero "
                                 "(crear el equipo ahora lo duplicaría).")
    if r.crear_nuevo:
        nuevo = conn.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, %s) ON CONFLICT (nombre, pais) DO NOTHING RETURNING id",
                             (a["nombre_externo"], a["pais"])).fetchone()
        if nuevo is None:
            raise HTTPException(409, f"Ya existe el equipo «{a['nombre_externo']}» en ese país: elígelo en lugar de crearlo.")
        eid = nuevo["id"]
    try:
        previo = conn.execute("""INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo) VALUES (%s, %s, %s)
                                 ON CONFLICT (fuente, nombre_externo) DO UPDATE SET equipo_id = EXCLUDED.equipo_id, automatico = false
                                 RETURNING (SELECT e.equipo_id FROM equipo_alias e WHERE e.fuente = %s AND e.nombre_externo = %s) AS equipo_id""",
                              (eid, a["fuente"], a["nombre_externo"], a["fuente"], a["nombre_externo"])).fetchone()
    except psycopg.errors.ForeignKeyViolation:
        raise HTTPException(404, "Ese equipo no existe.")
    conn.execute("UPDATE alias_pendientes SET resuelto = true WHERE id = %s", (aid,))
    _anotar(request, conn, "alias_resuelto", f"alias_pendiente:{aid}", {**previo, "resuelto": a["resuelto"]},
            {"equipo_id": eid, "equipo_nuevo": r.crear_nuevo, "fuente": a["fuente"], "nombre_externo": a["nombre_externo"]})
    return {"equipo_id": eid}


class ResolverConflicto(BaseModel):
    correcto: str = Field(pattern="^(actual|nuevo)$")


@app.post("/conflictos/{cid}")
def post_conflicto(cid: int, r: ResolverConflicto, request: Request, conn=Depends(conexion)):
    """Resuelve a mano un desacuerdo entre fuentes. Hasta entonces el partido no se liquida."""
    c = conn.execute("""SELECT c.*, p.goles_local, p.goles_visitante, p.resultado_fuente, p.resultado_confirmado, p.xg_local, p.xg_visitante
                        FROM conflictos_datos c JOIN partidos p ON p.id = c.partido_id WHERE c.id = %s AND NOT c.resuelto FOR UPDATE""",
                     (cid,)).fetchone()
    if c is None:
        raise HTTPException(404, "conflicto no encontrado o ya resuelto")
    antes = {k: c[k] for k in ("partido_id", "goles_local", "goles_visitante", "resultado_fuente", "resultado_confirmado", "xg_local", "xg_visitante")}
    cambia = {}
    if r.correcto == "nuevo":
        a, b = (float(x) for x in c["valor_nuevo"].split("-"))
        if c["campo"] == "resultado":
            conn.execute("""UPDATE partidos SET goles_local = %s, goles_visitante = %s, resultado_fuente = %s,
                            resultado_confirmado = true WHERE id = %s""", (int(a), int(b), c["fuente_nueva"], c["partido_id"]))
            cambia = {"goles_local": int(a), "goles_visitante": int(b), "resultado_fuente": c["fuente_nueva"], "resultado_confirmado": True}
        else:
            conn.execute("UPDATE partidos SET xg_local = %s, xg_visitante = %s WHERE id = %s", (a, b, c["partido_id"]))
            cambia = {"xg_local": a, "xg_visitante": b}
    elif c["campo"] == "resultado":
        conn.execute("UPDATE partidos SET resultado_confirmado = true WHERE id = %s", (c["partido_id"],))
        cambia = {"resultado_confirmado": True}
    conn.execute("UPDATE conflictos_datos SET resuelto = true WHERE id = %s", (cid,))
    _anotar(request, conn, "conflicto_resuelto", f"conflicto:{cid}", antes, {**antes, **cambia, "correcto": r.correcto, "campo": c["campo"]})
    return {"ok": True}


@app.get("/conflictos")
def get_conflictos(conn=Depends(conexion)):
    return conn.execute("""SELECT c.*, el.nombre AS local, ev.nombre AS visitante FROM conflictos_datos c
                           JOIN partidos p ON p.id = c.partido_id JOIN equipos el ON el.id = p.local_id
                           JOIN equipos ev ON ev.id = p.visitante_id WHERE NOT c.resuelto""").fetchall()


rutas.registrar_todas(app, servicio, conexion)          # las rutas nuevas van en api/rutas/<tema>.py

if RUTA_WEB.is_dir():          # al final: no pisa ninguna ruta de la API
    app.mount("/app", StaticFiles(directory=str(RUTA_WEB), html=True), name="pwa")
