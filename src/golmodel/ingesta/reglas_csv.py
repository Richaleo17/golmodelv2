"""Qué filas y cuotas de un CSV de football-data se aceptan. Las usan la carga del histórico (`limpieza.limpiar`) y la consulta diaria
(`FootballDataCsv.obtener`). Cada regla deja constancia en el reporte: nada se descarta en silencio.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import pandas as pd

from golmodel.ingesta.tipos import CuotaExterna
from golmodel.modelos.mercados import GRUPO_DE

MAX_GOLES = 15                 # por encima: error de captura
MARGEN_MIN, MARGEN_MAX = 0.0, 0.30   # margen fuera de rango -> cuotas del grupo descartadas


@dataclass
class ReporteLimpieza:
    filas_leidas: int = 0
    partidos: int = 0
    finalizados: int = 0
    descartes: dict[str, int] = field(default_factory=dict)

    def descartar(self, motivo: str, n: int) -> None:
        if n:
            self.descartes[motivo] = self.descartes.get(motivo, 0) + n


def filtrar_partidos(df: pd.DataFrame, rep: ReporteLimpieza) -> pd.DataFrame:
    """Filas de `leer_csv` con equipos distintos, marcador posible (o sin jugar) y sin repetir."""
    df = df.assign(HomeTeam=df["HomeTeam"].astype(str).str.strip(), AwayTeam=df["AwayTeam"].astype(str).str.strip())
    misma = df["HomeTeam"] == df["AwayTeam"]
    rep.descartar("local = visitante", int(misma.sum()))
    df = df[~misma].copy()

    for c in ("FTHG", "FTAG"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    # Partido sin jugar = ambos marcadores vacíos (válido). Un solo marcador vacío es error.
    jugado = df["FTHG"].notna() & df["FTAG"].notna()
    medio = df["FTHG"].notna() ^ df["FTAG"].notna()
    malo = medio | (jugado & ((df["FTHG"] < 0) | (df["FTAG"] < 0) | (df["FTHG"] > MAX_GOLES)
                              | (df["FTAG"] > MAX_GOLES) | (df["FTHG"] % 1 != 0) | (df["FTAG"] % 1 != 0)))
    rep.descartar("marcador inválido", int(malo.sum()))
    df = df[~malo]

    dia = df["inicio"].dt.date
    dup = df.assign(_d=dia).duplicated(subset=["HomeTeam", "AwayTeam", "_d"], keep="last")
    rep.descartar("duplicado", int(dup.sum()))
    return df[~dup]


def filtrar_cuotas(cuotas: Sequence[CuotaExterna], rep: ReporteLimpieza) -> pd.DataFrame:
    """Cuotas de mercados completos con un margen posible, con su `margen`. El índice es la posición en `cuotas`."""
    c = pd.DataFrame([x.__dict__ for x in cuotas])
    if c.empty:
        return c
    c["grupo"] = c["seleccion"].map(GRUPO_DE)
    clave = ["local", "visitante", "inicio", "casa", "tipo", "grupo"]
    tam_grupo = c.groupby("grupo")["seleccion"].transform("nunique")
    n_sel = c.groupby(clave)["seleccion"].transform("nunique")
    incompleto = n_sel < tam_grupo
    rep.descartar("grupo de cuotas incompleto", int(incompleto.sum()))
    c = c[~incompleto]
    m = c.groupby(clave)["cuota"].transform(lambda s: (1 / s).sum() - 1)
    fuera = (m < MARGEN_MIN) | (m > MARGEN_MAX)
    rep.descartar("margen fuera de rango", int(fuera.sum()))
    return c[~fuera].assign(margen=m[~fuera])
