"""Catálogo de equipos y emparejado por ABREVIATURAS (las casas, p. ej. Draftea, escriben «CHE», «MCI», «RMA»).

El catálogo ya existe en la base: `equipos` (nombre canónico) + `equipo_alias` (cómo lo llama cada API: football-data, API-Football,
The Odds API… y alias manuales). Este módulo NO crea tablas nuevas: solo
  * lista ese catálogo con sus alias y las abreviaturas plausibles de cada equipo, y
  * resuelve un par de abreviaturas («CHE - HAC») contra los partidos PROGRAMADOS, con una regla de seguridad:
    el par solo se acepta si entre los partidos de esos días hay UNO solo donde ambos equipos encajan.
    Si hay varios o ninguno, NO se adivina: se devuelven las opciones para que la persona elija.

Las abreviaturas se DERIVAN del nombre (no se inventa ninguna lista de la casa). Una abreviatura que no se pueda derivar
(p. ej. «BHA» para Brighton) se resuelve agregándola como alias manual (`agregar_alias`) o por el nombre completo que lea Anthropic.
"""
from __future__ import annotations

import re
import unicodedata

import psycopg

from golmodel import db
from golmodel.ingesta.normalizacion import RamaDistinta, cerrar_pendiente, clave, corregir_alias, crear_alias, crear_equipo
from golmodel.ingesta.tipos import es_nombre_femenil
from golmodel.servicios import captura, selecciones

# Palabras que no aportan a una abreviatura («FC», «CF», «AFC»…).
RUIDO = {"fc", "cf", "afc", "sc", "ac", "as", "cd", "ud", "rc", "ca", "de", "del", "la", "el", "los", "las", "club", "the", "women", "femenil", "w",
         "and", "of", "republic", "rep"}                          # «Bosnia and Herzegovina» no debe dar «AND» (Andorra) ni «Czech Republic» «REP»
MAX_OPCIONES = 4


def _limpio(t: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFD", str(t or "").lower()) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def codigos_de(nombre: str) -> set[str]:
    """Abreviaturas de 3 letras (MAYÚSCULAS) plausibles de un nombre. «Man City» → {MAN, CIT, MCI, MC…}; «Chelsea» → {CHE}."""
    oficiales = selecciones.codigos(nombre)
    if oficiales:                                                     # selección nacional: SOLO sus códigos («Spain» → ESP; «Germany» → GER/ALE). Los derivados
        return set(oficiales)                                         # chocarían entre países: «NOR» de «Northern Ireland» es el código de Noruega.
    toks = [t for t in _limpio(nombre).split() if t]
    util = [t for t in toks if t not in RUIDO] or toks
    out: set[str] = set()
    if not util:
        return out
    pegado = "".join(util)
    if len(pegado) >= 3:
        out.add(pegado[:3].upper())                                   # CHE (Chelsea) · MAN (Man City)
    for t in util:
        if len(t) >= 3:
            out.add(t[:3].upper())                                    # cada palabra: MAN, CIT
    if len(util) >= 2:
        out.add((util[0][0] + util[-1][:2]).upper())                  # MCI (Man City) · RMA (Real Madrid) · MUN (Man United)
        if len(util) >= 3:
            out.add("".join(t[0] for t in util[:3]).upper())          # PSG (Paris Saint Germain)
    return {c for c in out if len(c) == 3 and c.isalnum()}


def es_abreviatura(texto: str) -> bool:
    """Una sola palabra de 2 a 4 letras («CHE», «MCI», «PSG»)."""
    t = str(texto or "").strip()
    return bool(re.fullmatch(r"[A-Za-zÁÉÍÓÚÑáéíóúñ]{2,4}\.?", t))


def encaja(texto: str, nombres: set[str]) -> float:
    """Qué tan bien encaja `texto` con un equipo (todos sus nombres y alias). 0 si no encaja.
    · Texto normal (nombre completo o parcial): el puntaje de nombres de siempre (≥ 0.80).
    · Texto corto de una sola palabra (2-4 letras: «CHE», «AND», «Roma»): reglas ESTRICTAS, sin parecido difuso —
      1.0 si es idéntico a un nombre/alias (con o sin «FC», «AS»…); 0.85 si es un código del equipo o una palabra completa de su nombre.
      (El parecido difuso daba falsos positivos: «AND» de Andorra encajaba con «Bosnia and Herzegovina» por la palabra «and».)"""
    if not es_abreviatura(texto):
        base = captura.puntaje(texto, nombres)
        return base if base >= captura.MIN_PUNTAJE else 0.0
    t = _limpio(texto).replace(" ", "")
    mejor = 0.0
    for n in nombres:
        ln = _limpio(n)
        palabras = [x for x in ln.split() if x not in RUIDO]
        if t == ln.replace(" ", "") or (palabras and t == "".join(palabras)):
            return 1.0                                                 # «Roma» = «AS Roma»; alias manual «BHA»
        if t.upper() in codigos_de(n) or (len(t) >= 3 and t in palabras and not selecciones.codigos(n)):
            mejor = 0.85                                               # código, o palabra completa del nombre de un club («City» en «Man City»)
    return mejor


def emparejar_flexible(local: str, visitante: str, partidos: list[dict], nombres: dict[int, set[str]]) -> tuple[dict | None, str, list[dict]]:
    """(partido | None, motivo, opciones). Acepta nombres completos, parciales o abreviaturas, en cualquier mezcla.
    Regla de seguridad: SOLO si hay un único partido donde ambos equipos encajan en el orden local-visitante."""
    cand: list[tuple[float, dict]] = []
    inv = 0
    for p in partidos:
        sl, sv = encaja(local, nombres[p["local_id"]]), encaja(visitante, nombres[p["visitante_id"]])
        if sl and sv:
            cand.append((sl + sv, p))
        elif encaja(local, nombres[p["visitante_id"]]) and encaja(visitante, nombres[p["local_id"]]):
            inv += 1
    if len(cand) == 1:
        return cand[0][1], "", []
    if not cand:
        if inv:
            return None, "Orden invertido: en tu casa el equipo LOCAL va primero (el de la izquierda).", []
        return None, f"No encontré «{local} - {visitante}» entre los partidos programados de los próximos días.", []
    cand.sort(key=lambda x: -x[0])
    if cand[0][0] - cand[1][0] >= 0.10:                                # uno encaja claramente mejor (p. ej. nombre completo vs. abreviatura)
        return cand[0][1], "", []
    opciones = [{"partido_id": p["id"], "partido": f"{p['local']} vs {p['visitante']}", "liga": p["liga"]} for _, p in cand[:MAX_OPCIONES]]
    return None, "Ambiguo: la abreviatura encaja con varios partidos (" + "; ".join(o["partido"] for o in opciones) + "). Elige el correcto.", opciones


# ------------------------------------------------------------------ catálogo (lectura y alias manuales)
def listar(conn, *, q: str = "", limite: int = 60) -> list[dict]:
    """Equipos con sus alias por fuente (o por liga, los que solo valen en una), sus ligas y sus abreviaturas derivadas. `q` filtra por nombre, alias o abreviatura."""
    limite = max(1, min(int(limite), 200))
    filas = conn.execute("""
        SELECT e.id, e.nombre, e.pais,
               coalesce(array_agg(DISTINCT l.codigo) FILTER (WHERE l.codigo IS NOT NULL), '{}') AS ligas
        FROM equipos e
        LEFT JOIN partidos p ON p.local_id = e.id OR p.visitante_id = e.id
        LEFT JOIN ligas l ON l.id = p.liga_id
        GROUP BY e.id ORDER BY e.nombre""").fetchall()
    alias: dict[int, dict[str, list[str]]] = {}
    for r in conn.execute("""SELECT a.equipo_id, coalesce(a.fuente, l.codigo) AS origen, a.nombre_externo FROM equipo_alias a
                             LEFT JOIN ligas l ON l.id = a.liga_id ORDER BY a.fuente, l.codigo, a.nombre_externo"""):
        alias.setdefault(r["equipo_id"], {}).setdefault(r["origen"], []).append(r["nombre_externo"])
    qn = _limpio(q)
    qc = str(q or "").strip().upper()
    out = []
    for f in filas:
        nombres = {f["nombre"]} | {n for lst in alias.get(f["id"], {}).values() for n in lst}
        codigos = sorted(set().union(*(codigos_de(n) for n in nombres)))
        if qn and not (any(qn in _limpio(n) for n in nombres) or (len(qc) == 3 and qc in codigos)):
            continue
        out.append({"id": f["id"], "nombre": f["nombre"], "pais": f["pais"], "ligas": sorted(f["ligas"]),
                    "alias": alias.get(f["id"], {}), "abreviaturas": codigos})
        if len(out) >= limite:
            break
    return out


class ErrorCatalogo(Exception):
    def __init__(self, mensaje: str, codigo: int = 422):
        super().__init__(mensaje)
        self.codigo = codigo


def pendientes(conn) -> list[dict]:
    """Nombres externos que nadie ha dicho de qué equipo son. `liga_sin_historico`: en esa liga todavía no se puede crear un equipo."""
    return conn.execute("""SELECT a.*, l.codigo AS liga, e.nombre AS sugerencia,
                                  NOT EXISTS (SELECT 1 FROM partidos p WHERE p.liga_id = a.liga_id
                                              AND p.estado = 'finalizado') AS liga_sin_historico
                           FROM alias_pendientes a
                           JOIN ligas l ON l.id = a.liga_id LEFT JOIN equipos e ON e.id = a.sugerencia_id
                           WHERE NOT a.resuelto ORDER BY l.codigo, a.veces DESC""").fetchall()


def resolver_alias(conn, pendiente_id: int, equipo_id: int | None, crear_nuevo: bool) -> dict:
    """Una persona dice de qué equipo es un nombre pendiente: uno que ya existe (`equipo_id`) o uno nuevo (`crear_nuevo`, p. ej. un ascendido).
    Devuelve cómo estaba (`antes`) y cómo quedó (`despues`): `solo_en_liga` si el alias vale solo en ella, `equipo_fundido` si juntó a un duplicado."""
    a = conn.execute("""SELECT a.*, l.codigo, l.pais, l.solo_mercado FROM alias_pendientes a JOIN ligas l ON l.id = a.liga_id
                        WHERE a.id = %s FOR UPDATE OF a""", (pendiente_id,)).fetchone()
    if a is None:
        raise ErrorCatalogo("alias no encontrado", 404)
    if (equipo_id is None) == (not crear_nuevo):
        raise ErrorCatalogo("indica equipo_id o crear_nuevo, no ambos")
    if crear_nuevo:
        if not conn.execute("SELECT 1 FROM partidos WHERE liga_id = %s AND estado = 'finalizado' LIMIT 1", (a["liga_id"],)).fetchone():
            raise ErrorCatalogo("Esta liga aún no tiene histórico cargado: carga el histórico primero (crear el equipo ahora lo duplicaría).", 409)
        equipo_id = crear_equipo(conn, a["nombre_externo"], a["pais"])
        if equipo_id is None:
            raise ErrorCatalogo(f"Ya existe el equipo «{a['nombre_externo']}» en ese país: elígelo en lugar de crearlo.", 409)
    try:
        c = corregir_alias(conn, equipo_id, a["fuente"], a["nombre_externo"],
                           {"id": a["liga_id"], "codigo": a["codigo"], "pais": a["pais"], "solo_mercado": a["solo_mercado"]})
    except psycopg.errors.ForeignKeyViolation:
        raise ErrorCatalogo("Ese equipo no existe.", 404)
    except RamaDistinta as e:
        raise ErrorCatalogo(str(e))
    except db.Ocupado:
        raise ErrorCatalogo("Hay una actualización en curso y este nombre junta dos equipos. Inténtalo de nuevo cuando termine.", 409)
    cerrar_pendiente(conn, pendiente_id)
    return {"antes": {"equipo_id": c["equipo_id"], "resuelto": a["resuelto"]},
            "despues": {"equipo_id": equipo_id, "equipo_nuevo": crear_nuevo, "fuente": a["fuente"], "nombre_externo": a["nombre_externo"],
                        **{k: c[k] for k in ("solo_en_liga", "equipo_fundido") if c[k] is not None}}}


def agregar_alias(conn, equipo_id: int, alias: str) -> dict:
    """Alias MANUAL (fuente 'manual') para un equipo: sirve para abreviaturas que no se derivan del nombre («BHA» → Brighton).
    Un alias solo puede pertenecer a UN equipo: si ya es de otro, se rechaza diciendo de cuál. Cuentan sus alias de cualquier fuente y su nombre,
    sin mirar mayúsculas, acentos ni siglas de club (la clave con la que se emparejan los nombres)."""
    alias = " ".join(str(alias or "").split())
    if not (2 <= len(alias) <= 60):
        raise ErrorCatalogo("El alias debe tener entre 2 y 60 caracteres.")
    eq = conn.execute("SELECT id, nombre FROM equipos WHERE id = %s", (equipo_id,)).fetchone()
    if eq is None:
        raise ErrorCatalogo("Ese equipo no existe.", 404)
    previo = conn.execute("""SELECT e.id, e.nombre FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id
                             WHERE a.fuente = 'manual' AND a.nombre_externo = %s""", (alias,)).fetchone()
    if previo is not None:
        if previo["id"] == eq["id"]:
            return {"equipo_id": eq["id"], "equipo": eq["nombre"], "alias": alias, "nuevo": False}
        raise ErrorCatalogo(f"«{alias}» ya es alias de «{previo['nombre']}». Un alias no puede apuntar a dos equipos.", 409)
    if es_nombre_femenil(alias) and not es_nombre_femenil(eq["nombre"]):
        raise ErrorCatalogo(f"«{alias}» es un nombre femenil y «{eq['nombre']}» es el club varonil: son dos equipos.")
    k = clave(alias)
    iguales = [r for r in conn.execute("""SELECT id, nombre, nombre AS texto FROM equipos UNION ALL
                                          SELECT e.id, e.nombre, a.nombre_externo FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id""")
               if clave(r["texto"]) == k]
    if iguales and eq["id"] not in {r["id"] for r in iguales}:                     # si ya era suyo no hay nada que quitarle a otro
        raise ErrorCatalogo(f"«{alias}» ya es de «{iguales[0]['nombre']}» (allí se escribe «{iguales[0]['texto']}»). "
                            "Un alias no puede apuntar a dos equipos.", 409)
    crear_alias(conn, eq["id"], fuente="manual", nombre=alias)
    return {"equipo_id": eq["id"], "equipo": eq["nombre"], "alias": alias, "nuevo": True}
