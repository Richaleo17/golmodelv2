"""Barrido único: busca en ESPN (sin llave ni créditos) el marcador de los partidos «solo mercado» ya jugados que siguen sin resultado, por
viejos que sean. La actualización normal solo mira `calendario_espn.dias_atras_solo_mercado` días atrás.

    python scripts/cerrar_pendientes_solo_mercado.py            # muestra lo que haría, sin guardar
    python scripts/cerrar_pendientes_solo_mercado.py --aplicar  # lo guarda y lo anota en la bitácora

Usa DATABASE_URL y dice primero a qué base apunta. Solo cambia los partidos que lista. Al aplicar también quedan guardados los nombres que ESPN le
da a cada equipo, como en la actualización normal. Se puede repetir: lo ya cerrado no cambia. Lo que ESPN no cubre queda en la alerta «partidos jugados sin resultado».
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from golmodel import db, repositorio as repo, usuarios  # noqa: E402
from golmodel.config import cargar  # noqa: E402
from golmodel.ingesta.proveedores.espn import FuenteESPN  # noqa: E402
from golmodel.servicios import calendario_espn  # noqa: E402


def _como_estan(conn, ids: list[int]) -> dict[int, dict]:
    """Lo que el barrido puede cambiar de cada partido, con lo necesario para mostrarlo."""
    return {p["id"]: p for p in conn.execute("""
        SELECT p.id, l.codigo, p.inicio, el.nombre AS local, ev.nombre AS visitante, p.estado, p.goles_local, p.goles_visitante, p.resultado_fuente,
               p.espn_id, p.fase, (SELECT count(*) FROM conflictos_datos c WHERE c.partido_id = p.id AND NOT c.resuelto) AS conflictos
        FROM partidos p JOIN ligas l ON l.id = p.liga_id JOIN equipos el ON el.id = p.local_id JOIN equipos ev ON ev.id = p.visitante_id
        WHERE p.id = ANY(%s) ORDER BY p.inicio, p.id""", (ids,)).fetchall()}


def cerrar(conn, fuente: FuenteESPN, cfg: dict, ahora: datetime) -> tuple[list[dict], list[dict]]:
    """(los que cambiaron, los que siguen sin resultado; uno puede estar en las dos). No confirma la transacción."""
    corte = ahora - timedelta(hours=2)
    pendientes = repo.jugados_sin_resultado(conn, corte, solo_mercado=True)
    if not pendientes:
        return [], []
    ids = [p["id"] for p in pendientes]
    antes = _como_estan(conn, ids)
    c = (cfg.get("calendario_espn") or {}) | {"dias_atras": 0, "dias_adelante": 0,
                                              "dias_atras_solo_mercado": (ahora - pendientes[0]["inicio"]).days + 1}
    calendario_espn.conciliar(conn, fuente, cfg | {"calendario_espn": c}, ahora, forzar=True, solo_estos=set(ids))
    cambiados = [p for i, p in _como_estan(conn, ids).items() if p != antes[i]]
    if cambiados:
        usuarios.anotar_accion(conn, "pendientes_solo_mercado", "partidos", {str(p["id"]): antes[p["id"]] for p in cambiados},
                               {str(p["id"]): p for p in cambiados}, actor="cerrar_pendientes_solo_mercado.py")
    return cambiados, repo.jugados_sin_resultado(conn, corte, solo_mercado=True)


def destino(info) -> str:
    """A qué base apunta la conexión: servidor y nombre, nunca el usuario ni la contraseña."""
    aviso = "" if os.environ.get("DATABASE_URL") else "  (no hay DATABASE_URL: es la base local, no producción)"
    return f"Base: {info.dbname} en {info.host or 'este equipo'}{aviso}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Cierra con ESPN los partidos «solo mercado» jugados sin resultado.")
    ap.add_argument("--aplicar", action="store_true", help="guarda los cambios (sin esto, solo los muestra)")
    a = ap.parse_args()
    with db.bloqueo() as candado:                                 # no a la vez que una actualización
        print(destino(candado.info), flush=True)
        conn = db.conectar()
        try:
            cambiados, quedan = cerrar(conn, FuenteESPN(), cargar(), datetime.now(timezone.utc))
            conn.commit() if a.aplicar else conn.rollback()
        finally:
            conn.close()
    for p in cambiados:
        marcador = "" if p["goles_local"] is None else f" {p['goles_local']}-{p['goles_visitante']}"
        conflicto = " · con conflicto por resolver" if p["conflictos"] else ""
        print(f"  #{p['id']} {p['codigo']} {p['inicio']:%Y-%m-%d} {p['local']} vs {p['visitante']}: {p['estado']}{marcador}{conflicto}")
    print(f"{len(cambiados)} con cambio{'' if a.aplicar else ' (sin guardar: falta --aplicar)'}; {len(quedan)} siguen sin resultado:")
    for p in quedan:
        print(f"  #{p['id']} {p['codigo']} {p['inicio']:%Y-%m-%d}")


if __name__ == "__main__":
    main()
