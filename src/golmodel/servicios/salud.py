"""Lo que se vigila de la propia app: que sus procesos den señal de vida, los cierres que nadie tomó, la memoria y el tamaño de la base.

Solo lee. Lo muestran `GET /estado`, como avisos, y `GET /salud/trabajos`. La sonda de Render no pasa por aquí: un aviso no debe hacer que reinicie la app.
"""
from __future__ import annotations

import re
import resource
import sys
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

from golmodel import repositorio as repo
from golmodel.servicios import cierre

NOMBRES = {repo.CIERRE: "El proceso de cuotas de cierre", repo.AUTO: "El hilo de actualizaciones automáticas"}
MB = 2**20
CGROUP = Path("/sys/fs/cgroup")
# Uso, límite y detalle de la memoria del contenedor, en las dos formas en que Linux los publica. Del detalle, lo guardado de archivos leídos.
_ARCHIVOS = (("memory.current", "memory.max", "memory.stat", "inactive_file"),
             ("memory/memory.usage_in_bytes", "memory/memory.limit_in_bytes", "memory/memory.stat", "total_inactive_file"))
_SIN_LIMITE = 2**50                                         # la forma vieja escribe un número enorme cuando no hay


def trabajos(conn, cfg: dict, ahora: datetime, procesos: Iterable[str] = repo.PROCESOS) -> dict:
    """Cuándo dio señal cada proceso y si ya se pasó de su margen (`salud.umbral_min`). Al automático se le espera más cuando su última señal dice que
    va a la mitad de una etapa: la calibración semanal pasa una hora en la misma."""
    latidos, margen, filas = repo.latidos(conn), cfg["salud"]["umbral_min"], []
    for p in procesos:
        ultimo, detalle = (latidos[p]["ultimo"], latidos[p]["detalle"]) if p in latidos else (None, None)
        tope = margen["auto_en_etapa"] if p == repo.AUTO and detalle else margen[p]
        edad = None if ultimo is None else max(ahora - ultimo, timedelta(0))
        filas.append({"proceso": p, "ultimo": ultimo, "minutos": None if edad is None else int(edad.total_seconds() // 60), "umbral_min": tope,
                      "atrasado": edad is None or edad > timedelta(minutes=tope), "detalle": detalle})
    atrasados = cierre.atrasados(conn, ahora, timedelta(minutes=margen["cierre"]))
    return {"ok": not atrasados and not any(f["atrasado"] for f in filas), "trabajos": filas, "cierres_atrasados": atrasados}


def _leer(ruta: Path) -> str:
    try:
        return ruta.read_text()
    except OSError:
        return ""


def _dato(ruta: Path, clave: str = "") -> int | None:
    """El número que sigue a `clave` en ese archivo; sin clave, el único que trae."""
    m = re.search(rf"^{clave}\s*(\d+)", _leer(ruta), re.M)
    return int(m[1]) if m else None


def memoria(cfg: dict, cgroup: Path = CGROUP, proceso: Path = Path("/proc/self/status")) -> dict:
    """La que usa el contenedor entero y cuánto es de su límite; fuera de uno, la de este proceso. Son tres archivos que el sistema tiene en memoria."""
    usada = limite = None
    for uso, tope, detalle, guardado in _ARCHIVOS:
        if (usada := _dato(cgroup / uso)) is not None:
            usada -= _dato(cgroup / detalle, guardado) or 0
            limite = _dato(cgroup / tope)
            break
    de = "proceso" if usada is None else "contenedor"
    if usada is None:
        kb = _dato(proceso, "VmRSS:")
        usada = kb * 1024 if kb else resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    limite_mb = cfg["salud"]["memoria_mb"] or (round(limite / MB) if limite and limite < _SIN_LIMITE else None)
    return {"usada_mb": round(usada / MB), "limite_mb": limite_mb, "pct": round(100 * usada / MB / limite_mb) if limite_mb else None, "de": de}


def bd_mb(conn) -> int:
    return round(conn.execute("SELECT pg_database_size(current_database()) AS b").fetchone()["b"] / MB)


def avisos(cfg: dict, vida: dict, memoria: dict) -> list[str]:
    """Uno nuevo se agrega también a `api/lector.py::FRASES`."""
    textos = [f"{NOMBRES[f['proceso']]} " + ("no ha dado señal de vida." if f["minutos"] is None else f"no da señal de vida desde hace {f['minutos']} min.")
              for f in vida["trabajos"] if f["atrasado"]]
    if n := vida["cierres_atrasados"]:
        textos.append(f"{n} cuota{'s' if n > 1 else ''} de cierre sin tomar a su hora en el último día.")
    if (memoria["pct"] or 0) >= cfg["salud"]["memoria_max_pct"]:
        textos.append(f"El servidor tiene la memoria al {memoria['pct']} % ({memoria['usada_mb']} de {memoria['limite_mb']} MB).")
    return textos
