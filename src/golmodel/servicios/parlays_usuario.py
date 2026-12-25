"""Parlays del responsable: «Qué meter» (3-5), «Soñadoras» (6-10) y «Boletos de 7».

* MENÚ ABIERTO (2026-11-27, pedido del responsable: «déjalo abierto a todo… pero busca la precisión»): cada pierna de fútbol puede ser
  Gana, doble oportunidad, PA(1) (= ese equipo anota el PRIMER gol), más/menos goles, ambos anotan o el otro anota (`jugadas` en config).
  De cada partido se toma la jugada más segura dentro de [p_min, p_max]: con los partidos de noviembre 2026 esa regla subió el acierto por
  pierna de 75.9% (solo Gana/PA(1), 83 piernas) a 83.5% (237 piernas) y el de un parlay de 3 de ~50% a ~71% esperado. `p_max` deja fuera
  piernas que casi no pagan (momio < 1.08).
* COMPROBACIÓN DE PRECIO: cada pierna de fútbol la compara Cerebro 2 (cerebro2/parlays.py) con el consenso de varias casas y otro devig. Es el
  mismo mercado del que sale la probabilidad de la app, no una segunda opinión. Si la app
  ve la pierna más probable que el mercado por encima de `cerebro2.veto_pp`, o el partido no tiene cuotas ni confirmación en ESPN/FotMob
  (calendario dudoso), la pierna NO entra. Se ordena por p_conservadora = min(p_app, p_C2).
* Cada pierna trae «alternativas»: otras jugadas del mismo partido, para cambiarla en la casa si esa no aparece; y todas dicen de dónde sale
  su probabilidad (`origen_texto`).
* BOLETOS DE 7: dentro de cada banda van primero las piernas «confirmada» y luego la p_conservadora. Córners y tarjetas pueden entrar, con su
  cuota mínima y el rótulo `provisional`: ninguna casa que se lea da su precio.
* Se mezclan ligas y hasta 3 días; cada pierna dice su día y hora. Dentro de cada sección los parlays NO comparten partidos.
* Fuera: partidos que ya empezaron, los que «rompen parlays», los de datos poco respaldados (`confianza_min`) y lo vetado por Cerebro 2.
* Probabilidad del parlay = producto de sus piernas con la probabilidad de la app (calibrada en producción). Son partidos DISTINTOS
  (casi independientes); no se combinan dos piernas del mismo partido.
* Dinero (`numeros_de_dinero`, `pago_de_la_casa`): todo después de impuestos, con una sola retención sobre el pago del boleto. El momio justo
  no es lo que paga la casa: la ganancia sale del momio que escribe la persona. Nada de esto se guarda.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from golmodel.casas import PerfilImpuestos, perfil_activo
from golmodel.momios import cuota_min_mostrada, leer_momio
from golmodel.motor.valor import cuota_bruta, cuota_justa, cuota_minima, cuota_neta, ev_neto, ganancia_neta, umbral_sin_mercado

DIAS_SEMANA = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def _escudos(p: dict) -> dict:
    """Escudo (id de ESPN) o bandera de cada equipo, para pintar la pierna como un boleto de Draftea."""
    return {k: p.get(k) for k in ("escudo_local", "escudo_visitante", "bandera_local", "bandera_visitante")}


MENU = ("ganador", "dc", "primer_gol", "mas15", "mas25", "menos35", "ambos", "otro")
DETALLE = {"ganador": "gana el partido (sin empate)", "primer_gol": "anota el PRIMER gol del partido", "ambos": "ambos anotan",
           "mas15": "más de 1.5 goles", "mas25": "más de 2.5 goles", "menos35": "menos de 3.5 goles", "dc": "gana o empata"}
_OTRO_DEPORTE = ("nba_", "nfl_", "tenis_")


def _sel(clave: str, pick: str, lado: str | None) -> str | None:
    """Selección canónica de la pierna (la que audita Cerebro 2). None = jugada sin mercado (córners, tarjetas)."""
    si = str(pick).strip().lower() in ("sí", "si")
    riv = {"local": "visitante", "visitante": "local"}.get(lado or "")
    return {"ganador": lado and ("1X2:1" if lado == "local" else "1X2:2"), "dc": lado and ("DC:1X" if lado == "local" else "DC:X2"),
            "primer_gol": lado and f"PA1:{lado}", "otro": riv and f"ANOTA:{riv}:si",
            "ambos": "BTTS:si" if si else "BTTS:no", "mas15": "OU:1.5:over" if si else "OU:1.5:under",
            "mas25": "OU:2.5:over" if si else "OU:2.5:under", "menos35": "OU:3.5:under" if si else "OU:3.5:over"}.get(clave)


def _origen(x: dict) -> dict:
    """De dónde sale la probabilidad de `x`, como lo dice el panel."""
    return {"origen": x.get("origen"), "origen_texto": x.get("origen_texto")}


def _provisional(sel: str | None, clave: str, liga: str) -> str | None:
    """El rótulo de una jugada sin mercado; None si lo tiene. El porqué lo dice la comparación de precios (`c2`). En Portugal las tarjetas se
    cumplen menos de lo que dice el modelo (docs/prerregistro_corners_tarjetas.md)."""
    if sel is not None:
        return None
    return "provisional" + ("; en Portugal acierta menos de lo que dice" if clave == "tarjetas" and liga == "POR" else "")


def candidatos_de_panel(pan: dict, dia: date, ahora: datetime, cfg: dict, *, perfil: PerfilImpuestos) -> list[dict]:
    """TODAS las jugadas razonables de cada partido (Gana, doble oportunidad, PA(1), goles, ambos, el otro anota, córners…). Cada una
    lleva el umbral que le puso el panel; si no trae, el más alto."""
    cp = cfg.get("parlays_usuario") or {}
    conf_min = float(cp.get("confianza_min", 3.5))
    u_max = umbral_sin_mercado(cfg).valor
    zona = ZoneInfo(cfg["zona_horaria"])
    rompe = {r["partido_id"] for r in pan.get("rompe") or []}
    out = []
    for p in pan.get("partidos") or []:
        if not p.get("prediccion") or p.get("prediccion_vieja") or p.get("estado") != "programado":
            continue
        if p["partido_id"] in rompe or (p.get("confianza") or 0) < conf_min:
            continue
        hh, mm = (int(x) for x in str(p["hora"]).split(":"))
        inicio = datetime(dia.year, dia.month, dia.day, hh, mm, tzinfo=zona)
        if inicio <= ahora:
            continue
        g, pg = p["gana"], p["primer_gol"]
        lado = g.get("lado") or "local"
        ops = []
        for m in p.get("mercados") or []:                         # p de decisión: la recalibración por KPI no entra a los parlays
            texto = {"ganador": f"Gana {m['pick']}", "primer_gol": f"PA(1) {m['pick']}"}.get(m["clave"], f"{m['titulo']}: {m['pick']}")
            ops.append((m["clave"], texto, DETALLE.get(m["clave"], m["titulo"]), float(m.get("p_original", m["p"])),
                        _sel(m["clave"], m["pick"], lado), m.get("umbral", u_max), m))
        if not ops:
            ops = [("ganador", f"Gana {g['favorito']}", DETALLE["ganador"], g["p"], _sel("ganador", "", lado), u_max, g),
                   ("primer_gol", f"PA(1) {pg['equipo']}", DETALLE["primer_gol"], pg["p"], _sel("primer_gol", "", lado), u_max, pg)]
        if g.get("empate") is not None:
            ops.append(("dc", f"Doble oportunidad: {g['favorito']} o empate", DETALLE["dc"], float(g["p"]) + float(g["empate"]),
                        _sel("dc", "", lado), g.get("umbral_doble", u_max), g))
        ot = p.get("otro_anota") or {}
        if ot.get("p") is not None and ot.get("p") >= 0.5:
            ops.append(("otro", f"{ot['equipo']} anota", "el que no es favorito anota al menos un gol", float(ot["p"]),
                        _sel("otro", "", lado), ot.get("umbral", u_max), ot))
        for tipo, jugada, detalle, prob, sel, u, de in ops:
            out.append({"partido_id": p["partido_id"], "dia": str(dia), "dia_texto": f"{DIAS_SEMANA[dia.weekday()]} {dia.day:02d}/{dia.month:02d}",
                        "hora": p["hora"], "inicio": inicio.isoformat(), "liga": p.get("liga_nombre") or p["liga"],
                        "partido": f"{p['local']} vs {p['visitante']}", "tipo": tipo, "jugada": jugada, "detalle": detalle,
                        "p": prob, "cuota_justa": cuota_justa(prob), **cuota_min_mostrada(cuota_minima(prob, u, perfil=perfil)),
                        "confianza": p.get("confianza"), "fuente": p.get("fuente"), "sel": sel,
                        "provisional": _provisional(sel, tipo, p["liga"]), **_origen(de), **_escudos(p)})
    return out


def p_conservadora(c: dict) -> float:
    """min(p de la app, p de Cerebro 2); sin auditoría, la de la app."""
    p2 = (c.get("c2") or {}).get("p")
    return min(c["p"], p2) if p2 is not None else c["p"]


def _vetada(c: dict) -> bool:
    return (c.get("c2") or {}).get("estado") == "vetada"


def elegir_por_partido(cands: list[dict], cfg: dict) -> list[dict]:
    """Qué meter y Soñadoras: de cada partido, la jugada más probable (por p_conservadora) del menú y dentro de [p_min, p_max], con hasta
    2 alternativas del mismo partido. NBA, NFL y tenis traen sus propias jugadas (moneyline, líneas alternativas, sets)."""
    cp = cfg.get("parlays_usuario") or {}
    p_min, p_max = float(cp.get("p_min", 0.65)), float(cp.get("p_max", 0.93))
    menu = set(cp.get("jugadas") or MENU)
    por: dict = {}
    for c in cands:
        por.setdefault(c["partido_id"], []).append(c)
    out = []
    for lst in por.values():
        ok = [c for c in lst if (c["tipo"] in menu or str(c["tipo"]).startswith(_OTRO_DEPORTE)) and p_min <= c["p"] <= p_max and not _vetada(c)]
        if not ok:
            continue
        mejor = max(ok, key=lambda c: (p_conservadora(c), c["p"]))
        vistas, alts = {mejor["jugada"]}, []
        for a in sorted(lst, key=lambda c: -c["p"]):
            if a["jugada"] not in vistas and a["p"] >= 0.5 and not _vetada(a):
                vistas.add(a["jugada"])
                alts.append({"jugada": a["jugada"], "p": a["p"], "c2": (a.get("c2") or {}).get("estado"), "provisional": a.get("provisional"),
                             **_origen(a)})
        out.append({**mejor, "alternativas": alts[:2]})
    return out


def piernas_de_panel(pan: dict, dia: date, ahora: datetime, cfg: dict, *, perfil: PerfilImpuestos) -> list[dict]:
    """Una pierna por partido de un panel de fútbol (sin la auditoría de Cerebro 2, que necesita la base)."""
    return elegir_por_partido(candidatos_de_panel(pan, dia, ahora, cfg, perfil=perfil), cfg)


def auditar(conn, cfg: dict, cands: list[dict], ahora: datetime) -> dict:
    """Cerebro 2 sobre cada pierna (marca `c2` en cada candidata). Fútbol: consenso multicasa; NBA/NFL/tenis: sin auditoría multicasa
    (sus líneas vienen de una sola fuente). Si Cerebro 2 falla, las piernas quedan «sin_auditar» y los parlays se arman igual."""
    from golmodel.cerebro2 import parlays as c2
    cp = (cfg.get("parlays_usuario") or {}).get("cerebro2") or {}
    sin = {"estado": "sin_auditar", "p": None, "casas": 0, "dif": None, "version": c2.VERSION, "texto": "Sin comparar con otras casas"}
    if not cp.get("activo", True):
        for c in cands:
            c["c2"] = {**sin, "nota": "Cerebro 2 apagado en config"}
        return {"activo": False}
    for c in cands:
        if not isinstance(c["partido_id"], int):
            c["c2"] = {**sin, "nota": "sin consenso multicasa en este deporte (una sola fuente de líneas)",
                       "texto": "Sin comparar con otras casas: una sola fuente de líneas"}
    ids = sorted({c["partido_id"] for c in cands if isinstance(c["partido_id"], int)})
    if ids:
        conn.execute("SAVEPOINT cerebro2_parlays")
        try:
            from golmodel import repositorio as repo
            from golmodel.config import cargar_v3
            cfg3 = cargar_v3()
            conf = {r["id"]: bool(r["espn_id"] or r["fotmob_id"])
                    for r in conn.execute("SELECT id, espn_id, fotmob_id FROM partidos WHERE id = ANY(%s)", (ids,))}
            datos = {}
            for pid in ids:
                cons = c2.consenso(repo.cuotas_vigentes(conn, pid), cfg3)
                datos[pid] = (cons, c2.probabilidades(cons))
            for c in cands:
                if c["partido_id"] in datos:
                    cons, probs = datos[c["partido_id"]]
                    c["c2"] = c2.veredicto(c["p"], c.get("sel"), cons, probs, ahora, confirmado=conf.get(c["partido_id"], False), cfg=cfg,
                                          solo_modelo=c.get("origen") == "modelo")
            conn.execute("RELEASE SAVEPOINT cerebro2_parlays")
        except Exception as e:                                   # noqa: BLE001 — el auditor nunca tumba los parlays
            conn.execute("ROLLBACK TO SAVEPOINT cerebro2_parlays")
            for c in cands:
                if isinstance(c["partido_id"], int):
                    c["c2"] = {**sin, "nota": f"Cerebro 2 no disponible ({type(e).__name__})"}
    cuenta: dict = {}
    for c in cands:
        e = (c.get("c2") or {}).get("estado", "sin_auditar")
        cuenta[e] = cuenta.get(e, 0) + 1
    return {"activo": True, "version": c2.VERSION, "piernas": cuenta}


def _orden_boleto(c: dict) -> tuple[bool, float, float]:
    """Primero lo que confirman varias casas; luego, la p_conservadora."""
    return (c.get("c2") or {}).get("estado") == "confirmada", p_conservadora(c), c["p"]


def armar_boletos(cands: list[dict], bandas: list[dict], n: int = 7) -> list[dict]:
    """Boletos de `n` piernas (una por partido), cada uno con su banda de probabilidad por pierna; sin repetir partidos entre
    boletos mientras alcancen. La pierna de cada partido y los partidos del boleto se eligen con `_orden_boleto`."""
    usados: set = set()
    out = []
    for b in bandas:
        lo, hi = float(b["p_min"]), float(b["p_max"])
        mejor: dict = {}
        for c in cands:
            if not (lo <= c["p"] <= hi) or c["partido_id"] in usados:
                continue
            if c["partido_id"] not in mejor or _orden_boleto(c) > _orden_boleto(mejor[c["partido_id"]]):
                mejor[c["partido_id"]] = c
        elegidas = sorted(mejor.values(), key=_orden_boleto, reverse=True)[:n]
        if len(elegidas) < n:
            continue
        usados |= {x["partido_id"] for x in elegidas}
        x = _parlay(elegidas)
        x["titulo"] = b["titulo"]
        out.append(x)
    return out


def quitar_duplicados(piernas: list[dict]) -> tuple[list[dict], list[str]]:
    """Un equipo no puede jugar dos partidos a la misma hora: si el calendario lo trae así (dato malo de la fuente),
    se queda solo la pierna más probable y se avisa."""
    orden = sorted(piernas, key=lambda x: -x["p"])
    vistos: set[tuple[str, str]] = set()
    out, avisos = [], []
    for x in orden:
        equipos = [e.strip() for e in x["partido"].split(" vs ")]
        claves = {(e, x["inicio"]) for e in equipos}
        if claves & vistos:
            avisos.append(f"{x['partido']} ({x['dia_texto']} {x['hora']}): el equipo ya juega a esa hora en otro partido; dato dudoso, se omite")
            continue
        vistos |= claves
        out.append(x)
    return out, avisos


def _parlay(piernas: list[dict]) -> dict:
    prob = 1.0
    for x in piernas:
        prob *= x["p"]
    orden = sorted(piernas, key=lambda x: x["inicio"])
    c2 = sum(1 for x in piernas if (x.get("c2") or {}).get("estado") == "confirmada")
    return {"n": len(piernas), "p": prob, "cuota_justa": cuota_justa(prob), "uno_de_cada": 1 / prob if prob > 0 else None,
            "dias": sorted({x["dia"] for x in piernas}), "piernas": orden, "c2_confirmadas": c2}


def numeros_de_dinero(p: float, casa: str, perfil: PerfilImpuestos) -> dict:
    """Lo que la pantalla enseña de un boleto antes de saber cuánto paga la casa. `cuota_equilibrio_neta`: la cuota que tiene que publicar
    la casa para recuperar lo apostado después de impuestos; `cuota_min_mostrar` y `momio_min` son esa misma, redondeada hacia arriba."""
    justo, equilibrio = cuota_justa(p), cuota_minima(p, 0.0, perfil=perfil)
    return {"momio_justo": justo, "pago_por_unidad_justo": cuota_neta(justo, perfil) if justo and justo > 1 else None,
            "cuota_equilibrio_neta": equilibrio, **cuota_min_mostrada(equilibrio), "casa": casa}


def pago_de_la_casa(momio: str, p: float) -> dict:
    """Lo que deja un boleto de probabilidad `p` con el momio que da la casa, por unidad apostada y después de impuestos."""
    cuota = leer_momio(momio)
    if cuota is None:
        raise ValueError("Escribe el momio del boleto como lo muestra tu casa: 4.00 o +300.")
    perfil = perfil_activo()
    ev = ev_neto(p, cuota, perfil)
    return {"momio": cuota, "pago_por_unidad": cuota_neta(cuota, perfil), "ganancia_por_unidad": ganancia_neta(cuota, perfil),
            "ev_neto": ev, "llega_al_equilibrio": ev >= -1e-9}


def _aviso_de_pago(boletos: list[dict]) -> str | None:
    """Para la cabecera: ningún boleto recupera lo apostado aunque la casa pague el momio justo."""
    if not boletos or any(x["momio_justo"] >= x["cuota_equilibrio_neta"] for x in boletos):
        return None
    return ("Ningún boleto recupera lo apostado si tu casa paga el momio justo: después de impuestos se cobra menos. "
            "Solo conviene el que te pague su mínimo o más.")


def armar_opciones(piernas: list[dict], tamanos: list[int]) -> tuple[list[dict], bool]:
    """Parlays sin partidos repetidos entre sí (los mejores primero). Si no alcanzan los partidos, se permite repetir
    (y se avisa) para no dejar la sección vacía."""
    pool = sorted(piernas, key=lambda x: -p_conservadora(x))              # los dos cerebros: primero lo que ambos ven seguro
    usados: set[int] = set()
    out, repetidos = [], False
    for n in tamanos:
        libres = [x for x in pool if x["partido_id"] not in usados]
        if len(libres) < n:
            if len(pool) < n:
                continue                                         # ni repitiendo alcanza
            libres = libres + [x for x in pool if x["partido_id"] in usados]
            repetidos = True
        elegidas = libres[:n]
        usados |= {x["partido_id"] for x in elegidas}
        out.append(_parlay(elegidas))
    return out, repetidos


def una_por_partido(piernas: list[dict]) -> list[dict]:
    """La más probable de cada partido (Qué meter y Soñadoras asumen una pierna por partido; los Boletos eligen entre varias)."""
    mejor: dict = {}
    for x in piernas:
        if x["partido_id"] not in mejor or x["p"] > mejor[x["partido_id"]]["p"]:
            mejor[x["partido_id"]] = x
    return list(mejor.values())


def armar(conn, cfg: dict, dia: date, ahora: datetime) -> dict:
    from golmodel.servicios import sugerencias
    cp = cfg.get("parlays_usuario") or {}
    perfil = perfil_activo()
    dias = [dia + timedelta(days=k) for k in range(int(cp.get("dias", 3)))]
    cands: list[dict] = []
    for d in dias:
        cands += candidatos_de_panel(sugerencias.panel(conn, cfg, d, ahora), d, ahora, cfg, perfil=perfil)
    from zoneinfo import ZoneInfo
    zona = ZoneInfo(cfg["zona_horaria"])
    hasta = datetime(dias[-1].year, dias[-1].month, dias[-1].day, tzinfo=zona) + timedelta(days=1)
    extras, avisos_extra = {}, []
    fuentes = []
    if cp.get("incluir_nfl", True) and (cfg.get("nfl") or {}).get("activo"):
        from golmodel.motor_nfl import servicio as nfl
        fuentes.append(("nfl", "NFL", nfl.piernas_parlay))
    if cp.get("incluir_tenis", True) and (cfg.get("tenis") or {}).get("activo"):
        from golmodel.motor_tenis import servicio as tenis
        fuentes.append(("tenis", "Tenis", tenis.piernas_parlay))
    if cp.get("incluir_nba", True) and (cfg.get("nba") or {}).get("activo"):
        from golmodel.motor_nba import servicio as nba
        fuentes.append(("nba", "NBA", nba.piernas_parlay))
    for clave, nombre, fn in fuentes:                            # otros deportes: si fallan, siguen los parlays de fútbol
        conn.execute(f"SAVEPOINT parlays_{clave}")
        try:
            extra = fn(conn, cfg, ahora, hasta, float(cp.get("p_min", 0.65)))
            conn.execute(f"RELEASE SAVEPOINT parlays_{clave}")
            # Cada deporte trae lo mínimo que hay que cobrar por unidad; aquí se pasa a la cuota que tiene que publicar la casa
            cands += [{**x, **cuota_min_mostrada(cuota_bruta(x["cuota_min"], perfil)), "origen_texto": x.get("origen_texto") or x.get("fuente")} for x in extra]
            extras[clave] = len(extra)
        except Exception as e:                                   # noqa: BLE001
            conn.execute(f"ROLLBACK TO SAVEPOINT parlays_{clave}")
            avisos_extra.append(f"{nombre} no disponible para los parlays ({type(e).__name__}).")
    auditoria = auditar(conn, cfg, cands, ahora)                 # Cerebro 2 sobre cada pierna (veta lo que el mercado no respalda)
    vetados = sorted({f"{c['partido']} ({c['dia_texto']} {c['hora']}): {c['c2']['nota']}" for c in cands
                      if _vetada(c) and "calendario" in c["c2"].get("nota", "")})
    piernas, avisos = quitar_duplicados(elegir_por_partido(cands, cfg))
    avisos += avisos_extra + [f"Cerebro 2 dejó fuera {v}" for v in vetados]
    cands = [c for c in cands if not _vetada(c)]
    dueno: dict = {}                                             # mismo equipo a la misma hora en dos «partidos» = dato malo
    limpios = []
    for c in sorted(cands, key=lambda x: str(x["partido_id"])):
        claves = {(e.strip(), c["inicio"]) for e in c["partido"].split(" vs ")}
        otros = {dueno[k] for k in claves if k in dueno} - {c["partido_id"]}
        if otros:
            continue
        for k in claves:
            dueno[k] = c["partido_id"]
        limpios.append(c)
    boletos = armar_boletos(limpios, cp["boletos"], int(cp["boleto_piernas"]))
    qm, rep_qm = armar_opciones(piernas, list(cp.get("que_meter", [3, 4, 5])))
    so, rep_so = armar_opciones(piernas, list(cp.get("sonadoras", [6, 8, 10])))
    nombres = {"que_meter": ("Opción A · la más probable", "Opción B", "Opción C"),
               "sonadoras": ("Soñadora 1", "Soñadora 2", "Soñadora 3")}
    for clave, lista in (("que_meter", qm), ("sonadoras", so)):
        for i, x in enumerate(lista):
            x["titulo"] = nombres[clave][i] if i < 3 else f"Opción {i + 1}"
    todos = [*qm, *so, *boletos]
    for x in todos:
        x.update(numeros_de_dinero(x["p"], cfg["mercado"]["casa_manual_nombre"], perfil))
    return {"dias": [str(d) for d in dias], "piernas_disponibles": len(piernas), "piernas_nfl": extras.get("nfl", 0), "piernas_tenis": extras.get("tenis", 0), "piernas_nba": extras.get("nba", 0), "que_meter": qm, "sonadoras": so, "boletos": boletos,
            "repiten_partidos": {"que_meter": rep_qm, "sonadoras": rep_so}, "avisos": avisos, "aviso_pago": _aviso_de_pago(todos),
            "cerebro2": auditoria,
            "nota": "Fútbol: de cada partido, la jugada más probable del menú (gana, doble oportunidad, PA(1) = anota el primer gol, goles, "
                    "ambos anotan, el otro anota) que pague al menos 1.08, comparada con el precio de varias casas (el mismo mercado, no una segunda opinión). NFL, NBA y "
                    "tenis: moneyline o líneas alternativas (una sola fuente de líneas, sin comparar). Probabilidad del parlay = "
                    "producto de sus piernas (partidos distintos). «Mete si paga» es la cuota que debe publicar tu casa si apuestas esa jugada "
                    "sola, con los impuestos ya descontados; en un parlay se cobran una sola vez, sobre lo que paga el boleto completo: "
                    "el mínimo que cuenta ahí es el del boleto. Ninguna combinada es segura."}


CAMPOS_PIERNA = ("partido_id", "liga", "partido", "inicio", "tipo", "jugada", "p")


def _regla_del_auditor(cfg: dict) -> dict:
    """Con qué auditó Cerebro 2 las piernas: su versión, sus umbrales y la huella de todo lo que lo configura (también el consenso de casas)."""
    from golmodel.cerebro2 import parlays as c2
    from golmodel.config import cargar_v3, hash_config
    cp = cfg["parlays_usuario"]["cerebro2"]
    consenso = cargar_v3()["cerebro2"]["consenso_mercado"]
    return {"version": c2.VERSION, "aviso_pp": cp["aviso_pp"], "veto_pp": cp["veto_pp"], "frescura_aviso_h": cp["frescura_aviso_h"],
            "config": hash_config({"parlays_usuario.cerebro2": cp, "cerebro2.consenso_mercado": consenso})}


def _pierna_registrada(pi: dict, regla: Callable[[], dict]) -> dict:
    """La pierna como se guarda. `casas_c2` = casas del consenso; `auditor` = la regla con que se auditó, o None si no se auditó."""
    c2 = pi.get("c2") or {}
    auditada = c2.get("estado") not in (None, "sin_auditar")
    return {**{k: pi.get(k) for k in CAMPOS_PIERNA}, "c2": c2.get("estado"), "p_c2": c2.get("p"), "casas_c2": c2.get("casas"),
            "auditor": regla() if auditada else None}


def registrar(conn, cfg: dict, dia: date, ahora: datetime, disparado_por: str, *, armado: dict | None = None) -> int:
    """Guarda lo que muestra la sección (parlays_registro) para medir su efectividad real. Mismas piernas el mismo día = una fila."""
    import hashlib
    import json
    r = armado if armado is not None else armar(conn, cfg, dia, ahora)
    regla = cache(lambda: _regla_del_auditor(cfg))               # una vez por corrida, y solo si hubo auditoría
    n = 0
    for seccion in ("que_meter", "sonadoras", "boletos"):
        for x in r.get(seccion) or []:
            piernas = [_pierna_registrada(pi, regla) for pi in x["piernas"]]
            firma = hashlib.sha1(json.dumps(sorted((str(pi["partido_id"]), pi["jugada"]) for pi in piernas)).encode()).hexdigest()[:16]
            cur = conn.execute("""INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma)
                                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s) ON CONFLICT (dia, seccion, firma) DO NOTHING""",
                               (dia, ahora, disparado_por, seccion, x.get("titulo") or seccion, x["n"], float(x["p"]),
                                json.dumps(piernas, default=str), firma))
            n += cur.rowcount
    return n
