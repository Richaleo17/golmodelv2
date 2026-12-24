"""Lo que ve el rol `lector` del estado de la app: se entera de qué falló y dónde; el texto del error es solo del administrador.

Todo sale por lista de lo PERMITIDO. Lo que no está aquí no le llega: un campo nuevo de `/estado` se agrega a `ESTADO`, y un aviso o una alerta nuevos
(cuyo texto puede llevar dentro el de un error) a `FRASES`; mientras tanto ve que hay un aviso, sin el texto. Son funciones puras: `para_rol`
decide a quién se le aplican.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from fastapi import Request

from golmodel import acceso
from golmodel.ingesta.proveedores.registro import EQUIVALENCIA
from golmodel.ingesta.tipos import Calidad

ETAPA_FALLO = "La etapa falló; el administrador puede ver el detalle."
ACTUALIZACION_FALLO = "La actualización falló; el administrador puede ver el detalle."
AVISO = "Hay un aviso técnico; el administrador puede ver el detalle."
SIN_TICKET = "V3: no se pudo generar la decisión; sin ticket."

_NOTAS_RESPALDO = "|".join(re.escape(f" {nota}") for nota in sorted({nota for _, nota in EQUIVALENCIA.values() if nota}))
# (la frase completa, lo que ve el lector). Sin segundo valor, la ve igual.
FRASES: list[tuple[re.Pattern, str | None]] = [(re.compile(patron, banderas), ve) for patron, ve, banderas in (
    # avisos de las etapas (ingesta/pipeline.py, proveedores/cadena.py, servicios/prediccion.py, motor/bankroll.py)
    (r"La liga \w+ no existe en la base: reinicia la API para aplicar las migraciones \(docker compose up -d --build\)\.", None, 0),
    (rf"Se usó \w+ como respaldo\.({_NOTAS_RESPALDO})?", None, 0),
    (r"Ningún proveedor entregó \w+ para \w+\.", None, 0),
    (r"\w+ no entregó \d+ de \d+ consultas: [\w ,-]+\.", None, 0),
    (r"sin cuotas de \w+; p_mercado = mediana sin margen de las casas disponibles y α queda como no calibrado\.", None, 0),
    (r"Sin partidos programados en los próximos días: no se consultaron cuotas \(así no se gastan créditos\)\.", None, 0),
    (r"V3: config/v3_umbrales\.yaml no cargada; sin ticket V3 \(no se usa independencia\)\.", None, 0),
    (r"V3: (ABSTENCIÓN por error|no se pudo generar/guardar).*", SIN_TICKET, re.S),
    (r"s:\d+:[\w:.+-]+: (sin stake \(f\* <= 0\)|stake no válido|ya hay una simple con stake en este partido|límite diario alcanzado"
     r"|recortada por límite diario \([\d.e-]+ -> [\d.e-]+\))", None, 0),
    (r"v3:\d{4}-\d\d-\d\d: (sin stake \(f\* <= 0\)|stake no válido|límite diario alcanzado"
     r"|no cabe en el límite diario \([\d.e-]+ > [\d.e-]+\))", None, 0),
    (r"Partido \d+ · [\w:.+-]+: cuota o probabilidad no válida; no se evaluó\.", None, 0),
    (r"Modelo con \d+ días sin reajuste", None, 0),
    (r"\d+ partidos? de «solo mercado» ya jugados? siguen? sin resultado\.", None, 0),
    (r"No se recalculó: la consulta no trajo cuotas nuevas y siguen las predicciones anteriores\.", None, 0),
    (r"\d+ partidos? sin registro de córners y tarjetas por un error\.", None, 0),
    # también en las alertas de /estado (servicios/pronostico_selecciones.py)
    (r"(Motivación|Bajas) a mano \(config/(motivacion|bajas)\.yaml\), no se aplica( nada)?: .+\.", None, 0),
    # alertas de /estado (servicios/vistas.py, servicios/frescura.py)
    (r"\d+ partidos? jugados? sin resultado\.", None, 0),
    (r"\d+ llamadas? a proveedores sin anotar en la base: ya cuentan? en el gasto y se reintenta cada minuto\.", None, 0),
    (r"La base rechazó \d+ registros? de llamadas a proveedores; el detalle está en el registro del servidor\.", None, 0),
    (r"Cuotas vencidas: (las últimas son de hace \d+ (min|h|días)|ninguna consulta ha traído cuotas)\.", None, 0),
    (r"La última consulta de cuotas falló en: .+\.", None, 0),
    (r"Datos atrasados: \w+ \(hace \d+ (min|h|días)\)(, \w+ \(hace \d+ (min|h|días)\))*\.", None, 0),
    (r"Modelo con más de \d+ días sin reajuste\.", None, 0),
    (r"α sin muestra: se usa el mercado \([\w.:]+: \d+ de \d+ partidos(; [\w.:]+: \d+ de \d+ partidos)*\)\.", None, 0),
    (r"(Recálculo incompleto: \d+ partidos? sin predicción nueva por un error) \(id [\d, ]+…?\)\.", r"\1.", 0),
    # alertas de /estado (servicios/salud.py)
    (r"(El proceso de cuotas de cierre|El hilo de actualizaciones automáticas) no (da señal de vida desde hace \d+ min|ha dado señal de vida)\.", None, 0),
    (r"\d+ cuotas? de cierre sin tomar a su hora en el último día\.", None, 0),
    (r"El servidor tiene la memoria al \d+ % \(\d+ de [\d.]+ MB\)\.", None, 0),
    # avisos de los parlays (servicios/parlays_usuario.py)
    (r".+: el equipo ya juega a esa hora en otro partido; dato dudoso, se omite", None, 0),
    (r"Cerebro 2 dejó fuera .+", None, 0),
    (r"(\w+ no disponible para los parlays) \(\w+\)\.", r"\1.", 0),
)]
_SIN_CEREBRO2 = re.compile(r"(Cerebro 2 no disponible)\b.*", re.S)

# Palabras del resumen de una etapa que la pantalla escribe tal cual (además de sus cuentas).
_PALABRAS = {"semanal", "diario", *(c.value for c in Calidad)}
# La pantalla solo distingue estas causas (`explicar_pausa` en ui/app.py); con cualquier otra dice que falló varias veces seguidas.
_CAUSAS_PAUSA = (("plan", ("plan", "401", "403", "subscription", "season")), ("límite", ("request", "límite", "limit")), ("mantenimiento", ("mantenimiento",)))

_EJECUCION = ("id", "tipo", "estado", "iniciada_en", "terminada_en", "costo_estimado", "disparada_por")
_ETAPA = ("ejecucion_id", "orden", "etapa", "estado", "progreso", "iniciada_en", "terminada_en")


def para_rol(request: Request, dato: dict, vista: Callable[[dict], dict]) -> dict:
    """El administrador recibe `dato` completo; los demás, lo que deja pasar su `vista`."""
    return dato if request.state.rol == acceso.ADMIN else vista(dato)


def _solo(d: dict, campos: Iterable[str]) -> dict:
    return {k: d[k] for k in campos if k in d}


def frase(texto) -> str:
    """Un aviso o alerta de la lista, como lo ve el lector; si no está en ella, solo que hay uno."""
    for patron, ve in FRASES:
        if isinstance(texto, str) and (m := patron.fullmatch(texto)):
            return texto if ve is None else m.expand(ve)
    return AVISO


def _frases(textos) -> list[str]:
    return list(dict.fromkeys(frase(t) for t in textos)) if isinstance(textos, list) else []


def _cuentas(x):
    """Los números y las `_PALABRAS` de un resumen, con sus claves; None si no hay nada que mostrar."""
    if isinstance(x, dict):
        return {k: v for k, v in ((k, _cuentas(v)) for k, v in x.items()) if v is not None and re.fullmatch(r"[\w-]{1,40}", k)}
    return x if isinstance(x, (int, float)) or (isinstance(x, str) and x in _PALABRAS) else None


def _etapa(et: dict) -> dict:
    r = et["resumen"]
    if isinstance(r, dict):
        r = {**_cuentas(r), **({"avisos": _frases(r["avisos"])} if "avisos" in r else {})}
    else:
        r = None
    return {**_solo(et, _ETAPA), "error": ETAPA_FALLO if et["error"] else None, "resumen": r}


def ejecucion(e: dict) -> dict:
    return {**_solo(e, _EJECUCION), "etapas": [_etapa(et) for et in e["etapas"]]}


def actualizacion(a: dict) -> dict:
    """La última actualización de NFL, tenis o NBA: cómo va y si falló."""
    return {**_solo(a, ("estado", "inicio")), "error": ACTUALIZACION_FALLO if a["error"] else None, "resumen": None}


def _pausas(interruptores: dict) -> dict:
    def causa(motivo: str) -> str:
        return next((c for c, claves in _CAUSAS_PAUSA if any(k in motivo.lower() for k in claves)), "")
    return {prov: {"hasta": i["hasta"], "motivo": causa(i["motivo"])} for prov, i in interruptores.items()}


def _igual(x):
    return x


ESTADO = {
    **dict.fromkeys(("ahora_local", "frescura", "consumo_api", "ejecucion_en_curso", "alias_pendientes", "conflictos_abiertos", "modelo", "crs_modo_ajuste",
                     "casa_manual", "casa_activa", "casa_identificada", "impuestos", "ejecuciones_interrumpidas", "cobertura_ligas", "calibracion",
                     "ligas_sin_historico", "cobertura_xg", "llaves", "trabajos_atrasados", "cierres_atrasados", "memoria", "bd_mb"), _igual),
    "alertas": _frases,
    "avisos_24h": lambda avisos: [{**_solo(a, ("etapa", "corridas", "ultima")), "aviso": frase(a["aviso"])} for a in avisos],
    "interruptores": _pausas,
    "ultima_ejecucion": lambda e: ejecucion(e) if e else None,
}


def estado(e: dict) -> dict:
    return {k: ver(e[k]) for k, ver in ESTADO.items() if k in e}


def parlays(d: dict) -> dict:
    """`/parlays_usuario`: lo mismo, sin el tipo de error cuando falta un deporte o la auditoría de Cerebro 2."""
    def pierna(p: dict) -> dict:
        c2 = p.get("c2")
        return {**p, "c2": {**c2, "nota": _SIN_CEREBRO2.sub(r"\1", c2["nota"])}} if c2 and c2.get("nota") else p

    def boletos(lista: list[dict]) -> list[dict]:
        return [{**b, "piernas": [pierna(p) for p in b["piernas"]]} for b in lista]
    return {**d, "avisos": _frases(d["avisos"]), **{k: boletos(d[k]) for k in ("que_meter", "sonadoras", "boletos")}}
