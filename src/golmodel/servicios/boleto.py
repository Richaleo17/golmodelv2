"""Boleto por captura: imagen → (visión de Anthropic) → partidos y selecciones del catálogo → análisis con la p de DECISIÓN.

Flujo (todo admin): `leer_captura` manda la imagen a la API de Anthropic y obtiene un JSON con lo que se VE (no se inventa nada); `resolver` empareja cada partido con los
programados de la BD (mismos alias que «Capturar cuotas») y traduce cada selección al catálogo (1X2, doble oportunidad, ambos anotan, más/menos 0.5-4.5, anota). Solo entran
mercados de los 90 minutos de una lista cerrada (ver `clasificar`); cualquier otro texto se marca con lo que se leyó y NO entra al análisis. `analizar` calcula, con las MISMAS primitivas que el ticket V3
(`motor/dependencia.py`: factores compartidos + incertidumbre por equipo), la probabilidad conjunta del boleto, su escenario pesimista, el EV con la cuota
que corresponde a lo analizado (la total solo si entró todo el boleto) y qué pasa si quitas cada partido.

Cada partido entra con la misma p de decisión que el Diario (`prediccion.p_decision`), no con la del modelo solo: `_p_de_decision` y `_conjunta`. Sin casas que lo coticen no
entra. El EV, la cuota mínima y el stake van después de impuestos, una vez sobre el pago del boleto. El stake solo sale si el boleto entró completo, todos sus partidos tienen
matriz de mercado y el EV pesimista pasa `umbral_ev_cons_ticket`.

Honestidad: la lectura de la imagen puede equivocarse → el usuario la confirma/edita antes de analizar. La llave `ANTHROPIC_API_KEY` la lee la ruta y va dentro del cliente
(`ingesta/proveedores/anthropic.py`); aquí no llega. Es análisis estadístico, no una garantía ni una recomendación de apostar.
"""
from __future__ import annotations

import base64
import dataclasses
import difflib
import itertools
import json
import logging
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import numpy as np

from golmodel import repositorio as repo
from golmodel.casas import PerfilImpuestos, perfil_activo
from golmodel.ingesta.normalizacion import ABREVIATURAS, PALABRAS_VACIAS
from golmodel.ingesta.proveedores.base import ErrorFormato, ErrorProveedor, SinPresupuesto
from golmodel.modelos import incertidumbre as inc
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.modelos.mercados import CONDICIONES, PUSH, probabilidad
from golmodel.momios import cuota_min_mostrada
from golmodel.motor import bankroll
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_v2 as dv2
from golmodel.motor.valor import cuota_justa, cuota_minima, ev_neto
from golmodel.servicios import captura, catalogo
from golmodel.servicios.frescura import hace
from golmodel.servicios.prediccion import INSUMOS_MERCADO, p_decision, procedencia

log = logging.getLogger(__name__)

MEDIA_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_BYTES = 5_000_000
MAX_IMAGENES = 10                            # tramos de una captura larga
MAX_TOKENS = 8000                            # ~24 selecciones ya pasaban de 1800 tokens y la respuesta se cortaba a la mitad (JSON incompleto)
MODELO_DEFECTO = "claude-sonnet-5-5"
LINEAS_OU = (1.5, 2.5, 3.5)
MAX_SGP = 2                                  # selecciones por partido dentro de una misma pierna (como el ticket V3)

PROMPT = """Eres un lector de capturas de boletos de apuestas deportivas. Devuelve SOLO un JSON con esta forma:
{"partidos":[{"fecha":"DD/MM"|null,"local":"..","visita":"..","local_completo":null|"..","visita_completo":null|"..","selecciones":[{"mercado_texto":"..","seleccion_texto":"..","linea":null|número,"cuota":null|número,"cuota_americana":null|número}]}],
"monto":número|null,"cobro":número|null,"cuota_total":número|null,"cuota_total_americana":null|número,"moneda":"MXN","confianza_lectura":0-1}
Reglas: copia los textos tal como aparecen (ej. mercado "GANA" + selección "Cruz Azul"; mercado "TOTAL DE GOLES" + selección "Más 2.5" -> seleccion_texto "Más", linea 2.5).
"mercado_texto" lleva el nombre COMPLETO del mercado, con el periodo y la variante si se ven en la fila o en su título (p. ej. «1er tiempo», «tiempo extra», «hándicap», «empate no apuesta»): no lo resumas,
no lo traduzcas y no quites nada. Si hay más de una línea («2.5, 3.0»), "linea" va en null y se copia completa en "seleccion_texto".
"local"/"visita" van TAL COMO se ven (si la casa abrevia con 3 letras como "CHE", pon "CHE"). En "local_completo"/"visita_completo" pon el nombre completo del club SOLO si estás seguro de a cuál se refiere la abreviatura; si dudas, null (nunca adivines).
"cuota" es la cuota de ESA selección si se ve; si solo se ve la cuota total del boleto, ponla en "cuota_total". No inventes datos que no se vean: lo ilegible va como null.
Formato de Caliente, Draftea y casas parecidas: cada fila trae fecha/hora, «ABC vs XYZ» (abreviaturas de 3 letras: copia las letras tal cual), el mercado (p. ej. «GOLES TOTALES 90'») y la selección con una flecha:
«↑ 1.5» = Más de 1.5 (seleccion_texto "Más", linea 1.5); «↓ 3.5» = Menos de 3.5 (seleccion_texto "Menos", linea 3.5). La cuota de cada fila se ve como «1.16x» → 1.16.
Si una cuota se ve en formato AMERICANO (con signo, p. ej. «-600», «+350», como en Caliente), NO la conviertas: ponla con su signo en
"cuota_americana" (o "cuota_total_americana" si es la del boleto completo) y deja "cuota" (o "cuota_total") en null.
"fecha" es el día del partido de esa fila como DD/MM («12/nov» → "12/11"); si no se ve, null.
En el encabezado: «Entrada» = monto apostado, «Momio» (p. ej. 90.51x) = cuota_total del boleto, «Ganancia potencial» = cobro. Un «$» sin otra indicación es MXN.
Devuelve el JSON COMPACTO (sin saltos de línea ni espacios de sobra) y con TODAS las filas del boleto, hasta la última.
No incluyas texto fuera del JSON."""


def _cuota_leida(decimal, americana, tope: float = 1000.0) -> float | None:
    """Cuota de una fila: la decimal si se leyó; si la casa la muestra en americano (Caliente: «−600», «+350»), se convierte aquí
    (no se le pide la aritmética al lector de la imagen). `tope` es el de una selección; el momio de todo el boleto es un producto
    y puede pasarlo: se pide con `tope=math.inf`."""
    from golmodel.momios import americano_a_decimal
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)          # noqa: E731
    if num(decimal) and 1.0 < decimal < tope:
        return float(decimal)
    if num(americana) and (c := americano_a_decimal(americana)) is not None and 1.0 < c < tope:
        return c
    return None


def _numero_leido(texto: str) -> int | float | None:
    """Un número del JSON leído; None si no es finito (no se puede usar ni devolver)."""
    x = float(texto)
    if not math.isfinite(x):
        return None
    return int(texto) if texto.lstrip("-").isdigit() else x


_NO_ES_TEXTO = re.compile("[\x00\ud800-\udfff]")           # el nulo y las mitades sueltas de un par Unicode: no se pueden guardar ni devolver


def _campos_leidos(d: dict) -> dict:
    """Los campos de un objeto del JSON leído: textos sin caracteres inservibles, números tal cual y None donde venga otra cosa."""
    def valor(v):
        return _NO_ES_TEXTO.sub("", v) if isinstance(v, str) else v if isinstance(v, (int, float)) else None
    return {valor(k): valor(v) for k, v in d.items()}


def _lectura_limpia(d: dict) -> dict:
    """La lectura con la forma que pide el PROMPT (boleto → partidos → selecciones), venga como venga."""
    def objetos(x) -> list[dict]:
        return [o for o in x if isinstance(o, dict)] if isinstance(x, list) else []
    partidos = [{**_campos_leidos(p), "selecciones": [_campos_leidos(s) for s in objetos(p.get("selecciones"))]} for p in objetos(d["partidos"])]
    return {**_campos_leidos(d), "partidos": partidos}


class ErrorBoleto(Exception):
    """Error mostrable al usuario. `codigo` = estado HTTP sugerido."""

    def __init__(self, mensaje: str, codigo: int = 422):
        super().__init__(mensaje)
        self.codigo = codigo


# ------------------------------------------------------------------ lectura de la imagen (Anthropic)
Enviar = Callable[[str, dict], dict]        # `post_json` del cliente de Anthropic: (ruta, cuerpo) → lo que contestó


def _enviar_anthropic(payload: dict, enviar: Enviar) -> dict:
    try:
        return enviar("/v1/messages", payload)
    except ErrorProveedor as e:
        raise _error_de_lectura(e) from None


def _error_de_lectura(e: ErrorProveedor) -> ErrorBoleto:
    if isinstance(e, SinPresupuesto):
        if e.sin_cuenta:
            return ErrorBoleto("No se pudo revisar cuántos boletos se han leído, así que no se mandó la foto. Intenta de nuevo en un minuto.", 503)
        return ErrorBoleto("Ya se usaron todas las lecturas de boletos de hoy. Mañana podrás leer más.", 429)
    if e.http_status == 401:
        return ErrorBoleto("Anthropic rechazó la llave (ANTHROPIC_API_KEY inválida o sin saldo).", 502)
    if e.http_status == 429:
        return ErrorBoleto("Anthropic limitó las peticiones; intenta de nuevo en un minuto.", 502)
    if isinstance(e, ErrorFormato):
        return ErrorBoleto("Anthropic respondió algo que no se entiende. Intenta de nuevo.", 502)
    if e.http_status:
        return ErrorBoleto(f"Anthropic respondió con error {e.http_status}.", 502)
    return ErrorBoleto(f"No se pudo conectar con Anthropic ({str(e).removeprefix('[anthropic] ')}).", 502)


def validar_imagen(imagen: bytes, media_type: str) -> None:
    if media_type not in MEDIA_TYPES:
        raise ErrorBoleto("Formato de imagen no admitido. Usa PNG, JPG, WEBP o GIF.")
    if not imagen:
        raise ErrorBoleto("La imagen está vacía.")
    if len(imagen) > MAX_BYTES:
        raise ErrorBoleto(f"La imagen pesa {len(imagen) / 1e6:.1f} MB (máximo {MAX_BYTES // 1_000_000} MB). Recórtala o baja la calidad.")


def _fusionar(lectura: dict) -> dict:
    """Une bloques del MISMO partido (una captura larga se lee por tramos con solapamiento: un partido puede salir en dos tramos) y quita selecciones
    repetidas (mismo mercado, selección y línea). Un boleto no puede repetir la misma selección en el mismo partido, así que esto no pierde datos reales."""
    por_partido: dict[tuple[str, str], dict] = {}
    for b in lectura.get("partidos", []):
        if not isinstance(b, dict):
            continue
        k = (_n(b.get("local")), _n(b.get("visita") or b.get("visitante")))
        dest = por_partido.setdefault(k, {**b, "selecciones": []})
        vistas = {(_n(s.get("mercado_texto")), _n(s.get("seleccion_texto")), str(s.get("linea"))) for s in dest["selecciones"] if isinstance(s, dict)}
        for s in b.get("selecciones") or []:
            if not isinstance(s, dict):
                continue
            clave_s = (_n(s.get("mercado_texto")), _n(s.get("seleccion_texto")), str(s.get("linea")))
            if clave_s not in vistas:
                vistas.add(clave_s)
                dest["selecciones"].append(s)
        for campo in ("local_completo", "visita_completo"):                        # conserva el nombre completo si algún tramo lo trajo
            if not dest.get(campo) and b.get(campo):
                dest[campo] = b[campo]
    return {**lectura, "partidos": list(por_partido.values())}


def leer_captura(imagen: "bytes | list[bytes]", media_type: "str | list[str]" = "image/png", *, enviar: Enviar | None = None,
                 modelo: str = "") -> dict:
    """Devuelve el JSON leído de la captura. `imagen` puede ser UNA imagen o una lista de TRAMOS consecutivos (con solapamiento) de una captura larga:
    se mandan juntos en una sola petición. `enviar`: el `post_json` del cliente de Anthropic, que ya lleva su llave; None si no hay llave. `modelo`: el
    que lee; vacío, `MODELO_DEFECTO`."""
    imagenes = [bytes(imagen)] if isinstance(imagen, (bytes, bytearray)) else [bytes(x) for x in imagen]
    tipos = [media_type] * len(imagenes) if isinstance(media_type, str) else list(media_type)
    if not imagenes or len(tipos) != len(imagenes):
        raise ErrorBoleto("La imagen está vacía.")
    if len(imagenes) > MAX_IMAGENES:
        raise ErrorBoleto(f"La captura vino en {len(imagenes)} tramos (máximo {MAX_IMAGENES}). Recórtala en dos capturas.")
    for im, t in zip(imagenes, tipos):
        validar_imagen(im, t)
    if enviar is None:
        raise ErrorBoleto("Falta ANTHROPIC_API_KEY en el servidor: agrégala a las variables de entorno (.env o el panel de Render) para leer capturas.", 503)
    contenido = [{"type": "image", "source": {"type": "base64", "media_type": t, "data": base64.b64encode(im).decode()}} for im, t in zip(imagenes, tipos)]
    nota = (f"\nLas {len(imagenes)} imágenes son tramos CONSECUTIVOS (de arriba abajo, con un poco de solapamiento) de UNA SOLA captura larga: lee todos y no repitas "
            "una selección que se vea en dos tramos.") if len(imagenes) > 1 else ""
    payload = {"model": modelo or MODELO_DEFECTO, "max_tokens": MAX_TOKENS,
               "messages": [{"role": "user", "content": contenido + [{"type": "text", "text": PROMPT + nota}]}]}
    resp = _enviar_anthropic(payload, enviar)
    texto = "".join(b.get("text", "") for b in resp.get("content", []) if isinstance(b, dict) and b.get("type") == "text")
    cortado = resp.get("stop_reason") == "max_tokens"
    m = re.search(r"\{.*\}", texto, re.S)
    muy_largo = "Tu boleto tiene tantas selecciones que la lectura no cupo en una sola respuesta. Súbelo en dos capturas (mitad de arriba y mitad de abajo)."
    if not m:
        if cortado:
            raise ErrorBoleto(muy_largo)
        raise ErrorBoleto("No pude leer el boleto en la imagen (la respuesta no trae datos). Prueba con una captura más nítida.")
    try:
        lectura = json.loads(m.group(0), parse_constant=lambda _: None, parse_float=_numero_leido, parse_int=_numero_leido)
    except (json.JSONDecodeError, RecursionError) as e:
        if cortado:                                                               # la respuesta se cortó por longitud: se dice la causa real, no «intenta de nuevo»
            raise ErrorBoleto(muy_largo) from e
        raise ErrorBoleto("La lectura del boleto llegó incompleta. Intenta de nuevo o con otra captura.") from e
    if cortado:                                                                   # JSON válido pero la respuesta se cortó: podrían faltar filas → no se da por bueno
        raise ErrorBoleto(muy_largo)
    if not isinstance(lectura, dict) or not isinstance(lectura.get("partidos"), list) or not lectura["partidos"]:
        raise ErrorBoleto("No vi partidos en la imagen. ¿Es la captura de un boleto?")
    return _fusionar(_lectura_limpia(lectura))


# ------------------------------------------------------------------ normalización al catálogo
def _n(t) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", str(t or "").lower()) if unicodedata.category(c) != "Mn").strip()


MAX_TEXTO = 160                              # ningún mercado ni selección es más largo
_FRACCIONES = tuple((re.compile(rf"\s*{c}"), r) for c, r in (("½", ".5"), ("¼", ".25"), ("¾", ".75")))
_SIMBOLOS = tuple((re.compile(p), r) for p, r in (
    (r"[‐‑‒–—−]", "-"), (r"[↑▲⬆]", " mas "), (r"[↓▼⬇]", " menos "), (r"(?<=\d),(?=\d)", "."),                                    # ↑/↓ = Draftea
    (r"[+-]\d{3,5}(?![\d.])|\d+\.\d+\s?x(?!\w)", " "),                                                                       # el momio junto a la selección: «-120», «1.16x»
    (r"\+\s*/\s*-", " mas menos "), (r"\+\s*(?=\.?\d|de\s)", " mas "), (r"^\s*-\s*(?=\.?\d|de\s)|(?<=[\s(\[:])-(?=\.?\d)", " menos "),   # «+2.5» y «-2.5»: junto a un equipo, un hándicap
    (r"\.{2,}", " … "), (r"(?<!\d)\.(?=\d)", "0."), (r"(?<!\d)\.|\.(?!\d)|[\s/|\\()\[\]{}:;,·•_\-'\"«»“”‘’`´′″¿?¡!*]+", " ")))

# «90 minutos» dicho de cualquier forma: no cambia el mercado
_NOVENTA = re.compile(
    r"(?:\b(?:en|a|al|los|de|del|el|final|em|in|at)\s)*"
    r"(?:(?:(?<![\d.])90\s?(?:min(?:uto|ute)?s?)?(?![\w.])|tiempo\s?(?:reglamentario|regular|completo|normal)|partido\s?completo|full\s?time|\bft\b"
    r"|regula(?:r|tion)\s?time|tempo\s?(?:regulamentar|regular|normal))(?:\s?(?:mas|y|\+|incluye)\s?tiempo\s?(?:anadido|agregado|de\s(?:compensacion|descuento)))?"
    r"|(?:sin(?:\sincluir)?|no\sincluye)\s(?:tiempos?\sextras?|prorroga)(?:\sni\s(?:tiempos?\sextras?|prorroga|penal(?:es|tis)))*)")

# Palabras de otro mercado, otro periodo u otra variante. La lista de lo que se acepta NO depende de ellas: explican el rechazo y revisan los nombres del encabezado.
_SIN_MODELO = r"esquinas?|corners?|escanteios?|tarjetas?|cards?|cartoes|amarillas?|rojas|tiros|remates|shots|faltas|fouls?|jugador\w*|players?|jogador\w*|puntos"
_PERIODO = (r"\d\s?[th]|tiempos?|tempos?|medio|mitad(?:es)?|partes?|half\w*|halves|ht|pt|descanso|intervalo|et|aet|prorroga|extra|alargue|overtime|penal(?:es|ty|ties)?|penaltis?"
            r"|clasific\w*|avanza\w*|qualif\w*|eliminatoria")
_VARIANTE = r"(?:mas|menos) \d\S*|handicaps?|spread|asiatic\w*|exact[oa]s?|cero|gol(?:es)?|goals?|gols|total|ambos|dnb"
_AJENO = re.compile(rf"\b(?:{_SIN_MODELO}|{_PERIODO}|{_VARIANTE})\b")
_PEGADO = re.compile(rf"{_SIN_MODELO}|{_PERIODO}|{_VARIANTE}|st")                  # lo mismo, pegado al nombre de un equipo («AméricaHT»)


def _texto(t) -> str:
    """En minúsculas, sin acentos y con un espacio en lugar de cada separador. Lo que no se conoce (otro alfabeto, otro símbolo, los puntos de un texto cortado) se conserva: así no pasa inadvertido."""
    s = "" if t is None else str(t)
    for patron, por in _FRACCIONES:                                               # antes de NFKD, que las separa en «1⁄2»
        s = patron.sub(por, s)
    s = "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if unicodedata.category(c) not in ("Mn", "Cf"))
    for patron, por in _SIMBOLOS:
        s = patron.sub(por, s)
    return " ".join(s.split())


def _sin_90(texto: str) -> str:
    """«resultado tiempo reglamentario» → «resultado»."""
    return " ".join(_NOVENTA.sub(" ", texto).split())


def _junto(texto: str) -> str:
    """Sin espacios, salvo entre dos números: da igual que la casa lo escriba pegado, con guiones o en dos líneas."""
    return re.sub(r"(?<!\d) | (?!\d)", "", texto)


def _frases(*partes: str) -> frozenset[str]:
    """Combina una opción de cada parte (separadas por «|»; una vacía = se puede omitir)."""
    return frozenset(_junto(" ".join(c)) for c in itertools.product(*(p.split("|") for p in partes)))


# ---- LISTA CERRADA de mercados: lo que no está aquí no entra al análisis
_DEL_PARTIDO = "|partido|de partido|del partido|el partido|encuentro|del encuentro|el encuentro|juego|del juego|da partida|a partida|do jogo|o jogo|do encontro|match|the match"
_TRES_VIAS = "|1x2|3 vias|a 3 vias|3 opciones|3 way"
_MONEYLINE = "moneyline|money line|linea de dinero"
_SOLO_90 = _frases("tiempo reglamentario|tiempo regular|tempo regulamentar|full time|regular time|regulation time|90|90 min|90 minutos")       # así titulan algunas casas el 1X2
_GANADOR = (_frases("gana|ganar|ganara|ganador|equipo ganador|para ganar|a ganar|quien gana|quien ganara|resultado|resultado final|1x2|vencedor|vence|para vencer|to win", _DEL_PARTIDO, _TRES_VIAS, "|1x2")
            | _frases("partido|encuentro|1x2", f"1x2|ganador|ganador del partido|resultado|resultado final|resultado del partido|{_MONEYLINE}")
            | _frases(f"winner|result|final result|match winner|match result|match odds|match betting|{_MONEYLINE}", _TRES_VIAS, "|1x2")
            | _frases("3 way|3 vias|a 3 vias", f"result|match result|{_MONEYLINE}"))
_DOBLE = _frases("|resultado", "doble oportunidad|doble op|doble chance|double chance|dupla chance|chance dupla|dupla hipotese", _DEL_PARTIDO, "|1x2")
_AMBOS = "|".join(sorted(_frases("ambos|ambos equipos|los dos|los dos equipos", "anotan|anotaran|en anotar|marcan|marcaran", "|gol|un gol|al menos un gol", "|en el partido") | _frases("anotan|marcan", "ambos|ambos equipos|los dos|los dos equipos")
                         | _frases("ambas|ambas equipes|ambas as equipes|ambas as equipas", "marcam", "|gol") | _frases("btts|both teams to score|both teams score|both to score"), key=len, reverse=True))
_SI_NO = {"si": "si", "yes": "si", "sim": "si", "no": "no", "nao": "no"}
_AMBOS_MERCADO = re.compile(rf"(?:{_AMBOS})(?:btts)?(?:sino|yesno|simnao)?(si|yes|sim|no|nao)?")
_AMBOS_SELECCION = re.compile(rf"(?:(?:{_AMBOS})(?:btts)?(?:sino|yesno|simnao)?)?(si|yes|sim|no|nao)?(?:{_AMBOS})?")
# El total de goles se titula de muchas formas con las mismas palabras: TODAS deben ser de esta lista y alguna, de goles o de más/menos.
_LADO_GOLES = {**{w + cola: {"over"} for w in ("mas", "mais", "over", "alta", "altas", "acima") for cola in ("", "de", "que")},
               **{w + cola: {"under"} for w in ("menos", "under", "baja", "bajas", "abaixo") for cola in ("", "de", "que")},
               **{w: {"over", "under"} for w in ("masomenos", "masymenos", "maisoumenos", "altasybajas", "altaybaja", "ou")}}                                   # «O/U»
_PALABRA_GOLES = re.compile("|".join([*sorted((*_LADO_GOLES, *"total totales goles goals gols suma numero cantidad linea lineas principal alternativo alternativos alternativa alternativas alternative adicional adicionales".split(),
                                               *"partido encuentro match jogo partida delpartido departido enelpartido delencuentro enelencuentro dojogo nojogo dapartida napartida".split()),
                                              key=len, reverse=True), r"de(?=gol|total)"]))
_ANOTA = frozenset(("anota", "anotara", "marca", "marcara", "score", "scores"))
_ANOTA_RELLENO = frozenset(("equipo", "el", "gol", "to", "team"))
# Lo que algunas casas ponen junto al nombre del mercado sin cambiarlo: la liga o el partido («Ganador - Liga MX», «Cruz Azul vs América - Ganador»).
# Las copas no están: «Ganador - Champions League» en una final puede ser quién se lleva el título.
_LIGA = _frases("liga mx|liga bbva mx|liga mx femenil|mls|premier league|laliga|la liga|serie a|bundesliga|ligue 1|eredivisie|pro league|primeira liga|liga portugal|brasileirao|brasileirao serie a")
_SEPARA = re.compile(r"\s[-‐‑‒–—−]|[-‐‑‒–—−]\s|[|·•:()\[\]\n]")
_CONTRA = re.compile(r"(.+?)\s+(?:vs?\.?|contra)\s+(.+)", re.I | re.S)
_SIN_LINEA = frozenset(("null", "none"))      # «sin línea» escrito como texto
_LINEA_NEUTRA = frozenset((0.0, 90.0))        # una línea 0 o el 90 de los minutos no cambian un mercado que no lleva línea
# ---- Cómo se escribe un resultado
_DICHO = {**dict.fromkeys(("1", "local", "ellocal", "equipolocal", "home", "hometeam", "casa", "mandante"), "local"),
          **dict.fromkeys(("2", "visitante", "elvisitante", "equipovisitante", "visita", "away", "awayteam", "fora"), "visitante"),
          **dict.fromkeys(("x", "empate", "elempate", "empata", "empatan", "draw", "thedraw", "tie"), "empate")}
_1X2 = {"local": "1X2:1", "empate": "1X2:X", "visitante": "1X2:2"}
_DC = {frozenset(("local", "empate")): "DC:1X", frozenset(("visitante", "empate")): "DC:X2", frozenset(("local", "visitante")): "DC:12"}
_DC_CODIGO = {"1x": "DC:1X", "x2": "DC:X2", "12": "DC:12"}
_DC_PARTES = re.compile(r"\s+(?:o|ó|u|or|ou)\s+|\s[-–—]\s|[/|()\[\],;:]", re.I)
_GANAR = re.compile(r"^(?:gana(?:r|ra|dor)?|vence(?:r|dor)?|winner|(?:victoria|triunfo)(?:\sdel?)?)\s(?:el partido\s)?(?=\S)"
                    r"|\s(?:(?:para|a|to)\s)?(?:gana(?:r|ra|dor)?|vencer?|wins?)(?:\s(?:el partido|a partida|the match))?(?:\s(?:si|yes|sim))?$|\s(?:si|yes|sim)$")
_RUIDO = catalogo.RUIDO | PALABRAS_VACIAS | frozenset("f fem femenino feminino futbol rcd sd sl gd cp cr sk fk bk vfb vfl tsg fsv rsc krc kv aj ogc osc".split())    # femenil y siglas de club


def _lado(texto: str, nl: set[str], nv: set[str]) -> str | None:
    """«local» / «visitante» según a qué equipo se parece `texto` (nombre completo, parcial o abreviatura de 2-4 letras como «CHE»).
    `nl`/`nv`: todos los nombres y alias de cada equipo. Si encaja igual con los dos, no se adivina (None)."""
    if catalogo.es_abreviatura(texto):
        al, av = catalogo.encaja(texto, nl), catalogo.encaja(texto, nv)
        if not (al or av) or abs(al - av) < 0.05:
            return None
        return "local" if al > av else "visitante"
    sl, sv = captura.puntaje(texto, {_n(x) for x in nl}), captura.puntaje(texto, {_n(x) for x in nv})
    if max(sl, sv) < 0.6 or abs(sl - sv) < 0.05:
        return None
    return "local" if sl > sv else "visitante"


def _son_de(palabras: list[str], nombres: set[str]) -> bool:
    """¿Todas las palabras son de esos nombres? Vale una abreviatura («Atl»), una inicial («R. Madrid») o una errata, si es de una palabra que no está ya escrita."""
    listas = [_texto(n).split() for n in nombres]
    conocidas = {x for ps in listas for p in ps for x in (p, ABREVIATURAS.get(p, p))}
    juntas = {"".join(ps[i:j]) for ps in listas for i in range(len(ps)) for j in range(i + 2, len(ps) + 1)}
    libres = {x for x in conocidas if len(x) >= 4 and x.isalpha() and x not in palabras}

    def es(i: int, p: str) -> bool:
        if p in conocidas or p in juntas or ABREVIATURAS.get(p) in conocidas:
            return True
        if not p.isalpha() or _AJENO.fullmatch(p):
            return False
        if len(p) == 1:
            return i + 1 < len(palabras) and any(x[0] == p for x in libres)
        return any(len(p) >= 3 and x.startswith(p) or len(p) >= 4 and _es_errata(p, x) for x in libres)
    return all(es(i, p) for i, p in enumerate(palabras))


def _es_errata(p: str, x: str) -> bool:
    """¿`p` es la palabra `x` mal escrita o en otro idioma («Amérca», «Hamburgo»)? Dos o más letras de más al principio o al final son otra cosa pegada
    («AméricaHT»), salvo las siglas de un club («AméricaFC») y el «er» alemán («Hamburger»)."""
    m = difflib.SequenceMatcher(None, p, x)
    if m.ratio() < 0.8:
        return False
    bloques = m.get_matching_blocks()                                              # el último es el fin de los textos, de largo 0
    puntas = p[:bloques[0].a], p[bloques[-2].a + bloques[-2].size:]
    return all(len(t) < 2 or t in _RUIDO or t == "er" for t in puntas)


def _repite(palabras: list[str], nombres: set[str]) -> bool:
    """¿Dice lo mismo dos veces («Cruz Azul/Cruz Azul», «X/X»)? Son dos resultados (descanso y final), no el del partido. «Colo Colo» se llama así."""
    de_nombre = [_texto(n).split() for n in nombres]
    return any(v > max((ps.count(p) for ps in de_nombre), default=0) for p, v in Counter(palabras).items() if v > 1 and p not in _RUIDO)


def _resultado(texto: str, nl: set[str], nv: set[str]) -> tuple[str | None, bool]:
    """(«local» | «visitante» | «empate» | None, ¿se conoce todo el texto?). Si sobra una palabra, el texto no se conoce."""
    if not texto:
        return None, True
    t = _GANAR.sub("", texto)
    escritos = {_junto(texto), _junto(t)}
    dichos = ({lado for lado, ns in (("local", nl), ("visitante", nv)) if escritos & {_junto(_texto(n)) for n in ns}} | {_DICHO[x] for x in escritos & set(_DICHO)})
    if dichos:
        return (dichos.pop() if len(dichos) == 1 else None), True
    if _repite(t.split(), nl | nv):
        return None, False
    if m := re.fullmatch(r"([12x]) (\D.*)", t):                                     # «1 - Cruz Azul», «X (Empate)»
        igual = _resultado(m.group(2), nl, nv)[0] == _DICHO[m.group(1)]
        return (_DICHO[m.group(1)] if igual else None), igual
    if {_DICHO.get(p) for p in t.split()} == {"empate"}:                            # «Empate (X)»
        return "empate", True
    palabras = [p for p in t.split() if p not in _RUIDO] or t.split()
    lado = _lado(" ".join(palabras), nl, nv)
    if lado is None:
        return None, _son_de(palabras, nl | nv)
    if len(palabras) == 1 and catalogo.es_abreviatura(palabras[0]):
        return lado, True
    ok = _son_de([p for p in palabras if p.isdigit() or _DICHO.get(p) != lado], nl if lado == "local" else nv)      # «Cruz Azul (Local)»
    return (lado if ok else None), ok


# ---- Un lector por familia: (código | None, ¿se conoce todo el texto?, motivo si falta algo)
def _numeros(texto: str) -> tuple[set[float], str]:
    """(números del texto, el resto sin espacios)."""
    numero = r"\d+(?:\.\d+)?"
    return {float(x) for x in re.findall(numero, texto)}, "".join(re.sub(numero, " ", texto).split())


def _lados_goles(junto: str) -> set[str] | None:
    """Lados («over»/«under») que nombra un texto escrito solo con palabras de total de goles; None si trae cualquier otra cosa."""
    palabras = _PALABRA_GOLES.findall(junto)
    return set().union(*(_LADO_GOLES.get(p, ()) for p in palabras)) if "".join(palabras) == junto else None


def _leer_goles(m: str, s: str, ln: str) -> tuple[str | None, bool, str] | None:
    """Total de goles. None si el mercado no es ese."""
    (nums_m, resto_m), (nums_s, resto_s) = _numeros(m), _numeros(s)
    lados_m = _lados_goles(resto_m)
    if lados_m is None or not (lados_m or re.search(r"gol|goal|total", resto_m)):
        return None
    if resto_s in ("o", "u"):                                                     # «O 2.5» / «U 2.5»
        lados_s = {"over" if resto_s == "o" else "under"}
    else:                                                                         # «Más de 2.5 goles: Sí»
        lados_s = set() if len(lados_m) == 1 and _SI_NO.get(resto_s) == "si" else _lados_goles(resto_s)
    if lados_s is None:
        return None, False, "No entendí la selección"
    nums = nums_m | nums_s | ({float(ln)} if ln else set())
    lineas = sorted((*LINEAS_OU, *LINEAS_EXTRA))
    if fuera := nums - set(lineas):
        return None, False, f"Línea {min(fuera):g} fuera del catálogo del modelo (solo {', '.join(f'{x:g}' for x in lineas)})"
    if len(nums) > 1:
        return None, False, "La fila trae más de una línea de goles"
    dos = {"over", "under"}
    lados = (lados_m or dos) & (lados_s or dos)
    if len(lados) != 1:
        return None, True, "No entendí si es más o menos goles."
    return (f"OU:{nums.pop()}:{lados.pop()}", True, "") if nums else (None, True, "No entendí la línea de goles.")


def _leer_ganador(s: str, nl: set[str], nv: set[str]) -> tuple[str | None, bool, str]:
    r, conocido = _resultado(s, nl, nv)
    return _1X2.get(r), conocido, "No pude saber a qué equipo corresponde el ganador."


def _leer_doble(seleccion, nl: set[str], nv: set[str]) -> tuple[str | None, bool, str]:
    codigos, lados, dichas, conocido = set(), set(), set(), True
    for parte in _DC_PARTES.split("" if seleccion is None else str(seleccion)):     # «Cruz Azul o empate», «1X (Local o empate)», «1/X»
        t = _sin_90(_texto(parte))
        conocido &= not t or t not in dichas                                      # «1X/1X»: dos resultados
        dichas.add(t)
        if t.replace(" ", "") in _DC_CODIGO:
            codigos.add(_DC_CODIGO[t.replace(" ", "")])
        elif t and t not in _RUIDO:
            r, ok = _resultado(t, nl, nv)
            lados.add(r)
            conocido &= ok
    if lados:
        codigos.add(_DC.get(frozenset(lados)))
    return (next(iter(codigos)) if conocido and len(codigos) == 1 else None), conocido, "No entendí la doble oportunidad."


def _leer_ambos(m: str, s: str) -> tuple[str | None, bool, str] | None:
    """Ambos anotan. None si el mercado no es ese."""
    en_m, en_s = _AMBOS_MERCADO.fullmatch(_junto(m)), _AMBOS_SELECCION.fullmatch("yes" if s == "y" else _junto(s))
    if not en_m:
        return None
    dichos = {_SI_NO[x.group(1)] for x in (en_m, en_s) if x and x.group(1)}
    return (f"BTTS:{dichos.pop()}" if en_s and len(dichos) == 1 else None), bool(en_s), "No entendí si es «ambos anotan: sí» o «no»."


def _leer_anota(m: str, s: str, nl: set[str], nv: set[str]) -> tuple[str | None, bool, str] | None:
    """Un equipo anota al menos un gol. None si el mercado no es ese."""
    if not _ANOTA & set(m.split()):
        return None
    dichos = {_SI_NO[p] for p in s.split() if p in _SI_NO}
    de_equipos = {p for n in nl | nv for p in _texto(n).split()}
    lados = set()
    for texto in (m, " ".join(p for p in s.split() if p not in _SI_NO)):           # el equipo puede venir en el mercado o en la selección
        palabras = [p for p in re.sub(r"\b(?:al menos )?un gol\b", "gol", texto).split() if p not in _ANOTA | _ANOTA_RELLENO]
        r, conocido = _resultado(" ".join(palabras), nl, nv)
        if not conocido or r == "empate" or {"1", "2", "x"} & set(palabras) - de_equipos or _GANAR.search(" ".join(palabras)):      # «anota 2», «gana y anota»
            return None, False, "No entendí qué equipo debe anotar."
        if palabras:
            lados.add(r)
    lado = lados.pop() if len(lados) == 1 else None
    return (f"ANOTA:{lado}:{dichos.pop() if dichos else 'si'}" if lado and len(dichos) < 2 else None), True, "No entendí qué equipo debe anotar."


def _sin_contexto(mercado: str, nl: set[str], nv: set[str]) -> str:
    """El mercado sin la liga ni el partido que la casa le puso al lado. Solo se quitan partes completas, separadas por un guion, dos puntos, paréntesis…"""
    def es_equipo(texto: str, propios: set[str], lado: str) -> bool:
        t = _texto(texto)
        palabras = [p for p in t.split() if p not in _RUIDO]
        return _junto(t) in {_junto(_texto(n)) for n in propios} or bool(palabras) and _lado(" ".join(palabras), nl, nv) == lado and _son_de(palabras, propios)

    def sobra(parte: str) -> bool:
        m = _CONTRA.fullmatch(parte)
        return _junto(_texto(parte)) in _LIGA or bool(m) and es_equipo(m.group(1), nl, "local") and es_equipo(m.group(2), nv, "visitante")
    partes = [x.strip() for x in _SEPARA.split(mercado) if x.strip()]
    quedan = [x for x in partes if not sobra(x)]
    return " - ".join(quedan) if quedan and len(quedan) < len(partes) else mercado


def clasificar(mercado_texto, seleccion_texto, linea, local: str, visita: str, nl: set[str] | None = None, nv: set[str] | None = None) -> tuple[str | None, str, str]:
    """(código del catálogo | None, estado, motivo) de una fila del boleto. La lista es de lo que se ACEPTA: los mercados de 90 minutos del catálogo.
    · «ok»: el mercado es de la lista y se entendió TODO lo que dice la fila (mercado, selección y línea).
    · «no_soportado»: el mercado no es de la lista, la línea no es del catálogo o sobra algo que no se conoce. No se puede elegir a mano.
    · «no_reconocido»: el mercado es de la lista y no sobra nada, pero falta un dato (la línea, el equipo, el sí/no): lo elige la persona.
    El motivo trae el texto leído. `nl`/`nv` (opcionales): nombres y alias de cada equipo, para entender abreviaturas («CHE») además del nombre."""
    nl, nv = {x[:MAX_TEXTO] for x in (local, *(nl or ()))}, {x[:MAX_TEXTO] for x in (visita, *(nv or ()))}
    crudos = ["" if t is None or str(t).strip().lower() in _SIN_LINEA and i == 2 else str(t) for i, t in enumerate((mercado_texto, seleccion_texto, linea))]
    leido = " · ".join(x for x in (" ".join(t.split())[:MAX_TEXTO] for t in crudos) if x)
    ln = crudos[2].strip().replace(",", ".")
    lectura = None
    if max(map(len, crudos)) <= MAX_TEXTO:
        m90, s = _texto(_sin_contexto(crudos[0], nl, nv)), _sin_90(_texto(seleccion_texto))
        m = _sin_90(m90)
        if numero := re.fullmatch(r"(?:\d+(?:\.\d+)?)?", ln):
            lectura = _leer_goles(m, s, ln)
        if lectura is None and (not ln or numero and float(ln) in _LINEA_NEUTRA):      # otra línea en cualquier otro mercado es un hándicap u otra variante
            if _junto(m) in _GANADOR or _junto(m90) in _SOLO_90:
                lectura = _leer_ganador(s, nl, nv)
            elif _junto(m) in _DOBLE:
                lectura = _leer_doble(seleccion_texto, nl, nv)
            else:
                lectura = _leer_ambos(m, s) or _leer_anota(m, s, nl, nv)
        if lectura is None:                                                       # solo para explicarlo
            motivo = ("Mercado que el modelo no cubre (esquinas, tarjetas, tiros o jugadores)" if re.search(rf"\b(?:{_SIN_MODELO})\b", m) else
                      "No es un mercado del partido completo (90 minutos)" if re.search(rf"\b(?:{_PERIODO})\b", m) else
                      "«Primer gol» no se modela en la probabilidad conjunta (se muestra en el Diario)" if re.search(r"\b(?:primero?|first)\b", m) else
                      "Es una promoción: no dice qué mercado es" if re.search(r"\b(?:cuota|momio|promo\w*|boost\w*)\b", m) else
                      "Mercado o línea no reconocidos por el modelo" if ln else None)
            lectura = (None, False, motivo) if motivo else None
    codigo, conocido, motivo = lectura or (None, False, "Mercado no reconocido por el modelo" if leido else "No leí ninguna selección de este partido")
    if codigo:
        return codigo, "ok", ""
    if conocido:
        return None, "no_reconocido", f"{motivo} Se leyó: «{leido}»."
    return None, "no_soportado", f"{motivo.rstrip('.')}: no entra al análisis. Se leyó: «{leido}»."


def normalizar(mercado_texto, seleccion_texto, linea, local: str, visita: str, nl: set[str] | None = None, nv: set[str] | None = None) -> tuple[str | None, str]:
    """(código del catálogo | None, motivo): `clasificar` sin el estado."""
    codigo, _, motivo = clasificar(mercado_texto, seleccion_texto, linea, local, visita, nl, nv)
    return codigo, motivo


def _encabezado_ajeno(leidos: set[str], nombres: set[str]) -> bool:
    """¿El encabezado de la fila («América - 1er tiempo», «Cruz Azul (Córners)», «AméricaHT») dice algo de otro mercado, además de los equipos?"""
    conocidas = {p for n in nombres for p in _texto(n).split()}
    largas = [x for x in conocidas if len(x) >= 4]

    def trae_pegado(p: str) -> bool:
        return any(p.startswith(x) and _PEGADO.fullmatch(p[len(x):]) or p.endswith(x) and _PEGADO.fullmatch(p[:-len(x)]) for x in largas)
    otras = [[p for p in _texto(x).split() if p not in conocidas] for x in leidos]
    return any(_AJENO.search(" ".join(ps)) or any(map(trae_pegado, ps)) for ps in otras)


# ------------------------------------------------------------------ resolver partidos y selecciones
def _ubicar_partido(local: str, visita: str, local_completo: str, visita_completo: str, partidos: list[dict],
                    nombres: dict[int, set[str]]) -> tuple[dict | None, str, list[dict], str]:
    """(partido | None, motivo, opciones, vía). Orden: nombre tal cual → nombre completo que leyó Anthropic → abreviaturas («CHE - HAC»).
    TODO se valida contra los partidos PROGRAMADOS: si la lectura del modelo o la abreviatura no encaja con un partido único, no se acepta."""
    if not (local and visita and partidos):
        return None, "No encontré ese partido entre los programados de los próximos días.", [], ""
    err = ""
    if not (catalogo.es_abreviatura(local) or catalogo.es_abreviatura(visita)):   # con abreviaturas NO se usa el parecido difuso de nombres (falsos positivos)
        p, err = captura.emparejar(local, visita, partidos, nombres)
        if p:
            return p, "", [], "nombre"
    if local_completo and visita_completo:
        p2, _, _ = catalogo.emparejar_flexible(local_completo, visita_completo, partidos, nombres)
        if p2:
            return p2, "", [], "nombre_completo"
    p3, err3, opciones = catalogo.emparejar_flexible(local, visita, partidos, nombres)
    if p3:
        return p3, "", [], "abreviatura"
    return None, (err if "invertido" in err else err3), opciones, ""


_MESES = {"ene": 1, "jan": 1, "feb": 2, "mar": 3, "abr": 4, "apr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8, "aug": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12, "dec": 12}


def _fecha(texto, hoy: date) -> date | None:
    """Fecha de una fila del boleto («12/11», «12/nov», «12-11») como fecha completa; el año es el más cercano a `hoy`. None si no se entiende."""
    m = re.search(r"(\d{1,2})\s*[/\-. ]\s*(\d{1,2}|[a-zA-Z]{3})", str(texto or ""))
    if not m:
        return None
    mes = int(m.group(2)) if m.group(2).isdigit() else _MESES.get(m.group(2).lower())
    try:
        f = date(hoy.year, mes, int(m.group(1)))
    except (TypeError, ValueError):
        return None
    if (f - hoy).days < -180:
        f = f.replace(year=hoy.year + 1)
    elif (f - hoy).days > 180:
        f = f.replace(year=hoy.year - 1)
    return f


MAX_FILA = 300                  # largo de `texto` que acepta la API en cada selección
_FILA = re.compile(r"\[fila (\d{1,4}) de (\d{1,4})\]$")


def _numerar(legs: list[dict]) -> None:
    """Escribe al final del texto de cada fila cuál es y cuántas trae el boleto. La pantalla devuelve ese texto con las filas que se analizan:
    así `analizar` sabe si la cuota total cubre más filas que las que recibió (ver `_filas_fuera`)."""
    for i, g in enumerate(legs, 1):
        marca = f" [fila {i} de {len(legs)}]"
        g["texto"] = g["texto"][:MAX_FILA - len(marca)] + marca


def _filas_fuera(legs: list[dict]) -> int:
    """Cuántas filas del boleto leído NO vienen en `legs` (la app no las conoce, no se encontró su partido o la persona las quitó). 0 si no vienen numeradas: no se sabe."""
    marcas = [m for g in legs if (m := _FILA.search(str(g.get("texto") or "")))]
    return max(0, max((int(m.group(2)) for m in marcas), default=0) - len({m.group(1) for m in marcas}))


TOLERANCIA_PRODUCTO = 0.02      # el momio de un parlay es el producto de sus cuotas (redondeos de la casa: ≤ 2 %)


def _verificar_lectura(legs: list[dict], cuota_total) -> dict | None:
    """Comprobación de la LECTURA con aritmética del propio boleto: en un parlay el momio total es el producto de las cuotas de sus filas.
    Si se leyeron todas las cuotas y el total, y el producto no coincide, casi seguro se leyó mal una cuota o falta/sobra una fila.
    None si no hay datos para comprobar (falta el total o alguna cuota). No valida equipos ni selecciones: solo los números."""
    cuotas = [g.get("cuota") for g in legs]
    if not legs or not all(cuotas) or not isinstance(cuota_total, (int, float)) or isinstance(cuota_total, bool) or cuota_total <= 1:
        return None
    producto = float(np.prod(cuotas))
    coincide = abs(producto - float(cuota_total)) <= TOLERANCIA_PRODUCTO * float(cuota_total)
    return {"producto": producto, "cuota_total": float(cuota_total), "coincide": coincide, "n": len(legs),
            "mensaje": (f"✓ El producto de las {len(legs)} cuotas leídas ({producto:.2f}) coincide con el momio del boleto ({float(cuota_total):.2f}): la lectura de cuotas es consistente."
                        if coincide else
                        f"⚠ El producto de las {len(legs)} cuotas leídas ({producto:.2f}) NO coincide con el momio del boleto ({float(cuota_total):.2f}). "
                        "Puede haberse leído mal una cuota, faltar o sobrar una fila, o que tu casa aplique un bono. Revisa las filas contra tu boleto antes de analizar.")}


def resolver(conn, ahora: datetime, zona: ZoneInfo, lectura: dict, *, dias: int = 7) -> dict:
    if _cuota_leida(lectura.get("cuota_total"), None, math.inf) is None and lectura.get("cuota_total_americana") is not None:
        lectura = {**lectura, "cuota_total": _cuota_leida(None, lectura.get("cuota_total_americana"), math.inf)}   # Caliente: momio total americano
    hoy = ahora.astimezone(zona).date()
    partidos = repo.partidos_de_dias(conn, [hoy + timedelta(days=i) for i in range(-1, dias + 1)])
    nombres = captura._nombres(conn, partidos) if partidos else {}
    por_id = {q["id"]: q for q in partidos}

    def dia_de(q) -> date | None:
        return q["inicio"].astimezone(zona).date() if q.get("inicio") else None
    cargados = [d for d in (dia_de(q) for q in partidos) if d]
    ultimo = max(cargados) if cargados else None
    legs: list[dict] = []
    for bloque in lectura.get("partidos", []):
        if not isinstance(bloque, dict):
            continue
        encabezado = [str(x or "").strip() for x in (bloque.get("local"), bloque.get("visita") or bloque.get("visitante"), bloque.get("local_completo"), bloque.get("visita_completo"))]
        local, visita, lc, vc = (x[:MAX_TEXTO] for x in encabezado)
        fecha = _fecha(bloque.get("fecha"), hoy)
        p, err, opciones, via = _ubicar_partido(local, visita, lc, vc, partidos, nombres)
        # La FECHA de la fila (si se leyó) afina el resultado; nunca lo relaja. ±1 día de tolerancia por husos horarios.
        if p is None and opciones and fecha:                                         # ambiguo: la fecha desempata si deja UN solo candidato
            del_dia = [o for o in opciones if (d := dia_de(por_id[o["partido_id"]])) and abs((d - fecha).days) <= 1]
            if len(del_dia) == 1:
                p, err, opciones, via = por_id[del_dia[0]["partido_id"]], "", [], "abreviatura"
        elif p is not None and fecha and (d := dia_de(p)) and abs((d - fecha).days) > 1:   # encaja por nombre pero NO por fecha: no se da por bueno
            opciones = [{"partido_id": p["id"], "partido": f"{p['local']} vs {p['visitante']} ({d:%d/%m})", "liga": p["liga"]}]
            err = f"La fecha no coincide: tu boleto dice {fecha:%d/%m} y el único partido que encaja es del {d:%d/%m}. Si es ese, elígelo."
            p = None
        if p is None and not opciones and fecha and "invertido" not in err:           # motivo preciso en vez de un «no encontré» genérico
            if fecha < hoy:
                err = f"Ese partido es del {fecha:%d/%m}: ya pasó."
            elif ultimo is None or fecha > ultimo:
                err = (f"Ese partido es del {fecha:%d/%m} y la app todavía no lo tiene cargado (solo carga los próximos días"
                       + (f"; hoy llega hasta el {ultimo:%d/%m}" if ultimo else "") + "). Se podrá analizar cuando falte menos y actualices datos.")
            else:                                                                    # ese día sí hay partidos cargados, pero no este
                err = (f"No encontré «{local} - {visita}» entre los partidos cargados del {fecha:%d/%m}. Puede que la app aún no haya cargado ese día para esa competición "
                       "(carga solo los próximos días) o que no la cubra. Vuelve a intentarlo después de «Actualizar datos», más cerca del partido."
                       + (" Si ya empezó, ya no se puede analizar." if fecha == hoy else ""))
        # La fila se lee con los nombres de la base y los del propio boleto. Con varios partidos posibles, solo se sugiere lo que se lee igual en todos.
        izq, der = {x for x in (local, lc) if x}, {x for x in (visita, vc) if x}
        posibles = [p] if p else [por_id[o["partido_id"]] for o in opciones]
        equipos = [(q["local"], q["visitante"], nombres[q["local_id"]] | izq, nombres[q["visitante_id"]] | der) for q in posibles] or [(local, visita, izq, der)]
        ajeno = max(map(len, encabezado)) > MAX_TEXTO or _encabezado_ajeno(izq | der, {n for q in posibles for i in (q["local_id"], q["visitante_id"]) for n in nombres[i]})
        for sel in [x for x in bloque.get("selecciones") or [] if isinstance(x, dict)] or [{}]:      # un partido del que no se leyó la selección también cuenta: la cuota total lo cubre
            texto = f"{f'{fecha:%d/%m} ' if fecha else ''}{local} - {visita}: {sel.get('mercado_texto') or ''} {sel.get('seleccion_texto') or ''} {sel.get('linea') or ''}".strip()
            cuota = _cuota_leida(sel.get("cuota"), sel.get("cuota_americana"))
            leg = {"texto": texto, "partido_id": None, "partido": f"{local} vs {visita}", "seleccion": None, "cuota": cuota, "estado": "ok", "motivo": ""}
            lecturas = {clasificar(sel.get("mercado_texto"), sel.get("seleccion_texto"), sel.get("linea"), *e) for e in equipos}
            if ajeno:
                lecturas = {(None, "no_soportado", f"El encabezado del partido no es solo de los equipos: no entra al análisis. Se leyó: «{texto[:2 * MAX_TEXTO]}».")}
            codigo, estado, motivo = min(lecturas, key=lambda x: x[2])
            if p is None and opciones and all(x[1] == "no_soportado" for x in lecturas):      # sea cual sea el partido, el mercado no entra: no hay nada que elegir
                leg.update(estado=estado, motivo=motivo)
            elif p is None:
                leg.update(estado="sin_partido", motivo=err, opciones=opciones, seleccion_sugerida=codigo if len(lecturas) == 1 else None)
            elif codigo is None:
                leg.update(partido_id=p["id"], partido=f"{p['local']} vs {p['visitante']}", estado=estado, motivo=motivo)
            else:
                leg.update(partido_id=p["id"], partido=f"{p['local']} vs {p['visitante']}", seleccion=codigo)
            if p is not None and via in ("abreviatura", "nombre_completo"):
                leg["entendido_como"] = f"«{local} - {visita}» → {p['local']} vs {p['visitante']} (por {'abreviatura' if via == 'abreviatura' else 'nombre completo leído'}): confírmalo"
            legs.append(leg)
    _numerar(legs)
    n_ok = sum(1 for g in legs if g["estado"] == "ok")
    verificacion = _verificar_lectura(legs, lectura.get("cuota_total"))
    if verificacion and n_ok < len(legs):
        verificacion["mensaje"] += f" {len(legs) - n_ok} fila(s) todavía no entran al análisis: si se quedan fuera, el EV usa las cuotas de las demás, no el momio del boleto."
    return {"legs": legs, "n_ok": n_ok, "n_total": len(legs), "verificacion": verificacion,
            "monto": lectura.get("monto"), "cobro": lectura.get("cobro"), "cuota_total": lectura.get("cuota_total"),
            "moneda": lectura.get("moneda"), "confianza_lectura": lectura.get("confianza_lectura")}


# ------------------------------------------------------------------ análisis con el modelo (V3)
def _prediccion_leg(conn, partido: dict, ahora: datetime):
    from golmodel.integracion import candidatas as cd
    pred = cd._prediccion(conn, partido["id"], ahora)
    if pred is None:
        return None, None
    pesos = cd._pesos(conn, pred["version_id"], [partido["local_id"], partido["visitante_id"]])
    return pred, pesos


# Escalera de alternativas MÁS SEGURAS de una selección (misma dirección, menos exigente). Paga menos: se reporta la cuota justa nueva.
ESCALERA = {"OU:3.5:over": ("OU:2.5:over", "OU:1.5:over"), "OU:2.5:over": ("OU:1.5:over",),
            "OU:1.5:under": ("OU:2.5:under", "OU:3.5:under"), "OU:2.5:under": ("OU:3.5:under",),
            "1X2:1": ("DC:1X",), "1X2:2": ("DC:X2",)}
ETIQ = {"OU:1.5:over": "Más de 1.5 goles", "OU:2.5:over": "Más de 2.5 goles", "OU:3.5:over": "Más de 3.5 goles", "OU:1.5:under": "Menos de 1.5 goles",
        "OU:2.5:under": "Menos de 2.5 goles", "OU:3.5:under": "Menos de 3.5 goles", "DC:1X": "Local o empate (1X)", "DC:X2": "Empate o visitante (X2)",
        "1X2:1": "Gana el local", "1X2:2": "Gana el visitante"}
MAX_SUGERENCIAS = 5

# Líneas de goles que muchas casas ofrecen y el catálogo del motor V3 NO cubre: se evalúan solo con la matriz del partido (bloque independiente).
LINEAS_EXTRA = (0.5, 4.5)
EXTRA_OU = frozenset(f"OU:{ln}:{lado}" for ln in LINEAS_EXTRA for lado in ("over", "under"))
_LINEAS_TODAS = tuple(sorted(set(LINEAS_OU) | set(LINEAS_EXTRA)))
ETIQ.update({f"OU:{ln}:{lado}": f"{'Más' if lado == 'over' else 'Menos'} de {ln} goles" for ln in LINEAS_EXTRA for lado in ("over", "under")})
# Alternativas más seguras para el bloque independiente (más líneas que la escalera del motor V3).
ESCALERA_IND = {**{f"OU:{ln}:over": tuple(f"OU:{x}:over" for x in reversed(_LINEAS_TODAS[:i])) for i, ln in enumerate(_LINEAS_TODAS)},
                **{f"OU:{ln}:under": tuple(f"OU:{x}:under" for x in _LINEAS_TODAS[i + 1:]) for i, ln in enumerate(_LINEAS_TODAS)},
                "1X2:1": ("DC:1X",), "1X2:2": ("DC:X2",)}


def _p_codigos(m, selecciones) -> float:
    """P(todas las selecciones a la vez) sobre la matriz de UN partido; admite las líneas extra (0.5 / 4.5) además del catálogo."""
    n = m.shape[0]
    i, j = np.indices((n, n))
    mask = np.ones((n, n), dtype=bool)
    for s in selecciones:
        if s in EXTRA_OU:
            _, ln, lado = s.split(":")
            mask &= ((i + j) > float(ln)) if lado == "over" else ((i + j) < float(ln))
        else:
            mask &= CONDICIONES[s](i, j)
    return float(m[mask].sum())


def _p_de_decision(selecciones, *, sels: dict[str, dict], m, m_mercado, cfg: dict, alpha_extra: float) -> float | None:
    """P de decisión de una o dos selecciones del MISMO partido. Una sola: la del Diario (`p_decision`). Dos, o una línea que no se guarda (0.5 / 4.5, con `alpha_extra`):
    sumando celdas de la matriz implícita del mercado, mezclada con la del modelo si hay un α (el menor de los dos). None si las casas no dan para saberla: la del modelo
    sola no la sustituye."""
    if len(selecciones) == 1 and selecciones[0] in CONDICIONES:
        d = p_decision(selecciones[0], sels, m, m_mercado, cfg)
        return None if d.origen == "modelo" else d.p
    if m_mercado is None:
        return None
    alpha = min(sels[s]["alpha"] if s in sels else alpha_extra for s in selecciones)
    return alpha * _p_codigos(m, selecciones) + (1 - alpha) * _p_codigos(m_mercado, selecciones)


def _origen(selecciones, *, sels: dict[str, dict], cfg: dict, alpha_extra: float) -> dict:
    """De dónde sale la p de `_p_de_decision`: el precio de esa selección o, si no tiene o son dos, la matriz de los precios del partido."""
    r = sels.get(selecciones[0])
    if len(selecciones) == 1 and r and r["p_adj"] is not None:
        return procedencia("mercado", r["alpha"], bool(r["p_mercado_consenso"]))
    sin_fila = cfg["mercado"]["alpha_por_defecto"] if len(selecciones) == 1 and selecciones[0] in CONDICIONES else alpha_extra
    return procedencia("derivada", min(sels[s]["alpha"] if s in sels else sin_fila for s in selecciones),
                       any((sels.get(x) or {}).get("p_mercado_consenso") for x in INSUMOS_MERCADO))


def _conjunta(piernas: list[dep.Pierna], decidir: Mapping[int, Callable], sampler, cfg_v3: dict, semilla: int) -> dep.ResultadoConjunta:
    """La conjunta del motor V3, llevada a la p de decisión: se multiplica por Π(p de decisión / p de las λ de la pierna). Con las λ del mercado y α = 0 el factor es 1 o casi
    (la matriz ajusta a las casas con un error de hasta 0.015). Sin ellas, las del modelo solo dan la forma de la incertidumbre: el nivel lo pone p_adj."""
    r = dv2.segun(cfg_v3).probabilidad_conjunta(piernas, sampler, cfg_v3, semilla)
    k = math.prod(decidir[x.partido_id](x.selecciones) / probabilidad(matriz_marcadores(x.lambda_local, x.lambda_visitante, x.rho), *x.selecciones) for x in piernas)
    if k == 1.0:
        return r
    media, cons, indep, bajo, alto = (min(1.0, x * k) for x in (r.p_media, r.p_conservadora, r.p_independencia, *r.ic))
    return dataclasses.replace(r, p_media=media, p_conservadora=cons, p_independencia=indep, ic=(bajo, alto), error_mc=r.error_mc * k)


def _comparar_ancho(conn, ahora: datetime, piernas: list[dep.Pierna], pesos_de: dict, decidir: Mapping[int, Callable], version, cfg_v3: dict, semilla: int,
                    hoy: dep.ResultadoConjunta) -> None:
    """Modo sombra (R32): la conjunta del boleto con la versión 2, anotada en el log junto a la que se muestra. Un fallo aquí no toca el análisis."""
    from golmodel.integracion import benchmark as bm
    try:
        v, cfg = bm.version_en_sombra(conn, ahora, version), dv2.en_activo(cfg_v3)
        armadas = [dataclasses.replace(x, **dict(zip(("tau_local", "tau_visit"), (dv2.tau(v.c_global, w, cfg) for w in pesos_de[x.partido_id])))) for x in piernas]
        r = _conjunta(armadas, decidir, inc.FactorSamplerJerarquico(sigma_g=float(v.sigma_g), sigma_liga=v.sigma_liga), cfg, semilla)
        bm.anotar_sombra("boleto", n_partidos=len(piernas), c_global_hoy=version.c_global, c_global=v.c_global,
                         **{k: {"p_media": x.p_media, "p_conservadora": x.p_conservadora, "lift_dependencia": x.lift_dependencia} for k, x in (("hoy", hoy), ("nueva", r))})
    except Exception as e:                       # noqa: BLE001
        log.error("la comparación en sombra del boleto falló: %s: %s", type(e).__name__, e)


SIN_VENTAJA = "sin ventaja medible"


def _stake_referencia(p_cons: float, ev_cons: float, cuota: float, cfg_v3: dict, perfil: PerfilImpuestos, *, completo: bool, sin_matriz: list[str],
                      es_del_mercado: bool) -> tuple[float, str | None]:
    """(stake en unidades, por qué es 0). No dice nada de lo ya apostado en el día: los boletos jugados no se registran."""
    if not completo:
        return 0.0, "solo se calculó una parte de tu boleto"
    if sin_matriz:
        return 0.0, f"las cuotas de las casas no alcanzan para la matriz de mercado de {', '.join(sin_matriz)}"
    if not ev_cons > cfg_v3["umbrales_provisionales"]["umbral_ev_cons_ticket"]:
        return 0.0, SIN_VENTAJA + (": la probabilidad es la del mercado" if es_del_mercado else "")
    if not 0.0 < p_cons < 1.0:
        return 0.0, "la probabilidad pesimista salió en un extremo y no sirve para calcularlo"
    b = cfg_v3["bankroll"]
    return bankroll.stake_u(bankroll.kelly_neto(p_cons, cuota, perfil), fraccion=b["kelly_fraccion_parlay"], max_u=b["stake_max_parlay_u"], unidad_pct=b["unidad_pct_banca"]), None


def _cuota_para(filas: list[dict], cuota_total: float | None, *, es_todo: bool) -> tuple[float | None, bool]:
    """(cuota que corresponde a `filas`, ¿es el producto de una parte?). Si `filas` son todo el boleto, es la cuota total que dio la persona. Si son una parte, es el
    producto de sus cuotas individuales (la total, si es menor): usar la total con la probabilidad de una parte inflaría el EV. None si no se puede saber: falta
    alguna cuota, o hay varias selecciones de un mismo partido (la casa paga por ellas menos que el producto)."""
    if not filas:
        return None, False
    if es_todo:
        return cuota_total, False
    cuotas = [f.get("cuota") for f in filas]
    if not all(cuotas) or any(len(f["selecciones"]) > 1 for f in filas):
        return None, True
    producto = float(np.prod(cuotas))
    return (cuota_total, False) if cuota_total and cuota_total < producto else (producto, True)


def _bloque_independiente(ind, resultado, cuota_total, cuota_parcial: bool = False, *, perfil: PerfilImpuestos):
    """(resumen del bloque independiente | None, boleto completo aproximado | None). Multiplica las probabilidades de los partidos del bloque
    (supone independencia) y, si hay conjunta del motor V3, la combina con ella. Da las alternativas que más suben la probabilidad.
    NO es la conjunta calibrada: se etiqueta como aproximación."""
    if not ind:
        return None, None
    prod = 1.0
    for fila, _ in ind:
        prod *= float(fila["p_mostrar"])
    sug: list[dict] = []
    for fila, p_de in ind:
        p_i = float(fila["p_mostrar"])
        if p_i <= 0:
            continue
        sug.append({"tipo": "quitar", "partido": fila["partido"], "p_despues": prod / p_i, "sube_x": 1.0 / p_i})
        if len(fila["selecciones"]) == 1:
            sel = fila["selecciones"][0]
            for alt in ESCALERA_IND.get(sel, ()):
                p_alt = p_de((alt,))
                if p_alt is None:                                                 # las casas no dan para saber la de esta alternativa
                    continue
                if p_alt > p_i:
                    sug.append({"tipo": "bajar", "partido_id": fila.get("partido_id"), "partido": fila["partido"], "de": sel, "a": alt, "de_etiqueta": ETIQ.get(sel, sel), "a_etiqueta": ETIQ.get(alt, alt),
                                "p_pierna_antes": p_i, "p_pierna_despues": p_alt, "cuota_justa_nueva": cuota_justa(p_alt), "p_despues": prod / p_i * p_alt, "sube_x": p_alt / p_i})
    sug = [s for s in sug if s["sube_x"] > 1.0]
    sug.sort(key=lambda s: -s["sube_x"])
    bloque = {"n_partidos": len(ind), "p_producto": prod, "cuota_justa": cuota_justa(prod), "sugerencias": sug[:MAX_SUGERENCIAS]}
    p_media = prod * (resultado["p_media"] if resultado else 1.0)
    p_cons = prod * resultado["p_conservadora"] if resultado else None
    minima = cuota_minima(p_media, 0.0, perfil=perfil)                            # la que tiene que pagar la casa para no perder, ya con impuestos
    completo = {"n_partidos": len(ind) + (resultado["n_partidos"] if resultado else 0), "p_media": p_media, "p_conservadora": p_cons,
                "cuota_justa": minima, **cuota_min_mostrada(minima),              # `cuota_justa`: la misma, para la PWA anterior
                "supuesto": "Producto de la conjunta del motor V3 (si la hay) por la probabilidad del bloque independiente: aproximado, sin modelo de dependencia entre ambos."}
    if cuota_total:
        completo.update({"cuota_total": cuota_total, "cuota_parcial": cuota_parcial, "ev_media": ev_neto(p_media, cuota_total, perfil),
                         "ev_conservador": None if p_cons is None else ev_neto(p_cons, cuota_total, perfil)})
    return bloque, completo


def _sugerencias(piernas, decidir, base, sin, sampler, cfg_v3, semilla) -> list[dict]:
    """Qué cambiar para subir la probabilidad conjunta, con la p de decisión (nada inventado):
    · «bajar»: cambiar UNA selección por su alternativa más segura (más de 2.5 → más de 1.5, ganador → doble oportunidad).
    · «quitar»: sacar un partido (de `sin_cada_partido`).
    Se ordenan por cuánto sube la probabilidad conservadora del boleto. Cada alternativa PAGA MENOS: se da su cuota justa; la casa
    debe pagar al menos eso (y algo más) para que valga la pena. No son recomendaciones de apostar."""
    out: list[dict] = []
    if base.p_conservadora <= 0:
        return out
    for i, (fila, pierna) in enumerate(piernas):
        if len(pierna.selecciones) != 1:
            continue
        sel = pierna.selecciones[0]
        for alt in ESCALERA.get(sel, ()):
            p_alt = decidir[pierna.partido_id]((alt,))
            if p_alt is None:                                                     # las casas no dan para saber la de esta alternativa
                continue
            nueva = [dataclasses.replace(x[1], selecciones=(alt,)) if j == i else x[1] for j, x in enumerate(piernas)]
            rr = _conjunta(nueva, decidir, sampler, cfg_v3, semilla)
            out.append({"tipo": "bajar", "partido_id": fila["partido_id"], "partido": fila["partido"], "de": sel, "a": alt, "de_etiqueta": ETIQ.get(sel, sel), "a_etiqueta": ETIQ.get(alt, alt),
                        "p_pierna_antes": fila["p_mostrar"], "p_pierna_despues": p_alt, "cuota_justa_nueva": cuota_justa(p_alt),
                        "p_conservadora_despues": rr.p_conservadora, "sube_x": rr.p_conservadora / base.p_conservadora})
    for x in sin:
        if x.get("sube_x"):
            out.append({"tipo": "quitar", "partido": x["partido"], "p_conservadora_despues": x["p_conservadora"], "sube_x": x["sube_x"]})
    out = [o for o in out if o["sube_x"] and o["sube_x"] > 1.0]
    out.sort(key=lambda o: -o["sube_x"])
    return out[:MAX_SUGERENCIAS]


def _exigir_posible(p: float, base: dict) -> None:
    if p <= 0:
        raise ErrorBoleto(f"{base['partido']}: estas selecciones no pueden cumplirse a la vez. Corrígelas o quita el partido.")


def analizar(conn, cfg: dict, cfg_v3: dict, ahora: datetime, legs: list[dict], *, cuota_total: float | None = None, monto: float | None = None,
             semilla: int | None = None) -> dict:
    """`legs`: [{partido_id, seleccion, cuota?, texto?}]; `texto` es el que dio `resolver`, que dice cuántas filas trae el boleto.
    Devuelve la tabla por pierna, la conjunta del boleto y lo que cambia al quitar cada partido."""
    from golmodel.integracion import benchmark as bm
    from golmodel.integracion import candidatas as cd
    perfil = perfil_activo()
    if not legs:
        raise ErrorBoleto("No hay selecciones que analizar.")
    por_partido: dict[int, list[dict]] = {}
    for g in legs:
        if g.get("seleccion") not in CONDICIONES and g.get("seleccion") not in EXTRA_OU:
            raise ErrorBoleto("Hay una selección fuera del catálogo.")
        if g["seleccion"] in PUSH:                           # si queda justo en la línea la casa devuelve la apuesta: ni gana ni pierde, y la conjunta no lo cubre (igual que en los tickets)
            raise ErrorBoleto("El hándicap de línea entera (±1.0) no entra al análisis: si el partido queda justo en la línea, la casa devuelve la apuesta. Quítalo del boleto.")
        lst = por_partido.setdefault(int(g["partido_id"]), [])
        if g["seleccion"] not in {x["seleccion"] for x in lst}:
            lst.append(g)
    cuota_total = float(cuota_total) if cuota_total and float(cuota_total) > 1.0 else None
    version = bm.resolver_version(conn, ahora, cfg_v3)
    sampler = inc.FactorSamplerJerarquico(sigma_g=float(version.sigma_g), sigma_liga=version.sigma_liga)
    semilla = int(ahora.strftime("%Y%m%d")) if semilla is None else int(semilla)
    filas, piernas, avisos = [], [], []
    ind: list[tuple[dict, Callable]] = []                # (fila, su p de decisión) de los partidos que van por el bloque independiente
    decidir: dict[int, Callable] = {}                    # partido -> p de decisión de unas selecciones suyas (None: no se sabe)
    origen_de: dict[int, Callable] = {}                  # partido -> de dónde sale esa p
    pesos_de: dict[int, tuple[float, float]] = {}        # partido -> historial efectivo de sus dos equipos
    viejas = repo.con_prediccion_vieja(conn, ahora)
    sin_matriz: list[str] = []                           # partidos con p de decisión, pero sin λ de mercado
    for pid, gs in por_partido.items():
        p = conn.execute("""SELECT p.*, l.codigo AS liga, l.solo_mercado, el.nombre AS local, ev.nombre AS visitante FROM partidos p JOIN ligas l ON l.id = p.liga_id
                            JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id WHERE p.id = %s""", (pid,)).fetchone()
        if p is None:
            raise ErrorBoleto("Un partido del boleto no existe.")
        if len(gs) > MAX_SGP:
            raise ErrorBoleto(f"{p['local']} vs {p['visitante']}: máximo {MAX_SGP} selecciones por partido.")
        base = {"partido_id": pid, "partido": f"{p['local']} vs {p['visitante']}", "liga": p["liga"], "selecciones": [g["seleccion"] for g in gs]}
        cuotas = [g.get("cuota") for g in gs if g.get("cuota")]
        base["cuota"] = float(np.prod(cuotas)) if len(cuotas) == len(gs) else None
        if p["estado"] != "programado" or p["inicio"] <= ahora:
            filas.append({**base, "estado": "ya_empezo", "motivo": "El partido ya empezó o terminó.", "p_modelo": None, "p_mostrar": None})
            continue
        # Un partido de una competición SOLO MERCADO o con una línea fuera del catálogo V3 (0.5 / 4.5) NO entra a la conjunta calibrada del motor V3:
        # se evalúa aparte con la p de decisión del propio partido y se multiplica SUPONIENDO independencia.
        solo_mercado = bool(p["solo_mercado"])
        independiente = solo_mercado or any(s in EXTRA_OU for s in base["selecciones"])
        pred, pesos = _prediccion_leg(conn, p, ahora)
        if pred is None or not (independiente or all(pesos.get(i, 0) > 0 for i in (p["local_id"], p["visitante_id"]))):
            motivo = ("Competición solo mercado: todavía no hay cuotas suficientes (1X2 y Más/Menos 2.5) para calcularla. Prueba «Actualizar solo cuotas»."
                      if solo_mercado else "Sin predicción del modelo para este partido (¿falta actualizar datos?)")
            filas.append({**base, "estado": "sin_modelo", "motivo": motivo, "p_modelo": None, "p_mostrar": None})
            continue
        if pid in viejas:
            filas.append({**base, "estado": "prediccion_vieja", "p_modelo": None, "p_mostrar": None,
                          "motivo": f"El último recálculo no pudo con este partido: su predicción es de {hace(ahora - pred['creada_en'])} y no se usa para calcular tu boleto."})
            continue
        # Selecciones nacionales con modelo propio: la matriz guardada es la de las λ ya mezcladas; la del modelo sale de sus λ. De aquí toma el Diario su rótulo.
        propio = (pred["cr_scores"] or {}).get("_selecciones")
        m = matriz_marcadores(*propio["lambda_modelo"], pred["rho"]).p if propio else cd._matriz_decision(pred)
        p_mod = _p_codigos(m, base["selecciones"])
        _exigir_posible(p_mod, base)
        rows = {r["seleccion"]: r for r in conn.execute("SELECT * FROM predicciones_seleccion WHERE prediccion_id = %s", (pred["id"],))}
        propia = rows.get(base["selecciones"][0]) if len(base["selecciones"]) == 1 else None
        p_mk = propia["p_mercado"] if propia else None
        lam = (pred["lambda_mercado_local"], pred["lambda_mercado_visitante"])
        m_mk = None if None in lam else matriz_marcadores(*lam, pred["rho"]).p
        if p_mk is None and m_mk is not None:
            p_mk = _p_codigos(m_mk, base["selecciones"])
        alpha_extra = propio["alpha"] if propio else cfg["mercado"]["alpha_por_defecto"]
        p_de = partial(_p_de_decision, sels=rows, m=m, m_mercado=m_mk, cfg=cfg, alpha_extra=alpha_extra)
        origen_de[pid] = partial(_origen, sels=rows, cfg=cfg, alpha_extra=alpha_extra)
        p_show = p_de(base["selecciones"])
        if p_show is None:
            filas.append({**base, "estado": "sin_mercado", "p_modelo": p_mod, "p_mostrar": None,
                          "motivo": "Las cuotas de las casas no alcanzan para saber esta probabilidad, y la del modelo sola no se usa para apostar. Prueba «Actualizar solo cuotas»."})
            continue
        fila = {**base, "estado": "ok", "motivo": "", "p_modelo": None if solo_mercado else p_mod, "p_mercado": p_mk, "p_mostrar": p_show,
                "cuota_justa": cuota_justa(p_show), **origen_de[pid](base["selecciones"])}
        filas.append(fila)
        if independiente:
            mezcla = propio["fuente"] if propio and propio["alpha"] > 0 else None
            pesos_extra = fila["origen_texto"] if not solo_mercado and " · modelo " in fila["origen_texto"] else None
            fila.update(bloque="independiente", fuente=mezcla or pesos_extra,
                        nota=(f"Selecciones nacionales: probabilidad mezclada, {mezcla}." if mezcla
                              else "Solo mercado: probabilidad de las casas (sin margen), sin modelo propio." if solo_mercado
                              else f"Línea fuera del catálogo del motor V3: probabilidad mezclada, {pesos_extra}." if pesos_extra
                              else "Línea fuera del catálogo del motor V3: probabilidad sacada de las cuotas de las casas (sin margen).") + " Se multiplica suponiendo independencia.")
            ind.append((fila, p_de))
            continue
        decidir[pid] = p_de
        if m_mk is None:
            sin_matriz.append(base["partido"])
            lam = (pred["lambda_local"], pred["lambda_visitante"])
        piernas.append((fila, dep.Pierna(pid, p["liga"], float(lam[0]), float(lam[1]), float(pred["rho"]), tuple(base["selecciones"]),
                                         *(dv2.segun(cfg_v3).tau(version.c_global, pesos[p[k]], cfg_v3) for k in ("local_id", "visitante_id")))))
        pesos_de[pid] = (pesos[p["local_id"]], pesos[p["visitante_id"]])
    # El EV solo es correcto si la CUOTA corresponde a las MISMAS selecciones que la probabilidad. La cuota total del boleto cubre todas sus filas:
    # si alguna quedó fuera del cálculo (o va por otro bloque), se usa el producto de las cuotas incluidas; si no se puede saber, no hay EV.
    faltan = [f for f in filas if f["estado"] != "ok"]
    fuera = _filas_fuera(legs)
    es_todo = not faltan and not fuera
    filas_v3 = [x[0] for x in piernas]
    filas_ok = filas_v3 + [x[0] for x in ind]
    cuota_boleto, boleto_parcial = _cuota_para(filas_ok, cuota_total, es_todo=es_todo)               # V3 + bloque independiente
    cuota_v3, v3_parcial = _cuota_para(filas_v3, cuota_total, es_todo=es_todo and not ind)           # solo los partidos del motor V3
    resultado = None
    if piernas:
        r, sl = _conjunta([x[1] for x in piernas], decidir, sampler, cfg_v3, semilla), version.sigma_liga
        minima = cuota_minima(r.p_conservadora, 0.0, perfil=perfil)               # la que tiene que pagar la casa para no perder, ya con impuestos
        resultado = {"n_partidos": len(piernas), "p_media": r.p_media, "p_conservadora": r.p_conservadora, "p_independencia": r.p_independencia, "lift": r.lift_dependencia, "ic": list(r.ic),
                     "dependencia_medida": version.sigma_g > 0 or any((sl.get(x.liga, 0.0) if isinstance(sl, dict) else sl) > 0 for _, x in piernas),      # con σ = 0 el lift no mide dependencia
                     "cuota_justa_conservadora": minima, **cuota_min_mostrada(minima)}      # `cuota_justa_conservadora`: la misma, para la PWA anterior
        if cuota_v3:
            ev_cons = ev_neto(r.p_conservadora, cuota_v3, perfil)
            stake, motivo = _stake_referencia(r.p_conservadora, ev_cons, cuota_v3, cfg_v3, perfil, completo=es_todo and not ind, sin_matriz=sin_matriz,
                                              es_del_mercado=all(f["p_mercado"] is not None and math.isclose(f["p_mostrar"], f["p_mercado"]) for f in filas_v3))
            resultado.update({"cuota_total": cuota_v3, "cuota_parcial": v3_parcial, "ev_media": ev_neto(r.p_media, cuota_v3, perfil), "ev_conservador": ev_cons,
                              "stake_referencia_u": stake, "stake_motivo": motivo})
            if monto:
                resultado["monto"] = float(monto)
        if not dv2.activa(cfg_v3):
            _comparar_ancho(conn, ahora, [x[1] for x in piernas], pesos_de, decidir, version, cfg_v3, semilla, r)
        if len(piernas) > 1:
            sin = []
            for i, (fila, _) in enumerate(piernas):
                resto = [x[1] for j, x in enumerate(piernas) if j != i]
                rr = _conjunta(resto, decidir, sampler, cfg_v3, semilla)
                item = {"partido": fila["partido"], "p_media": rr.p_media, "p_conservadora": rr.p_conservadora, "sube_x": rr.p_conservadora / r.p_conservadora if r.p_conservadora > 0 else None}
                if cuota_v3 and fila.get("cuota"):
                    c2 = cuota_v3 / fila["cuota"]
                    item.update({"cuota": c2, "ev_conservador": ev_neto(rr.p_conservadora, c2, perfil)}) if c2 > 1.0 else None
                sin.append(item)
            resultado["sin_cada_partido"] = sin
        resultado["sugerencias"] = _sugerencias(piernas, decidir, r, resultado.get("sin_cada_partido") or [], sampler, cfg_v3, semilla)
    independiente, completo = _bloque_independiente(ind, resultado, cuota_boleto, boleto_parcial, perfil=perfil)
    for s in (s for b in (resultado, independiente) if b for s in b["sugerencias"] if s["tipo"] == "bajar"):
        s.update(origen_de[s["partido_id"]]((s["a"],)))
    if faltan:
        avisos.append(f"{len(faltan)} partido(s) NO entran al cálculo (sin predicción o con una anterior, sin cuotas de las casas o ya empezaron): el resultado es del resto, no del boleto completo.")
    if fuera:
        avisos.append(f"{fuera} selección(es) de tu boleto NO se incluyeron: el resultado es del resto, no del boleto completo.")
        if completo:
            completo["supuesto"] = f"No incluye {fuera} selección(es) de tu boleto. {completo['supuesto']}"
    if cuota_total and (boleto_parcial and cuota_boleto or v3_parcial and cuota_v3):
        avisos.append("El EV se calcula con el producto de las cuotas de los partidos que SÍ entraron a cada cálculo, no con la cuota total del boleto "
                      "(esa cubre también partidos que quedaron fuera o que van por otro bloque).")
    con_cuota = all(f["cuota"] for f in filas_ok)
    if cuota_total and filas_ok and (cuota_boleto is None or (piernas and cuota_v3 is None)):
        avisos.append("Una parte del boleto lleva varias selecciones de un mismo partido: la casa paga por ellas menos que el producto de sus cuotas, así que esa parte no tiene EV."
                      if con_cuota else
                      "Falta la cuota de algún partido: no se puede calcular el EV de esa parte sin mezclar partidos que no corresponden. Captura la cuota de cada selección.")
    if cuota_total and filas_ok and es_todo and con_cuota and cuota_total > (producto := float(np.prod([f["cuota"] for f in filas_ok]))) * (1 + TOLERANCIA_PRODUCTO):
        avisos.append(f"⚠ La cuota total ({cuota_total:.2f}) es más alta que el producto de las cuotas de tus selecciones ({producto:.2f}). Solo es correcta si tu casa agregó un bono: "
                      "si falta una fila o el total está mal escrito, el EV sale inflado. Compáralo con tu boleto antes de decidir.")
    if filas_ok:
        avisos.append("El EV, la cuota mínima y la referencia de stake ya descuentan los impuestos, una sola vez sobre el pago del boleto. "
                      "La cuota justa de cada selección va antes de impuestos.")
    if independiente:
        avisos.append(f"{independiente['n_partidos']} partido(s) son de competiciones solo mercado o de líneas que el motor V3 no cubre: se calculan aparte y se multiplican "
                      "SUPONIENDO que son independientes entre sí y de los demás (sin modelo de dependencia ni calibración). Es una aproximación, menos confiable que la conjunta del motor V3.")
    if version.calibrado_con != "oos_real":
        avisos.append("Calibración PROVISIONAL (sin validar con datos reales): tómalo con más reserva.")
    avisos.append("El modelo no sabe de motivación ni de rotaciones (equipos ya clasificados, partidos sin nada en juego, descanso por otra competición). El mercado sí las suele reflejar cuando se conocen: ante la duda, revisa alineaciones y noticias antes de apostar.")
    avisos.append("La probabilidad conservadora es un escenario pesimista, no validado. Ninguna apuesta es segura; esto es análisis estadístico, no una garantía.")
    return {"piernas": filas, "conjunta": resultado, "independiente": independiente, "completo": completo, "avisos": avisos, "calibrado_con": version.calibrado_con,
            "n_draws": int(cfg_v3["dependencia"]["n_draws"]), "dia": ahora.date().isoformat()}
