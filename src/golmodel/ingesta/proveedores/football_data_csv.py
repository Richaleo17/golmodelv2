"""CSVs de football-data.co.uk: resultados y cuotas históricas (incluido el cierre).

Gratis y sin límite. Es la base del backtest y el respaldo del cierre para CLV.
Columnas: https://www.football-data.co.uk/notes.txt  (# VERIFICAR EN DOCUMENTACIÓN por liga)
"""
from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from golmodel.ingesta.proveedores.base import ErrorFormato, Proveedor
from golmodel.ingesta.proveedores.http import ClienteHTTP
from golmodel.ingesta.reglas_csv import ReporteLimpieza, filtrar_cuotas, filtrar_partidos
from golmodel.ingesta.tipos import Capacidad, CuotaExterna, PartidoExterno, Solicitud

log = logging.getLogger(__name__)
BASE_URL = "https://www.football-data.co.uk"
CODIGOS = {"EPL": ("E0", "principal"), "SA": ("I1", "principal"),
           "MX1": ("MEX", "extra"), "MLS": ("USA", "extra"), "BR1": ("BRA", "extra"),
           "LL": ("SP1", "principal"), "BUN": ("D1", "principal"), "L1": ("F1", "principal"),
           "ERE": ("N1", "principal"), "BEL": ("B1", "principal"), "POR": ("P1", "principal")}
ZONA_CSV = ZoneInfo("Europe/London")  # VERIFICAR EN DOCUMENTACIÓN: hora del campo Time

# (prefijo de casa, casa normalizada). Pre-partido = sin 'C'; cierre = con 'C'.
# 'Max' (máximo entre casas) no se carga: no es una casa real y su "margen" es negativo.
# Casas reales según football-data `notes.txt` (autoridad: el responsable del proyecto, 2026-11-09): B365, BW, IW, LB, PS, WH, VC.
# Se cargan TODAS para que el consenso independiente de Cerebro 2 (>= 3 casas) sea posible también en el histórico.
# Cada archivo solo trae las casas/columnas de su temporada y liga (`cuotas_desde_df` ignora las ausentes): el nº de casas
# por partido es un DATO, no una suposición — donde haya < 3 el gate de mercado queda en AVISO (techo CON_RESERVAS).
# BFD, BV, PP y SKB aparecen en los archivos de 2026/27, donde de las anteriores solo quedan B365 y BW. # VERIFICAR EN notes.txt
# (también BW). No están en `casas_elegibles` de Cerebro 2: agregarlas ahí lo decide el responsable.
# 'williamhill' es la MISMA clave que entrega The Odds API, para que vivo e histórico hablen de la misma casa.
CASAS = [("PS", "pinnacle"), ("B365", "bet365"), ("BW", "betway"), ("IW", "interwetten"), ("LB", "ladbrokes"),
         ("WH", "williamhill"), ("VC", "vcbet"), ("BFD", "betfred"), ("BV", "betvictor"), ("PP", "paddypower"), ("SKB", "skybet"),
         ("Avg", "promedio")]


def _columnas_1x2(pref: str, cierre: bool) -> dict[str, str]:
    c = "C" if cierre else ""
    return {f"{pref}{c}H": "1X2:1", f"{pref}{c}D": "1X2:X", f"{pref}{c}A": "1X2:2"}


def _columnas_ou(pref: str, cierre: bool) -> dict[str, str]:
    p = "P" if pref == "PS" else pref        # Pinnacle O/U usa 'P>2.5' / 'PC>2.5'
    c = "C" if cierre else ""
    return {f"{p}{c}>2.5": "OU:2.5:over", f"{p}{c}<2.5": "OU:2.5:under"}


def leer_csv(texto: str, liga: str) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(texto), encoding_errors="replace")
    df = df.rename(columns={"Home": "HomeTeam", "Away": "AwayTeam", "HG": "FTHG", "AG": "FTAG"})
    faltan = {"Date", "HomeTeam", "AwayTeam"} - set(df.columns)
    if faltan:
        raise ErrorFormato("football_data_csv", f"faltan columnas {faltan}")
    df = df.dropna(subset=["HomeTeam", "AwayTeam", "Date"]).copy()
    hora = (df["Time"].fillna("15:00").astype(str) if "Time" in df.columns
            else pd.Series("15:00", index=df.index))
    fecha = df["Date"].astype(str).str.strip()
    iso = fecha.str.match(r"\d{4}\D")                       # año primero: con `dayfirst` se leería con el día y el mes cambiados
    texto = fecha + " " + hora
    local = pd.to_datetime(texto.where(~iso), dayfirst=True, format="mixed").fillna(pd.to_datetime(texto.where(iso), format="mixed"))
    # La hora que se repite al terminar el horario de verano se lee como la segunda (GMT): una hora de duda es mejor que perder el partido.
    df["inicio"] = local.dt.tz_localize(ZONA_CSV, ambiguous=False, nonexistent="shift_forward").dt.tz_convert("UTC")
    df["liga"] = liga
    return df.dropna(subset=["inicio"])


def partidos_desde_df(df: pd.DataFrame) -> list[PartidoExterno]:
    salida = []
    for r in df.itertuples(index=False):
        fin = pd.notna(getattr(r, "FTHG", None)) and pd.notna(getattr(r, "FTAG", None))
        salida.append(PartidoExterno(
            fuente="football_data_csv", liga=r.liga, inicio=r.inicio.to_pydatetime(),
            local=str(r.HomeTeam).strip(), visitante=str(r.AwayTeam).strip(),
            estado="finalizado" if fin else "programado",
            temporada=str(getattr(r, "Season", "")) or None,
            goles_local=int(r.FTHG) if fin else None, goles_visitante=int(r.FTAG) if fin else None,
        ))
    return salida


def _numero(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None                          # descarta NaN


def cuotas_desde_df(df: pd.DataFrame, *, cierre: bool) -> list[CuotaExterna]:
    salida = []
    tipo = "cierre" if cierre else "prepartido"
    for pref, casa in CASAS:
        cols = {**_columnas_1x2(pref, cierre), **_columnas_ou(pref, cierre)}
        presentes = {c: s for c, s in cols.items() if c in df.columns}
        for r in df.to_dict("records"):
            inicio = r["inicio"].to_pydatetime()
            # Cierre: observado justo antes del inicio. Pre-partido: fecha desconocida;
            # football-data la toma ~viernes/martes previo -> se fecha 2 días antes (conservador).
            capt = inicio if cierre else inicio - pd.Timedelta(days=2).to_pytimedelta()
            for col, sel in presentes.items():
                v = _numero(r.get(col))             # celdas con texto («x», «-») cuentan como sin cuota
                if v is not None and v > 1.0:
                    salida.append(CuotaExterna("football_data_csv", casa, sel, v, tipo, capt,
                                               str(r["HomeTeam"]).strip(), str(r["AwayTeam"]).strip(),
                                               inicio))
    return salida


def ruta_csv(liga: str, anio_inicio: int | None) -> str:
    codigo, formato = CODIGOS[liga]
    if formato == "extra":
        return f"/new/{codigo}.csv"                       # todas las temporadas en un archivo
    if anio_inicio is None:
        raise ValueError("Las ligas principales necesitan año de temporada")
    yy = f"{anio_inicio % 100:02d}{(anio_inicio + 1) % 100:02d}"
    return f"/mmz4281/{yy}/{codigo}.csv"


class FootballDataCsv(Proveedor):
    nombre = "football_data_csv"
    capacidades = frozenset({Capacidad.RESULTADOS, Capacidad.CUOTAS_CIERRE, Capacidad.CUOTAS})
    ligas = frozenset(CODIGOS)

    def __init__(self, **kw: Any):
        self.http = ClienteHTTP(self.nombre, BASE_URL, **kw)

    def obtener(self, s: Solicitud) -> list[Any]:
        anio = int(s.temporada[:4]) if s.temporada else (s.desde or datetime.now(timezone.utc).date()).year
        if CODIGOS[s.liga][1] == "principal" and not s.temporada:
            fecha = s.desde or datetime.now(timezone.utc).date()
            anio = fecha.year if fecha.month >= 7 else fecha.year - 1
        df = leer_csv(self.http.get(ruta_csv(s.liga, anio), costo=0).text, s.liga)
        if s.desde:
            df = df[df["inicio"].dt.date >= s.desde]
        if s.hasta:
            df = df[df["inicio"].dt.date <= s.hasta]
        rep = ReporteLimpieza()
        df = filtrar_partidos(df, rep)
        if s.capacidad is Capacidad.RESULTADOS:
            datos: list[Any] = [p for p in partidos_desde_df(df) if p.estado == "finalizado"]
        else:
            cuotas = cuotas_desde_df(df, cierre=s.capacidad is Capacidad.CUOTAS_CIERRE)
            datos = [cuotas[k] for k in filtrar_cuotas(cuotas, rep).index]
        if rep.descartes:
            log.warning("football-data %s: descartes %s", s.liga, rep.descartes)
        return datos
