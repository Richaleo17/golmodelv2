"""Elección de competiciones SOLO-MERCADO (sin histórico ni modelo propio) entre los deportes que ofrece The Odds API.

Regla (decisión 2026-11-10): las competiciones femeniles (`femeniles` en config) se incluyen por reglas de TOKENS sobre la clave del deporte, aunque la
config excluya `women`. NO se inventan claves: si The Odds API no ofrece la competición, simplemente no aparece (ni partidos ni cuotas). Como el resto de
las competiciones solo-mercado, no tienen histórico ni modelo: el sistema no genera picks ni tickets V3 para ellas y quedan fuera del ajuste de calibración.
"""
from __future__ import annotations

from datetime import date

from golmodel.ingesta.tipos import LIGAS_FEMENILES, es_nombre_femenil

TOKENS_FEMENIL = ("women", "womens", "femenil")

# De qué países (`ligas.pais`) son los clubes que juegan cada competición, por el principio de su clave en The Odds API. El mismo nombre puede ser de
# otro club en otro país («Nacional», «Guadalajara», «Athletic Club»). Una competición que no está aquí no une a nadie con un club de liga.
_EUROPA = frozenset(("Inglaterra", "España", "Italia", "Francia", "Alemania", "Países Bajos", "Bélgica", "Portugal"))
_NORTE = frozenset(("México", "EE. UU."))
PAISES_CLUBES = {
    "soccer_uefa_champs": _EUROPA, "soccer_uefa_europa": _EUROPA, "soccer_uefa_conf": _EUROPA,
    "soccer_conmebol_copa_libertadores": frozenset(("Brasil",)), "soccer_conmebol_copa_sudamericana": frozenset(("Brasil",)),
    "soccer_concacaf_leagues_cup": _NORTE, "soccer_concacaf_champions": _NORTE, "soccer_fifa_club_world_cup": _EUROPA | _NORTE | {"Brasil"},
    **{clave: frozenset((pais,)) for clave, pais in (
        ("soccer_epl", "Inglaterra"), ("soccer_efl_", "Inglaterra"), ("soccer_england_", "Inglaterra"), ("soccer_fa_cup", "Inglaterra"),
        ("soccer_spain_", "España"), ("soccer_italy_", "Italia"), ("soccer_france_", "Francia"), ("soccer_germany_", "Alemania"),
        ("soccer_netherlands_", "Países Bajos"), ("soccer_belgium_", "Bélgica"), ("soccer_portugal_", "Portugal"), ("soccer_mexico_", "México"),
        ("soccer_usa_", "EE. UU."), ("soccer_brazil_", "Brasil"), ("soccer_saudi_arabia_", "Arabia Saudí"), ("soccer_turkey_", "Turquía"),
        ("soccer_argentina_", "Argentina"))},
}


def es_femenil(competicion: str) -> bool:
    """¿Es de la rama femenil? `competicion`: el código de la liga («MXF», «MK:soccer_…») o su clave en The Odds API."""
    return competicion in LIGAS_FEMENILES or any(t in competicion.lower() for t in TOKENS_FEMENIL)


def paises_de(competicion: str) -> frozenset[str]:
    """Países de los clubes que la juegan. Vacío: es de selecciones o no se sabe."""
    clave = competicion.removeprefix("MK:")
    return next((paises for inicio, paises in PAISES_CLUBES.items() if clave.startswith(inicio)), frozenset())


def puede_jugar(equipo: dict, competicion: dict) -> bool:
    """¿El club de una liga (`nombre`, `pais`) puede ser el que esa competición (`codigo`, `pais`) llama igual? Solo si es de su rama y de un país que
    la juega."""
    paises = {competicion["pais"]} if competicion["pais"] else paises_de(competicion["codigo"])
    return es_nombre_femenil(equipo["nombre"]) == es_femenil(competicion["codigo"]) and equipo["pais"] in paises


def _coincide_femenil(clave: str, regla: dict) -> bool:
    """`todos`: lista de grupos; cada grupo es una lista de alternativas. Coincide si de CADA grupo aparece al menos una alternativa en la clave."""
    return all(any(t.lower() in clave for t in grupo) for grupo in regla["todos"])


def elegir_competiciones(deportes: list[dict], modeladas: set[str], cm: dict) -> list[dict]:
    pats = [x.lower() for x in cm["patrones"]]
    excl = [x.lower() for x in cm["excluir"]]
    femeniles = cm["femeniles"]
    elegidos = []
    fem_de: dict[str, bool] = {}
    for d in deportes:
        k = str(d["key"]).lower()
        if d["key"] in modeladas:
            continue
        es_fem = any(_coincide_femenil(k, r) for r in femeniles)
        fem_de[d["key"]] = es_fem
        excl_ef = [x for x in excl if x not in TOKENS_FEMENIL] if es_fem else excl     # una femenil elegida NO se excluye por ser femenil
        if (es_fem or any(x in k for x in pats)) and not any(x in k for x in excl_ef):
            elegidos.append(d)
    # Prioridad = orden de los patrones (Champions primero). Una femenil pedida por el responsable que NO case ningún patrón (p. ej. Liga MX Femenil)
    # tendría prioridad 99 y sería la primera en caerse con el tope de créditos: se le da la del primer patrón.
    elegidos.sort(key=lambda d: min((i for i, x in enumerate(pats) if x in d["key"].lower()), default=0 if fem_de.get(d["key"]) else 99))
    return elegidos


def compiten(clave: str, liga: str, copas: dict[str, list[dict]]) -> bool:
    """¿Es de los clubes de `liga` un partido de la competición solo-mercado `clave`? The Odds API usa el mismo nombre para el club femenil y para
    los homónimos de otro país: no es suyo si la competición es de la otra rama o si, según `copas` (config: crs.copas.ligas), solo la juegan
    clubes de otras ligas. Una competición que no está en ninguna lista sí cuenta."""
    if es_femenil(clave) != es_femenil(liga):
        return False
    juegan = {l for l, cs in copas.items() if any(clave.startswith(c["clave"]) for c in cs if "clave" in c)}
    return not juegan or liga in juegan or liga not in copas


def es_copa_de(clave: str, liga: str, copas: dict[str, list[dict]]) -> bool:
    """¿`clave` es una de las copas que `copas` (config: crs.copas.ligas) lista para `liga`, o su fase previa? Al revés que en `compiten`, una que no
    está en la lista no cuenta: es la misma lista con la que `copas_sin_seguir` decide si se siguen todas."""
    return es_femenil(clave) == es_femenil(liga) and any(clave.startswith(c["clave"]) for c in copas.get(liga, ()) if "clave" in c)


def copas_sin_seguir(liga: str, cfg: dict, dias: list[date], inactivas: set[str] = frozenset()) -> list[str]:
    """Por qué no se conocen todos los partidos de los clubes de `liga` en `dias`: las copas que juegan entonces y no entran al sistema.
    Vacío = se siguen todas. `inactivas`: claves de las competiciones apagadas en la base."""
    copas, cm = cfg["crs"]["copas"], cfg["competiciones_mercado"]
    if liga not in copas["ligas"]:
        return [f"sin lista de copas para {liga}"]
    if max(dias) > date.fromisoformat(copas["vigente_hasta"]):
        return [f"la lista de copas es de otra temporada (vigente_hasta: {copas['vigente_hasta']})"]
    claves = [{"key": c["clave"]} for c in copas["ligas"][liga] if "clave" in c]
    seguidas = {d["key"] for d in elegir_competiciones(claves, set(), cm)} - set(inactivas) if cm["activo"] else set()
    meses = {d.month for d in dias}
    return [c["nombre"] for c in copas["ligas"][liga]
            if (c["clave"] not in seguidas if "clave" in c else "meses" not in c or meses & set(c["meses"]))]


def diagnostico(deportes: list[dict], modeladas: set[str], cm: dict) -> dict:
    """Qué ofrece The Odds API frente a las reglas del proyecto (sin gastar créditos: solo usa la lista de deportes).
    Sirve para saber CON CERTEZA si una competición (p. ej. Liga MX Femenil) existe y cómo se llama su clave, en vez de adivinarla."""
    def _ficha(d):
        return {"key": d["key"], "title": d.get("title") or d["key"]}
    claves = lambda d: str(d["key"]).lower()                                                       # noqa: E731
    elegidas = elegir_competiciones(deportes, modeladas, cm)
    reglas = []
    for r in cm["femeniles"]:
        hallazgos = [_ficha(d) for d in deportes if _coincide_femenil(claves(d), r)]
        reglas.append({"nombre": r.get("nombre", "?"), "ofrecida": bool(hallazgos), "coincide": hallazgos})
    return {"total_futbol_activo": len(deportes), "elegidas": [_ficha(d) for d in elegidas],
            "femeniles_ofrecidas": [_ficha(d) for d in deportes if any(t in claves(d) for t in TOKENS_FEMENIL)],
            "mexico": [_ficha(d) for d in deportes if any(t in claves(d) for t in ("mexic", "ligamx", "liga_mx"))],
            "reglas_femeniles": reglas}
