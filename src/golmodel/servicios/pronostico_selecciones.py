"""Pronóstico de selecciones: modelo propio + factores de partido + mercado.

    λ_modelo  = modelo de selecciones (histórico con amistosos) × factores (altitud, clima, motivación, ambiente)
    λ_mercado = λ implícitas en las cuotas sin margen × (factores ^ aplicar_sobre_mercado)
    p_final   = α · p(λ_modelo) + (1 − α) · p(λ_mercado)        (sin cuotas: p_final = p(λ_modelo))

Salida por partido: gana / empate / pierde, PA(1) = «ese equipo anota el PRIMER gol del partido», anota, +2.5, ambos anotan
y las razones de cada ajuste.
"""
from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

from golmodel.modelos import factores_partido as fp
from golmodel.modelos import selecciones_modelo as sm
from golmodel.modelos.matriz import matriz_marcadores

RAIZ = Path(__file__).resolve().parents[3]
RUTA_EXTRA = RAIZ / "config" / "selecciones_resultados_extra.csv"
RUTA_MOTIVACION = RAIZ / "config" / "motivacion.yaml"


def primer_gol(lh: float, la: float) -> tuple[float, float, float]:
    """(local anota primero, visitante anota primero, 0-0). Tiempos al primer gol exponenciales e independientes."""
    t = lh + la
    if t <= 0:
        return 0.0, 0.0, 1.0
    alguno = 1 - math.exp(-t)
    return lh / t * alguno, la / t * alguno, 1 - alguno


def mercados(lh: float, la: float, rho: float, gmax: int = 10) -> dict[str, float]:
    m = matriz_marcadores(lh, la, rho, gmax).p
    n = m.shape[0]
    p1 = sum(m[i, j] for i in range(n) for j in range(n) if i > j)
    px = sum(m[i, i] for i in range(n))
    p2 = 1 - p1 - px
    o25 = sum(m[i, j] for i in range(n) for j in range(n) if i + j >= 3)
    o15 = sum(m[i, j] for i in range(n) for j in range(n) if i + j >= 2)
    u35 = sum(m[i, j] for i in range(n) for j in range(n) if i + j <= 3)
    btts = sum(m[i, j] for i in range(1, n) for j in range(1, n))
    pa_l, pa_v, nadie = primer_gol(lh, la)
    return {"1": p1, "X": px, "2": p2, "PA1_local": pa_l, "PA1_visitante": pa_v, "sin_goles": nadie,
            "anota_local": 1 - math.exp(-lh), "anota_visitante": 1 - math.exp(-la), "over15": o15, "over25": o25, "under35": u35, "btts": btts}


@dataclass
class Pronostico:
    local: str
    visitante: str
    lambda_modelo: tuple[float, float] | None
    lambda_mercado: tuple[float, float] | None
    lambda_final: tuple[float, float]
    p: dict[str, float]
    alpha: float
    fuente: str
    factores: fp.Factores
    avisos: list[str] = field(default_factory=list)


RUTA_BAJAS = RAIZ / "config" / "bajas.yaml"
# Topes de los dos archivos cargados a mano. Uno bien escrito usa 6 niveles y unos 500 bytes por partido.
TAMANO_MAX = 32 * 1024                     # bytes. Se leen en cada partido de la corrida: el peor de este tamaño tarda unas décimas de segundo
PROFUNDIDAD_MAX = 20
ENTRADAS_EN_AVISO = 5


class ErrorManual(ValueError):
    """Un archivo cargado a mano, o una de sus entradas, que no se puede usar. El texto dice por qué y se le muestra al usuario."""


def _visible(texto: str) -> str:
    """Lo que se ve: un espacio duro queda como espacio y un carácter invisible se quita. Se cuelan al pegar desde una página."""
    return "".join({"Zs": " ", "Cf": ""}.get(unicodedata.category(x), x) for x in texto)


def _cruce(texto: str) -> str:
    """«Local vs Visitante» para buscarlo, sin espacios de más."""
    return " ".join(p for p in _visible(texto).split(" ") if p)


def _corto(texto: str) -> str:
    return texto if len(texto) <= 80 else texto[:79] + "…"


class _Lector(yaml.SafeLoader):
    """Lee sin copiar un dato en otro lugar (`*`), que crece sin tope, y sin pasar de PROFUNDIDAD_MAX."""
    nivel = 0

    def compose_node(self, padre, indice):
        if self.check_event(yaml.AliasEvent):
            e = self.get_event()
            return yaml.Node("*", None, e.start_mark, e.end_mark)                             # `_contenido` descarta solo la entrada que lo trae
        if self.nivel == PROFUNDIDAD_MAX:
            raise ErrorManual(f"no se puede leer: trae demasiadas listas una dentro de otra (renglón {self.peek_event().start_mark.line + 1})")
        self.nivel += 1
        nodo = super().compose_node(padre, indice)
        self.nivel -= 1
        return nodo


def _contenido(nodo: yaml.Node):
    """Lo que dice un nodo de YAML, todo como texto: así una fecha imposible no truena al leerla y se juzga con el resto de la entrada."""
    if isinstance(nodo, yaml.SequenceNode):
        return [_contenido(n) for n in nodo.value]
    if isinstance(nodo, yaml.MappingNode):
        mapa: dict[str, object] = {}
        for campo, valor in nodo.value:
            if not isinstance(campo, yaml.ScalarNode):
                raise ErrorManual("un campo no es texto")
            if campo.value in mapa:
                raise ErrorManual(f"«{_corto(campo.value)}» está repetido")
            mapa[campo.value] = _contenido(valor)
        return mapa
    if not isinstance(nodo, yaml.ScalarNode):
        raise ErrorManual("usa «*» para repetir otro dato: hay que escribirlo completo")
    return None if nodo.tag == "tag:yaml.org,2002:null" else nodo.value


def _leer(ruta: Path) -> yaml.Node | None:
    try:
        with ruta.open("rb") as archivo:
            crudo = archivo.read(TAMANO_MAX + 1)
    except FileNotFoundError:
        raise ErrorManual("no existe") from None
    except OSError:
        raise ErrorManual("no se puede leer: es una carpeta o falta permiso para abrirlo") from None
    if len(crudo) > TAMANO_MAX:
        raise ErrorManual(f"pesa más de {TAMANO_MAX // 1024} KB, que es lo máximo: quita los partidos que ya se jugaron")
    try:
        return yaml.compose(_visible(crudo.decode("utf-8")), Loader=_Lector)
    except ErrorManual:
        raise
    except UnicodeDecodeError:
        raise ErrorManual("no se puede leer: guárdalo de nuevo como texto UTF-8") from None
    except (yaml.YAMLError, ValueError, OverflowError) as e:
        marca = getattr(e, "problem_mark", None)
        raise ErrorManual("no se puede leer: está mal escrito" + (f" cerca del renglón {marca.line + 1}" if marca else "")) from None


def _cargar_manual(ruta: Path) -> dict[str, dict | ErrorManual]:
    """{"Local vs Visitante": entrada} de un archivo cargado a mano. Una entrada repetida o ilegible trae en su lugar el motivo; si lo que no se
    puede leer es el archivo, lo lanza. Si no sirve, siempre es un ErrorManual: `_a_mano` lo convierte en aviso."""
    raiz = _leer(ruta)
    if raiz is None:
        raise ErrorManual("está vacío")
    partidos = [valor for clave, valor in raiz.value if clave.value == "partidos"] if isinstance(raiz, yaml.MappingNode) else []
    if len(partidos) != 1:
        raise ErrorManual("trae «partidos» más de una vez" if partidos else "no trae «partidos»")
    if not isinstance(partidos[0], yaml.MappingNode):
        if not isinstance(partidos[0], yaml.CollectionNode) and _contenido(partidos[0]) is None:          # «partidos:» sin nada debajo: hoy no hay
            return {}
        raise ErrorManual("no trae en «partidos» un mapa de «Local vs Visitante»")
    entradas: dict[str, dict | ErrorManual] = {}
    for clave, valor in partidos[0].value:
        cruce = _cruce(clave.value) if isinstance(clave, yaml.ScalarNode) else f"renglón {clave.start_mark.line + 1}"
        try:
            entradas[cruce] = ErrorManual("está repetida") if cruce in entradas else _contenido(valor)
        except ErrorManual as e:
            entradas[cruce] = e
    return entradas


def cargar_bajas(ruta: Path = RUTA_BAJAS) -> dict[str, dict | ErrorManual]:
    """Bajas confirmadas por partido ("Local vs Visitante" → {local: [...], visitante: [...]}), sin revisar (ver `_a_mano`)."""
    return _cargar_manual(ruta)


def cargar_motivacion(ruta: Path = RUTA_MOTIVACION) -> dict[str, dict | ErrorManual]:
    return _cargar_manual(ruta)


def _estado_valido(estado, reglas: dict) -> bool:
    return isinstance(estado, str) and (estado == "normal" or estado in reglas)


def _bajas_validas(lista, reglas: dict) -> bool:
    return isinstance(lista, list) and all(
        isinstance(b, dict) and isinstance(b.get("jugador"), str) and b["jugador"].isprintable()
        and str(b.get("rol")).lower() in (reglas.get("roles") or {}) and str(b.get("peso", "titular")).lower() in (reglas.get("peso") or {}) for b in lista)


def _defecto(cruce: str, entrada, valido, reglas: dict, pide: str) -> str | None:
    """Por qué no se aplica una entrada cargada a mano, o None si está bien escrita. Vale completa o no vale."""
    if isinstance(entrada, ErrorManual):
        return str(entrada)
    if " vs " not in cruce:
        return "la clave no es «Local vs Visitante»"
    if not isinstance(entrada, dict) or set(entrada) - {"fecha", "local", "visitante"}:
        return "debe traer fecha, local y visitante, y nada más"
    if fp.fecha_de(entrada) is None:
        return "sin fecha válida (AAAA-MM-DD)"
    malos = [lado for lado in ("local", "visitante") if entrada.get(lado) is not None and not valido(entrada[lado], reglas)]
    return f"«{malos[0]}» no es {pide}" if malos else None


def _a_mano(cfg: dict) -> tuple[list[dict[str, dict]], list[str]]:
    """([motivación, bajas], avisos): las entradas bien escritas de cada archivo, y un aviso por archivo con lo que no se aplica. Es la única
    puerta a los dos archivos: uno mal escrito no detiene nada."""
    reglas = cfg.get("factores_partido") or {}
    sirven, avisos = [], []
    for que, nombre, cargar, valido, pide in (("Motivación", "motivacion", cargar_motivacion, _estado_valido, "un estado conocido"),
                                              ("Bajas", "bajas", cargar_bajas, _bajas_validas, "una lista con jugador (sin caracteres raros), rol y peso conocidos")):
        archivo = f"{que} a mano (config/{nombre}.yaml)"
        try:
            entradas = cargar()
        except ErrorManual as e:
            sirven.append({})
            avisos.append(f"{archivo}, no se aplica nada: el archivo {e}.")
            continue
        malas = {c: d for c, e in entradas.items() if (d := _defecto(c, e, valido, reglas.get(nombre) or {}, pide))}
        sirven.append({c: e for c, e in entradas.items() if c not in malas})
        if malas:
            dichas = [f"{_corto(c)}: {d}" for c, d in list(malas.items())[:ENTRADAS_EN_AVISO]]
            dichas += [f"y {len(malas) - len(dichas)} más"] if len(malas) > len(dichas) else []
            avisos.append(f"{archivo}, no se aplica: {'; '.join(dichas)}.")
    return sirven, ["".join(x if x.isprintable() else "?" for x in a) for a in avisos]             # hay caracteres que ni la base ni la API aceptan


def a_mano(cfg: dict, local: str, visitante: str, inicio: datetime | None) -> tuple[dict | None, dict | None]:
    """(motivación, bajas) cargadas a mano para el partido que empieza en `inicio`: solo las que llevan la fecha de ese día de negocio."""
    if inicio is None:
        return None, None
    dia, cruce = inicio.astimezone(ZoneInfo(cfg["zona_horaria"])).date(), _cruce(f"{local} vs {visitante}")
    motivacion, bajas = _a_mano(cfg)[0]
    return fp.del_dia(motivacion.get(cruce), dia), fp.del_dia(bajas.get(cruce), dia)


def avisos_a_mano(cfg: dict) -> list[str]:
    """Lo que no se aplica de los archivos cargados a mano, y por qué: un aviso por archivo."""
    return _a_mano(cfg)[1]


def cargar_extra(ruta: Path = RUTA_EXTRA) -> pd.DataFrame:
    if not ruta.exists():
        return sm.resultados_extra([])
    df = pd.read_csv(ruta)
    df["neutral"] = df.get("neutral", False).astype(str).str.upper().eq("TRUE")
    return sm.resultados_extra(df.to_dict("records"))


def entrenar(cfg: dict, texto_csv: str, extra: pd.DataFrame | None = None, ahora: datetime | None = None) -> sm.ModeloSelecciones:
    hist = sm.leer_resultados(texto_csv)
    return sm.ajustar(sm.unir(hist, extra if extra is not None else cargar_extra()), cfg["selecciones_modelo"], ahora)


def pronosticar(modelo: sm.ModeloSelecciones | None, cfg: dict, local: str, visitante: str, *, inicio: datetime | None = None,
                neutral: bool = False, amistoso: bool = False, lambda_mercado: tuple[float, float] | None = None,
                sedes: dict | None = None, clima=None, motivacion: dict | None = None,
                bajas: dict | None = None) -> Pronostico | None:
    cs, cf = cfg["selecciones_modelo"], cfg["factores_partido"]
    sedes = sedes if sedes is not None else fp.cargar_sedes()
    loc, vis = sm.nombre_canonico(local), sm.nombre_canonico(visitante)
    avisos: list[str] = []

    # ---- clima (opcional)
    t_sede = t_vis = t_loc = None
    if clima is not None and inicio is not None and cf.get("activo"):
        s_p = None if neutral else sedes.get(loc)
        if s_p:
            t_sede = clima.temperatura(s_p["lat"], s_p["lon"], inicio)
        if sedes.get(vis):
            t_vis = clima.media_dia(sedes[vis]["lat"], sedes[vis]["lon"], inicio)
        if t_sede is None:
            avisos.append("sin dato de clima")
    if motivacion is None or bajas is None:
        mot, baj = a_mano(cfg, loc, vis, inicio)
        motivacion, bajas = mot if motivacion is None else motivacion, baj if bajas is None else bajas
    fac = fp.calcular(loc, vis, sedes, cf, neutral=neutral, temp_sede=t_sede, temp_casa_visitante=t_vis,
                      temp_casa_local=t_loc, motivacion=motivacion, amistoso=amistoso, bajas=bajas) if cf.get("activo") else fp.Factores()

    lam_mod = None
    if modelo is not None and modelo.tiene(loc) and modelo.tiene(vis):
        if min(modelo.peso_efectivo.get(loc, 0), modelo.peso_efectivo.get(vis, 0)) >= cs["peso_min"]:
            lh, la = modelo.lambdas(loc, vis, neutral=neutral)
            lam_mod = (lh * fac.mult_local, la * fac.mult_visitante)
        else:
            avisos.append("poco historial de alguna selección: no se usa el modelo propio")
    elif modelo is not None:
        avisos.append("selección fuera del histórico")

    lam_mk = None
    if lambda_mercado is not None:
        k = cf["aplicar_sobre_mercado"]
        lam_mk = (lambda_mercado[0] * fac.mult_local ** k, lambda_mercado[1] * fac.mult_visitante ** k)

    rho = modelo.rho if modelo is not None else cs.get("rho", -0.05)
    if lam_mod and lam_mk:
        a = float(cs["alpha"])
        pm, pk = mercados(*lam_mod, rho), mercados(*lam_mk, rho)
        p = {s: a * pm[s] + (1 - a) * pk[s] for s in pm}
        lam_f = (a * lam_mod[0] + (1 - a) * lam_mk[0], a * lam_mod[1] + (1 - a) * lam_mk[1])
        fuente = f"modelo propio {a:.0%} + mercado {1 - a:.0%}"
    elif lam_mod:
        a, p, lam_f, fuente = 1.0, mercados(*lam_mod, rho), lam_mod, "solo modelo propio (sin cuotas)"
    elif lam_mk:
        a, p, lam_f, fuente = 0.0, mercados(*lam_mk, rho), lam_mk, "solo mercado + factores"
    else:
        return None
    return Pronostico(loc, vis, lam_mod, lam_mk, lam_f, p, a, fuente, fac, avisos)


# ------------------------------------------------------------------ uso desde el pipeline (prediccion.construir_mercado)
PATRONES_SELECCIONES = ("nations_league", "friendl", "qualif", "world_cup", "euro", "copa_america", "concacaf", "africa_cup", "asian_cup")
_CACHE: dict = {"dia": None, "modelo": None, "clima": None, "sedes": None}


def es_partido_de_selecciones(liga: str, local: str, visitante: str) -> bool:
    from golmodel.servicios import selecciones as sel_nombres
    liga = str(liga or "").lower()
    if not any(x in liga for x in PATRONES_SELECCIONES):
        return False
    return bool(sel_nombres.codigos(local)) or bool(sel_nombres.codigos(visitante)) or "friendl" in liga or "nations" in liga


def resultados_db(conn) -> pd.DataFrame:
    """Resultados de selecciones ya guardados en la base (The Odds API /scores) que el CSV público aún no trae."""
    filas = conn.execute("""
        SELECT p.inicio AS fecha, el.nombre AS local, ev.nombre AS visitante, p.goles_local, p.goles_visitante, l.codigo AS torneo
        FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
        WHERE l.solo_mercado AND p.estado = 'finalizado' AND p.goles_local IS NOT NULL AND p.inicio > now() - interval '180 days'
    """).fetchall()
    filas = [dict(f) for f in filas if any(x in str(f["torneo"]).lower() for x in PATRONES_SELECCIONES)]
    for f in filas:
        f["torneo"] = "friendly" if "friendl" in f["torneo"].lower() else f["torneo"]
    return sm.resultados_extra(filas)


def modelo_del_dia(cfg: dict, ahora: datetime | None = None, descargar=None, conn=None) -> sm.ModeloSelecciones | None:
    """Ajusta una vez al día o cuando llegan resultados nuevos (el CSV pesa ≈ 4 MB y el ajuste tarda < 1 s).
    Sin red: None (queda solo mercado, como antes)."""
    from datetime import timezone
    ahora = ahora or datetime.now(timezone.utc)
    extra = cargar_extra()
    if conn is not None:
        try:
            with conn.transaction():                              # savepoint: un error aquí no aborta la transacción del recálculo
                db = resultados_db(conn)
            extra = sm.unir(extra, db) if not extra.empty else db
        except Exception:                                         # noqa: BLE001
            pass
    clave = (ahora.date(), len(extra))
    if _CACHE["dia"] == clave and _CACHE["modelo"] is not None:
        return _CACHE["modelo"]
    try:
        if descargar is None:
            import httpx
            texto = httpx.get(cfg["selecciones_modelo"]["url_historico"], timeout=60, follow_redirects=True).text
        else:
            texto = descargar()
        _CACHE["modelo"] = entrenar(cfg, texto, extra=extra, ahora=ahora)
        _CACHE["dia"] = clave
    except Exception:                                             # noqa: BLE001
        _CACHE["modelo"] = None
    return _CACHE["modelo"]


def para_partido(cfg: dict, partido: dict, lambda_mercado: tuple[float, float], conn=None) -> Pronostico | None:
    cs = cfg.get("selecciones_modelo") or {}
    if not cs.get("activo") or "factores_partido" not in cfg:
        return None
    if not es_partido_de_selecciones(partido.get("liga", ""), partido.get("local", ""), partido.get("visitante", "")):
        return None
    modelo = modelo_del_dia(cfg, conn=conn)
    if modelo is None:
        return None
    if _CACHE["sedes"] is None:
        _CACHE["sedes"] = fp.cargar_sedes()
    if _CACHE["clima"] is None:
        from golmodel.ingesta.proveedores.clima import Clima
        _CACHE["clima"] = Clima()
    return pronosticar(modelo, cfg, partido["local"], partido["visitante"], inicio=partido.get("inicio"),
                       amistoso="friendl" in str(partido.get("liga", "")).lower(), lambda_mercado=lambda_mercado,
                       sedes=_CACHE["sedes"], clima=_CACHE["clima"])
