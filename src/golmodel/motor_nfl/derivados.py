"""Mercados extra de NFL desde la línea del mercado (spread y total): puntos por equipo, 1.ª mitad y total par/impar.

Medido contra la línea de cierre (nflverse 2015-2025, 3,179 partidos; 1.ª mitad con el marcador por cuarto de ESPN 2023-2025, 816):
* puntos por equipo = (total ± margen)/2 con σ 9.16 (la normal acierta ~1 pt de -10 a +10 del esperado);
* 1.ª mitad: total = 0.5156·T (σ 8.62), margen = 0.6634·μ (σ 9.89), empate 6.0%; favorito 60-70% prometía 65.4% y salió 66.2%;
* el total del partido sale IMPAR el 53.0% de las veces (estable por temporada: 49.5-55.4%).
Total de touchdowns: no se agrega; la fuente no trae los TDs por partido para medirlo.
"""
from __future__ import annotations

from golmodel.modelos import lineas
from golmodel.modelos.lineas import mas_cercana
from golmodel.motor.valor import cuota_justa

SIGMA_EQUIPO = 9.16
MITAD = {"nombre": "1.ª mitad", "k_total": 0.5156, "k_margen": 0.6634, "s_total": 8.62, "s_margen": 9.89, "empate": 0.060}
P_IMPAR = 0.530


def derivados(mu_local: float, total: float) -> dict:
    """mu_local = margen esperado del local según la línea (spread del local −3.5 → +3.5); total = total de la línea."""
    d = lineas.derivados(mu_local, total, sigma_equipo=SIGMA_EQUIPO, amplitud_equipo=12, tramos={"1T": MITAD}, amplitud_tramo=10)
    return {"equipos": d["equipos"], "par_impar": {"impar": P_IMPAR, "par": round(1 - P_IMPAR, 3)}, "1T": d["1T"]}


def recomendadas(der: dict, local: str, visitante: str, mu_local: float) -> list[dict]:
    """Puntos del favorito ≈ 85% y spread de 1.ª mitad del favorito ≈ 85%."""
    fav, nombre = ("local", local) if mu_local >= 0 else ("visitante", visitante)
    out = []
    e = mas_cercana(der["equipos"][fav]["lineas"], "p_over", 0.85, 0.75)
    if e:
        out.append({"tipo": "equipo_total", "jugada": f"{nombre}: más de {e['linea']:.1f} puntos", "p": e["p_over"],
                    "detalle": "puntos de ese equipo en el juego"})
    s = mas_cercana(der["1T"]["spreads_local" if fav == "local" else "spreads_visitante"], "p", 0.85, 0.75)
    if s:
        out.append({"tipo": "mitad_spread", "jugada": f"1.ª mitad: {nombre} {s['linea']:+.1f}", "p": s["p"], "detalle": "spread de la primera mitad"})
    return [{**r, "cuota_justa": cuota_justa(r["p"]), "origen": "derivada", "origen_texto": "derivada de la línea de Las Vegas"} for r in out]
