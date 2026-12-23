"""Corrección única de los catálogos ya guardados. Tres cosas:

1. Partidos de una competición femenil «solo mercado» guardados con el club varonil: pasan al club femenil. El varonil conserva lo suyo.
2. Partidos guardados con otro club por un nombre mal unido (`DE_OTRO_CLUB`, y lo que se diga con --es-de).
3. Clubes repetidos en dos equipos (`MISMO_CLUB`): se funden en el de siempre.

    python scripts/corregir_catalogo.py                      # simula: muestra la lista completa y su huella, sin guardar
    python scripts/corregir_catalogo.py --aplicar HUELLA     # guarda esa lista, y solo esa

Una fusión no se deshace: respaldo primero (`scripts/respaldar.py`), leer la lista y aplicar con su huella. Si algo de la lista cambió desde que se
mostró, aunque sea una cuota, no guarda nada y hay que simular otra vez. Todo entra en una transacción, no corre a la vez que una actualización y
queda en la bitácora con los equipos que tenía cada partido. Repetirlo no cambia nada.

Encuentra todo por su nombre y su liga, nunca por id: sirve en cualquier copia de la base. No toca cuotas, predicciones, picks ni parámetros de un
modelo ya usado; por esos parámetros, algunos equipos fundidos se quedan vacíos en vez de borrarse. Lo que no cuadra no se corrige: sale en «Sin tocar».

Una respuesta dada con --es-de se puede cambiar, también después de guardarla: cada corrida la muestra en «Ya lo contestaste» con las líneas que hacen
falta. Los `--es-de` de una orden se miran juntos, sin importar el orden: dos clubes pueden intercambiar sus partidos.
"""
from __future__ import annotations

import argparse
import hashlib
import shlex
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cerrar_pendientes_solo_mercado import destino  # noqa: E402
from golmodel import db, migraciones, repositorio as repo, usuarios  # noqa: E402
from golmodel.ingesta import normalizacion as nz  # noqa: E402
from golmodel.ingesta.competiciones import es_femenil  # noqa: E402
from golmodel.ingesta.tipos import es_nombre_femenil, nombre_femenil  # noqa: E402

# (liga, equipo que se queda, equipo que se va). Solo clubes que constan como el mismo. Parecerse no basta: Athletic Club (MG), Botafogo-SP, Grêmio
# Novorizontino, Celta Fortuna, Real Sociedad B y Villanueva Atletico son otros clubes. América Mineiro es America MG, no Atlético-MG.
MISMO_CLUB = (
    ("MXF", "Monterrey Femenil", "C.F. Monterrey Femenil"),
    ("MXF", "Pachuca Femenil", "C.F. Pachuca Femenil"),
    ("MXF", "Guadalajara Femenil", "C.D. Guadalajara Femenil"),
    ("MXF", "Toluca Femenil", "Deportivo Toluca F.C. Femenil"),
    ("MXF", "Pumas UNAM Femenil", "Club Universidad Nacional Femenil"),
    ("MXF", "Pumas UNAM Femenil", "Pumas Femenil"),
    ("BR1", "Palmeiras", "Palmeiras-SP"),
    ("BR1", "America MG", "América Mineiro"),
    ("BR1", "Atletico GO", "Atletico Goianiense"),
    ("BEL", "Oud-Heverlee Leuven", "Leuven"),
    ("EPL", "Norwich", "Norwich City"),
    ("EPL", "West Ham", "West Ham United"),
    ("EPL", "Wolves", "Wolverhampton Wanderers"),
    ("SA", "Verona", "Hellas Verona"),
    ("BUN", "Bielefeld", "Arminia Bielefeld"),
    ("BUN", "Bochum", "VfL Bochum"),
    ("BUN", "Darmstadt", "SV Darmstadt 98"),
    ("BUN", "Heidenheim", "1. FC Heidenheim"),
    ("BUN", "Hertha", "Hertha Berlin"),
    ("BUN", "Wolfsburg", "VfL Wolfsburg"),
    ("L1", "Reims", "Stade de Reims"),
    ("L1", "St Etienne", "Saint Etienne"),
    ("LL", "Valladolid", "Real Valladolid CF"),
)
# (liga, día en México, equipo que tiene, rival, equipo al que pertenece). Son los de la migración 015, que los busca por id y solo sirve en una base.
DE_OTRO_CLUB = (
    ("L1", "2026-11-07", "Paris FC", "Troyes", "Paris SG"),
    ("L1", "2026-11-21", "Paris FC", "Nice", "Paris SG"),
    ("LL", "2026-11-07", "Barcelona", "La Coruna", "Espanol"),
    ("LL", "2026-11-20", "Barcelona", "Ath Bilbao", "Espanol"),
)
DEL_PARTIDO = ("alineaciones", "contexto_lesiones", "calendario_equipos")      # tablas que dicen de qué equipo hablan dentro de un partido: van con él
FUENTES = ("odds_api", "espn")                              # las que nombran a los clubes de una competición femenil «solo mercado»
SEGUIDOS = "48 hours"                                       # nadie juega dos partidos de esa competición en menos


class Rechazo(Exception):
    """Lo que se pidió no se puede hacer: no se guarda nada."""


@dataclass
class Lista:
    cambios: list[dict] = field(default_factory=list)
    sin_tocar: list[str] = field(default_factory=list)
    dudas: list[str] = field(default_factory=list)
    contestadas: list[str] = field(default_factory=list)
    repetidos: list[str] = field(default_factory=list)
    total: dict = field(default_factory=dict)
    antes: dict = field(default_factory=lambda: {"partidos": {}, "equipos": {}})        # para la bitácora, con ids
    despues: dict = field(default_factory=lambda: {"partidos": {}, "cambios": [], "a_mano": []})

    def texto(self) -> str:
        filas = [f"CAMBIOS: {len(self.cambios)} (se queda ← se va)"]
        if self.cambios:
            filas.append(f"En total: {_cuanto(self.total)}. Un partido sale dos veces si cambian sus dos clubes.")
        for k, c in enumerate(self.cambios, 1):
            filas += [f"{k}. [{c['liga']}] «{c['queda']}» ← «{c['se_va']}»", f"   {_cuanto(c)}",
                      f"   Por qué: {c['motivo']}", *(f"   {x}" for x in c["detalle"])]
        for titulo, lineas in (("SIN TOCAR (no cuadra; revísalo tú)", self.sin_tocar), ("FALTA QUE DIGAS", self.dudas),
                               ("YA LO CONTESTASTE (por si hay que cambiarlo)", self.contestadas),
                               ("CLUBES FEMENILES QUE PARECEN REPETIDOS (este guion no los une)", self.repetidos)):
            if lineas:
                filas += ["", f"{titulo}: {len(lineas)}", *(f"  - {x}" for x in lineas)]
        return "\n".join(filas)

    def huella(self) -> str:
        return hashlib.sha256(self.texto().encode()).hexdigest()[:12]


def _cuanto(toca: dict) -> str:
    return " · ".join(f"{toca[k]} {k[:-1] if toca[k] == 1 else k}" for k in ("partidos", "cuotas", "picks", "boletos"))


# ------------------------------------------------------------------ leer
def _partidos(conn, donde: str, datos: dict) -> list[dict]:
    return conn.execute(f"""SELECT p.id, p.liga_id, l.codigo, p.inicio, dia_mx(p.inicio) AS dia, p.local_id, p.visitante_id, el.nombre AS local,
                                   ev.nombre AS visitante
                            FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
                            WHERE {donde} ORDER BY p.inicio, p.id""", datos).fetchall()


def _di(p: dict) -> str:
    return f"#{p['id']} {p['dia']} {p['local']} – {p['visitante']}"


def _toca(conn, ids: list[int]) -> dict:
    """Lo que cuelga de esos partidos. Se queda con ellos, sin cambios."""
    return {"partidos": len(ids),
            **{t: conn.execute(f"SELECT count(*) AS n FROM {t} WHERE partido_id = ANY(%s)", (ids,)).fetchone()["n"] for t in ("cuotas", "picks")},
            "boletos": conn.execute("""SELECT count(*) AS n FROM parlays_registro WHERE EXISTS (
                                           SELECT 1 FROM jsonb_array_elements(piernas) x WHERE x->'partido_id' = ANY(%s::jsonb[]))""",
                                    ([str(i) for i in ids],)).fetchone()["n"]}


def _y_sus_boletos(conn, p: dict, queda: str = "se queda") -> str:
    """Lo que hay que decir de un partido que no se corrige y todavía no tiene marcador, si algún boleto lo incluye."""
    if conn.execute("SELECT goles_local FROM partidos WHERE id = %s", (p["id"],)).fetchone()["goles_local"] is not None:
        return ""
    n = _toca(conn, [p["id"]])["boletos"]
    return f" El #{p['id']} está en {n} boleto{'s' if n > 1 else ''} y {queda} sin marcador." if n else ""


def _a_la_vez(conn, uno: int, otro: int) -> list[dict]:
    """Partidos de los dos equipos que empiezan tan cerca que un solo club no pudo jugar ambos (o es el mismo, guardado dos veces)."""
    pares = conn.execute("""SELECT p.id AS p, q.id AS q FROM partidos p JOIN partidos q ON p.inicio - q.inicio BETWEEN -%(t)s AND %(t)s
                            WHERE %(uno)s IN (p.local_id, p.visitante_id) AND %(otro)s IN (q.local_id, q.visitante_id)
                            ORDER BY p.inicio, p.id, q.id LIMIT 1""", {"t": repo.TOLERANCIA_EMPAREJAR, "uno": uno, "otro": otro}).fetchone()
    return _partidos(conn, "p.id = ANY(%(ids)s)", {"ids": list(pares.values())}) if pares else []


# ------------------------------------------------------------------ cambiar
def _anotar(lista: Lista, liga: str, queda: dict, se_va: dict, toca: dict, motivo: str, detalle: list[str]) -> None:
    lista.cambios.append({"liga": liga, "queda": queda["nombre"], "se_va": se_va["nombre"], **toca, "motivo": motivo, "detalle": detalle})
    lista.antes["equipos"][str(len(lista.cambios))] = se_va
    lista.despues["cambios"].append({"liga": liga, "queda": queda, "se_va": {k: se_va[k] for k in ("id", "nombre")}, **toca})


def _recordar(lista: Lista, partidos: list[dict]) -> None:
    for p in partidos:
        lista.antes["partidos"].setdefault(str(p["id"]), [p["local_id"], p["visitante_id"]])


def _cambiar_club(conn, p: dict, viejo: int, nuevo: int) -> None:
    """El partido es el mismo (id, localía, cuotas, marcador): solo cambia de quién es ese lado."""
    lado = "local_id" if p["local_id"] == viejo else "visitante_id"
    conn.execute(f"UPDATE partidos SET {lado} = %s WHERE id = %s", (nuevo, p["id"]))
    for tabla in DEL_PARTIDO:
        conn.execute(f"UPDATE {tabla} SET equipo_id = %s WHERE partido_id = %s AND equipo_id = %s", (nuevo, p["id"], viejo))


def _club_femenil(conn, liga: dict, eid: int, nombre: str) -> dict | None:
    """El club femenil que corresponde a ese equipo: `id` (None si todavía no existe) y los `nombres` que le dan las fuentes. None si hay más de uno."""
    alias = conn.execute("""SELECT fuente, nombre_externo AS n FROM equipo_alias WHERE equipo_id = %s AND fuente = ANY(%s)
                            ORDER BY fuente <> 'odds_api', nombre_externo <> %s, length(nombre_externo), nombre_externo""",
                         (eid, list(FUENTES), nombre)).fetchall()
    odds = [a["n"] for a in alias if a["fuente"] == "odds_api"] or [nombre]
    ya = conn.execute("""SELECT DISTINCT e.id, e.nombre FROM equipo_alias a JOIN equipos e ON e.id = a.equipo_id
                         WHERE a.nombre_externo = ANY(%s) AND (a.liga_id = %s OR a.fuente = 'odds_api')""",
                      ([nombre_femenil(n) for n in odds], liga["id"])).fetchall()
    if len(ya) > 1 or ya and not es_nombre_femenil(ya[0]["nombre"]):
        return None
    return {"id": ya[0]["id"] if ya else None, "odds": odds[0], "nombres": [(a["fuente"], nombre_femenil(a["n"])) for a in alias]}


def _a_la_femenil(conn, lista: Lista) -> None:
    for liga in conn.execute("SELECT id, codigo FROM ligas WHERE solo_mercado ORDER BY codigo").fetchall():
        if not es_femenil(liga["codigo"]):
            continue
        partidos = _partidos(conn, "p.liga_id = %(l)s", {"l": liga["id"]})
        varoniles = {p[f"{lado}_id"]: p[lado] for p in partidos for lado in ("local", "visitante") if not es_nombre_femenil(p[lado])}
        clubes = {eid: _club_femenil(conn, liga, eid, nombre) for eid, nombre in varoniles.items()}
        mueve: dict[int, list[dict]] = {}
        for p in partidos:
            viejos = [i for i in (p["local_id"], p["visitante_id"]) if i in varoniles]
            if not viejos:
                continue
            if dos := [varoniles[i] for i in viejos if clubes[i] is None]:
                lista.sin_tocar.append(f"[{liga['codigo']}] {_di(p)}: hay más de un club femenil que puede ser «{'» y «'.join(dos)}».")
                continue
            lados = [clubes[i]["id"] if i in clubes else i for i in (p["local_id"], p["visitante_id"])]
            otro = None if None in lados else repo.buscar_partido(conn, liga["id"], *lados, p["inicio"])
            if otro:
                gemelo = _partidos(conn, "p.id = %(i)s", {"i": otro["id"]})[0]
                lista.sin_tocar.append(f"[{liga['codigo']}] {_di(p)}: partido repetido. Ya está guardado con los clubes femeniles en "
                                       f"{_di(gemelo)}, y ese recibe el marcador.{_y_sus_boletos(conn, p)}")
                continue
            for i in viejos:
                mueve.setdefault(i, []).append(p)
        for eid, suyos in sorted(mueve.items(), key=lambda x: varoniles[x[0]]):
            club, ya_estaba = clubes[eid], clubes[eid]["id"] is not None
            nuevo = club["id"] if ya_estaba else repo.equipo_mercado(conn, liga["id"], club["odds"], {})
            nz.registrar_temporada(conn, nuevo, liga["id"], "mercado")
            for fuente, n in club["nombres"]:
                conn.execute("INSERT INTO equipo_alias (equipo_id, fuente, nombre_externo, automatico) VALUES (%s, %s, %s, true) "
                             "ON CONFLICT (fuente, nombre_externo) DO NOTHING", (nuevo, fuente, n))
            _recordar(lista, suyos)
            for p in suyos:
                _cambiar_club(conn, p, eid, nuevo)
            conn.execute("""DELETE FROM equipo_temporada t WHERE equipo_id = %(e)s AND liga_id = %(l)s AND NOT EXISTS (
                                SELECT 1 FROM partidos p WHERE p.liga_id = t.liga_id AND %(e)s IN (p.local_id, p.visitante_id))""",
                         {"e": eid, "l": liga["id"]})
            queda = conn.execute("SELECT id, nombre FROM equipos WHERE id = %s", (nuevo,)).fetchone()
            nombres = ", ".join(sorted({f"{r['fuente']} «{r['nombre_externo']}»" for r in conn.execute(
                "SELECT fuente, nombre_externo FROM equipo_alias WHERE equipo_id = %s AND fuente = ANY(%s)", (nuevo, list(FUENTES)))}))
            _anotar(lista, liga["codigo"], queda, {"id": eid, "nombre": varoniles[eid]}, _toca(conn, [p["id"] for p in suyos]),
                    f"es una competición femenil y estaba guardada con «{varoniles[eid]}», que conserva todo lo demás.",
                    [f"El club femenil {'ya existía' if ya_estaba else 'es nuevo'}. Así lo llaman: {nombres}.", *map(_di, suyos)])


def _por_cambiar(conn, liga: str, dia: str, tiene: str, rival: str, correcto: str, *, a_mano: bool) -> dict | None:
    """El partido `p`, el `lado` que está mal, el club que tiene (`viejo`) y el que le toca (`nuevo`; el mismo si ya está con él). None si en esta
    base no está."""
    cruce = "l.codigo = %(liga)s AND dia_mx(p.inicio)::text = %(dia)s AND (el.nombre, ev.nombre) IN ((%(club)s, %(rival)s), (%(rival)s, %(club)s))"
    mal, bien = (_partidos(conn, cruce, {"liga": liga, "dia": dia, "rival": rival, "club": c}) for c in (tiene, correcto))
    club = conn.execute("""SELECT DISTINCT e.id, e.nombre FROM equipos e JOIN equipo_temporada t ON t.equipo_id = e.id JOIN ligas l ON l.id = t.liga_id
                           WHERE l.codigo = %s AND e.nombre = %s""", (liga, correcto)).fetchall()
    if len(club) != 1 or len(mal) != 1 and not bien:
        if a_mano:
            raise Rechazo(f"No encuentro «{tiene}» contra «{rival}» el {dia} en {liga}, o «{correcto}» no juega ahí: revisa --es-de.")
        return None
    p, esta = (mal[0], tiene) if len(mal) == 1 else (bien[0], correcto)
    lado = "local" if p["local"] == esta else "visitante"
    return {"liga": liga, "p": p, "lado": lado, "viejo": {"id": p[f"{lado}_id"], "nombre": esta}, "nuevo": club[0]}


def _a_esa_hora(conn, c: dict, cambios: list[dict]) -> list[dict]:
    """Otros partidos que el club tendría tan cerca de este que no pudo jugar los dos, contando lo que los demás `cambios` le quitan y le dan."""
    club, inicio, tope = c["nuevo"]["id"], c["p"]["inicio"], repo.TOLERANCIA_EMPAREJAR
    se_van = {x["p"]["id"] for x in cambios if x["viejo"]["id"] == club} - {c["p"]["id"]}                      # en su propio partido es el rival
    tiene = _partidos(conn, "%(e)s IN (p.local_id, p.visitante_id) AND p.inicio BETWEEN %(i)s - %(t)s AND %(i)s + %(t)s", {"e": club, "i": inicio, "t": tope})
    return [p for p in tiene if p["id"] not in se_van] + [x["p"] for x in cambios if x is not c and x["nuevo"]["id"] == club
                                                          and abs(x["p"]["inicio"] - inicio) <= tope]


def _a_su_club(conn, lista: Lista, filas: Iterable[tuple], *, a_mano: bool) -> None:
    """filas: (liga, día, equipo que tiene, rival, equipo al que pertenece). Se miran todas antes de cambiar ninguna: así dos clubes se intercambian
    partidos. Si una no se puede, tampoco las que contaban con ella."""
    dichos: dict[tuple, dict] = {}
    for fila in filas:
        if c := _por_cambiar(conn, *fila, a_mano=a_mano):
            ya = dichos.setdefault((c["p"]["id"], c["lado"]), c)
            if ya["nuevo"]["id"] != c["nuevo"]["id"]:
                raise Rechazo(f"Dos --es-de no dicen lo mismo de {_di(c['p'])}: «{ya['nuevo']['nombre']}» y «{c['nuevo']['nombre']}». Deja solo uno.")
    cambios = [c for c in dichos.values() if c["viejo"]["id"] != c["nuevo"]["id"]]
    while chocan := [(c, otros) for c in cambios if (otros := _a_esa_hora(conn, c, cambios))]:
        for c, otros in chocan:
            lista.sin_tocar.append(f"[{c['liga']}] {_di(c['p'])}: es de «{c['nuevo']['nombre']}», que ya tiene un partido a esa hora "
                                   f"({' · '.join(map(_di, otros))}).{_y_sus_boletos(conn, c['p'])}")
        cambios = [c for c in cambios if all(c is not x for x, _ in chocan)]
    _recordar(lista, [c["p"] for c in cambios])
    for c in cambios:
        p, viejo, nuevo = c["p"], c["viejo"], c["nuevo"]
        _cambiar_club(conn, p, viejo["id"], nuevo["id"])
        if a_mano:
            lista.despues["a_mano"].append({"partido": p["id"], "lado": c["lado"], "era": viejo["id"], "es": nuevo["id"]})
        _anotar(lista, c["liga"], nuevo, viejo, _toca(conn, [p["id"]]),
                f"ese partido es de «{nuevo['nombre']}»; " + ("lo dices tú con --es-de." if a_mano else "un nombre mal unido lo guardó con otro club."), [_di(p)])


def _de_uno_solo(conn, lista: Lista, liga: str, queda: str, se_va: str) -> None:
    """Funde el equipo repetido en el del club. Si ya se hizo, o en esta base no está, no hay nada que decir."""
    pais = conn.execute("SELECT pais FROM ligas WHERE codigo = %s", (liga,)).fetchone()["pais"]
    club = conn.execute("SELECT id, nombre FROM equipos WHERE nombre = %s AND pais = %s", (queda, pais)).fetchone()
    for dup in conn.execute("SELECT id, nombre FROM equipos WHERE nombre = %s AND pais IN ('', %s) ORDER BY pais", (se_va, pais)).fetchall() if club else ():
        filas = {f"{t}.{c}": n for t, c in nz.TABLAS_EQUIPO
                 if (n := conn.execute(f"SELECT count(*) AS n FROM {t} WHERE {c} = %s", (dup["id"],)).fetchone()["n"])}
        if not filas:
            continue
        if not nz.es_el_mismo_club(conn, dup["id"], club["id"]):
            juega = ", ".join(sorted(c["codigo"] for c in nz.competiciones_de(conn, dup["id"])))
            lista.sin_tocar.append(f"[{liga}] «{queda}» ← «{se_va}»: juega algo que no es de ese club ({juega}).")
            continue
        if choque := _a_la_vez(conn, club["id"], dup["id"]):
            lista.sin_tocar.append(f"[{liga}] «{queda}» ← «{se_va}»: un solo club no juega a la vez {' y '.join(map(_di, choque))}."
                                   + "".join(_y_sus_boletos(conn, p, "puede quedarse") for p in choque))
            continue
        suyos = _partidos(conn, "%(e)s IN (p.local_id, p.visitante_id)", {"e": dup["id"]})
        nombres = conn.execute("SELECT id, fuente, liga_id, nombre_externo FROM equipo_alias WHERE equipo_id = %s ORDER BY id", (dup["id"],)).fetchall()
        _recordar(lista, suyos)
        out = nz.fusionar_equipo(conn, dup["id"], club["id"])
        if out["quedan"] == filas:
            continue
        resto = "El equipo repetido se borra." if out["borrado"] else "El equipo repetido se queda vacío: un modelo ya usado tiene sus parámetros."
        if out["quedan"]:
            resto = f"En el equipo repetido se quedan filas que el otro ya tiene: {out['quedan']}."
        fuentes = " y ".join(sorted({n["fuente"] or "una liga" for n in nombres}))
        _anotar(lista, liga, club, dup | {"filas": filas, "alias": nombres}, _toca(conn, [p["id"] for p in suyos]),
                f"es el mismo club{f'; «{se_va}» es como lo llama {fuentes}' if fuentes else ' con dos nombres'}.",
                [resto, *(f"{_di(p)} ({p['codigo']})" for p in suyos)])


def _linea(p: dict, tiene: str, correcto: str) -> str:
    return "--es-de " + shlex.quote(f"{p['codigo']}|{p['dia']}|{tiene}|{p['visitante'] if p['local'] == tiene else p['local']}|{correcto}")


def _seguidos(conn) -> list[dict]:
    """Parejas de partidos (`p`, `q`) que un mismo club (`id`, `nombre`) tiene casi juntos en una competición femenil «solo mercado» (`codigo`)."""
    return [d for d in conn.execute("""
        SELECT e.id, e.nombre, l.codigo, p.id AS p, q.id AS q FROM partidos p JOIN ligas l ON l.id = p.liga_id AND l.solo_mercado
        JOIN partidos q ON q.liga_id = p.liga_id AND (q.inicio, q.id) > (p.inicio, p.id) AND q.inicio < p.inicio + %s::interval
        JOIN equipos e ON e.id IN (p.local_id, p.visitante_id) AND e.id IN (q.local_id, q.visitante_id)
        WHERE 'cancelado' NOT IN (p.estado, q.estado) ORDER BY p.inicio, p.id, q.id""", (SEGUIDOS,)).fetchall() if es_femenil(d["codigo"])]


def _dudas(conn, lista: Lista) -> None:
    """Dos partidos seguidos del mismo club en una competición femenil: uno es de otro, y la base no dice cuál."""
    for d in _seguidos(conn):
        opciones = "".join(f"\n    {_di(p)}\n      {_linea(p, d['nombre'], 'CLUB CORRECTO')}"
                           for p in _partidos(conn, "p.id = ANY(%(ids)s)", {"ids": [d["p"], d["q"]]}))
        lista.dudas.append(f"[{d['codigo']}] «{d['nombre']}» tiene dos partidos en menos de 48 horas: uno es de otro club y la base no dice cuál. "
                           f"Los dos se quedan con «{d['nombre']}»; el que no es suyo, si aún no tiene marcador, no lo recibirá. Cuando lo sepas, "
                           f"simula otra vez con su línea:"
                           f"{opciones}")


def _contestadas(conn, lista: Lista) -> None:
    """Lo que ya se dijo con --es-de, en esta lista o en una guardada antes (está en la bitácora), con las líneas para cambiarlo. Si el club que tenía
    el partido juega otro casi a la vez, la respuesta equivocada es la pareja al revés."""
    era: dict[tuple, int] = {}
    for d in (*(r["x"] for r in conn.execute("""SELECT x FROM acciones_admin a, jsonb_array_elements(a.despues->'a_mano') WITH ORDINALITY j(x, n)
                                                WHERE a.accion = 'corregir_catalogo' ORDER BY a.id, n""")), *lista.despues["a_mano"]):
        era.setdefault((d["partido"], d["lado"]), d["era"])
    for p in _partidos(conn, "p.id = ANY(%(ids)s)", {"ids": [i for i, _ in era]}):
        for lado in ("local", "visitante"):
            antes = conn.execute("SELECT id, nombre FROM equipos WHERE id = %s", (era.get((p["id"], lado)),)).fetchone()
            if antes is None or antes["id"] == p[f"{lado}_id"]:
                continue                                                          # nadie lo cambió, o volvió a su club de antes
            ahora = p[lado]
            pareja = _partidos(conn, "p.liga_id = %(l)s AND p.id <> %(p)s AND %(e)s IN (p.local_id, p.visitante_id) AND p.estado <> 'cancelado' "
                                     "AND p.inicio > %(i)s - %(s)s::interval AND p.inicio < %(i)s + %(s)s::interval",
                               {"l": p["liga_id"], "p": p["id"], "e": antes["id"], "i": p["inicio"], "s": SEGUIDOS})
            if len(pareja) == 1:
                lista.contestadas.append(f"[{p['codigo']}] De quién es cada uno:\n    {_di(p)}\n    {_di(pareja[0])}\n    Si es al revés, simula otra vez con "
                                         f"estas dos líneas, en lugar de la que diste:\n      {_linea(p, ahora, antes['nombre'])} \\\n"
                                         f"      {_linea(pareja[0], antes['nombre'], ahora)}")
            else:
                lista.contestadas.append(f"[{p['codigo']}] {_di(p)}: es de «{ahora}», no de «{antes['nombre']}». Una vez guardado, se cambia con:\n"
                                         f"      {_linea(p, ahora, 'CLUB CORRECTO')}")


def _repetidos(conn, lista: Lista) -> None:
    """Clubes femeniles que responden a los nombres de un mismo club: alguien creó a mano uno que ya existía con otro nombre."""
    femeniles: dict[str, dict[int, str]] = {}
    nombres: dict[int, set[str]] = {}
    for a in conn.execute("SELECT e.id, e.nombre, a.nombre_externo AS alias FROM equipos e JOIN equipo_alias a ON a.equipo_id = e.id ORDER BY e.id, a.id"):
        for n in (a["nombre"], a["alias"]):
            if es_nombre_femenil(a["nombre"]):
                femeniles.setdefault(nz.clave(nombre_femenil(n)), {})[a["id"]] = a["nombre"]
            else:
                nombres.setdefault(a["id"], set()).add(nz.clave(nombre_femenil(n)))
    juntos = [*femeniles.values(), *({i: n for k in claves for i, n in femeniles.get(k, {}).items()} for claves in nombres.values())]
    for clubes in sorted({tuple(sorted(c.values())) for c in juntos if len(c) > 1}):
        lista.repetidos.append(f"«{'» y «'.join(clubes)}» parecen el mismo club. Sus partidos, cuotas y marcadores se reparten entre los dos: avisa antes "
                               "de seguir a quien lleva el código.")


def corregir(conn, es_de: list[str] = ()) -> Lista:
    """Hace los cambios en la transacción de `conn` y devuelve la lista. No confirma: simular es deshacerla.

    es_de: partidos que son de otro club, `LIGA|AAAA-MM-DD|EQUIPO QUE TIENE|RIVAL|CLUB CORRECTO`, con los nombres que quedan tras el paso 1."""
    lista = Lista()
    _a_la_femenil(conn, lista)
    _a_su_club(conn, lista, DE_OTRO_CLUB, a_mano=False)
    dichas = [tuple(x.strip() for x in texto.split("|")) for texto in es_de]
    if any(len(partes) != 5 for partes in dichas):
        raise Rechazo("--es-de lleva cinco datos: 'LIGA|AAAA-MM-DD|EQUIPO QUE TIENE|RIVAL|CLUB CORRECTO'.")
    _a_su_club(conn, lista, dichas, a_mano=True)
    for fila in MISMO_CLUB:                                                       # después del 1: un club no se une si aún tiene partidos de la femenil
        _de_uno_solo(conn, lista, *fila)
    _dudas(conn, lista)
    _contestadas(conn, lista)
    _repetidos(conn, lista)
    lista.total = _toca(conn, [int(i) for i in lista.antes["partidos"]])
    lista.despues["partidos"] = {str(p["id"]): [p["local_id"], p["visitante_id"]]
                                 for p in _partidos(conn, "p.id = ANY(%(ids)s)", {"ids": [int(i) for i in lista.antes["partidos"]]})}
    return lista


def _al_dia(conn) -> None:
    hay = conn.execute("SELECT to_regclass('golmodel.migraciones') IS NOT NULL AS hay").fetchone()["hay"]
    hechas = {r["nombre"] for r in conn.execute("SELECT nombre FROM golmodel.migraciones")} if hay else set()
    if faltan := sorted({f.name for f in migraciones.DIRECTORIO.glob("*.sql")} - hechas):
        raise Rechazo(f"A esta base le faltan migraciones ({', '.join(faltan) if hay else 'no tiene ninguna'}). La app las aplica al arrancar: arráncala "
                      "con esta versión y repite. No se guardó nada.")


def _correr(conn, a) -> None:
    _al_dia(conn)
    lista = corregir(conn, a.es_de)
    huella = lista.huella()
    if a.aplicar and lista.cambios:
        if a.aplicar != huella:
            raise Rechazo(f"La lista ya no es la de la huella {a.aplicar}: algo cambió desde que se mostró. No se guardó nada; simula otra vez y léela.")
        usuarios.anotar_accion(conn, "corregir_catalogo", "equipos", lista.antes, {"huella": huella, **lista.despues}, actor="corregir_catalogo.py")
        conn.commit()
        print("Guardado.\n")
    elif lista.cambios:
        conn.rollback()
        print("Simulación: no se guardó nada.\n")
    print(lista.texto())
    if not lista.cambios:
        print("\nNo hay nada que corregir.")
    elif not a.aplicar:
        print(f"\nHuella de esta lista (para guardarla: --aplicar y la huella): {huella}")


def main(args: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Corrige una vez los catálogos ya guardados. Sin --aplicar solo muestra lo que haría.")
    modo = ap.add_mutually_exclusive_group()
    modo.add_argument("--simular", action="store_true", help="muestra la lista sin guardar; es lo que hace si no se le dice nada")
    modo.add_argument("--aplicar", metavar="HUELLA", help="guarda la lista que tiene esa huella; si ya no es la misma, no guarda nada")
    ap.add_argument("--es-de", action="append", default=[], metavar="'LIGA|DÍA|TIENE|RIVAL|CLUB'", help="un partido guardado con otro club; se puede repetir")
    a = ap.parse_args(args)
    conn = db.conectar()
    try:
        print(destino(conn.info), flush=True)
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ             # lo que entre mientras corre no se cuela en los cambios
        with db.bloqueo():
            _correr(conn, a)
    except db.Ocupado:
        raise SystemExit("Hay una actualización en curso: espera a que termine. No se guardó nada.") from None
    except Rechazo as e:
        raise SystemExit(str(e)) from None
    finally:
        conn.close()                                                              # sin confirmar, no queda nada


if __name__ == "__main__":
    main()
