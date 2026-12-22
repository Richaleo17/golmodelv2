"""La norma de `docs/arquitectura/`, comprobada leyendo el código con `ast`: sin importarlo, sin base y sin red.

Cada prueba lleva el número de la regla que vigila. Cómo leer una falla:

- «NUEVAS»: tu cambio rompe una regla. Arregla el código. Agregar una línea a `CONOCIDAS` pide un ADR aceptado por el dueño
  (`docs/arquitectura/README.md`, «Cómo se cambia la arquitectura»).
- «YA NO EXISTEN»: arreglaste una excepción. Borra su línea (o baja su número) en `CONOCIDAS` y en `tests/arquitectura_linea_base.json`, y pon
  al día el «Hoy» de la regla en la norma.
- Regla reservada, o R4 y el entorno de R15: el mensaje solo trae el conteo y el tope, a propósito. Qué hacer:
  `docs/arquitectura/09_proceso_de_cambio.md`, «Reglas reservadas en la prueba».

Las listas están en dos archivos también a propósito. `CONOCIDAS` es la de hoy; la línea base es la que se midió al nacer esta prueba, en bb0110a, y
solo pierde líneas. Lo que esté en la primera y no en la segunda exige un ADR aceptado, anotado en `EXCEPCIONES_CON_ADR`.

No dependen de números de línea: una excepción es «archivo: cosa», así que mover código dentro de un archivo no rompe nada. Las rutas se escriben
como en la norma: la que no empieza con una carpeta de la raíz es relativa a `src/golmodel/`.

`python tests/test_arquitectura.py [R1 R10 …]` imprime lo que mide hoy cada regla.
"""
from __future__ import annotations

import ast
import builtins
import functools
import json
import re
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1]
LINEA_BASE = "tests/arquitectura_linea_base.json"

# ══════════════════════════════════════════════════════════════════════════════════════════════
# 1. LA NORMA. Cambiar esta sección es cambiar la arquitectura: pide ADR.
# ══════════════════════════════════════════════════════════════════════════════════════════════

# R0 y R1 · Capas. Unidad = primer nombre bajo `golmodel`. La tabla en palabras: 02_capas_y_dependencias.md.
BASE = {"config", "db", "momios", "acceso", "limites", "casas"}
CALCULO = {"modelos", "motor", "backtest"}
DATOS = {"ingesta", "repositorio"}
DEPORTES = {"motor_nfl", "motor_nba", "motor_tenis"}
DECISION = {"cerebro2", "integracion"}
_DEPORTE = {"ingesta", "modelos", "motor", "momios", "config", "casas"} # el detalle fino, en R13
_SERVICIOS = {"servicios"} | DECISION | DATOS | CALCULO | DEPORTES | BASE
PUEDE_IMPORTAR: dict[str, set[str]] = {
    "golmodel": set(), "config": set(), "db": set(), "momios": set(), "acceso": set(), "limites": set(),
    "migraciones": {"db"}, "usuarios": {"db"}, "casas": {"config"},
    **dict.fromkeys(CALCULO, CALCULO | {"config", "momios", "casas"}),
    "ingesta": DATOS | {"modelos"} | BASE, "repositorio": DATOS | {"modelos"} | BASE,
    "motor_nfl": _DEPORTE, "motor_nba": _DEPORTE, "motor_tenis": _DEPORTE,
    "cerebro2": CALCULO | BASE,
    "integracion": {"cerebro2", "repositorio"} | CALCULO | BASE,
    "servicios": _SERVICIOS,
    "jobs": _SERVICIOS,                                                  # sin `migraciones`: se aplican antes de arrancar los procesos
    "api": _SERVICIOS | {"jobs", "usuarios", "migraciones"},
    "diag": _SERVICIOS - DEPORTES,
}
# R2 · Quién puede importar a cada entrada.
ENTRADAS = {"api": {"api"}, "diag": set(), "jobs": {"jobs", "api"}}

# R4 · La única puerta a internet, y las librerías de red que solo ella puede importar.
PUERTA_RED = "ingesta/proveedores/http.py"
LIBRERIAS_RED = ("httpx", "httpcore", "requests", "urllib3", "urllib.request", "http.client", "aiohttp", "httplib2", "pycurl", "socket", "websocket",
                 "websockets", "smtplib", "ftplib", "anthropic", "openai")
# R5 · Dónde se construyen los objetos de red. Cada `motor_<x>/datos.py` construye además los `ClienteHTTP` de su fuente.
OBJETOS_RED = {"ClienteHTTP", "Clima", "Interruptor", "Presupuesto"}     # más los `Proveedor` y las clases `Fuente…`
CONSTRUYE_RED = ("ingesta/proveedores/", "jobs/")

# R6 · Lo que no toca la base.
SIN_BD = CALCULO | {"config", "momios", "acceso"}
# R8 · Lo único del proyecto que importa Streamlit: la regla de acceso.
UI_PUEDE_IMPORTAR = {"golmodel.acceso", "golmodel.api.seguridad"}

# R0 y R10 · Dueño de cada tabla: el archivo, o la lista cerrada de archivos, que puede escribirla. En palabras: 03_datos.md.
_NORMALIZACION, _PIPELINE, _ALINEACIONES = "ingesta/normalizacion.py", "ingesta/pipeline.py", "servicios/alineaciones.py"
DUENO: dict[str, set[str]] = {
    # partidos y equipos
    "ligas": {"repositorio.py"}, "partidos": {"repositorio.py"}, "conflictos_datos": {"repositorio.py"},
    "equipos": {"repositorio.py", _NORMALIZACION}, "equipo_alias": {"repositorio.py", _NORMALIZACION},
    "equipo_temporada": {"repositorio.py", _NORMALIZACION}, "alias_pendientes": {_NORMALIZACION},
    "selecciones": set(),
    "estadisticas_partido": {"ingesta/estadisticas.py"},
    "calendario_equipos": {_PIPELINE}, "calendario_cobertura": {_PIPELINE}, "jugadores": {_PIPELINE}, "jugador_produccion": {_PIPELINE},
    "contexto_lesiones": {_PIPELINE},
    "alineaciones": {_ALINEACIONES}, "bajas_partido": {_ALINEACIONES}, "plantilla_jugadores": {_ALINEACIONES}, "equipos_espn": {_ALINEACIONES},
    "participaciones_espn": {_ALINEACIONES},
    # cuotas
    "casas_apuestas": {"repositorio.py"}, "cuotas": {"repositorio.py"}, "cuotas_sgp": {"repositorio.py"},
    "cierres_programados": {"servicios/prediccion.py", "jobs/cierre.py"},
    # modelo
    "versiones_modelo": {"servicios/modelo.py"}, "parametros_liga": {"servicios/modelo.py"}, "parametros_equipo": {"servicios/modelo.py"},
    "predicciones": {"servicios/prediccion.py"}, "predicciones_seleccion": {"servicios/prediccion.py"},
    "calibracion_kpi": {"servicios/calibracion_kpi.py"}, "versiones_calibrador_tickets": {"integracion/almacen_calibradores.py"},
    "backtest_runs": set(),
    # decisión y dinero
    "auditoria_decisiones": {"cerebro2/persistencia.py"}, "evaluaciones_riesgo": {"cerebro2/persistencia.py"},
    "picks": {"servicios/prediccion.py"}, "pick_eventos": {"servicios/prediccion.py"}, "pick_liquidaciones": {"servicios/liquidacion.py"},
    "parlays_sugeridos": set(), "parlay_bloques": set(), "parlay_eventos": set(), "parlay_liquidaciones": {"servicios/liquidacion.py"},
    "parlays_registro": {"servicios/parlays_usuario.py"}, "dashboard_registro": {"servicios/aciertos.py"},
    # usuarios y operación
    "usuarios_app": {"usuarios.py"}, "accesos_app": {"usuarios.py"}, "acciones_admin": {"usuarios.py"},
    "ejecuciones": {"repositorio.py"}, "ejecucion_etapas": {"repositorio.py"}, "llamadas_api": {"repositorio.py"},
    "migraciones": {"migraciones.py"},
}
PREFIJO_DEPORTE = {"motor_nfl": "nfl_", "motor_nba": "nba_", "motor_tenis": "tenis_"}      # sus tablas las escribe solo su paquete (R13)

# R13 · Contrato de deporte (06_deportes.md).
CONTRATO_DEPORTE = ("actualizar", "semana", "dashboard", "piernas_parlay")
DEPORTE_PUEDE_IMPORTAR = {"golmodel.ingesta.proveedores.http", "golmodel.modelos.devig", "golmodel.motor.valor", "golmodel.motor.bankroll",
                          "golmodel.momios", "golmodel.config", "golmodel.casas"}
MEZCLA_DEPORTES = "servicios/parlays_usuario.py"                         # el único punto fuera de las entradas que los conoce

# R14 · Estado en memoria permitido: arranque, caché recalculable o freno. Crece con su fila en 04_procesos.md, sin ADR.
INVENTARIO_MEMORIA = {
    "api/main.py: _servicio", "api/main.py: _control", "api/seguridad.py: limitador",
    "config.py: config()", "ingesta/normalizacion.py: semillas()",
    "ingesta/estadisticas.py: _INTENTOS", "ingesta/historico_api.py: _INTENTOS", "servicios/alineaciones.py: _INTENTOS",
    "servicios/calendario_espn.py: _ULTIMA",
    "integracion/mercados_extendidos.py: _CACHE_CORNERS", "integracion/mercados_extendidos.py: _CACHE_TARJETAS",
    "modelos/elo_clubes.py: _CACHE", "motor_nfl/servicio.py: _CACHE_ESTADO", "motor_nfl/servicio.py: _CACHE_SIM",
    "motor_tenis/servicio.py: _CACHE",
}

# R15 · Quién lee YAML y quién lee variables de entorno.
PUERTA_YAML = "config.py"
PUERTA_ENTORNO = ("config.py", "db.py", "diag.py", "api/", "jobs/")
# R16 · Quién confirma o deshace una transacción, y dónde nacen las conexiones (03_datos.md).
PUEDE_CONFIRMAR = ("api/", "jobs/", "diag.py", "db.py", "migraciones.py", "ingesta/pipeline.py")
ABRE_CONEXION = {"db.py", "diag.py"}
EN_AUTOCOMMIT = {"repositorio.py"}                                       # el registrador de llamadas, con su propia conexión
# R20 · Una app por proceso servidor.
APPS = {"api/main.py", "diag.py"}
# R21 · Lo que recibe la hora como parámetro.
SIN_RELOJ = CALCULO | DECISION | {"servicios"}
# R27 · Donde irá la única conversión a día de negocio.
PUERTA_DIA = "config.py"
# R30 · Claves de casas reales: ningún archivo decide con una de ellas escrita a mano.
CASAS = {"pinnacle", "bet365", "caliente", "codere", "playdoit", "betway", "strendus", "winpot", "betcris", "novibet", "1xbet", "bwin"}
# R29 · Donde viven EV, cuota mínima, stake y ganancia.
PUERTA_DINERO = {"motor/valor.py", "motor/bankroll.py"}

# ══════════════════════════════════════════════════════════════════════════════════════════════
# 2. EXCEPCIONES CONOCIDAS, medidas en bb0110a. Solo se encogen.
#    Con número (`cosa: 4`) cuando la regla cuenta lugares; sin número cuando cuenta archivos.
# ══════════════════════════════════════════════════════════════════════════════════════════════
CONOCIDAS: dict[str, set[str] | dict[str, int]] = {
    "R1": {
        "backtest/selecciones_wf.py -> golmodel.servicios.pronostico_selecciones",
        "ingesta/pipeline.py -> golmodel.servicios.aciertos",
        "ingesta/pipeline.py -> golmodel.servicios.alineaciones",
        "ingesta/pipeline.py -> golmodel.servicios.calendario_espn",
        "ingesta/pipeline.py -> golmodel.servicios.calibracion_kpi",
        "ingesta/pipeline.py -> golmodel.servicios.liquidacion",
        "ingesta/pipeline.py -> golmodel.servicios.modelo",
        "ingesta/pipeline.py -> golmodel.servicios.prediccion",
        "ingesta/pipeline.py -> golmodel.servicios.pronostico_selecciones",
        "integracion/benchmark.py -> golmodel.servicios.prediccion",
        "integracion/candidatas.py -> golmodel.servicios.prediccion",
        "integracion/cestas_historicas.py -> golmodel.servicios.modelo",
        "integracion/mercados_extendidos.py -> golmodel.servicios.sugerencias",
        "integracion/sonadoras.py -> golmodel.servicios.sugerencias",
        "modelos/contexto.py -> golmodel.ingesta.normalizacion",
    },
    "R2": {
        "ingesta/pipeline.py -> golmodel.jobs.automatico",
    },
    "R3": set(),
    "R5": {
        "api/main.py: FuenteESPN(",
        "api/main.py: FuenteFotMob(",
        "api/main.py: FuenteNBA(",
        "api/main.py: FuenteNFL(",
        "api/main.py: FuenteTenis(",
        "api/main.py: Interruptor(",
        "ingesta/historico_api.py: Interruptor(",
        "servicios/prediccion.py: Clima(",
        "servicios/pronostico_selecciones.py: Clima(",
    },
    "R6": set(),
    "R7": {
        "api/main.py: .execute(": 16,
        "jobs/automatico.py: .execute(": 8,
        "jobs/cierre.py: .execute(": 3,
    },
    "R8": set(),
    "R9": set(),
    "R10": {
        "api/main.py escribe alias_pendientes",
        "api/main.py escribe conflictos_datos",
        "api/main.py escribe cuotas_sgp",
        "api/main.py escribe ejecuciones",
        "api/main.py escribe equipo_alias",
        "api/main.py escribe equipos",
        "api/main.py escribe partidos",
        "ingesta/historico_api.py escribe equipo_temporada",
        "ingesta/pipeline.py escribe alineaciones",
        "ingesta/pipeline.py escribe ejecuciones",
        "ingesta/pipeline.py escribe partidos",
        "jobs/automatico.py escribe ejecuciones",
        "servicios/alineaciones.py escribe partidos",
        "servicios/calendario_espn.py escribe partidos",
        "servicios/catalogo.py escribe equipo_alias",
        "servicios/vistas.py escribe ejecucion_etapas",
        "servicios/vistas.py escribe ejecuciones",
    },
    "R10b": {
        "api/main.py decide el resultado",
        "servicios/calendario_espn.py decide el resultado",
    },
    "R11": set(),
    "R12": {
        "api/main.py: Thread": 4,
    },
    "R13": set(),
    "R14": {
        "api/main.py: _NBA",
        "api/main.py: _NFL",
        "api/main.py: _TENIS",
        "servicios/pronostico_selecciones.py: _CACHE",
    },
    "R15_yaml": {
        "cerebro2/metacalibracion.py",
        "ingesta/normalizacion.py",
        "modelos/factores_partido.py",
        "servicios/pronostico_selecciones.py",
    },
    "R16": {
        "integracion/backtest_oos.py: commit()": 1,
        "motor_nfl/servicio.py: commit()": 3,
        "motor_tenis/servicio.py: commit()": 4,
        "motor_tenis/servicio.py: rollback()": 1,
        "servicios/vistas.py: rollback()": 1,
        "usuarios.py: commit()": 1,
    },
    "R18": {
        "api/main.py: rutas": 49,
    },
    "R19": {
        "número repetido: 004_cerebro2.sql, 004_liga_mx_femenil.sql",
    },
    "R20": set(),
    "R21": {
        "integracion/backtest_oos.py: now()": 1,
        "modelos/selecciones_modelo.py: now()": 1,
        "servicios/pronostico_selecciones.py: now()": 1,
    },
    "R27": {
        "ingesta/pipeline.py: .date() sin zona": 4,
        "ingesta/proveedores/football_data_csv.py: .date() sin zona": 2,
        "ingesta/proveedores/odds_api.py: datetime.combine(…, utc)": 5,
        "ingesta/proveedores/thesportsdb.py: .date() sin zona": 2,
        "ingesta/proveedores/understat.py: .date() sin zona": 2,
        "integracion/mercados_extendidos.py: .date() sin zona": 2,
        "jobs/cierre.py: .date() sin zona": 2,
        "motor_nba/servicio.py: .date() sin zona": 1,
        "motor_tenis/datos.py: .date() sin zona": 2,
        "motor_tenis/servicio.py: .date() sin zona": 4,
        "servicios/aciertos.py: .date() sin zona": 1,
        "servicios/boleto.py: .date() sin zona": 1,
        "servicios/boleto.py: strftime sin zona": 1,
        # Los cuatro van en UTC a propósito (T82): el calendario se pide y se guarda por día UTC (`calendario_cobertura.dia`). No son día de negocio.
        "servicios/prediccion.py: .date() sin zona": 3,
        "servicios/prediccion.py: datetime.combine(…, utc)": 1,
        "servicios/pronostico_selecciones.py: .date() sin zona": 1,
    },
    "R29": {
        "cerebro2/metacalibracion.py",
        "cerebro2/riesgo.py",
        "integracion/mercados_extendidos.py",
        "integracion/sonadoras.py",
        "motor/sonadoras.py",
        "motor/sonadoras_analiticas.py",
        "motor/tickets.py",
        "motor_nba/servicio.py",
        "motor_nfl/mercados.py",
        "motor_nfl/servicio.py",
        "motor_tenis/servicio.py",
        "servicios/boleto.py",
        "servicios/liquidacion.py",
        "servicios/sugerencias.py",
    },
    "R30": {
        "api/main.py",
        "integracion/candidatas.py",
        "integracion/mercados_extendidos.py",
        "servicios/captura.py",
        "servicios/liquidacion.py",
        "servicios/prediccion.py",
        "servicios/sugerencias.py",
        "servicios/vistas.py",
    },
    "R32": {
        "modelos/elo_clubes.py",
        "servicios/modelo.py",
    },
}
# Excepción agregada después de la línea base -> ADR que la aprueba: {"R4 · servicios/x.py -> httpx": "0019"}. El ADR debe estar «aceptado» y
# nombrar la regla y el archivo.
EXCEPCIONES_CON_ADR: dict[str, str] = {}


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 3. LECTURA DEL CÓDIGO
# ══════════════════════════════════════════════════════════════════════════════════════════════
_LEIDO: dict[tuple, object] = {}


def _recordar(f):
    """Guarda cada resultado por repo (`RAIZ`): así cada archivo se lee una sola vez."""
    @functools.wraps(f)
    def con_memoria(*a):
        clave = (RAIZ, f.__name__, *a)
        if clave not in _LEIDO:
            _LEIDO[clave] = f(*a)
        return _LEIDO[clave]
    return con_memoria


def _rel(p: Path) -> str:
    return p.relative_to(RAIZ).as_posix().removeprefix("src/golmodel/")


@_recordar
def _archivos(carpeta: str = "src/golmodel") -> tuple[Path, ...]:
    return tuple(sorted(p for p in (RAIZ / carpeta).rglob("*.py") if "__pycache__" not in p.parts))


def _modulo(p: Path) -> str:
    partes = p.relative_to(RAIZ).with_suffix("").parts
    return ".".join(partes[partes[0] == "src":len(partes) - (partes[-1] == "__init__")])


def _unidad(mod: str) -> str:
    return (mod.split(".") + ["golmodel"])[1] if "." in mod else "golmodel"


@_recordar
def _modulos() -> dict[str, Path]:
    return {_modulo(p): p for p in _archivos()}


# ── Los nombres importados, como se llaman donde nacieron. Se resuelve aquí, una vez: las reglas leen `_arbol` y no saben de alias. ──
_FUNCIONES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _relativo(paquete: str, puntos: int, resto: str) -> str:
    partes = paquete.split(".")
    return ".".join(partes[: len(partes) - (puntos - 1)] + ([resto] if resto else []))


def _paquete(p: Path) -> str:
    return _modulo(p) if p.name == "__init__.py" else _modulo(p).rpartition(".")[0]


def _propios(n: ast.AST):
    """Los nodos de un módulo o de una función, sin entrar a las funciones que lleva dentro."""
    pila = [n.body] if isinstance(n, ast.Lambda) else list(n.body)
    while pila:
        n = pila.pop()
        yield n
        if not isinstance(n, _FUNCIONES):
            pila.extend(ast.iter_child_nodes(n))


def _guardados(nodos) -> set[str]:
    return {n.id for n in nodos if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _traidos(nodos, paquete: str) -> dict[str, tuple[str, str]]:
    """{nombre en el archivo: (módulo del que viene, nombre allá)} de los imports que hay en `nodos`."""
    out = {}
    for n in nodos:
        if isinstance(n, ast.Import):
            out |= {a.asname: ("", a.name) for a in n.names if a.asname}
        elif isinstance(n, ast.ImportFrom):
            base = _relativo(paquete, n.level, n.module or "") if n.level else n.module or ""
            out |= {a.asname or a.name: (base, a.name) for a in n.names if a.name != "*"}
    return out


def _leer(p: Path) -> ast.Module:
    """El archivo, tal como está escrito. Un `from x import *` trae los nombres que el archivo usa sin haberlos definido."""
    arbol = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
    nodos = list(ast.walk(arbol))
    todo = [n for n in nodos if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)]
    if todo:
        definidos = _guardados(nodos) | set(dir(builtins)) | {n.arg for n in nodos if isinstance(n, ast.arg)} | {
            n.name for n in nodos if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))} | {
            (a.asname or a.name).split(".")[0] for n in nodos if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        sueltos = sorted({n.id for n in nodos if isinstance(n, ast.Name)} - definidos)
        for n in todo:
            n.names = [*n.names, *(ast.alias(name=x) for x in sueltos)]
    return arbol


@_recordar
def _leido(p: Path) -> tuple[ast.Module, dict[str, tuple[str, str]]]:
    """El archivo y lo que importa a nivel de módulo."""
    arbol = _leer(p)
    return arbol, _traidos(_propios(arbol), _paquete(p))


def _de_origen(mod: str, nombre: str) -> str:
    """El nombre con que nació, aunque llegue por varios módulos del proyecto."""
    vistos = set()
    while mod in _modulos() and (mod, nombre) not in vistos and nombre in _leido(_modulos()[mod])[1]:
        vistos.add((mod, nombre))
        mod, nombre = _leido(_modulos()[mod])[1][nombre]
    return nombre


class _SinAlias(ast.NodeTransformer):
    """Escribe cada nombre importado con su nombre de origen. Un parámetro o una variable local que se llama igual que el import no se toca."""

    def __init__(self, paquete: str, del_modulo: dict[str, tuple[str, str]]):
        self.paquete, self.tabla = paquete, self._origenes(del_modulo)

    @staticmethod
    def _origenes(traidos: dict[str, tuple[str, str]]) -> dict[str, str]:
        return {aqui: _de_origen(*origen) for aqui, origen in traidos.items()}

    def visit_FunctionDef(self, n):
        fuera, propios = self.tabla, tuple(_propios(n))
        n.args = self.visit(n.args)
        if not isinstance(n, ast.Lambda):
            n.decorator_list, n.returns = [self.visit(d) for d in n.decorator_list], n.returns and self.visit(n.returns)
        locales = _guardados(propios) | {a.arg for a in ast.walk(n.args) if isinstance(a, ast.arg)}
        self.tabla = {k: v for k, v in fuera.items() if k not in locales} | self._origenes(_traidos(propios, self.paquete))
        n.body = self.visit(n.body) if isinstance(n, ast.Lambda) else [self.visit(x) for x in n.body]
        self.tabla = fuera
        return n

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_Name(self, n):
        raiz, *resto = self.tabla.get(n.id, n.id).split(".")
        if raiz == n.id and not resto or isinstance(n.ctx, ast.Store):
            return n
        return functools.reduce(lambda x, parte: ast.Attribute(value=x, attr=parte, ctx=n.ctx), resto, ast.Name(id=raiz, ctx=n.ctx))


@_recordar
def _arbol(p: Path) -> ast.Module:
    arbol, traidos = _leido(p)
    return _SinAlias(_paquete(p), traidos).visit(arbol)


@_recordar
def _nodos(p: Path) -> tuple[ast.AST, ...]:
    return tuple(ast.walk(_arbol(p)))


def _nombre(n) -> str:
    """El último nombre de una expresión: `a.b.c` -> c, `x["ev"]` -> ev, `float(cuota)` -> cuota."""
    if isinstance(n, ast.Name):
        return n.id
    if isinstance(n, ast.Attribute):
        return n.attr
    if isinstance(n, ast.Subscript):
        return _nombre(n.slice)
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.Call) and n.args:
        return _nombre(n.args[0])
    return n if isinstance(n, str) else ""


def _llamada(n) -> str:
    """Nombre final de lo que se llama: `x.y.Thread(…)` -> Thread. Vacío si `n` no es una llamada."""
    return _nombre(n.func) if isinstance(n, ast.Call) and isinstance(n.func, (ast.Name, ast.Attribute)) else ""


class _Imports(ast.NodeVisitor):
    """Junta (destino, diferido). `diferido`: el import está dentro de una función. Cuenta también `importlib.import_module`; si el nombre no está
    escrito, el destino es `golmodel.?`, que ninguna capa puede importar."""

    def __init__(self, paquete: str):
        self.paquete, self.nivel, self.salida = paquete, 0, []

    def visit_FunctionDef(self, n):
        self.nivel += 1
        self.generic_visit(n)
        self.nivel -= 1

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def _anotar(self, destino: str) -> None:
        self.salida.append((destino, self.nivel > 0))

    def visit_Import(self, n):
        for a in n.names:
            self._anotar(a.name)

    def visit_ImportFrom(self, n):
        base = _relativo(self.paquete, n.level, n.module or "") if n.level else n.module or ""
        for a in n.names:
            completo = f"{base}.{a.name}"
            self._anotar(completo if completo in _modulos() or not (base + ".").startswith("golmodel.") else base)

    def visit_Call(self, n):
        if _llamada(n) in {"import_module", "__import__"}:
            escritos = [a.value if isinstance(a, ast.Constant) else None for a in [*n.args, *(k.value for k in n.keywords)]]
            nombre = escritos[0] if escritos and isinstance(escritos[0], str) else "golmodel.?"
            if nombre.startswith("."):
                puntos = len(nombre) - len(nombre.lstrip("."))
                desde = escritos[1] if len(escritos) > 1 and isinstance(escritos[1], str) else self.paquete
                nombre = _relativo(desde, puntos, nombre.lstrip("."))
            self._anotar(nombre)
        self.generic_visit(n)


@_recordar
def _imports(p: Path) -> tuple[tuple[str, bool], ...]:
    v = _Imports(_paquete(p))
    v.visit(_arbol(p))
    return tuple(v.salida)


def _es_interno(destino: str) -> bool:
    return (destino + ".").startswith("golmodel.")


def _internos(p: Path) -> list[tuple[str, bool]]:
    return [(d, diferido) for d, diferido in _imports(p) if _es_interno(d)]


def _externos(p: Path) -> set[str]:
    """Con el nombre importado al final: `from urllib import request` -> urllib.request."""
    return {d for d, _ in _imports(p) if not _es_interno(d)}


def _raices_externas(p: Path) -> set[str]:
    return {d.split(".")[0] for d in _externos(p)}


def _texto(n: ast.AST) -> str | None:
    """El texto de una cadena, de una f-string o de una suma de cadenas. Cada hueco queda como «{}»."""
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in n.values)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        partes = [_texto(n.left), _texto(n.right)]
        return None if partes == [None, None] else "".join("{}" if x is None else x for x in partes)
    return None


def _cadenas(nodos):
    """(nodo, texto) de cada cadena, sin documentación. Una suma o una f-string sale una vez, entera."""
    fuera = set()
    for n in nodos:                                                                                         # cada nodo llega antes que sus partes
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body and isinstance(n.body[0], ast.Expr):
            fuera.add(id(n.body[0].value))
        elif (texto := _texto(n)) is not None:
            if id(n) not in fuera:
                yield n, texto
            fuera |= {id(x) for x in (n.values if isinstance(n, ast.JoinedStr) else [n.left, n.right] if isinstance(n, ast.BinOp) else [])}


@_recordar
def _textos(p: Path) -> tuple[str, ...]:
    return tuple(texto for _, texto in _cadenas(_nodos(p)))


# ── De quién es cada nombre, en todo el paquete. Lo usa R17. ──
# Lo que puede ser algo: ("def", función o clase), ("obj", clase), ("mod", módulo), ("texto", cadena), ("nombre", x) si solo se sabe que se llama x, o:
COSTO, QUIZA, AJENO, DE_AJENO, NADA, SIN_SABER = ((x, "") for x in ("cliente con costo", "quizá", "ajeno", "de algo ajeno", "nada", "sin saber"))
CON_COSTO = {"odds_api", "api_football", "anthropic"}                    # 05_proveedores_y_configuracion.md, R17
DOMINIOS_CON_COSTO = ("the-odds-api.com", "api-sports.io", "anthropic.com")
PUERTA = "ClienteHTTP"                                                   # la clase con que se arma cada cliente
_DE_PYTHON = {m for t in (dict, list, set, str) for m in dir(t)}         # x.get(…) sin saber qué es x: casi siempre es un diccionario
_LLAMAN_LO_QUE_RECIBEN = {"map", "filter", "iter", "property", "staticmethod", "classmethod"}
_DEVUELVEN_LO_QUE_RECIBEN = {"partial", "staticmethod", "classmethod", "cache"}
_PIDEN_POR_TEXTO = {"getattr", "methodcaller", "attrgetter"}
_COMPRENSIONES = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _opciones(x: ast.AST) -> list[ast.AST]:
    """Lo que puede valer `a or b`, `a if c else b`, `(x := a)` o `*a`; si no es nada de eso, `x`."""
    partes = x.values if isinstance(x, ast.BoolOp) else [x.body, x.orelse] if isinstance(x, ast.IfExp) else [x.value] if isinstance(
        x, (ast.NamedExpr, ast.Starred, ast.Await)) else []
    return [z for y in partes for z in _opciones(y)] or [x]


def _entrega(n: ast.Call) -> list[ast.AST]:
    """Lo que una llamada le da a otra función. Las de Python, como `len(x.cuotas)`, reciben datos."""
    recibe_datos = isinstance(n.func, ast.Name) and hasattr(builtins, n.func.id) and n.func.id not in _LLAMAN_LO_QUE_RECIBEN
    return [y for x in [*([] if recibe_datos else n.args), *(k.value for k in n.keywords)] for y in _opciones(x)]


def _es_propiedad(f) -> bool:
    return isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(_nombre(d) in {"property", "cached_property"} for d in f.decorator_list)


class _Ambito:
    """Un archivo, una clase o una función, con los nombres que define: por cada uno, las funciones que averiguan qué guarda."""

    def __init__(self, nodo: ast.AST, modulo: str, fuera: _Ambito | None = None):
        self.nodo, self.modulo, self.fuera = nodo, modulo, fuera
        self.nombres, self.prestados = defaultdict(list), {}             # `prestados`: los de `global` y `nonlocal`, con el ámbito al que pertenecen
        self.clase = nodo if isinstance(nodo, ast.ClassDef) else fuera and fuera.clase

    def contienen(self) -> list[ast.AST]:
        """Las funciones y clases que tienen dentro este sitio. De un método no se pasa a su clase, salvo de los especiales: `__init__` corre al
        crearla."""
        out, a = [], self
        while a.fuera:
            out += [] if isinstance(a.nodo, _COMPRENSIONES) else [a.nodo]
            es_metodo = isinstance(a.fuera.nodo, ast.ClassDef) and isinstance(a.nodo, (ast.FunctionDef, ast.AsyncFunctionDef))
            a = a.fuera.fuera if es_metodo and not re.fullmatch(r"__\w+__", a.nodo.name) else a.fuera
        return out


class _Nombres(ast.NodeVisitor):
    """Sigue cada nombre por los imports, `self`, la clase con que se creó, la anotación y lo que devuelve la función. Lo que no se puede seguir no se da
    por ajeno: queda como ("nombre", x), que es todo lo que en el paquete se llama así."""

    def __init__(self, archivos):
        self.modulos: dict[str, _Ambito] = {}
        self.ambitos: dict[ast.AST, _Ambito] = {}                        # el de cada función y cada clase
        self.miembros = defaultdict(list)                                # nombre -> [(clase, "" si es de un módulo o None si se guardó desde fuera; averigua)]
        self.sitios: list[tuple[ast.AST, _Ambito]] = []                  # dónde se nombra o se llama algo
        self.direcciones, self.usados, self.guardados = set(), set(), set()                 # `usados`: lo que se llama o se entrega para que otro lo llame
        self.sabido, self.en_curso, self.vuelta = {}, {}, float("inf")
        for p in archivos:
            arbol, self.paquete = _leer(p), _paquete(p)
            self.direcciones |= {n for n, t in _cadenas(ast.walk(arbol)) if any(d in t for d in DOMINIOS_CON_COSTO)}
            self.amb = self.modulos[_modulo(p)] = _Ambito(arbol, _modulo(p))
            self.generic_visit(arbol)

    # Primera vuelta: qué define cada ámbito.
    def visit(self, n):
        if n in self.direcciones:
            self.sitios.append((n, self.amb))
        super().visit(n)

    def _dentro(self, n: ast.AST, partes) -> None:
        self.amb = _Ambito(n, self.amb.modulo, self.amb)
        self.ambitos[n] = self.amb
        for x in partes:
            self.visit(x)
        self.amb = self.amb.fuera

    def _guardar(self, nombre: str, averigua) -> None:
        amb = self.amb.prestados.get(nombre, self.amb)
        amb.nombres[nombre].append(averigua)
        if isinstance(amb.nodo, (ast.Module, ast.ClassDef)):
            self.miembros[nombre].append((amb.clase or "", averigua))

    def _guardar_en(self, t: ast.AST, averigua) -> None:
        if isinstance(t, ast.Name):
            self.guardados.add(t)
            self._guardar(t.id, averigua)
        elif isinstance(t, ast.Attribute):
            self.miembros[t.attr].append((self.amb.clase if _nombre(t.value) in {"self", "cls"} else None, averigua))

    def visit_Assign(self, n):
        for t, v in _asignaciones(n):
            self._guardar_en(t, functools.partial(self.que_es, v, self.amb))
        self.generic_visit(n)

    visit_NamedExpr = visit_Assign

    def visit_AnnAssign(self, n):
        self._guardar_en(n.target, functools.partial(self._anotado, n.annotation, n.value, self.amb))
        for x in filter(None, (n.target, n.value)):
            self.visit(x)

    def visit_withitem(self, n):
        if n.optional_vars:
            self._guardar_en(n.optional_vars, lambda amb=self.amb: self.que_es(n.context_expr, amb) | {SIN_SABER})
        self.generic_visit(n)

    def visit_ExceptHandler(self, n):
        self._guardar(n.name or "", lambda: {SIN_SABER})
        self.generic_visit(n)

    def visit_Global(self, n):
        self.amb.prestados |= dict.fromkeys(n.names, self.modulos[self.amb.modulo])

    def visit_Nonlocal(self, n):
        for x in n.names:
            a = self.amb.fuera
            while a.fuera and x not in a.nombres:
                a = a.fuera
            self.amb.prestados[x] = a

    def visit_Import(self, n):
        for a in n.names:
            destino = a.name if a.asname else a.name.split(".")[0]
            self._guardar(a.asname or destino, lambda d=destino: {("mod", d)})
            self.sitios += [(a, self.amb)] if a.name.split(".")[0] in CON_COSTO else []

    def visit_ImportFrom(self, n):
        base = _relativo(self.paquete, n.level, n.module or "") if n.level else n.module or ""
        for a in n.names:
            self._guardar(a.asname or a.name, functools.partial(self.de_modulo, base, a.name))
            self.sitios += [(a, self.amb)] if base.split(".")[0] in CON_COSTO else []

    def visit_FunctionDef(self, n):
        es_lambda, fuera = isinstance(n, ast.Lambda), self.amb
        decoradores = [] if es_lambda else n.decorator_list
        if not es_lambda:
            self._guardar(n.name, lambda: {("def", n)})
        self._dentro(n, filter(None, [*decoradores, *n.args.defaults, *n.args.kw_defaults]))               # se leen con los nombres de fuera
        es_metodo = isinstance(fuera.nodo, ast.ClassDef) and not es_lambda and "staticmethod" not in map(_nombre, decoradores)
        self._dentro(n, ())
        for i, (a, defecto) in enumerate(_parametros(n.args)):
            es_self = es_metodo and i == 0
            averigua = functools.partial(self._recibido, a.annotation, defecto, fuera)
            self.ambitos[n].nombres[a.arg].append((lambda: {("obj", fuera.nodo)}) if es_self else averigua)
        self.amb = self.ambitos[n]
        for x in [n.body] if es_lambda else n.body:
            self.visit(x)
        self.amb = fuera

    visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

    def visit_ClassDef(self, n):
        self._guardar(n.name, lambda: {("def", n)})
        for x in [*n.decorator_list, *n.bases, *n.keywords]:
            self.visit(x)
        self._dentro(n, n.body)

    def visit_ListComp(self, n):
        self._dentro(n, ast.iter_child_nodes(n))

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def visit_Name(self, n):
        if isinstance(n.ctx, ast.Load):
            self.sitios.append((n, self.amb))
        elif n not in self.guardados:
            self._guardar(n.id, lambda: {SIN_SABER})

    def visit_Attribute(self, n):
        if isinstance(n.ctx, ast.Load):
            self.sitios.append((n, self.amb))
        self.generic_visit(n)

    def visit_Call(self, n):
        self.sitios.append((n, self.amb))
        self.usados |= {*_opciones(n.func), *_entrega(n)}
        self.generic_visit(n)

    # Segunda vuelta: qué es cada cosa. Cada respuesta es el conjunto de lo que puede ser.
    def _una_vez(self, clave, averigua) -> set[tuple]:
        """Guarda cada respuesta. Si una pregunta se muerde la cola, ahí no se sabe, y lo que salió a medias no se guarda: el orden no cambia nada."""
        if clave in self.sabido:
            return self.sabido[clave]
        if clave in self.en_curso:
            self.vuelta = min(self.vuelta, self.en_curso[clave])
            return {SIN_SABER}
        nivel = self.en_curso[clave] = len(self.en_curso)
        antes, self.vuelta = self.vuelta, float("inf")
        out = averigua()
        del self.en_curso[clave]
        if self.vuelta >= nivel:
            self.sabido[clave], self.vuelta = out, float("inf")
        self.vuelta = min(antes, self.vuelta)
        return out

    @staticmethod
    def _juntar(averiguan) -> set[tuple]:
        return {t for f in averiguan for t in f()}

    def que_es(self, n: ast.AST | None, amb: _Ambito) -> set[tuple]:
        return {SIN_SABER} if n is None else self._una_vez(n, lambda: self._que_es(n, amb))

    def _que_es(self, n: ast.AST, amb: _Ambito) -> set[tuple]:
        if (opciones := _opciones(n)) != [n]:
            return {t for x in opciones for t in self.que_es(x, amb)}
        if (texto := _texto(n)) is not None:
            partes = [x for x in ast.walk(n) if isinstance(x, (ast.Name, ast.Attribute))]
            return {COSTO} if n in self.direcciones or any(COSTO in self.que_es(x, amb) for x in partes) else {("texto", texto)}
        if isinstance(n, ast.Constant):
            return {NADA if n.value is None else AJENO}
        if isinstance(n, ast.Lambda):
            return {("def", n)}
        out, se_llama = {SIN_SABER}, _nombre(n)
        if isinstance(n, ast.Name):
            out = self.de_ambito(n.id, amb)
        elif isinstance(n, ast.Attribute):
            out = self.de_algo(self.que_es(n.value, amb), n.attr)
        elif isinstance(n, ast.Call):
            out, se_llama = self.al_llamar(n, amb), se_llama if _llamada(n) in {"get", "pop"} else ""                 # provs.get("odds_api")
        elif isinstance(n, ast.BinOp) and COSTO in self.que_es(n.left, amb) | self.que_es(n.right, amb):
            out = {COSTO}                                                                                             # DIRECCION + ruta
        return {QUIZA} if se_llama in CON_COSTO and any(t == SIN_SABER or t[0] == "nombre" for t in out) else out

    def de_ambito(self, x: str, amb: _Ambito) -> set[tuple]:
        """Qué es el nombre `x` escrito en `amb`."""
        a = amb
        while a and not (x in a.nombres and (a is amb or not isinstance(a.nodo, ast.ClassDef))):
            a = a.fuera
        if a:
            return self._una_vez((a, x), lambda: self._juntar(a.nombres[x]) - {NADA} or {SIN_SABER})
        return {AJENO} if hasattr(builtins, x) else {t for t in self.los_que_se_llaman(x) if t[0] == "def"} or {("nombre", x)}

    def de_modulo(self, modulo: str, x: str) -> set[tuple]:
        """Qué es `x` en un módulo, sea del proyecto o no."""
        modulo = f"scripts.{modulo}" if f"scripts.{modulo}" in self.modulos else modulo                               # un script importa a otro
        if f"{modulo}.{x}" in self.modulos:
            return {("mod", f"{modulo}.{x}")}
        if modulo in self.modulos and x in self.modulos[modulo].nombres:
            return {("nombre", x) if t == SIN_SABER else t for t in self.de_ambito(x, self.modulos[modulo])}
        return {("nombre", x)} if _es_interno(modulo) else {COSTO if modulo.split(".")[0] in CON_COSTO else AJENO}

    def los_que_se_llaman(self, x: str) -> set[tuple]:
        """Todo lo que se llama así en un módulo, una clase o un objeto."""
        return self._una_vez(("nombre", x), lambda: self._juntar(f for _, f in self.miembros.get(x, ())))

    def de_algo(self, tipos: set[tuple], m: str) -> set[tuple]:
        """Qué es `x.m`, si `x` es uno de `tipos`."""
        no_se_sabe, out = {SIN_SABER} if m in _DE_PYTHON else {("nombre", m)}, set()
        for t in tipos - {NADA} or {SIN_SABER}:
            clase, x = t
            if t == COSTO or t == QUIZA and m not in _DE_PYTHON or clase == "nombre" and COSTO in self.los_que_se_llaman(x):
                out.add(COSTO)
            elif t == AJENO or clase == "texto":
                out |= self._juntar(f for de, f in self.miembros.get(m, ()) if de is None) or {DE_AJENO}
            elif clase == "mod":
                out |= self.de_modulo(x, m)
            elif clase == "obj" or clase == "def" and isinstance(x, ast.ClassDef):
                hay = self._juntar(f for de, f in self.miembros.get(m, ()) if de is None or de in self.familia(x))
                out |= {COSTO} if not hay and self.es_cliente_con_costo(x) else no_se_sabe if not hay or SIN_SABER in hay else set()
                out |= hay - {SIN_SABER}
            elif _es_propiedad(x):
                out |= self.de_algo(self.devuelve(x), m)
            else:                                                                                                     # app.state puede guardar algo nuestro
                out |= no_se_sabe
        return out

    def al_llamar(self, n: ast.Call, amb: _Ambito) -> set[tuple]:
        """Qué da una llamada."""
        nombre, textos, out = _llamada(n), [_texto(a) for a in n.args], set()
        if nombre in _PIDEN_POR_TEXTO:                                                                                # getattr(self, f"_etapa_{x}")
            de = self.que_es(n.args[0], amb) if nombre == "getattr" and n.args else {SIN_SABER}
            pedido = textos[1:2] if nombre == "getattr" else textos[:1]
            forma = ".*".join(map(re.escape, (pedido or [""])[0].split("{}"))) if pedido != [None] else ""
            return {t for m in self.miembros if forma.strip(".*") and re.fullmatch(forma, m) for t in self.de_algo(de, m)} or {SIN_SABER}
        if nombre == "import_module" and textos and textos[0]:
            return {("mod", textos[0])}
        if nombre == "super" and amb.clase:
            return {("obj", amb.clase)}
        con_direccion = any(COSTO in self.que_es(a, amb) for a in _entrega(n))
        for t in self.que_es(n.func, amb):
            if self.es_puerta(t):
                proveedor = self.que_es(next(iter([*n.args, *(k.value for k in n.keywords if k.arg == "proveedor")]), None), amb) - {AJENO}
                es_gratis = {clase for clase, _ in proveedor} == {"texto"} and not {x for _, x in proveedor} & CON_COSTO
                out.add(AJENO if es_gratis and not con_direccion else COSTO)
            elif t[0] == "def":
                out |= {("obj", t[1])} if isinstance(t[1], ast.ClassDef) else self.devuelve(t[1])
            elif t in {AJENO, DE_AJENO} and nombre in _DEVUELVEN_LO_QUE_RECIBEN and n.args:
                out |= self.que_es(n.args[0], amb)
            elif t in {COSTO, AJENO, DE_AJENO} and nombre[:1].isupper():                                              # una clase de otra librería
                out.add(COSTO if t == COSTO or con_direccion else DE_AJENO)
            else:
                asi_se_llaman = self.los_que_se_llaman(t[1]) if t[0] == "nombre" else set()
                out |= {SIN_SABER} | {COSTO for clase, f in asi_se_llaman if clase == "def" and isinstance(f, _FUNCIONES) and COSTO in self.devuelve(f)}
        return out

    def devuelve(self, f: ast.AST) -> set[tuple]:
        def averigua():
            dados = [f.body] if isinstance(f, ast.Lambda) else [n.value for n in _propios(f) if isinstance(n, ast.Return)]
            out = {t for v in dados for t in self.que_es(v, self.ambitos[f])} or {SIN_SABER}
            return out if SIN_SABER not in out else out - {SIN_SABER} | self._promete(getattr(f, "returns", None), self.ambitos[f].fuera)
        return self._una_vez(("devuelve", f), averigua)

    def _anotado(self, anotacion: ast.AST, valor: ast.AST | None, amb: _Ambito) -> set[tuple]:
        out = self.que_es(valor, amb)
        return out if out != {NADA} and SIN_SABER not in out else out - {SIN_SABER} | self._promete(anotacion, amb)

    def _recibido(self, anotacion: ast.AST | None, defecto: ast.AST | None, amb: _Ambito) -> set[tuple]:
        out = self._promete(anotacion, amb)
        return out | self.que_es(defecto, amb) if SIN_SABER in out else out

    def _promete(self, a: ast.AST | None, amb: _Ambito) -> set[tuple]:
        """Lo que dice una anotación. `Any`, `Callable` o un `Protocol` no dicen de quién es."""
        if isinstance(a, ast.Constant):
            return self._promete(ast.parse(a.value, mode="eval").body, amb) if isinstance(a.value, str) else {NADA}
        if isinstance(a, ast.BinOp):
            return self._promete(a.left, amb) | self._promete(a.right, amb)
        if isinstance(a, ast.Subscript) and _nombre(a.value) in {"Optional", "Union", "ClassVar", "Final"}:
            return {t for x in (a.slice.elts if isinstance(a.slice, ast.Tuple) else [a.slice]) for t in self._promete(x, amb)}
        a = a.value if isinstance(a, ast.Subscript) else a                                                            # list[Partido]
        if a is None or _nombre(a) in {"Any", "object", "Callable", "type", "Type", "Self", "Annotated"}:
            return {SIN_SABER}
        return {COSTO if self.es_puerta(t) else ("obj", t[1]) if t[0] == "def" and not self._es_protocolo(t[1]) else t if t == AJENO else SIN_SABER
                for t in self.que_es(a, amb)}

    # Las clases.
    def mayores(self, c: ast.ClassDef) -> set[ast.ClassDef]:
        """La clase y las que hereda."""
        heredadas = (("def", x) for b in c.bases for _, k in self.que_es(b, self.ambitos[c].fuera) if isinstance(k, ast.ClassDef) for x in self.mayores(k))
        return {k for _, k in self._una_vez(("mayores", c), lambda: {("def", c), *heredadas}) if k}

    def clases(self) -> list[ast.ClassDef]:
        return [c for c in self.ambitos if isinstance(c, ast.ClassDef)]

    def familia(self, c: ast.ClassDef) -> set[ast.ClassDef]:
        """La clase, las que hereda y las que la heredan."""
        return {k for _, k in self._una_vez(("familia", c), lambda: {("def", k) for k in [*self.mayores(c), *(k for k in self.clases() if c in self.mayores(k))]})}

    def _es_protocolo(self, c: ast.AST) -> bool:
        return isinstance(c, ast.ClassDef) and any("Protocol" in map(_nombre, k.bases) for k in self.mayores(c))

    def es_puerta(self, t: tuple) -> bool:
        """Es la clase `ClienteHTTP`, o una que la hereda."""
        return t == ("nombre", PUERTA) or isinstance(t[1], ast.ClassDef) and t[0] == "def" and any(
            PUERTA in {k.name, *map(_nombre, k.bases)} for k in self.mayores(t[1]))

    def es_cliente_con_costo(self, c: ast.ClassDef) -> bool:
        """El `nombre` de la clase, propio o heredado, es el de un proveedor con costo."""
        return any(("texto", x) in self._juntar(f for de, f in self.miembros.get("nombre", ()) if de in self.mayores(c)) for x in CON_COSTO)


_TABLA = r'\s+(?:ONLY\s+)?(?:golmodel\.)?"?([a-z_][a-z0-9_]*)"?'
_ESCRIBE = re.compile(r"\b(INSERT\s+INTO|MERGE\s+INTO|UPDATE|DELETE\s+FROM|COPY)" + _TABLA + r"(?=[\s(;]|$)", re.I)
_VACIA = re.compile(r"\bTRUNCATE\b(?:\s+TABLE\b)?(.*)", re.I | re.S)
_COMENTARIO_SQL = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)


@_recordar
def _sentencias(p: Path) -> tuple[tuple[str, str, str], ...]:
    """(verbo, tabla, texto de la sentencia) de cada escritura con la tabla escrita tal cual en el SQL."""
    partes = [parte for txt in _textos(p) for parte in _COMENTARIO_SQL.sub(" ", txt).split(";")]
    escribe = [(m.group(1).split()[0].upper(), m.group(2).lower(), parte[m.start():]) for parte in partes for m in _ESCRIBE.finditer(parte)]
    vacia = [("TRUNCATE", t.group(1).lower(), m.group(0)) for parte in partes for m in _VACIA.finditer(parte) for x in m.group(1).split(",")
             if (t := re.match(_TABLA, " " + x, re.I))]
    return tuple(x for x in escribe + vacia if x[1] in _tablas())


@_recordar
def _sql_del_esquema() -> str:
    return "\n".join(f.read_text(encoding="utf-8") for f in [*(RAIZ / "db").glob("schema.sql"), *sorted((RAIZ / "db/migraciones").glob("*.sql"))])


@_recordar
def _tablas() -> frozenset[str]:
    creadas = re.findall(r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:golmodel\.)?"?([a-z_][a-z0-9_]*)', _sql_del_esquema(), re.I)
    return frozenset(t.lower() for t in creadas) | {"migraciones"}       # la crea `migraciones.py`


@_recordar
def _inmutables() -> frozenset[str]:
    triggers = re.findall(r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+\w+\s+BEFORE\s+[A-Z\s]+?\s+ON\s+(?:golmodel\.)?(\w+)(.*?);", _sql_del_esquema(), re.I | re.S)
    return frozenset(tabla.lower() for tabla, resto in triggers if "bloquear_mutacion" in resto)


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 4. QUÉ MIDE CADA REGLA. Todas devuelven {«archivo: cosa»: cuántas veces}.
# ══════════════════════════════════════════════════════════════════════════════════════════════
def r0_sin_capa() -> set[str]:
    fuera = {p.name for p in (RAIZ / "src").iterdir()} - {"golmodel", "__pycache__", ".DS_Store"}
    return {_unidad(m) for m in _modulos()} - set(PUEDE_IMPORTAR) | {f"src/{x}" for x in fuera if not x.endswith(".egg-info")}


def _de_deporte(tabla: str) -> bool:
    return tabla.startswith(tuple(PREFIJO_DEPORTE.values()))


def r0_sin_dueno() -> set[str]:
    return {t for t in _tablas() if t not in DUENO and not _de_deporte(t)}


def r1_capas() -> set[str]:
    out = set()
    for p in _archivos():
        u = _unidad(_modulo(p))
        for destino, _ in _internos(p):
            ud = _unidad(destino)
            if ud not in PUEDE_IMPORTAR.get(u, set()) | {u, "golmodel"} and ud not in ENTRADAS:            # a las entradas las vigila R2
                out.add(f"{_rel(p)} -> {destino}")
    return out


def r2_entradas() -> set[str]:
    return {f"{_rel(p)} -> {destino}" for p in _archivos() for destino, _ in _internos(p)
            if _unidad(destino) in ENTRADAS and _unidad(_modulo(p)) not in ENTRADAS[_unidad(destino)] | {_unidad(destino)}}


def r3_ciclos() -> set[str]:
    """Ciclos entre módulos contando solo los imports que corren al cargar (Tarjan, sin recursión)."""
    ady = {m: sorted({d for d, diferido in _internos(p) if not diferido and d in _modulos() and d != m}) for m, p in _modulos().items()}
    indice, bajo, pila, out = {}, {}, [], set()
    for inicio in sorted(ady):
        if inicio in indice:
            continue
        trabajo = [(inicio, iter(ady[inicio]))]
        indice[inicio] = bajo[inicio] = len(indice)
        pila.append(inicio)
        while trabajo:
            nodo, vecinos = trabajo[-1]
            for w in vecinos:
                if w not in indice:
                    indice[w] = bajo[w] = len(indice)
                    pila.append(w)
                    trabajo.append((w, iter(ady[w])))
                    break
                if w in pila:
                    bajo[nodo] = min(bajo[nodo], indice[w])
            else:
                trabajo.pop()
                if trabajo:
                    bajo[trabajo[-1][0]] = min(bajo[trabajo[-1][0]], bajo[nodo])
                if bajo[nodo] == indice[nodo]:
                    comp = pila[pila.index(nodo):]
                    del pila[pila.index(nodo):]
                    if len(comp) > 1:
                        out.add(" <-> ".join(sorted(comp)))
    return out


def r4_red() -> set[str]:
    return {f"{_rel(p)} -> {lib}" for p in _archivos() if _rel(p) != PUERTA_RED
            for lib in LIBRERIAS_RED for d in _externos(p) if (d + ".").startswith(lib + ".")}


@_recordar
def _clases_de_red() -> frozenset[str]:
    return frozenset(OBJETOS_RED | {n.name for p in _archivos() for n in _nodos(p) if isinstance(n, ast.ClassDef)
                                    and (n.name.startswith("Fuente") or "Proveedor" in map(_nombre, n.bases))})


def r5_objetos_de_red() -> set[str]:
    datos_deporte = {f"{d}/datos.py" for d in DEPORTES}
    return {f"{_rel(p)}: {c}(" for p in _archivos() if not _rel(p).startswith(CONSTRUYE_RED)
            for c in {_llamada(n) for n in _nodos(p)} & _clases_de_red() if not (c == "ClienteHTTP" and _rel(p) in datos_deporte)}


_SQL = {"execute", "executemany"}


def r6_calculo_sin_bd() -> set[str]:
    out = set()
    for p in _archivos():
        if _unidad(_modulo(p)) in SIN_BD:
            out |= {f"{_rel(p)} -> {x}" for x in _raices_externas(p) & {"psycopg", "psycopg2", "sqlalchemy", "sqlite3"}}
            out |= {f"{_rel(p)} -> {d}" for d, _ in _internos(p) if _unidad(d) in {"db", "repositorio"}}
            out |= {f"{_rel(p)}: .execute(" for n in _nodos(p) if _llamada(n) in _SQL}
    return out


def r7_sql_en_entradas() -> Counter:
    return Counter(f"{_rel(p)}: .execute(" for p in _archivos() if _rel(p).startswith(("api/", "jobs/")) for n in _nodos(p) if _llamada(n) in _SQL)


def r8_pantallas() -> set[str]:
    out = set()
    for p in _archivos("ui"):
        out |= {f"{_rel(p)} -> {d}" for d, _ in _imports(p)
                if (_es_interno(d) and d not in UI_PUEDE_IMPORTAR) or d.split(".")[0] in {"psycopg", "psycopg2", "sqlalchemy"}}
    return out


def r9_inmutables() -> set[str]:
    out = set()
    for p in (*_archivos(), *_archivos("scripts")):
        for verbo, tabla, texto in _sentencias(p):
            if tabla in _inmutables() and (verbo in {"UPDATE", "DELETE", "TRUNCATE", "MERGE"} or re.search(r"\bDO\s+UPDATE\b", texto, re.I)):
                out.add(f"{_rel(p)}: {verbo} {tabla}")
        out |= {f"{_rel(p)}: purga de backtest" for t in _textos(p) if "purga_backtest" in t}
        out |= {f"{_rel(p)}: apaga los triggers" for t in _textos(p) if re.search(r"\bDISABLE\s+TRIGGER\b|\bsession_replication_role\b", t, re.I)}
    return out


def r10_duenos() -> set[str]:
    return {f"{_rel(p)} escribe {tabla}" for p in _archivos() for _, tabla, _ in _sentencias(p)
            if not _de_deporte(tabla) and _rel(p) not in DUENO.get(tabla, set())}


def r10b_resultado() -> set[str]:
    """Quién decide el resultado confirmado o el estado de un partido: lo pone en un `INSERT` o en el `SET` de un `UPDATE` de `partidos`."""
    out = set()
    for p in _archivos():
        for verbo, tabla, texto in _sentencias(p):
            puesto = re.split(r"\bWHERE\b", texto, flags=re.I)[0] if verbo == "UPDATE" else texto
            if tabla == "partidos" and _rel(p) not in DUENO["partidos"] and re.search(r"\bresultado_confirmado\b|\bestado\b\s*(=|,|\))", puesto, re.I):
                out.add(f"{_rel(p)} decide el resultado")
    return out


def r11_archivos() -> set[str]:
    out = set()
    for p in _archivos():
        out |= {f"{_rel(p)} -> {lib}" for lib in _raices_externas(p) & {"pickle", "joblib", "shelve", "sqlite3", "tempfile", "shutil"}}
        for n in _nodos(p):
            nombre = _llamada(n)
            if nombre == "open":
                modo = n.args[1:2] if isinstance(n.func, ast.Name) else n.args[:1]                          # open(ruta, modo) y ruta.open(modo)
                modo = [m.value for m in [*modo, *(k.value for k in n.keywords if k.arg == "mode")] if isinstance(m, ast.Constant)]
                if any(isinstance(m, str) and set("wax+") & set(m) for m in modo):
                    out.add(f"{_rel(p)}: open(")
            elif nombre in {"write_text", "write_bytes", "to_pickle", "to_csv", "to_parquet", "to_excel", "savetxt", "savez"} or (
                    nombre == "dump" and _nombre(getattr(n.func, "value", "")) in {"pickle", "joblib", "json", "yaml"}):
                out.add(f"{_rel(p)}: {nombre}(")
    return out


_HILOS = {"Thread", "Timer", "Process", "ThreadPoolExecutor", "ProcessPoolExecutor", "Popen", "create_task", "ensure_future", "run_in_executor",
          "to_thread", "BackgroundTasks", "add_task", "start_new_thread", "BackgroundScheduler"}


def r12_hilos() -> Counter:
    out = Counter()
    for p in _archivos():
        if not _rel(p).startswith("jobs/"):
            out.update(f"{_rel(p)}: {_llamada(n)}" for n in _nodos(p) if _llamada(n) in _HILOS)
            out.update(f"{_rel(p)}: {_nombre(b)}" for n in _nodos(p) if isinstance(n, ast.ClassDef) for b in n.bases if _nombre(b) in _HILOS)
            out.update(f"{_rel(p)} -> {x}" for x in _raices_externas(p) & {"subprocess", "multiprocessing"})
    return out


def r13_deportes() -> set[str]:
    out = set()
    for paquete, prefijo in PREFIJO_DEPORTE.items():
        servicio = RAIZ / "src/golmodel" / paquete / "servicio.py"
        funciones = {n.name: [a.arg for a in n.args.args] for n in _arbol(servicio).body if isinstance(n, ast.FunctionDef)} if servicio.exists() else {}
        for nombre in CONTRATO_DEPORTE:
            if funciones.get(nombre, [""])[:1] != ["conn"]:
                out.add(f"{paquete}/servicio.py: falta {nombre}(conn, …)")
    for p in _archivos():
        u, r = _unidad(_modulo(p)), _rel(p)
        for destino, _ in _internos(p):
            if u in DEPORTES and _unidad(destino) != u and destino not in DEPORTE_PUEDE_IMPORTAR:
                out.add(f"{r} -> {destino}")
            if u not in DEPORTES and u not in ENTRADAS and r != MEZCLA_DEPORTES and _unidad(destino) in DEPORTES:
                out.add(f"{r} -> {destino}")
        for _, tabla, _ in _sentencias(p):
            if tabla.startswith(PREFIJO_DEPORTE[u]) if u in DEPORTES else not _de_deporte(tabla):
                continue
            out.add(f"{r} escribe {tabla}")
    return out


_MUTADORES = {"append", "extend", "insert", "update", "setdefault", "pop", "popitem", "popleft", "appendleft", "clear", "add", "discard", "remove"}


def _raiz_de(n) -> str:
    while isinstance(n, (ast.Subscript, ast.Attribute)):
        n = n.value
    return n.id if isinstance(n, ast.Name) else ""


def _modificados(fn: ast.AST) -> set[str]:
    """Nombres que `fn` modifica por dentro: `x[k] = …`, `x.a = …`, `del x[k]`, `x.append(…)`, `x.a[k] += …`."""
    out = set()
    for n in ast.walk(fn):
        if isinstance(n, (ast.Assign, ast.Delete, ast.AugAssign, ast.AnnAssign)):
            objetivos = n.targets if isinstance(n, (ast.Assign, ast.Delete)) else [n.target]
            out |= {_raiz_de(t) for t in objetivos if isinstance(t, (ast.Subscript, ast.Attribute))}
        elif _llamada(n) in _MUTADORES and isinstance(n.func, ast.Attribute):
            out.add(_raiz_de(n.func.value))
    return out - {""}


@_recordar
def _clases_con_estado() -> frozenset[str]:
    """Clases del proyecto con algún método, aparte de `__init__`, que modifica `self`: un objeto así en un módulo es estado en memoria."""
    return frozenset(c.name for p in _archivos() for c in _nodos(p) if isinstance(c, ast.ClassDef) for f in c.body
                     if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name != "__init__" and "self" in _modificados(f))


_CACHES = {"lru_cache", "cache"}


def _parametros(args: ast.arguments) -> list[tuple[ast.arg, ast.AST | None]]:
    """Cada parámetro con su valor por defecto, si tiene."""
    posicionales = [*args.posonlyargs, *args.args]
    return [*zip(posicionales, [None] * (len(posicionales) - len(args.defaults)) + args.defaults), *zip(args.kwonlyargs, args.kw_defaults),
            *((a, None) for a in (args.vararg, args.kwarg) if a)]


def _defectos_mutables(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Parámetros cuyo valor por defecto es una lista, un conjunto o un diccionario: vive entre una llamada y la siguiente."""
    return {a.arg for a, d in _parametros(fn.args) if isinstance(d, (ast.Dict, ast.List, ast.Set)) or _llamada(d) in {"dict", "list", "set", "defaultdict", "deque"}}


def r14_memoria() -> set[str]:
    """Nombres de módulo que cambian mientras el proceso vive."""
    out = set()
    for p in _archivos():
        del_modulo = set()
        for n in _arbol(p).body:
            objetivos = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
            nombres = {x.id for t in objetivos for x in ast.walk(t) if isinstance(x, ast.Name)}
            del_modulo |= nombres
            valor = getattr(n, "value", None)
            guarda = {_llamada(valor), _llamada(getattr(valor, "func", None))} & _CACHES                    # f = cache(g), f = lru_cache(…)(g)
            if guarda or _llamada(valor) in _clases_con_estado():
                out |= {f"{_rel(p)}: {x}" for x in nombres}
        for fn in _nodos(p):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            globales = {x for n in ast.walk(fn) if isinstance(n, ast.Global) for x in n.names}
            locales = {a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]}
            locales |= {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
            out |= {f"{_rel(p)}: {x}" for x in globales | (_modificados(fn) & del_modulo - (locales - globales))}
            if defectos := _defectos_mutables(fn):
                out |= {f"{_rel(p)}: {fn.name}({x})" for x in defectos & _modificados(fn) - _guardados(ast.walk(fn))}
            if any(_nombre(d.func if isinstance(d, ast.Call) else d) in _CACHES for d in fn.decorator_list):
                out.add(f"{_rel(p)}: {fn.name}()")
    return out


def r15_yaml() -> set[str]:
    return {_rel(p) for p in _archivos() if _rel(p) != PUERTA_YAML and _raices_externas(p) & {"yaml", "ruamel", "tomllib"}}


def r15_entorno() -> set[str]:
    return {_rel(p) for p in _archivos() if not _rel(p).startswith(PUERTA_ENTORNO)
            and (_externos(p) & {"os.environ", "os.getenv"} or "dotenv" in _raices_externas(p)
                 or any(isinstance(n, ast.Attribute) and n.attr in {"environ", "getenv", "environb"} for n in _nodos(p)))}


def r16_transacciones() -> Counter:
    out = Counter()
    for p in _archivos():
        if not _rel(p).startswith(PUEDE_CONFIRMAR):
            out.update(f"{_rel(p)}: {_llamada(n)}()" for n in _nodos(p) if _llamada(n) in {"commit", "rollback"})
            out.update(f"{_rel(p)}: {t.strip(' ;').lower()}()" for t in _textos(p) if t.strip(" ;\n").upper() in {"COMMIT", "ROLLBACK"})
            if _rel(p) not in EN_AUTOCOMMIT:
                out.update(f"{_rel(p)}: autocommit" for n in _nodos(p) for t, v in _asignaciones(n)
                           if _nombre(t) == "autocommit" and not (isinstance(v, ast.Constant) and v.value is False))
        if _rel(p) not in ABRE_CONEXION:
            out.update(f"{_rel(p)}: psycopg.connect(" for n in _nodos(p) if _llamada(n) == "connect" and "psycopg" in _raices_externas(p))
            out.update(f"{_rel(p)} -> {x}" for x in _raices_externas(p) & {"psycopg_pool"})
    return out


_VERBOS = {"get", "post", "put", "patch", "delete", "head", "options", "trace", "api_route", "route", "websocket", "websocket_route"}
_ALTAS = {"add_api_route", "add_route", "add_api_websocket_route", "add_websocket_route"}


def _rutas(p: Path) -> int:
    """Rutas declaradas en el archivo: `@app.get(…)`, `app.get(…)(f)` o `app.add_api_route(…)`. `TABLA.get(clave, otra)(x)` es un diccionario: `app.get`
    solo recibe la dirección por posición."""
    declaran = [d for n in _nodos(p) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) for d in n.decorator_list]
    declaran += [n.func for n in _nodos(p) if isinstance(n, ast.Call) and not (_llamada(n.func) == "get" and len(n.func.args) > 1)]
    return sum(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in _VERBOS for d in declaran) + sum(
        _llamada(n) in _ALTAS for n in _nodos(p))


def r18_rutas() -> Counter:
    """El tope de `api/main.py`, y toda ruta declarada fuera de su lugar (`api/rutas/<tema>.py`; las de `diag.py` las cuenta el diagnóstico)."""
    return Counter({f"{_rel(p)}: rutas": _rutas(p) for p in _archivos() if not _rel(p).startswith("api/rutas/") and _rel(p) != "diag.py" and _rutas(p)})


def r19_migraciones() -> set[str]:
    numeros, out = defaultdict(list), set()
    for f in sorted((RAIZ / "db/migraciones").iterdir()):
        if re.fullmatch(r"\d{3}_[a-z0-9_]+\.sql", f.name):
            numeros[int(f.name[:3])].append(f.name)
        elif not f.name.startswith("."):
            out.add(f"nombre no válido: {f.name}")
    out |= {f"número repetido: {', '.join(nombres)}" for nombres in numeros.values() if len(nombres) > 1}
    return out | {f"falta el número {n:03d}" for n in range(1, max(numeros, default=0)) if n not in numeros}


def r20_apps() -> Counter:
    hoy = Counter(_rel(p) for p in _archivos() for n in _nodos(p) if _llamada(n) in {"FastAPI", "Starlette"})
    return Counter({f"{a}: FastAPI(": n - (a in APPS) for a, n in hoy.items() if n > (a in APPS)})


def r21_reloj() -> Counter:
    out = Counter()
    for p in _archivos():
        if _unidad(_modulo(p)) in SIN_RELOJ:
            suelto = "time.time" in _externos(p)                                                         # from time import time
            out.update(f"{_rel(p)}: {_llamada(n)}()" for n in _nodos(p) if isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Attribute) and (n.func.attr in {"now", "utcnow", "today"}
                                                        or n.func.attr in {"time", "time_ns"} and _nombre(n.func.value) == "time"))
                or (suelto and isinstance(n.func, ast.Name) and n.func.id == "time")))
    return out


_HORA = re.compile(r"\b(ahora|now|utcnow|reloj|inicio)\b")


def _da_zona(n: ast.AST) -> bool:
    """`x.astimezone(zona)` o `now(zona)`, con una zona que no es UTC."""
    return _llamada(n) in {"astimezone", "now"} and any("utc" not in ast.unparse(z).lower() for z in [*n.args, *(k.value for k in n.keywords)])


def _sin_zona(n: ast.AST) -> bool:
    """`n` sale de una hora y nadie la pasó a otra zona: ni con `astimezone` ni con `now(zona)`."""
    return bool(_HORA.search(ast.unparse(n))) and not any(map(_da_zona, ast.walk(n)))


def _es_hora(n: ast.AST) -> bool:
    """Una hora sin zona escrita tal cual, sola o movida: `ahora`, `p["inicio"]`, `reloj() - DIA`, `x or ahora`."""
    if isinstance(n, ast.BinOp):
        return _es_hora(n.left)
    if isinstance(n, ast.BoolOp):
        return any(map(_es_hora, n.values))
    return bool(_HORA.fullmatch(_llamada(n) if isinstance(n, ast.Call) else _nombre(n))) and _sin_zona(n)


def _horas_guardadas(p: Path) -> set[int]:
    """Los usos de una variable local a la que solo se le asignan horas sin zona."""
    out = set()
    for fn in _nodos(p):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            propios, valores = tuple(_propios(fn)), defaultdict(list)
            for n in propios:
                for t, v in _asignaciones(n) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) else ():
                    valores[_nombre(t) if isinstance(t, ast.Name) else ""].append(v)
            horas = {x for x, vs in valores.items() if x and all(map(_es_hora, vs))}
            out |= {id(n) for n in propios if isinstance(n, ast.Name) and n.id in horas}
    return out


def _horas_con_zona(p: Path) -> set[int]:
    """Los usos de una variable local que ya guarda la hora en la zona de la app: `inicio = p["inicio"].astimezone(tz)`. Si el nombre también es un
    parámetro, cuentan los usos que van después de una asignación que siempre corre."""
    out = set()
    for fn in _nodos(p):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            propios, recibe = tuple(_propios(fn)), {a.arg for a, _ in _parametros(fn.args)}
            asigna = {t.id: n for n in fn.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name) and _da_zona(n.value)}
            veces = Counter(n.id for n in propios if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
            out |= {id(n) for n in propios if isinstance(n, ast.Name) and veces[n.id] == 1 and n.id in asigna
                    and (n.id not in recibe or n.lineno > asigna[n.id].end_lineno)}
    return out


def _es_fecha_cortada(n: ast.AST) -> bool:
    """`x.isoformat()[:10]`: los diez primeros caracteres son el día."""
    return (isinstance(n, ast.Subscript) and _llamada(n.value) == "isoformat" and isinstance(n.value.func, ast.Attribute)
            and isinstance(n.slice, ast.Slice) and getattr(n.slice.upper, "value", None) == 10)


def _es_dia(formato: ast.AST) -> bool:
    """Un formato de `strftime` con día y sin hora."""
    texto = _texto(formato) or ""
    return bool(re.search(r"%[dFxj]", texto)) and not re.search(r"%[HIMSTXcs]", texto)


def r27_dia_de_negocio() -> Counter:
    out = Counter()
    for p in _archivos():
        if _rel(p) == PUERTA_DIA:
            continue
        guardadas, con_zona = _horas_guardadas(p), _horas_con_zona(p)

        def sin_zona(x: ast.AST) -> bool:
            ya_en_zona = sum(id(y) in con_zona and bool(_HORA.fullmatch(y.id)) for y in ast.walk(x) if isinstance(y, ast.Name))
            return id(x) in guardadas or _sin_zona(x) and len(_HORA.findall(ast.unparse(x))) > ya_en_zona

        for n in _nodos(p):
            if _es_fecha_cortada(n) and sin_zona(n.value.func.value):
                out[f"{_rel(p)}: isoformat()[:10] sin zona"] += 1
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            if n.func.attr == "date" and sin_zona(n.func.value):
                out[f"{_rel(p)}: .date() sin zona"] += 1
            elif n.func.attr == "strftime" and n.args and _es_dia(n.args[0]) and sin_zona(n.func.value):
                out[f"{_rel(p)}: strftime sin zona"] += 1
            elif n.func.attr == "today" and _nombre(n.func.value) in {"date", "datetime"}:
                out[f"{_rel(p)}: date.today()"] += 1
            elif n.func.attr == "combine" and any("utc" in ast.unparse(a).lower() for a in [*n.args[2:], *(k.value for k in n.keywords)]):
                out[f"{_rel(p)}: datetime.combine(…, utc)"] += 1
    return out


_PAGINA = re.compile(r"tam($|_|a)|(por_)?pagina|page|size|limite?$")        # p * tam - 1 es la última fila de una página
_CIFRA = re.compile(r"(^|_)(ev|stake|ganancia|cuota_min|cuota_minima)(_|$)", re.I)


def _asignaciones(n: ast.AST):
    """(nombre, valor) de cada cosa que recibe un valor: variables, tuplas, claves de diccionario, argumentos con nombre y lo que devuelve una función."""
    if isinstance(n, ast.Assign):
        for t in n.targets:
            juntos = isinstance(t, ast.Tuple) and isinstance(n.value, ast.Tuple) and len(t.elts) == len(n.value.elts)
            yield from zip(t.elts, n.value.elts) if juntos else [(t, n.value)]
    elif isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and n.value is not None:
        yield n.target, n.value
    elif isinstance(n, ast.keyword) and n.arg:
        yield n.arg, n.value
    elif isinstance(n, ast.Dict):
        yield from ((k, v) for k, v in zip(n.keys, n.values) if k is not None)
    elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
        yield from ((n.name, r.value) for r in ast.walk(n) if isinstance(r, ast.Return) and r.value is not None)


def _es_uno(n: ast.AST) -> bool:
    return isinstance(n, ast.Constant) and type(n.value) in (int, float) and n.value == 1


def _es_kelly(n: ast.BinOp) -> bool:
    """`(b·p − q)/b` y `p − (1 − p)/b`, con cualquier nombre."""
    izq, der = n.left, n.right
    if isinstance(n.op, ast.Div) and isinstance(izq, ast.BinOp) and isinstance(izq.op, ast.Sub) and isinstance(izq.left, ast.BinOp):
        return isinstance(izq.left.op, ast.Mult) and ast.dump(der) in map(ast.dump, (izq.left.left, izq.left.right))
    if isinstance(n.op, ast.Sub) and isinstance(der, ast.BinOp) and isinstance(der.op, ast.Div) and isinstance(der.left, ast.BinOp):
        return isinstance(der.left.op, ast.Sub) and _es_uno(der.left.left) and ast.dump(izq) == ast.dump(der.left.right)
    return False


def _formula_de_dinero(n: ast.AST) -> bool:
    """Una cuenta escrita a mano: p·cuota − 1, cuota − 1, stake·cuota, (1 ± x)/p, Kelly, o una operación guardada en un nombre de EV, stake, ganancia
    o cuota mínima."""
    if isinstance(n, ast.BinOp):
        izq, der = n.left, n.right
        if _es_kelly(n):
            return True
        if isinstance(n.op, ast.Mult):
            lados = [_nombre(izq).lower(), _nombre(der).lower()]
            return any(re.search(r"stake|monto|apostado", a) and re.search(r"cuota|momio", b) for a, b in (lados, lados[::-1]))
        if isinstance(n.op, ast.Sub) and _es_uno(der):
            if "cuota" in _nombre(izq).lower():
                return True
            lados = [_nombre(x) for x in (izq.left, izq.right)] if isinstance(izq, ast.BinOp) and isinstance(izq.op, ast.Mult) else []
            return any(re.match(r"p($|[a-z]?$|_|rob)", x) for x in lados) and not any(map(_PAGINA.match, lados))
        if isinstance(n.op, ast.Div):
            return isinstance(izq, ast.BinOp) and isinstance(izq.op, (ast.Add, ast.Sub)) and _es_uno(izq.left) and bool(re.match(r"p($|[a-z]?$|_|rob)", _nombre(der)))
    return any(_CIFRA.search(_nombre(t)) and any(isinstance(x, ast.BinOp) and isinstance(x.op, (ast.Mult, ast.Div, ast.Sub)) for x in ast.walk(v))
               for t, v in _asignaciones(n))


def r29_dinero() -> set[str]:
    return {_rel(p) for p in _archivos() if _rel(p) not in PUERTA_DINERO and any(map(_formula_de_dinero, _nodos(p)))}


def _textos_sin_fuente(p: Path) -> list[str]:
    """Las cadenas del archivo, menos la que dice de dónde salió un dato: `x["fuente"] == "manual"`, `fuente="manual"`."""
    pares = [par for n in _nodos(p) for par in (_asignaciones(n) if not isinstance(n, ast.Compare) else [(n.left, n.comparators[0]), (n.comparators[0], n.left)])]
    de_fuente = {id(v) for t, v in pares if _nombre(t) == "fuente"}
    return [t for n, t in _cadenas(_nodos(p)) if id(n) not in de_fuente]


def r30_casa() -> set[str]:
    """Archivos que escriben una casa fija en lugar de recibir la del despliegue. Dentro de un SQL, `'manual'` solo cuenta como clave de una casa: también
    es la fuente de un alias, y tampoco cuenta lo que se compara con una `fuente` o se guarda en ella. `ingesta/` traduce los nombres de casas que trae
    cada proveedor."""
    return {_rel(p) for p in _archivos() for t in _textos_sin_fuente(p) if t in {"manual", "casa_ejecucion"} or re.search(r"\bclave\s*=\s*'\w+'", t) and "casa" in t
            or t in CASAS and not _rel(p).startswith("ingesta/")}


def _elige_el_mejor(n: ast.AST) -> bool:
    """`buscar(…, rejilla=…)`, `argmin(…)` o `argmax(…)`. El resultado más probable, `argmax(p)`, no es elegir un parámetro."""
    nombre = _llamada(n)
    if nombre in {"argmax", "nanargmax", "idxmax"}:
        return not re.match(r"p($|_|rob)|matriz", _nombre(n.args[0] if n.args else n.func.value))
    return nombre in {"argmin", "nanargmin", "idxmin"} or nombre == "buscar" and any(k.arg in {"rejilla", None} for k in n.keywords)


def r32_rejilla() -> set[str]:
    """Archivos de producción que eligen un parámetro por ser el mejor de una rejilla (`backtest/` y los backtests manuales solo miden)."""
    return {_rel(p) for p in _archivos() if _unidad(_modulo(p)) not in {"backtest"} and any(map(_elige_el_mejor, _nodos(p)))}


# ── Reglas reservadas: un solo número por regla, que cuenta TODOS los lugares que tocan el tema. Sin nombres ni motivo, tampoco en la falla. ──
# R17 · Un lugar con costo es un sitio de `src/golmodel/` o de `scripts/` que hace una de estas tres cosas, igual que en 09_proceso_de_cambio.md:
#   ESCRIBE la dirección de un proveedor con costo o con cupo, o importa su librería;
#   CREA uno de sus clientes o un `Presupuesto`, o usa la función o clase que lo crea ella misma;
#   GASTA: llama a uno de esos clientes, o usa una función, un método o una clase que lo llama, directo o por medio de otras.
# «Usar» es llamar, entregar a otra función, guardar o devolver; una propiedad se usa con solo nombrarla. `_Nombres` dice de quién es cada nombre. Si no
# se puede saber, cuenta lo que se llama igual que algo que crea o gasta, cuando se llama o se entrega a otra función. Límites de toda regla que mira
# nombres: 02_capas_y_dependencias.md, «Lo que la prueba no ve».
CUPO = "Presupuesto"
ESCRIBE, CREA, GASTA = "escribe", "crea", "gasta"


def _uso(q: _Nombres, n: ast.AST, amb: _Ambito) -> set:
    """Qué hace un sitio: `ESCRIBE`, `CREA` o `GASTA` él mismo, y las funciones y clases que llama, crea o entrega."""
    if n in q.direcciones or isinstance(n, ast.alias):
        return {ESCRIBE}
    tipos, por_texto = q.que_es(n, amb), _llamada(n) in _PIDEN_POR_TEXTO
    if isinstance(n, ast.Call) and not por_texto:
        if _llamada(n) == "import_module":
            return {ESCRIBE} if any(t == "mod" and x.split(".")[0] in CON_COSTO for t, x in tipos) else set()
        if COSTO in tipos and any(q.es_puerta(t) or t in {COSTO, AJENO, DE_AJENO} for t in q.que_es(n.func, amb)):
            return {CREA}
        tocan = {t for x in [*_opciones(n.func), *_entrega(n)] for t in q.que_es(x, amb)}
        return {GASTA} if any(t == COSTO or t[0] == "nombre" and COSTO in q.los_que_se_llaman(t[1]) for t in tocan) else set()
    for t in [t for t in tipos if t[0] == "nombre"]:
        tipos = tipos | {x for x in q.los_que_se_llaman(t[1]) if n in q.usados or por_texto or _es_propiedad(x[1])}
    nombra = {x for t, x in tipos if t == "def"} | ({CREA} if ("nombre", CUPO) in tipos else set())
    return nombra.union(*(q.mayores(c) for c in nombra if isinstance(c, ast.ClassDef)))


@_recordar
def _con_costo() -> tuple[_Nombres, set, list[tuple[ast.AST, _Ambito]]]:
    """(los nombres del paquete, lo que queda marcado, los lugares)."""
    q = _Nombres([*_archivos(), *_archivos("scripts")])
    usos = [(n, amb, uso) for n, amb in q.sitios if (uso := _uso(q, n, amb))]
    clientes = {CREA} | {c for c in q.clases() if c.name == CUPO or q.es_cliente_con_costo(c)}
    crean = clientes | {d for _, amb, uso in usos if uso & clientes for d in amb.contienen()}
    gastan = {GASTA} | {f for c in q.clases() if c.name == PUERTA for f in c.body if isinstance(f, _FUNCIONES) and not f.name.startswith("__")}
    antes = set()
    while antes != gastan:
        antes = set(gastan)
        gastan |= {d for _, amb, uso in usos if uso & antes for d in amb.contienen()}
    return q, crean | gastan, [(n, amb) for n, amb, uso in usos if uso & (crean | gastan | {ESCRIBE})]


def _lugares_con_costo() -> int:
    return len(_con_costo()[2])


def _lugares_de_la_puerta() -> int:
    """En la puerta de red: cada lugar que recibe o manda datos de la petición, y cada uno que escribe, registra, arma o lanza un error."""
    nodos = _nodos(RAIZ / "src/golmodel" / PUERTA_RED)
    lanza = {id(n.exc) for n in nodos if isinstance(n, ast.Raise) and n.exc is not None}
    return len(lanza | {id(n) for n in nodos if re.match(
        r"(Error|registrar$|print$|(debug|info|warning|error|exception|critical|log)$|(Async)?Client$|(get|post|request|send|stream)$)", _llamada(n))
        or isinstance(n, ast.keyword) and n.arg in {"headers", "params", "json", "data", "content", "auth", "cookies"}})


def _lugares_del_candado() -> int:
    """Direcciones que el candado de la API nombra."""
    return sum(t.startswith("/") for t in _textos(RAIZ / "src/golmodel/api/seguridad.py"))


def _lugares_del_diagnostico() -> int:
    """Rutas, consultas y conexiones del servicio de diagnóstico."""
    diag = RAIZ / "src/golmodel/diag.py"
    return _rutas(diag) + sum(_llamada(n) in _SQL | {"connect"} for n in _nodos(diag))


# Su estado es público, pero la lista no: tocan la red y las llaves, así que llevan solo el conteo, igual que las reservadas.
SOLO_CONTEO = {"R4": lambda: len(r4_red()), "R15_entorno": lambda: len(r15_entorno())}
RESERVADAS = {"R17": _lugares_con_costo, "R28": _lugares_de_la_puerta, "acceso": _lugares_del_candado, "diagnostico": _lugares_del_diagnostico}
MEDICIONES = {
    "R1": r1_capas, "R2": r2_entradas, "R3": r3_ciclos, "R4": r4_red, "R5": r5_objetos_de_red, "R6": r6_calculo_sin_bd, "R7": r7_sql_en_entradas,
    "R8": r8_pantallas, "R9": r9_inmutables, "R10": r10_duenos, "R10b": r10b_resultado, "R11": r11_archivos, "R12": r12_hilos, "R13": r13_deportes,
    "R14": r14_memoria, "R15_yaml": r15_yaml, "R15_entorno": r15_entorno, "R16": r16_transacciones, "R18": r18_rutas, "R19": r19_migraciones,
    "R20": r20_apps, "R21": r21_reloj, "R27": r27_dia_de_negocio, "R29": r29_dinero, "R30": r30_casa, "R32": r32_rejilla,
}
CON_LISTA = set(MEDICIONES) - set(SOLO_CONTEO)


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 5. LAS REGLAS
# ══════════════════════════════════════════════════════════════════════════════════════════════
def _lista(c: Counter) -> str:
    return "".join(f"\n    {cosa}" + (f"  (x{n})" if n > 1 else "") for cosa, n in sorted(c.items()))


def _falla(*partes: str) -> None:
    if any(partes):
        pytest.fail("\n  ".join(p for p in partes if p), pytrace=False)


# Estas reglas reconocen lo que buscan por su forma y sus nombres. Qué hacer si lo que señalan es otra cosa.
SI_ES_OTRA_COSA = {
    "R18": "si no es una ruta, sino un diccionario de funciones, usa `TABLA[clave](x)` o guarda la función en una variable antes de llamarla",
    "R27": "si la hora ya está en la zona de la app, conviértela ahí mismo o guárdala en una variable local con `astimezone(zona)`",
    "R29": "si la cuenta no es de dinero, dale a sus variables el nombre de lo que son (`pagina`, `dias`); `p`, `cuota` y `stake` se leen como dinero",
    "R30": "si `manual` no es la casa sino el origen de un dato, guárdalo en algo que se llame `fuente` o compáralo con eso",
    "R32": "si es el resultado más probable y no un parámetro, dale a la variable un nombre que empiece con `p_`",
}


def _comprobar(regla: str) -> None:
    hoy, conocidas = Counter(MEDICIONES[regla]()), Counter(CONOCIDAS[regla])
    nuevas, sobran = hoy - conocidas, conocidas - hoy
    _falla(f"{regla} no coincide con docs/arquitectura/README.md" if nuevas or sobran else "",
           f"NUEVAS. Arregla el código; no las agregues a la lista:{_lista(nuevas)}" if nuevas else "",
           f"¿Es otra cosa? Entonces {SI_ES_OTRA_COSA[regla]}." if nuevas and regla in SI_ES_OTRA_COSA else "",
           f"YA NO EXISTEN. Bórralas (o baja su número) en CONOCIDAS y en {LINEA_BASE}:{_lista(sobran)}" if sobran else "")


def test_r0_todo_tiene_capa_y_dueno():
    sin_capa, sin_dueno, de_mas = r0_sin_capa(), r0_sin_dueno(), set(DUENO) - _tablas()
    archivos = {a for duenos in DUENO.values() for a in duenos if not (RAIZ / "src/golmodel" / a).is_file()}
    _falla(f"R0 · sin capa en PUEDE_IMPORTAR (un paquete nuevo pide ADR): {sorted(sin_capa)}" if sin_capa else "",
           f"R0 · tablas sin dueño en DUENO (una tabla nueva pide ADR y su fila en docs/arquitectura/03_datos.md): {sorted(sin_dueno)}" if sin_dueno else "",
           f"R0 · DUENO nombra tablas o archivos que no existen: {sorted(de_mas | archivos)}" if de_mas | archivos else "")


def test_r1_solo_se_importa_hacia_abajo():
    _comprobar("R1")


def test_r2_nadie_importa_a_las_entradas():
    _comprobar("R2")


def test_r3_sin_ciclos_al_cargar():
    _comprobar("R3")


def test_r4_la_red_sale_por_una_puerta():
    _en_su_tope("R4", SOLO_CONTEO, _linea_base()["solo_conteo"])


def test_r5_los_objetos_de_red_se_construyen_en_un_lugar():
    _comprobar("R5")


def test_r6_el_calculo_no_toca_la_base():
    _comprobar("R6")


def test_r7_las_entradas_no_llevan_sql():
    _comprobar("R7")


def test_r8_las_pantallas_no_importan_el_proyecto():
    _comprobar("R8")


def test_r9_nadie_modifica_lo_inmutable():
    _comprobar("R9")


def test_r10_cada_tabla_la_escribe_su_dueno():
    _comprobar("R10")


def test_r10b_el_resultado_lo_decide_el_dueno_de_partidos():
    _comprobar("R10b")


def test_r11_src_no_escribe_archivos():
    _comprobar("R11")


def test_r12_los_hilos_nacen_en_jobs():
    _comprobar("R12")


def test_r13_cada_deporte_es_un_paquete_aislado():
    _comprobar("R13")


def test_r14_estado_en_memoria_inventariado():
    """Todo nombre de módulo que cambia está en el inventario o en la deuda, y las dos listas están escritas en 04_procesos.md."""
    hoy, deuda = r14_memoria(), CONOCIDAS["R14"]
    nuevas, sobran = hoy - INVENTARIO_MEMORIA - deuda, (INVENTARIO_MEMORIA | deuda) - hoy
    filas = [f for f in (RAIZ / "docs/arquitectura/04_procesos.md").read_text(encoding="utf-8").splitlines() if f.startswith("|")]
    sin_fila = {x for x in INVENTARIO_MEMORIA | deuda if not any(x.split(": ")[0] in f and x.split(": ")[1] in f for f in filas)}
    _falla(f"R14 · NUEVAS. Un trabajo o su resultado va en la base; una caché o un freno, en INVENTARIO_MEMORIA y en 04_procesos.md:{_lista(Counter(nuevas))}"
           if nuevas else "",
           f"R14 · YA NO EXISTEN; borra su línea:{_lista(Counter(sobran))}" if sobran else "",
           f"R14 · sin fila en 04_procesos.md:{_lista(Counter(sin_fila))}" if sin_fila else "",
           f"R14 · en el inventario y en la deuda a la vez:{_lista(Counter(INVENTARIO_MEMORIA & deuda))}" if INVENTARIO_MEMORIA & deuda else "")


def test_r15_el_yaml_se_lee_en_config():
    _comprobar("R15_yaml")


def test_r15_el_entorno_se_lee_en_las_entradas():
    _en_su_tope("R15_entorno", SOLO_CONTEO, _linea_base()["solo_conteo"])


def test_r16_confirma_y_deshace_quien_abre():
    _comprobar("R16")


def test_r18_las_rutas_nuevas_van_en_api_rutas():
    """El tope de `api/main.py` está en CONOCIDAS["R18"]; una ruta nueva va en `api/rutas/<tema>.py`."""
    _comprobar("R18")
    assert (RAIZ / "src/golmodel/api/rutas/__init__.py").is_file()


def test_r19_migraciones_numeradas_sin_repetir():
    _comprobar("R19")


def test_r20_una_app_por_proceso():
    _comprobar("R20")


def test_r21_la_logica_no_lee_el_reloj():
    _comprobar("R21")


def test_r27_dia_de_negocio():
    """Ve las formas más comunes de escribirlo; las demás se revisan a mano (04_procesos.md): que pase no declara cumplida la regla."""
    _comprobar("R27")


def test_r29_el_dinero_sale_de_un_solo_lugar():
    """Ve las fórmulas escritas en Python. Las de `web/` y si la cuota va en neto se revisan a mano (07_decision.md)."""
    _comprobar("R29")


def test_r30_ninguna_casa_fija():
    _comprobar("R30")


def test_r32_nada_se_elige_por_ser_el_mejor_de_una_rejilla():
    """Ve quién elige con `buscar` o `argmin`. Los valores fijos del YAML y el modo sombra los comprueban las pruebas de cada calibrador."""
    _comprobar("R32")


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 6. LAS LISTAS SOLO SE ENCOGEN
# ══════════════════════════════════════════════════════════════════════════════════════════════
def _linea_base() -> dict:
    return json.loads((RAIZ / LINEA_BASE).read_text(encoding="utf-8"))


def _adr_lo_aprueba(numero: str, regla: str, cosa: str) -> bool:
    """El ADR está aceptado por el dueño, con fecha, y nombra la regla y el archivo."""
    adr = next(iter((RAIZ / "docs/arquitectura/adr").glob(f"{numero}-*.md")), None)
    texto = adr.read_text(encoding="utf-8") if adr else ""
    return bool(re.search(r"^- \*\*Estado:\*\* aceptado \(aprobado por .+ el \d{4}-\d{2}-\d{2}\)", texto, re.M)
                and re.search(rf"\b{regla.split('_')[0]}\b", texto) and re.split(r":? ", cosa)[0] in texto)


def test_las_excepciones_no_crecen_sin_adr():
    base = _linea_base()["excepciones"]
    assert set(base) == set(CONOCIDAS) == CON_LISTA, "cada regla está en CONOCIDAS, en MEDICIONES y en la línea base"
    crecen = {f"{r} · {cosa}" for r in CONOCIDAS for cosa in Counter(CONOCIDAS[r]) - Counter(base[r])}
    olvidadas = {f"{r} · {cosa}" for r in CONOCIDAS for cosa in Counter(base[r]) - Counter(CONOCIDAS[r])}
    sin_adr = {x for x in crecen if not (x in EXCEPCIONES_CON_ADR and _adr_lo_aprueba(EXCEPCIONES_CON_ADR[x], *x.split(" · ", 1)))}
    de_mas = set(EXCEPCIONES_CON_ADR) - crecen
    _falla(f"Excepciones nuevas sin un ADR aceptado que nombre la regla y el archivo (EXCEPCIONES_CON_ADR):{_lista(Counter(sin_adr))}" if sin_adr else "",
           f"Ya no están en CONOCIDAS; bórralas también de {LINEA_BASE}:{_lista(Counter(olvidadas))}" if olvidadas else "",
           f"EXCEPCIONES_CON_ADR nombra excepciones que ya no existen:{_lista(Counter(de_mas))}" if de_mas else "")


def _en_su_tope(regla: str, reglas: dict, topes: dict) -> None:
    assert set(topes) == set(reglas)
    hoy = reglas[regla]()
    _falla(f"{regla}: {hoy} lugares; el tope es {topes[regla]}. Qué hacer: docs/arquitectura/09_proceso_de_cambio.md, «Reglas reservadas en la prueba»"
           if hoy != topes[regla] else "")


@pytest.mark.parametrize("regla", RESERVADAS)
def test_reglas_reservadas_en_su_tope(regla):
    _en_su_tope(regla, RESERVADAS, _linea_base()["reservadas"])


def test_la_norma_escrita_dice_lo_mismo():
    """Los dueños de 03_datos.md son los de DUENO, las tablas inmutables que cita son las que llevan el trigger, y los proveedores con costo o cupo de
    05_proveedores_y_configuracion.md son los de CON_COSTO."""
    texto = (RAIZ / "docs/arquitectura/03_datos.md").read_text(encoding="utf-8")
    escritos = {t: set(re.findall(r"`([\w/]+\.py)`", celdas[2])) for f in texto.splitlines() if f.startswith("| ") and len(celdas := f.strip("|").split("|")) == 4
                for t in re.findall(r"`(\w+)`", celdas[1])}
    distintos = {t for t, duenos in DUENO.items() if t not in escritos or not duenos <= escritos[t]}
    assert distintos == set(), "DUENO y la tabla de R10 en 03_datos.md no dicen lo mismo"
    proveedores = (RAIZ / "docs/arquitectura/05_proveedores_y_configuracion.md").read_text(encoding="utf-8")
    assert set(re.findall(r"^\| [^|]*\(`(\w+)`\) \| con (?:costo|cupo) \|", proveedores, re.M)) == CON_COSTO
    citadas = set(re.findall(r"`(\w+)`", texto.split("## R9 ·")[1].split("Reglas:")[0])) - {"UPDATE", "DELETE", "bloquear_mutacion", "bloquear_mutacion_hijo"}
    assert citadas == _inmutables()


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 7. LOS DETECTORES, CONTRA UN REPO DE JUGUETE: cada uno ve lo que debe y no se confunde con lo parecido.
# ══════════════════════════════════════════════════════════════════════════════════════════════
@pytest.fixture
def juguete(tmp_path, monkeypatch):
    def escribir(archivos: dict[str, str]) -> None:
        for ruta, texto in archivos.items():
            destino = tmp_path / (ruta if ruta.startswith(("db/", "ui/", "docs/", "tests/")) else f"src/golmodel/{ruta}")
            destino.parent.mkdir(parents=True, exist_ok=True)
            destino.write_text(texto, encoding="utf-8")
        for clave in [c for c in _LEIDO if c[0] == tmp_path]:
            del _LEIDO[clave]
    monkeypatch.setattr(sys.modules[__name__], "RAIZ", tmp_path)
    escribir({"db/schema.sql": "CREATE TABLE partidos (id int); CREATE TABLE picks (id int); CREATE TABLE nfl_juegos (id int);\n"
                               "CREATE TRIGGER t BEFORE UPDATE OR DELETE ON picks FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion();",
              "db/migraciones/001_uno.sql": "", "__init__.py": "", "acceso.py": "", "api/__init__.py": "", "api/seguridad.py": "", "servicios/__init__.py": "",
              "servicios/vistas.py": "", "ui/app.py": ""})
    return escribir


VE = {
    "R1": [({"modelos/x.py": "from ..servicios import vistas"}, "modelos/x.py -> golmodel.servicios.vistas"),
           ({"modelos/x.py": "import importlib\ndef f():\n    importlib.import_module('golmodel.servicios.vistas')"}, "modelos/x.py -> golmodel.servicios.vistas"),
           ({"modelos/x.py": "from importlib import import_module\nimport_module('..servicios.vistas', 'golmodel.modelos')"}, "modelos/x.py -> golmodel.servicios.vistas"),
           ({"modelos/x.py": "import importlib\nimportlib.import_module(nombre)"}, "modelos/x.py -> golmodel.?"),
           ({"modelos/x.py": "from importlib import import_module as im\nim('golmodel.servicios.vistas')"}, "modelos/x.py -> golmodel.servicios.vistas"),
           ({"modelos/x.py": "from .. import *\ndef f():\n    return servicios.vistas"}, "modelos/x.py -> golmodel.servicios")],
    "R2": [({"servicios/x.py": "def f():\n    from ..api import seguridad"}, "servicios/x.py -> golmodel.api.seguridad")],
    "R3": [({"motor/a.py": "from . import b", "motor/b.py": "from .a import f"}, "golmodel.motor.a <-> golmodel.motor.b")],
    "R4": [({"servicios/x.py": "from urllib import request"}, "servicios/x.py -> urllib.request"),
           ({"servicios/x.py": "import httpcore as h"}, "servicios/x.py -> httpcore")],
    "R5": [({"servicios/x.py": "c = ClienteHTTP('espn')"}, "servicios/x.py: ClienteHTTP("),
           ({"motor_nfl/datos.py": "class FuenteNFL: pass", "servicios/x.py": "f = FuenteNFL()"}, "servicios/x.py: FuenteNFL("),
           ({"servicios/x.py": "from ..ingesta.proveedores.http import ClienteHTTP as C\nc = C('espn')"}, "servicios/x.py: ClienteHTTP("),
           ({"ingesta/proveedores/a.py": "class A(Proveedor): pass", "servicios/y.py": "from ..ingesta.proveedores.a import A as B",
             "servicios/x.py": "from .y import B as C\ndef f():\n    return C()"}, "servicios/x.py: A(")],
    "R6": [({"modelos/x.py": "def f(conn):\n    conn.execute('SELECT 1')"}, "modelos/x.py: .execute(")],
    "R7": [({"api/rutas/demo.py": "def f(conn):\n    return conn.execute('SELECT 1')"}, "api/rutas/demo.py: .execute(")],
    "R8": [({"ui/x.py": "from golmodel.servicios import vistas"}, "ui/x.py -> golmodel.servicios.vistas")],
    "R9": [({"servicios/x.py": "Q = 'UPDATE picks SET id = 1'"}, "servicios/x.py: UPDATE picks"),
           ({"servicios/x.py": "Q = 'INSERT INTO picks VALUES (1) ON CONFLICT (id) DO UPDATE SET id = 2'"}, "servicios/x.py: INSERT picks"),
           ({"servicios/x.py": "Q = 'TRUNCATE partidos, golmodel.picks CASCADE'"}, "servicios/x.py: TRUNCATE picks"),
           ({"servicios/x.py": "Q = 'UPDATE ' + 'picks SET ' + campos"}, "servicios/x.py: UPDATE picks"),
           ({"servicios/x.py": "Q = 'UPDATE /* hoy */ picks SET id = 1'"}, "servicios/x.py: UPDATE picks"),
           ({"servicios/x.py": "Q = 'ALTER TABLE picks DISABLE TRIGGER ALL'"}, "servicios/x.py: apaga los triggers")],
    "R10": [({"servicios/x.py": "Q = 'INSERT INTO golmodel.partidos (id) VALUES (1)'"}, "servicios/x.py escribe partidos")],
    "R10b": [({"servicios/x.py": "Q = 'UPDATE partidos SET resultado_confirmado = true WHERE id = 1'"}, "servicios/x.py decide el resultado"),
             ({"servicios/x.py": "Q = f'UPDATE partidos SET estado = {e} WHERE id = 1'"}, "servicios/x.py decide el resultado")],
    "R11": [({"servicios/x.py": "open(ruta, 'w')"}, "servicios/x.py: open(")],
    "R12": [({"servicios/x.py": "import threading\ndef f():\n    threading.Thread(target=f).start()"}, "servicios/x.py: Thread"),
            ({"servicios/x.py": "from threading import Thread as T\ndef f():\n    T(target=f).start()"}, "servicios/x.py: Thread"),
            ({"servicios/x.py": "def f():\n    from threading import Thread as T\n    return lambda: T(target=f)"}, "servicios/x.py: Thread")],
    "R13": [({"motor_nfl/x.py": "from ..motor_nba import datos"}, "motor_nfl/x.py -> golmodel.motor_nba"),
            ({"servicios/x.py": "Q = 'DELETE FROM nfl_juegos'"}, "servicios/x.py escribe nfl_juegos"),
            ({"motor_nfl/servicio.py": "def semana(cfg): pass"}, "motor_nfl/servicio.py: falta semana(conn, …)")],
    "R14": [({"servicios/x.py": "_X = {}\ndef f():\n    _X['a'] = 1"}, "servicios/x.py: _X"),
            ({"servicios/x.py": "_X = None\ndef f():\n    global _X\n    _X = 1"}, "servicios/x.py: _X"),
            ({"servicios/x.py": "class C:\n    def f(self):\n        self.n += 1\n_X = C()"}, "servicios/x.py: _X"),
            ({"servicios/x.py": "import functools\n@functools.lru_cache(maxsize=1)\ndef f(): return 1"}, "servicios/x.py: f()"),
            ({"servicios/x.py": "from functools import lru_cache as guarda\n@guarda\ndef f(): return 1"}, "servicios/x.py: f()"),
            ({"servicios/x.py": "import functools\ndef g(): return 1\nf = functools.cache(g)"}, "servicios/x.py: f"),
            ({"servicios/x.py": "import functools\ndef g(): return 1\nf = functools.lru_cache(maxsize=1)(g)"}, "servicios/x.py: f"),
            ({"servicios/x.py": "def f(x, vistos={}):\n    vistos[x] = 1"}, "servicios/x.py: f(vistos)"),
            ({"servicios/x.py": "def f(x, *, vistos=set()):\n    vistos.add(x)"}, "servicios/x.py: f(vistos)")],
    "R15_yaml": [({"servicios/x.py": "import yaml"}, "servicios/x.py")],
    "R15_entorno": [({"servicios/x.py": "import os\nX = os.environ['X']"}, "servicios/x.py"), ({"servicios/x.py": "from os import getenv"}, "servicios/x.py"),
                    ({"servicios/x.py": "from os import *\nX = environ['X']"}, "servicios/x.py")],
    "R16": [({"servicios/x.py": "def f(conn):\n    conn.commit()"}, "servicios/x.py: commit()"),
            ({"servicios/x.py": "def f(conn):\n    conn.rollback()"}, "servicios/x.py: rollback()"),
            ({"servicios/x.py": "import psycopg\ndef f():\n    psycopg.connect('')"}, "servicios/x.py: psycopg.connect("),
            ({"servicios/x.py": "from psycopg import connect as c\ndef f():\n    c('')"}, "servicios/x.py: psycopg.connect("),
            ({"servicios/x.py": "def f(conn):\n    conn.autocommit = True"}, "servicios/x.py: autocommit"),
            ({"servicios/x.py": "def f(dsn):\n    return conectar(dsn, autocommit=True)"}, "servicios/x.py: autocommit"),
            ({"servicios/x.py": "from psycopg_pool import ConnectionPool"}, "servicios/x.py -> psycopg_pool")],
    "R18": [({"api/main.py": "app.add_api_route('/x', f)"}, "api/main.py: rutas"),
            ({"api/main.py": "app.get('/x')(f)"}, "api/main.py: rutas"),
            ({"api/main.py": "app.get(RUTA, tags=['x'])(f)\napp.websocket('/y', 'nombre')(f)"}, "api/main.py: rutas"),
            ({"servicios/x.py": "@ruta.get('/x')\ndef f(): pass"}, "servicios/x.py: rutas")],
    "R19": [({"db/migraciones/001_dos.sql": ""}, "número repetido: 001_dos.sql, 001_uno.sql"), ({"db/migraciones/003_tres.sql": ""}, "falta el número 002")],
    "R20": [({"servicios/x.py": "app = FastAPI()"}, "servicios/x.py: FastAPI("), ({"api/main.py": "a = FastAPI()\nb = FastAPI()"}, "api/main.py: FastAPI("),
            ({"servicios/x.py": "from fastapi import FastAPI as F\napp = F()"}, "servicios/x.py: FastAPI(")],
    "R21": [({"servicios/x.py": "import datetime\ndef f():\n    return datetime.datetime.now()"}, "servicios/x.py: now()"),
            ({"servicios/x.py": "from time import time\ndef f():\n    return time()"}, "servicios/x.py: time()"),
            ({"servicios/x.py": "from time import time as t\ndef f():\n    return t()"}, "servicios/x.py: time()"),
            ({"servicios/x.py": "import time as t\ndef f():\n    return t.time()"}, "servicios/x.py: time()"),
            ({"servicios/x.py": "from time import *\ndef f():\n    return time()"}, "servicios/x.py: time()")],
    "R27": [({"servicios/x.py": "def f(ahora):\n    return ahora.date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f():\n    return datetime.now(timezone.utc).date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(reloj):\n    return (reloj() - DIA).date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(p):\n    return p['inicio'].date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f():\n    return date.today()"}, "servicios/x.py: date.today()"),
            ({"servicios/x.py": "def f(d):\n    return datetime.combine(d, time.min, tzinfo=timezone.utc)"}, "servicios/x.py: datetime.combine(…, utc)"),
            ({"servicios/x.py": "from datetime import date as D\ndef f():\n    return D.today()"}, "servicios/x.py: date.today()"),
            ({"servicios/x.py": "def f(ahora):\n    return ahora.astimezone(timezone.utc).date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(p):\n    t = p['inicio'] - DIA\n    return t.date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(ahora):\n    return ahora.strftime('%Y-%m-%d')"}, "servicios/x.py: strftime sin zona"),
            ({"servicios/x.py": "def f(ahora):\n    return ahora.isoformat()[:10]"}, "servicios/x.py: isoformat()[:10] sin zona"),
            ({"servicios/x.py": "def f(ahora, tz):\n    dia = ahora.date()\n    ahora = ahora.astimezone(tz)\n    return dia"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(ahora, tz):\n    if tz:\n        ahora = ahora.astimezone(tz)\n    return ahora.date()"}, "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(p, tz):\n    inicio = p['inicio'].astimezone(tz)\n    inicio = p['inicio']\n    return inicio.date()"},
             "servicios/x.py: .date() sin zona"),
            ({"servicios/x.py": "def f(p, ahora, tz):\n    inicio = p['inicio'].astimezone(tz)\n    return min(inicio, ahora).date()"},
             "servicios/x.py: .date() sin zona")],
    "R29": [({"servicios/x.py": "def f(p, cuota):\n    return p * cuota - 1"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(s, u):\n    return {'stake_u': round(s / u, 2)}"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(umbral, p_gana):\n    return (1 + umbral) / p_gana"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(stake, cuota):\n    return stake * cuota"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(b, p, q):\n    return (b * p - q) / b"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(b, p):\n    return p - (1 - p) / b"}, "servicios/x.py")],
    "R30": [({"servicios/x.py": "def f(cuotas):\n    return cuotas['manual']"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(cuotas):\n    return cuotas['caliente']"}, "servicios/x.py"),
            ({"servicios/x.py": "def f(casa):\n    return casa == 'manual'"}, "servicios/x.py"),
            ({"servicios/x.py": "Q = \"SELECT id FROM casas_apuestas WHERE clave = 'manual'\""}, "servicios/x.py")],
    "R32": [({"servicios/x.py": "import numpy as np\ndef f(r, e):\n    return r[np.argmin(e)]"}, "servicios/x.py"),
            ({"servicios/x.py": "import numpy as np\ndef f(r, ganancia):\n    return r[np.argmax(ganancia)]"}, "servicios/x.py"),
            ({"servicios/x.py": "from ..modelos.calibracion import buscar\ndef f(df, r):\n    return buscar(df, rejilla=r)"}, "servicios/x.py")],
}
NO_VE = {
    "R1": {"servicios/x.py": "from ..modelos import mercados\nfrom . import vistas\nimport numpy"},
    "R2": {"api/x.py": "from ..jobs import automatico"},
    "R3": {"motor/a.py": "from . import b", "motor/b.py": "def f():\n    from . import a"},
    "R4": {"ingesta/proveedores/http.py": "import httpx", "servicios/x.py": "from urllib.parse import quote"},
    "R5": {"motor_nfl/datos.py": "c = ClienteHTTP('nfl')", "jobs/x.py": "p = Presupuesto(1)",
           "servicios/x.py": "from ..ingesta.proveedores.http import ClienteHTTP as C\ndef f(C):\n    return C()\ndef g(xs):\n    C = xs[0]\n    return C()"},
    "R7": {"servicios/x.py": "def f(conn):\n    conn.execute('SELECT 1')"},
    "R8": {"ui/x.py": "from golmodel import acceso\nfrom golmodel.api import seguridad\nfrom golmodel.acceso import Firma"},
    "R9": {"servicios/x.py": "Q = 'INSERT INTO picks VALUES (1) ON CONFLICT DO NOTHING'\nR = 'UPDATE ' + tabla + ' SET id = 1'\nS = 'SELECT 1 -- UPDATE picks'"},
    "R10": {"servicios/x.py": "'Aquí se explica INSERT INTO partidos.'\nQ = 'SELECT * FROM partidos FOR UPDATE'"},
    "R10b": {"servicios/x.py": "Q = \"UPDATE partidos SET espn_id = 1 WHERE estado = 'programado'\""},
    "R11": {"servicios/x.py": "open(ruta)\nopen(ruta, 'rb')\nruta.open()"},
    "R12": {"jobs/x.py": "import threading\nthreading.Thread(target=f).start()"},
    "R14": {"servicios/x.py": "TABLA = {'a': 1}\ndef f(TABLA):\n    TABLA['a'] = 2\ndef g():\n    otra = []\n    otra.append(1)\n"
                              "def h(x={}):\n    return x.get(1)\ndef i(x={}):\n    x = dict(x)\n    x[1] = 2"},
    "R15_yaml": {"config.py": "import yaml"},
    "R15_entorno": {"api/x.py": "import os\nX = os.environ['X']", "servicios/x.py": "import os\nX = os.sep"},
    "R16": {"jobs/x.py": "def f(conn):\n    conn.commit()", "db.py": "import psycopg\npsycopg.connect('')",
            "servicios/x.py": "def f(dsn):\n    return conectar(dsn, autocommit=False)", "repositorio.py": "def f(dsn):\n    return conectar(dsn, autocommit=True)"},
    "R18": {"api/rutas/x.py": "@ruta.get('/x')\ndef f(): pass", "servicios/x.py": "@functools.wraps(f)\ndef g(d): return d.get('/x')\ndef h(k, x):\n    return TABLA.get(k, str)(x)"},
    "R19": {"db/migraciones/002_dos.sql": ""},
    "R20": {"api/main.py": "app = FastAPI()", "diag.py": "app = FastAPI()"},
    "R21": {"servicios/x.py": "def f(ahora, reloj):\n    return reloj() - ahora", "jobs/x.py": "import time\ntime.time()"},
    "R27": {"servicios/x.py": "def f(ahora, tz, r):\n    return ahora.astimezone(tz).date(), datetime.now(ZoneInfo(tz)).date(), r['dia'].date()\n"
                              "def g(ahora, tz):\n    t = ahora.astimezone(tz=tz)\n    return t.date(), t.strftime('%Y-%m-%d'), ahora.strftime('%Y-%m-%dT%H:%M:%SZ'), ahora.isoformat()\n"
                              "def h(p, tz):\n    inicio = p['inicio'].astimezone(tz)\n    return inicio.date(), (inicio - DIA).date(), inicio.strftime('%Y-%m-%d')\n"
                              "def i(ahora, tz):\n    ahora = ahora.astimezone(tz)\n    return ahora.date()"},
    "R29": {"servicios/x.py": "def f(g, n, p):\n    return g * g - 1, n / p, 1 / p, (g * n - p) / 2, p - n / g\n"
                              "def h(p, tam):\n    return (p - 1) * tam, p * tam - 1", "motor/valor.py": "def ev(p, cuota):\n    return p * cuota - 1"},
    "R30": {"servicios/x.py": "Q = \"SELECT 1 FROM equipo_alias WHERE fuente = 'manual'\"\nT = 'un estadio caliente'\n"
                              "def f(x, g):\n    return x['fuente'] == 'manual', g(fuente='manual'), {'fuente': 'manual'}",
            "ingesta/proveedores/x.py": "CASAS = {'Pinnacle': 'pinnacle'}"},
    "R32": {"backtest/x.py": "def f(r, e):\n    return r[np.argmin(e)]", "servicios/x.py": "def f(p_final):\n    return np.argmax(p_final), p_final.argmax()\n"
                                                                                                "def buscar(conn, texto): pass\ndef g(conn):\n    return buscar(conn, 'león')"},
}


@pytest.mark.parametrize("regla, archivos, esperado", [(r, a, e) for r, casos in VE.items() for a, e in casos])
def test_el_detector_ve_la_violacion(juguete, regla, archivos, esperado):
    juguete(archivos)
    assert esperado in MEDICIONES[regla]()


@pytest.mark.parametrize("regla", NO_VE)
def test_el_detector_no_se_confunde(juguete, regla):
    juguete(NO_VE[regla])
    assert set(MEDICIONES[regla]()) == set()


def test_cada_regla_tiene_su_caso():
    assert set(VE) == set(MEDICIONES)


def test_una_excepcion_nueva_exige_adr_aceptado(juguete, monkeypatch):
    aqui, nueva = sys.modules[__name__], "R5 · servicios/x.py: Clima("
    juguete({LINEA_BASE: json.dumps({"excepciones": {r: [] for r in CON_LISTA}})})
    monkeypatch.setattr(aqui, "CONOCIDAS", {r: set() for r in CON_LISTA} | {"R5": {"servicios/x.py: Clima("}})
    monkeypatch.setattr(aqui, "EXCEPCIONES_CON_ADR", {})
    with pytest.raises(pytest.fail.Exception, match="sin un ADR aceptado"):
        test_las_excepciones_no_crecen_sin_adr()
    monkeypatch.setattr(aqui, "EXCEPCIONES_CON_ADR", {nueva: "0099"})
    adr = "# ADR 0099\n\n- **Estado:** {}\n- **Reglas que toca:** {}\n\nLa pide `servicios/x.py`."
    for estado, regla in (("propuesto", "R5"), ("aceptado", "R5"), ("aceptado (aprobado por el dueño el 2026-12-21)", "R6")):
        juguete({"docs/arquitectura/adr/0099-x.md": adr.format(estado, regla)})
        with pytest.raises(pytest.fail.Exception, match="sin un ADR aceptado"):
            test_las_excepciones_no_crecen_sin_adr()
    juguete({"docs/arquitectura/adr/0099-x.md": adr.format("aceptado (aprobado por el dueño el 2026-12-21)", "R5")})
    test_las_excepciones_no_crecen_sin_adr()
    monkeypatch.setattr(aqui, "CONOCIDAS", {r: set() for r in CON_LISTA})
    with pytest.raises(pytest.fail.Exception, match="ya no existen"):
        test_las_excepciones_no_crecen_sin_adr()


def test_arreglar_una_excepcion_pide_borrarla(juguete, monkeypatch):
    aqui = sys.modules[__name__]
    monkeypatch.setattr(aqui, "CONOCIDAS", {"R7": {"api/main.py: .execute(": 2}})
    juguete({"api/main.py": "conn.execute('SELECT 1')"})
    with pytest.raises(pytest.fail.Exception, match="YA NO EXISTEN"):
        _comprobar("R7")
    juguete({LINEA_BASE: json.dumps({"excepciones": {r: [] for r in CON_LISTA} | {"R5": ["servicios/x.py: Clima("]}})})
    monkeypatch.setattr(aqui, "CONOCIDAS", {r: set() for r in CON_LISTA})
    with pytest.raises(pytest.fail.Exception, match="bórralas también"):
        test_las_excepciones_no_crecen_sin_adr()


PROVEEDOR = {"ingesta/proveedores/a.py": "class A:\n    nombre = 'odds_api'\n    def __init__(self):\n        self.http = ClienteHTTP(self.nombre)\n"
                                         "    def pedir(self):\n        return self.http.get_json('/x')\n    def todo(self):\n        return self.pedir()",
             "ingesta/proveedores/lee.py": "URL = 'https://api.anthropic.com/v1'\ndef _enviar(x):\n    return httpx.post(URL, x)\ndef leer(x, enviar=None):\n    return (enviar or _enviar)(x)",
             "motor_nfl/datos.py": "class FuenteNFL:\n    def __init__(self):\n        self.odds = ClienteHTTP('odds_api')\n    def eventos(self):\n        return self.odds.get()"}


@pytest.mark.parametrize("ruta, texto, suben", [
    ("servicios/x.py", "from ..ingesta.proveedores.a import A\ndef f():\n    return A()", 1),
    ("servicios/x.py", "from ..ingesta.proveedores.a import A as B\ndef f():\n    c = B()\n    return c.nuevo()", 2),
    ("servicios/x.py", "def f():\n    return ClienteHTTP(proveedor='odds_api')", 1),
    ("servicios/x.py", "def f(prov):\n    return prov.pedir()", 1),
    ("servicios/x.py", "def f(prov):\n    return prov.todo()", 1),
    ("servicios/x.py", "def f(prov, correr):\n    return correr(prov.pedir), getattr(prov, 'pedir')", 2),
    ("servicios/x.py", "def f(provs):\n    return provs['odds_api'].nuevo()", 1),
    ("servicios/x.py", "def f(provs):\n    o = provs.get('odds_api')\n    h = o.http\n    return o.nuevo(), h.get('/x')", 2),
    ("servicios/x.py", "def f():\n    from ..ingesta.proveedores import lee\n    return lee.leer(1)", 1),
    ("api/rutas/x.py", "from ...ingesta.proveedores.lee import leer as l\ndef agregar(ruta, servicio, conexion):\n    ruta.get('/x')(lambda: l(1))", 1),
    ("servicios/x.py", "from ..ingesta.proveedores.lee import _enviar\ndef f():\n    return _enviar(1)", 1),
    ("servicios/x.py", "import anthropic\ndef f():\n    return anthropic.Anthropic()", 2),
    ("motor_nfl/servicio.py", "def f(fuente):\n    return fuente.eventos()", 1),
    ("jobs/x.py", "from ..motor_nfl import datos\ndef f(fuente):\n    return fuente.eventos()", 1),
    ("servicios/x.py", "def f(fuente, prov, eventos, leer):\n    eventos.append(leer(1))\n    return fuente.eventos(), prov.otra()", 1),
], ids=lambda v: None)
def test_el_tope_reservado_cuenta_cada_forma_de_crear_o_llamar(juguete, ruta, texto, suben):
    juguete(PROVEEDOR)
    antes = _lugares_con_costo()
    juguete({ruta: texto})
    assert _lugares_con_costo() - antes == suben


# Una llamada, de muchas formas, a algo que gasta en otro archivo. `PROVEEDOR` + esto = tantos lugares más.
FORMAS_DE_USAR = [
    ("def f(prov):\n    g = prov.pedir\n    return g()", 1),
    ("def f(prov, otra=None):\n    return (otra or prov.pedir)()", 1),
    ("class T:\n    def __init__(self, prov):\n        self.pide = prov.pedir\n    def f(self):\n        return self.pide()", 1),
    ("import threading\ndef f(s):\n    threading.Thread(target=s.prov.pedir).start()", 1),
    ("import operator\ndef f(prov):\n    return operator.methodcaller('pedir')(prov)", 1),
    ("def f(prov, x):\n    return getattr(prov, f'ped{x}')()", 1),
    ("import importlib\ndef f():\n    return importlib.import_module('golmodel.ingesta.proveedores.lee').leer(1)", 1),
    ("from ..ingesta.proveedores import lee\nTABLA = {'a': lee.leer}", 1),
    ("from ..ingesta.proveedores.lee import leer\ndef f(xs):\n    ys = [leer for leer in xs]\n    return leer(ys)", 1),
    ("from ..ingesta.proveedores.a import A\ndef f(a: 'A | None'):\n    return a.pedir()", 1),
    ("from typing import Protocol\nclass P(Protocol):\n    def pedir(self): ...\ndef f(a: P):\n    return a.pedir()", 1),
    ("from fastapi import Request\ndef f(request: Request):\n    return request.app.state.prov.pedir()", 1),
    ("from ..ingesta.proveedores.a import A\nclass B(A):\n    def pedir(self):\n        return super().pedir()", 2),
    ("class T:\n    def __init__(self, prov):\n        self.prov = prov\n    @property\n    def hoy(self):\n        return self.prov.pedir()\ndef f(t):\n    return t.hoy", 2),
    ("from ..motor_nfl.datos import FuenteNFL\nx = FuenteNFL()", 1),
    ("def f(fuente, g):\n    return fuente.odds.get('/x'), g(fuente.odds)", 2),
    ("from ..ingesta.proveedores.http import ClienteHTTP\ndef f(c: ClienteHTTP, nombre):\n    return c.get('/x'), ClienteHTTP(nombre, 'https://x.org')", 2),
    ("import httpx\nfrom ..ingesta.proveedores.lee import URL as U\ndef f(r):\n    u = U + r\n    with httpx.Client(base_url=U) as c:\n        return httpx.post(u), c.post(r)", 3),
    ("from golmodel.servicios import y\ndef a():\n    return b()\ndef b():\n    return a() or y.z()", 0),
]
# Lo que se llama parecido y no lo es: se sabe de quién es, o no se llama ni se entrega.
NO_ES_USAR = [
    "def f(cfg):\n    x = cfg['odds_api']\n    return cfg['fuentes']['odds_api'].get('activo'), x.get('activo'), x.items()\ndef g(conn):\n    x = conn.cursor()\n    x.close()",
    "def f(fila, prov):\n    return fila.pedir, len(fila.eventos), [e for e in fila.eventos], {'eventos': fila.eventos}, prov.otra()",
    "class Repo:\n    def pedir(self): pass\n    def dos(self): return self.pedir()\ndef f(r: Repo):\n    return r.pedir(), Repo().pedir()",
    "from dataclasses import dataclass\n@dataclass\nclass Fila:\n    eventos: list\ndef f(r: Fila, g):\n    return g(r.eventos)",
    "def pedir(): pass\ndef f(eventos, leer):\n    eventos.append(leer(1))\n    return pedir()",
    "from ..ingesta.proveedores.http import ClienteHTTP\ndef f():\n    c = ClienteHTTP('espn', 'https://x.org')\n    return c.get_json('/x'), c.get('/x')",
    "from ..ingesta.proveedores.a import A\ndef f(a: A) -> A:\n    'Habla de https://api.anthropic.com'\n    b: A\n    return a",
    "from golmodel.servicios import x\ndef pedir(): pass\ndef f():\n    return x.pedir()",
]


@pytest.mark.parametrize("texto, suben", FORMAS_DE_USAR + [(texto, 0) for texto in NO_ES_USAR], ids=lambda v: None)
def test_el_tope_reservado_sigue_cada_nombre_hasta_su_origen(juguete, texto, suben):
    juguete(PROVEEDOR)
    antes = _lugares_con_costo()
    juguete({"servicios/x.py": texto})
    assert _lugares_con_costo() - antes == suben


def test_el_tope_reservado_marca_a_quien_llama_hasta_arriba(juguete):
    """La función que gasta marca a la que la llama, y esa a la siguiente, estén en el archivo que estén. Crear el cliente marca solo a quien lo crea."""
    juguete(PROVEEDOR)
    antes = _lugares_con_costo()
    juguete({"servicios/uno.py": "def uno(prov):\n    return prov.pedir()", "servicios/dos.py": "from .uno import uno as u\ndef dos(prov):\n    return u(prov)",
             "servicios/tres.py": "class Tres:\n    def __init__(self, s):\n        self.s = s\n    def tres(self):\n        return self.s.dos()",
             "jobs/cuatro.py": "from ..servicios.tres import Tres\ndef cuatro(s):\n    return Tres(s).tres()", "scripts/cinco.py": ""})
    assert _lugares_con_costo() - antes == 4
    juguete({"jobs/cinco.py": "from . import cuatro\ndef cinco(s):\n    return cuatro.cuatro(s)"})
    assert _lugares_con_costo() - antes == 5
    juguete({"servicios/arma.py": "from ..motor_nfl.datos import FuenteNFL\ndef arma():\n    return FuenteNFL()", "jobs/seis.py": "from ..servicios.arma import arma\nx = arma()"})
    assert _lugares_con_costo() - antes == 6


def _llamadas_nuevas(q: _Nombres, marcado: set) -> list[str]:
    """El texto de una función nueva por cada forma de llamar, desde otro archivo, a cada función, método y clase de `marcado` que otro archivo puede llamar."""
    out = []
    for d in marcado & set(q.ambitos):
        fuera, m = q.ambitos[d].fuera, q.ambitos[d].modulo
        nombre, (paquete, _, corto) = getattr(d, "name", ""), m.rpartition(".")
        if nombre and isinstance(fuera.nodo, ast.Module) and paquete != "scripts":                         # lo que un módulo ofrece
            formas = [f"(correr):\n    from {m} import {nombre} as x\n    return x()", f"(correr):\n    from {paquete} import {corto} as x\n    return x.{nombre}()",
                      f"(correr):\n    from {m} import {nombre}\n    return correr({nombre})", f"(x):\n    return x.{nombre}()"]
        elif isinstance(fuera.nodo, ast.ClassDef) and not nombre.startswith("__") and not isinstance(d, ast.Lambda):
            clase, usar = fuera.nodo.name, "" if _es_propiedad(d) else "()"
            formas = [f"(x):\n    return x.{nombre}{usar}", f"(x):\n    return x.y.z.{nombre}{usar}", f"(x, correr):\n    return correr(x.{nombre})",
                      f"(x):\n    return getattr(x, '{nombre}'){usar}", f"(x):\n    from {m} import {clase}\n    y: {clase} = x\n    return y.{nombre}{usar}",
                      f"(x):\n    from {m} import {clase}\n    class H({clase}):\n        def h(self):\n            return self.{nombre}{usar}\n    return H"]
            formas = [f for f in formas if nombre not in _DE_PYTHON or "import" in f]                              # x.get(…): 02, «Lo que la prueba no ve»
        else:
            continue
        out += formas
    return [f"def nueva_{i}{f}\n" for i, f in enumerate(sorted(out))]


def _nuevas_con_lugar() -> int:
    """Cuántas funciones de los `llamadas_nuevas.py` traen un lugar con costo."""
    return len({(amb.modulo, d.name) for _, amb in _con_costo()[2] if amb.modulo.endswith(".llamadas_nuevas")
                for d in amb.contienen() if getattr(d, "name", "").startswith("nueva_")})


@pytest.mark.parametrize("texto", [
    "from ..ingesta.proveedores.lee import leer\npedido = lambda x: leer(x)",
    "class T:\n    def __init__(self, prov):\n        self.prov = prov\n    def get(self):\n        return self.prov.pedir()",
    "class T:\n    def __init__(self, prov):\n        self.prov = prov\n    def append(self):\n        return self.prov.pedir()",
    "class T:\n    def __init__(self, prov):\n        self.prov = prov\n    def split(self):\n        return self.prov.pedir()",
], ids=["lambda de módulo", "método con nombre de dict", "método con nombre de list", "método con nombre de str"])
def test_el_codigo_legitimo_no_confunde_a_las_llamadas_nuevas(juguete, texto):
    """Lo que no tiene nombre no se importa, y un nombre de dict, list o str solo se sigue si se sabe de quién es: no se pide contar lo que la regla no ve."""
    juguete(PROVEEDOR)
    juguete({"servicios/x.py": texto})
    nuevas = _llamadas_nuevas(*_con_costo()[:2])
    juguete({"jobs/llamadas_nuevas.py": "\n\n".join(nuevas)})
    assert _nuevas_con_lugar() == len(nuevas)


def test_toda_llamada_nueva_a_algo_marcado_sube_el_tope(tmp_path, monkeypatch):
    """Sobre una copia del código de hoy: una llamada nueva por cada función, método y clase que la regla marca, de cada forma y desde cada carpeta."""
    q, marcado, lugares = _con_costo()
    for carpeta in ("src/golmodel", "scripts"):
        shutil.copytree(RAIZ / carpeta, tmp_path / carpeta, ignore=shutil.ignore_patterns("__pycache__"))
    nuevas = _llamadas_nuevas(q, marcado)
    carpetas = ("jobs", "servicios", "api/rutas")
    for carpeta in carpetas:
        (tmp_path / "src/golmodel" / carpeta / "llamadas_nuevas.py").write_text("\n\n".join(nuevas), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "RAIZ", tmp_path)
    todas, cuentan, sube = len(nuevas) * len(carpetas), _nuevas_con_lugar(), _lugares_con_costo() - len(lugares)
    assert todas > 100
    _falla("" if cuentan == todas <= sube else f"R17 · de {todas} llamadas nuevas, el tope cuenta {cuentan} y sube {sube}: "
                                               "docs/arquitectura/09_proceso_de_cambio.md, «Qué es un lugar con costo».")


def test_el_tope_de_la_puerta_cuenta_todo_error_que_lanza(juguete):
    juguete({PUERTA_RED: "def f(x):\n    raise ErrorPlan(x)"})
    assert _lugares_de_la_puerta() == 1
    juguete({PUERTA_RED: "def f(x, e):\n    if x:\n        raise ValueError(x)\n    raise e"})
    assert _lugares_de_la_puerta() == 2


def test_el_tope_reservado_cuenta_todo_y_no_da_detalles(juguete):
    """Sube con cada lugar nuevo, y la falla solo trae la regla, el conteo y el tope."""
    juguete({"ingesta/proveedores/a.py": "class A:\n    nombre = 'odds_api'", "servicios/x.py": "a = A()\na.pedir()", PUERTA_RED: "", "diag.py": ""})
    assert _lugares_con_costo() == 2
    juguete({"servicios/y.py": "b = A()", LINEA_BASE: json.dumps({"reservadas": dict.fromkeys(RESERVADAS, 2)})})
    with pytest.raises(pytest.fail.Exception) as falla:
        test_reglas_reservadas_en_su_tope("R17")
    assert ".py" not in str(falla.value) and str(falla.value).startswith("R17: 3 lugares; el tope es 2")


def test_la_red_y_el_entorno_llevan_solo_el_conteo(juguete):
    juguete({"servicios/x.py": "import httpx, os\nX = os.environ['X']", LINEA_BASE: json.dumps({"solo_conteo": dict.fromkeys(SOLO_CONTEO, 0)})})
    for regla, prueba in {"R4": test_r4_la_red_sale_por_una_puerta, "R15_entorno": test_r15_el_entorno_se_lee_en_las_entradas}.items():
        with pytest.raises(pytest.fail.Exception, match=f"^{regla}: 1 lugares; el tope es 0") as falla:
            prueba()
        assert ".py" not in str(falla.value)
    base = json.loads((Path(__file__).parent / Path(LINEA_BASE).name).read_text(encoding="utf-8"))
    assert not set(SOLO_CONTEO) & (set(CONOCIDAS) | set(base["excepciones"]))


@pytest.mark.parametrize("sql", ["CREATE TABLE golmodel.nueva (id int)", 'CREATE TABLE IF NOT EXISTS "nueva" (id int)', "CREATE UNLOGGED TABLE nueva (id int)"])
def test_una_tabla_nueva_pide_dueno_y_su_fila_en_la_norma(juguete, sql):
    juguete({"db/migraciones/002_nueva.sql": sql})
    assert r0_sin_dueno() == {"nueva"}
    with pytest.raises(pytest.fail.Exception, match=r"docs/arquitectura/03_datos\.md\): \['nueva'\]"):
        test_r0_todo_tiene_capa_y_dueno()


if __name__ == "__main__":
    for regla in sys.argv[1:] or [*MEDICIONES, *RESERVADAS]:
        if regla in RESERVADAS | SOLO_CONTEO:
            print(f"== {regla}: {(RESERVADAS | SOLO_CONTEO)[regla]()}")
            continue
        hoy = Counter(MEDICIONES[regla]())
        print(f"== {regla}: {len(hoy)}")
        for cosa in sorted(hoy):
            print(f"   {hoy[cosa]:3}  {cosa}")
