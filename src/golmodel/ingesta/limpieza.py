"""Limpieza de CSVs de football-data.co.uk para modelado y backtest: un archivo → partidos, cuotas y reporte (reglas en `reglas_csv.py`)."""
from __future__ import annotations

import pandas as pd

from golmodel.ingesta.proveedores.football_data_csv import cuotas_desde_df, leer_csv
from golmodel.ingesta.reglas_csv import ReporteLimpieza, filtrar_cuotas, filtrar_partidos


def limpiar(texto_csv: str, liga: str) -> tuple[pd.DataFrame, pd.DataFrame, ReporteLimpieza]:
    rep = ReporteLimpieza()
    crudo = pd.read_csv(pd.io.common.StringIO(texto_csv), encoding_errors="replace")
    rep.filas_leidas = len(crudo)
    df = leer_csv(texto_csv, liga)
    rep.descartar("sin fecha/equipos/hora válida", rep.filas_leidas - len(df))
    df = filtrar_partidos(df, rep)

    partidos = pd.DataFrame({
        "inicio": df["inicio"], "liga": liga,
        "temporada": df["Season"].astype(str) if "Season" in df else None,
        "local": df["HomeTeam"], "visitante": df["AwayTeam"],
        "goles_local": df["FTHG"].astype("Int64"), "goles_visitante": df["FTAG"].astype("Int64"),
    }).sort_values("inicio").reset_index(drop=True)
    partidos["estado"] = partidos["goles_local"].notna().map({True: "finalizado", False: "programado"})
    rep.partidos = len(partidos)
    rep.finalizados = int((partidos["estado"] == "finalizado").sum())

    cuotas = [x for cierre in (False, True) for x in cuotas_desde_df(df, cierre=cierre)]
    return partidos, filtrar_cuotas(cuotas, rep), rep
