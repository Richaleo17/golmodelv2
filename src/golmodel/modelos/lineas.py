"""Líneas alternativas alrededor de la línea del mercado, para los deportes de puntos (NFL y NBA). Cada uno trae sus constantes medidas."""
from __future__ import annotations

from math import erf, exp, sqrt


def phi(x: float) -> float:
    return 0.5 * (1 + erf(x / sqrt(2)))


def _lineas(centro: float, amplitud: int) -> list[float]:
    c = int(centro) + 0.5
    return [c + k for k in range(-amplitud, amplitud + 1)]


def _totales(media: float, sigma: float, amplitud: int) -> list[dict]:
    return [{"linea": ln, "p_over": round(1 - phi((ln - media) / sigma), 4), "p_under": round(phi((ln - media) / sigma), 4)} for ln in _lineas(media, amplitud)]


def derivados(mu_local: float, total: float, *, sigma_equipo: float, amplitud_equipo: int, tramos: dict[str, dict], amplitud_tramo: int) -> dict:
    """Puntos por equipo y, por cada tramo (mitad o cuarto), ganador, 1x2 con empate, spreads y totales. `mu_local` = margen esperado del local.
    Un tramo trae `nombre`; `k_total` y `k_margen`, su parte del partido; `s_total` y `s_margen`, su dispersión; y `empate`, su tasa con margen 0."""
    out: dict = {"equipos": {lado: {"esperado": round(media, 1), "lineas": _totales(media, sigma_equipo, amplitud_equipo)}
                             for lado, media in (("local", (total + mu_local) / 2), ("visitante", (total - mu_local) / 2))}}
    for clave, t in tramos.items():
        m, tt = t["k_margen"] * mu_local, t["k_total"] * total
        pl = phi(m / t["s_margen"])
        emp = t["empate"] * exp(-m * m / (2 * t["s_margen"] ** 2))
        out[clave] = {
            "nombre": t["nombre"], "margen_esperado": round(m, 1), "total_esperado": round(tt, 1),
            "gana_local": round(pl, 4), "gana_visitante": round(1 - pl, 4),                              # moneyline del tramo (empate = devolución)
            "x12": {"local": round(pl * (1 - emp), 4), "empate": round(emp, 4), "visitante": round((1 - pl) * (1 - emp), 4)},
            "spreads_local": [{"linea": h, "p": round(phi((m + h) / t["s_margen"]), 4)} for h in _lineas(0, 10)],
            "spreads_visitante": [{"linea": h, "p": round(phi((-m + h) / t["s_margen"]), 4)} for h in _lineas(0, 10)],
            "totales": _totales(tt, t["s_total"], amplitud_tramo),
        }
    return out


def mas_cercana(lista: list[dict], clave: str, objetivo: float, minimo: float = 0.0) -> dict | None:
    """La línea cuya probabilidad queda más cerca de `objetivo` sin bajar de `minimo`."""
    ok = [x for x in lista if x[clave] >= minimo]
    return min(ok, key=lambda x: abs(x[clave] - objetivo)) if ok else None
