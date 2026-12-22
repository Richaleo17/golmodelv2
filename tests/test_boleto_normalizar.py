"""Qué filas de un boleto entran al análisis (servicios/boleto.py): solo mercados de los 90 minutos que la app conoce, de una lista cerrada.
Se prueba por `resolver`, lo que recibe la pantalla:
· «ok» = todo lo leído se entendió y es un mercado del catálogo;
· «no_soportado» = hay algo que la app no conoce: se muestra el texto leído y no se puede elegir a mano;
· «no_reconocido» = el mercado sí se conoce pero falta un dato (la línea, el equipo, el sí/no): la persona lo elige.
Los textos son los de las casas que operan en México y sus variantes en español, inglés y portugués. Sin base de datos ni red."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from golmodel.servicios import boleto as bo

AHORA = datetime(2026, 11, 12, 18, tzinfo=timezone.utc)
CRUZ, AME = "Cruz Azul", "América"


@pytest.fixture
def leer(monkeypatch):
    """Lee UNA fila de un boleto y devuelve lo que ve la pantalla. `encabezado`: cómo escribe la casa el partido; `alias`: otros nombres en la base."""
    def _leer(mercado, seleccion, linea=None, *, equipos=(CRUZ, AME), encabezado=None, alias=(), partidos=None, **bloque):
        ps = partidos or [equipos]
        ps = [{"id": i + 1, "local_id": 10 * i + 1, "visitante_id": 10 * i + 2, "local": a, "visitante": b, "liga": "MX1", "inicio": AHORA + timedelta(hours=5)}
              for i, (a, b) in enumerate(ps)]
        nombres = {k: v for p in ps for k, v in ((p["local_id"], {p["local"]}), (p["visitante_id"], {p["visitante"]}))}
        for lado, nombre in alias:
            nombres[1 if lado == "local" else 2].add(nombre)
        monkeypatch.setattr(bo.repo, "partidos_de_dias", lambda conn, dias: ps)
        monkeypatch.setattr(bo.captura, "_nombres", lambda conn, _: nombres)
        a, b = encabezado or equipos
        fila = {"mercado_texto": mercado, "seleccion_texto": seleccion, "linea": linea, "cuota": 1.8}
        return bo.resolver(None, AHORA, ZoneInfo("America/Mexico_City"), {"partidos": [{"local": a, "visita": b, **bloque, "selecciones": [fila]}]})["legs"][0]
    return _leer


def _es(g, codigo):
    assert (g["estado"], g["seleccion"], g["motivo"]) == ("ok", codigo, "")


def _no_entra(g, mercado, seleccion):
    assert g["estado"] == "no_soportado" and g["seleccion"] is None and "no entra al análisis" in g["motivo"]
    for t in (mercado, seleccion):                                                     # la persona ve qué se leyó
        assert " ".join(str(t or "").split()) in " ".join(g["motivo"].split())


# ------------------------------------------------------------------ lo que se acepta
GANADOR = ["GANA", "Ganador", "GANADOR DEL PARTIDO", "Ganador partido", "Resultado", "Resultado final", "Resultado del partido", "Resultado Final (1X2)", "1X2", "1x2 - 90'",
           "Quién ganará", "Ganará el partido", "Ganador encuentro", "Partido - 1X2", "1X2 Ganador", "Ganador 3 vías", "Moneyline", "Money Line", "Línea de dinero", "Match Winner", "Match result", "Full Time Result", "To win the match",
           "Vencedor do encontro", "Resultado da partida", "Para vencer",
           "Ganador - Liga MX", "Ganador (Liga MX)", "Liga MX: Ganador del partido", "Cruz Azul vs América - Ganador del partido", "Ganador del partido (Cruz Azul vs. América)", "Liga MX | Cruz Azul v América | 1X2",
           "Ganador a 3 vías (1X2)", "3-Way Moneyline", "Partido - Línea de dinero", "Ganador del partido (sin incluir prórroga)", "Resultado final (sin incluir tiempo extra ni penales)"]
AMBOS = ["AMBOS ANOTAN", "Ambos equipos anotan", "Ambos equipos anotarán", "Ambos Equipos Marcan", "Ambos equipos marcarán", "Ambos equipos en anotar", "Ambos equipos anotan un gol", "Ambos equipos anotarán en el partido", "Anotan ambos equipos", "Los dos equipos marcan",
         "Ambos equipos anotan (Sí/No)", "BTTS", "Both Teams To Score", "Ambas marcam", "Ambas as equipes marcam", "Ambos marcan (BTTS)"]
GOLES = ["TOTAL DE GOLES", "Total de goles", "Goles", "GOLES TOTALES 90'", "Total", "Goles - Más/Menos", "Más/Menos", "Más/Menos total de goles", "Total de goles más / menos",
         "Más o menos goles", "Número total de goles", "Goles del partido", "Total de goles en el partido", "Altas/Bajas", "Altas y Bajas goles", "Over/Under", "O/U", "Goles +/-",
         "Total Goals Over/Under", "Match Goals", "Gols Mais/Menos", "Total de Gols", "Mais ou menos gols", "Líneas alternativas de goles", "Total de goles - Línea principal",
         "Líneas de goles adicionales", "Total de goles - Premier League", "Cruz Azul vs América - Total de goles"]
DOBLE = ["DOBLE OPORTUNIDAD", "Doble oportunidad", "Doble chance", "Double Chance", "Dupla Chance", "Chance dupla", "Dupla hipótese", "Doble Oportunidad (1X2)", "Doble Op.", "Resultado doble oportunidad", "Doble oportunidad - Serie A"]


@pytest.mark.parametrize("mercado", GANADOR)
def test_ganador_de_90_minutos(leer, mercado):
    for seleccion, codigo in ((CRUZ, "1X2:1"), (AME, "1X2:2"), ("Empate", "1X2:X"), ("X", "1X2:X"), ("Draw", "1X2:X")):
        _es(leer(mercado, seleccion), codigo)


@pytest.mark.parametrize("mercado", AMBOS)
def test_ambos_anotan(leer, mercado):
    for seleccion, codigo in (("Sí", "BTTS:si"), ("SI", "BTTS:si"), ("Yes", "BTTS:si"), ("Sim", "BTTS:si"), ("No", "BTTS:no"), ("Não", "BTTS:no"), (f"{mercado}: Sí", "BTTS:si")):
        _es(leer(mercado, seleccion), codigo)


@pytest.mark.parametrize("mercado", GOLES)
def test_total_de_goles(leer, mercado):
    for seleccion, linea, codigo in (("Más", 2.5, "OU:2.5:over"), ("Más de 2.5", None, "OU:2.5:over"), ("Más 2,5 goles", 2.5, "OU:2.5:over"), ("Menos de 3.5 goles", None, "OU:3.5:under"),
                                     ("↑ 1.5", None, "OU:1.5:over"), ("⬇️ 4.5", 4.5, "OU:4.5:under"), ("Over 0.5", None, "OU:0.5:over"), ("U 2.5", None, "OU:2.5:under")):
        _es(leer(mercado, seleccion, linea), codigo)


@pytest.mark.parametrize("mercado", DOBLE)
def test_doble_oportunidad(leer, mercado):
    for seleccion, codigo in (("Cruz Azul o empate", "DC:1X"), ("Empate o América", "DC:X2"), ("Cruz Azul o América", "DC:12"), ("América / Empate", "DC:X2"), ("1X", "DC:1X"), ("X2", "DC:X2"),
                              ("12", "DC:12"), ("1 o X", "DC:1X"), ("1X (Cruz Azul o empate)", "DC:1X"), ("Local o empate", "DC:1X"), ("Empate o visitante", "DC:X2"), ("Home or Draw", "DC:1X"),
                              ("Empate ou América", "DC:X2"), ("Cruz Azul gana o empata", "DC:1X")):
        _es(leer(mercado, seleccion), codigo)


@pytest.mark.parametrize("mercado,seleccion,codigo", [
    ("ANOTA", "Cruz Azul Sí", "ANOTA:local:si"), ("Equipo anota", "América: No", "ANOTA:visitante:no"), ("Cruz Azul anota", "Sí", "ANOTA:local:si"), ("América anotará", "No", "ANOTA:visitante:no"),
    ("Anota gol", CRUZ, "ANOTA:local:si"), ("Anota al menos un gol", AME, "ANOTA:visitante:si"), ("Equipo local anota", "Sí", "ANOTA:local:si"), ("Visitante marca", "No", "ANOTA:visitante:no"), ("Marca", "América Sí", "ANOTA:visitante:si"),
    ("Cruz Azul to score", "Yes", "ANOTA:local:si"),
])
def test_un_equipo_anota(leer, mercado, seleccion, codigo):
    _es(leer(mercado, seleccion), codigo)


@pytest.mark.parametrize("mercado,seleccion,linea,codigo", [
    ("Ganador (tiempo reglamentario)", CRUZ, None, "1X2:1"), ("Resultado tiempo regular", AME, None, "1X2:2"), ("Resultado en los 90 minutos", "Empate", None, "1X2:X"),
    ("Ganador 90'", CRUZ, None, "1X2:1"), ("90 min - Ganador", CRUZ, None, "1X2:1"), ("Resultado al final del tiempo reglamentario", CRUZ, None, "1X2:1"), ("Resultado tiempo completo", CRUZ, None, "1X2:1"),
    ("Tiempo Reglamentario", CRUZ, None, "1X2:1"), ("Tiempo regular", "Empate", None, "1X2:X"), ("Full Time", AME, None, "1X2:2"), ("Regulation time result", AME, None, "1X2:2"),
    ("Vencedor (tempo regulamentar)", AME, None, "1X2:2"), ("Ganador (90 min + tiempo añadido)", CRUZ, None, "1X2:1"), ("Ganador del partido (sin tiempo extra)", CRUZ, None, "1X2:1"),
    ("Total de goles (tiempo reglamentario)", "Más de 2.5", None, "OU:2.5:over"), ("Total de goles 90 minutos", "Menos 1.5", 1.5, "OU:1.5:under"), ("GOLES TOTALES 90´", "↑ 2.5", 2.5, "OU:2.5:over"),
    ("Ambos equipos anotan 90'", "Sí", None, "BTTS:si"), ("Doble oportunidad (90 min.)", "1X", None, "DC:1X"), ("Cruz Azul anota en 90 minutos", "Sí", None, "ANOTA:local:si"),
    ("Ganador", "Cruz Azul (90')", None, "1X2:1"), ("Total de goles", "Más de 2.5 (tiempo reglamentario)", None, "OU:2.5:over"),
])
def test_tiempo_reglamentario_si_es_90(leer, mercado, seleccion, linea, codigo):
    _es(leer(mercado, seleccion, linea), codigo)


@pytest.mark.parametrize("mercado,seleccion,codigo", [
    ("Ambos equipos anotan - Liga MX", "Sí", "BTTS:si"), ("Cruz Azul vs América: Ambos anotan", "No", "BTTS:no"), ("LaLiga | Doble oportunidad", "X2", "DC:X2"), ("Bundesliga - Cruz Azul anota", "Sí", "ANOTA:local:si"),
    ("Cruz Azul vs América - Más/Menos 2.5", "Más", "OU:2.5:over"), ("CRU vs AME - Ganador", AME, "1X2:2"), ("Club América - Ganador", AME, None),
])
def test_la_liga_o_el_partido_junto_al_mercado_no_estorban(leer, mercado, seleccion, codigo):
    g = leer(mercado, seleccion)
    _es(g, codigo) if codigo else _no_entra(g, mercado, seleccion)


@pytest.mark.parametrize("linea", [0, 0.0, "0", 90, 90.0, "90", "null", "None"])
def test_una_linea_vacia_o_de_los_90_minutos_no_estorba(leer, linea):
    """Un mercado sin línea: el 0, el 90 de los minutos y «null» no dicen nada. Cualquier otra línea es una variante (ver RECHAZADOS)."""
    for mercado, seleccion, codigo in (("Ganador", CRUZ, "1X2:1"), ("Resultado final", "Empate", "1X2:X"), ("Tiempo reglamentario", AME, "1X2:2"), ("Doble oportunidad", "1X", "DC:1X"), ("Ambos anotan", "Sí", "BTTS:si")):
        _es(leer(mercado, seleccion, linea), codigo)
    assert leer("Hándicap", CRUZ, linea)["estado"] == "no_soportado"
    assert leer("Total de goles", "Más", linea)["seleccion"] is None


@pytest.mark.parametrize("mercado,seleccion,linea,codigo", [
    ("GOLESTOTALES90'", "↑1.5", None, "OU:1.5:over"), ("TotalDeGoles", "Másde2.5", None, "OU:2.5:over"), ("total_de_goles", "MENOS2.5", None, "OU:2.5:under"), ("TOTAL DE\nGOLES", "Más\n2.5", None, "OU:2.5:over"),
    ("TOTAL DE GO-\nLES", "Más", 2.5, "OU:2.5:over"), ("GanadorDelPartido", "CRUZAZUL", None, "1X2:1"), ("Ganador\ndel partido", "Cruz\nAzul", None, "1X2:1"), ("1 X 2", CRUZ, None, "1X2:1"), ("1-X-2", CRUZ, None, "1X2:1"),
    ("AmbosEquiposAnotan", "SÍ", None, "BTTS:si"), ("Ambos\nequipos\nanotan", "No", None, "BTTS:no"), ("DobleOportunidad", "1 X", None, "DC:1X"), ("Doble\noportunidad", "Cruz Azul\no empate", None, "DC:1X"),
    ("Goles · Más/Menos", "Más • 2.5", None, "OU:2.5:over"), ("Total de goles", "Más (2.5)", None, "OU:2.5:over"), ("Total de goles", "Más 2½", None, "OU:2.5:over"), ("Total", "o2.5", None, "OU:2.5:over"),
    ("Total de goles", "+2.5", None, "OU:2.5:over"), ("Total de goles", "+ de 2.5", None, "OU:2.5:over"), ("Total de goles", "- de 2.5 goles", None, "OU:2.5:under"), ("Total de goles", "−2.5", None, "OU:2.5:under"), ("Total de goles", "- 2.5", None, "OU:2.5:under"), ("Total de goles", "Alta 2.5", None, "OU:2.5:over"),
    ("Total de goles", "Baja", 2.5, "OU:2.5:under"), ("Gols", "Mais de 1.5", None, "OU:1.5:over"), ("Gols", "Abaixo de 1.5", None, "OU:1.5:under"), ("Goles", "Menos de .5", None, "OU:0.5:under"), ("Goles", "Más que 2.5", None, "OU:2.5:over"),
    ("Total de goles", "Más 2.5", "2.5", "OU:2.5:over"), ("Total de goles", "Más", "2,5", "OU:2.5:over"),
])
def test_pegado_partido_o_con_otro_separador(leer, mercado, seleccion, linea, codigo):
    _es(leer(mercado, seleccion, linea), codigo)


@pytest.mark.parametrize("mercado,seleccion,linea,codigo", [
    ("Más/Menos 2.5", "Más", None, "OU:2.5:over"), ("Más/Menos 2.5 goles", "Menos de 2.5", 2.5, "OU:2.5:under"), ("Más de 2.5 goles", "Más de 2.5 goles", None, "OU:2.5:over"),
    ("Más de 2.5 goles", "Sí", None, "OU:2.5:over"), ("Menos de 3.5 goles", None, None, "OU:3.5:under"), ("Over 1.5 goals", "", 1.5, "OU:1.5:over"),
    ("Total de goles - Más de", "Más", 1.5, "OU:1.5:over"), ("Ambos anotan: Sí", None, None, "BTTS:si"),
])
def test_la_linea_o_el_lado_pueden_venir_en_el_mercado(leer, mercado, seleccion, linea, codigo):
    _es(leer(mercado, seleccion, linea), codigo)


@pytest.mark.parametrize("mercado,seleccion,codigo", [
    ("Ganador", "Cruz Azul -120", "1X2:1"), ("Ganador", "América (+350)", "1X2:2"), ("Ganador", "Empate 3.40x", "1X2:X"), ("Total de goles", "Más 2.5 −120", "OU:2.5:over"), ("Total de goles", "↑ 1.5 1.16x", "OU:1.5:over"),
])
def test_el_momio_junto_a_la_seleccion_no_estorba(leer, mercado, seleccion, codigo):
    _es(leer(mercado, seleccion), codigo)


# ------------------------------------------------------------------ nombres de los equipos
@pytest.mark.parametrize("seleccion,codigo", [
    ("1", "1X2:1"), ("2", "1X2:2"), ("Local", "1X2:1"), ("Visitante", "1X2:2"), ("Visita", "1X2:2"), ("Home", "1X2:1"), ("Away", "1X2:2"), ("1 - Cruz Azul", "1X2:1"), ("2 (América)", "1X2:2"), ("X (Empate)", "1X2:X"), ("Empate (X)", "1X2:X"),
    ("Cruz Azul (Local)", "1X2:1"), ("Gana Cruz Azul", "1X2:1"), ("América gana", "1X2:2"), ("Cruz Azul para ganar", "1X2:1"), ("Cruz Azul to win", "1X2:1"), ("Cruz Azul: Sí", "1X2:1"), ("Victoria de América", "1X2:2"), ("Cruz Azul - Ganador", "1X2:1"), ("Gana el local", "1X2:1"), ("CRUZ AZUL FC", "1X2:1"),
    ("Club América", "1X2:2"), ("C. Azul", "1X2:1"), ("CRU", "1X2:1"), ("AME", "1X2:2"), ("Amérca", "1X2:2"), ("América (F)", "1X2:2"), ("América Femenil", "1X2:2"),
])
def test_como_se_escribe_un_ganador(leer, seleccion, codigo):
    _es(leer("Ganador del partido", seleccion), codigo)


@pytest.mark.parametrize("equipos,encabezado,seleccion,codigo", [
    (("Man City", "Man United"), None, "Manchester City", "1X2:1"), (("Man City", "Man United"), None, "Man Utd", "1X2:2"), (("Mainz 05", "Schalke 04"), None, "Schalke 04", "1X2:2"),
    (("Tigres", "Monterrey"), ("Tigres UANL", "CF Monterrey"), "Tigres UANL", "1X2:1"), (("Brighton", "Chelsea"), ("Brighton & Hove Albion", "Chelsea"), "Brighton & Hove Albion", "1X2:1"),
    (("Porto", "Casa Pia"), ("FC Porto", "Casa Pia AC"), "Casa Pia", "1X2:2"), (("O'Higgins", "Colo Colo"), None, "O'Higgins", "1X2:1"), (("Bodo/Glimt", "Lyon"), None, "Bodo/Glimt", "1X2:1"),
    (("Real Madrid", "Real Sociedad"), None, "R. Madrid", "1X2:1"), (("St. Louis City", "LAFC"), None, "St Louis City", "1X2:1"), (("St. Louis City", "LAFC"), None, "LAFC", "1X2:2"),
    (("Spain", "Germany"), ("ESP", "ALE"), "ESP", "1X2:1"),
    (("Hamburg", "Porto"), None, "Hamburgo", "1X2:1"), (("Hamburg", "Porto"), None, "Hamburger SV", "1X2:1"), (("Hamburg", "Porto"), None, "Oporto", "1X2:2"), (("Freiburg", "Bologna"), None, "Friburgo", "1X2:1"), (("Freiburg", "Bologna"), None, "Bolonia", "1X2:2"),
    (("Colo Colo", "O'Higgins"), None, "Colo Colo FC", "1X2:1"), (("Colo Colo", "O'Higgins"), None, "Gana Colo-Colo", "1X2:1"), (("Gimnasia La Plata", "Boca"), None, "Gimnasia y Esgrima de La Plata", None),
    (("Cruz Azul", "América"), None, "AméricaFC", "1X2:2"),
])
def test_los_nombres_de_la_casa_se_entienden(leer, equipos, encabezado, seleccion, codigo):
    g = leer("Ganador", seleccion, equipos=equipos, encabezado=encabezado)
    _es(g, codigo) if codigo else _no_entra(g, "Ganador", seleccion)


def test_el_nombre_completo_que_da_el_lector_tambien_vale(leer):
    g = leer("Ganador", "España", equipos=("Spain", "Germany"), encabezado=("ESP", "ALE"), local_completo="España", visita_completo="Alemania")
    _es(g, "1X2:1")


@pytest.mark.parametrize("equipos,seleccion,codigo", [
    (("Bodo/Glimt", "Lyon"), "Bodo/Glimt o empate", "DC:1X"), (("O'Higgins", "Colo Colo"), "O'Higgins o empate", "DC:1X"), (("Betis", "Osasuna"), "Betis u Osasuna", "DC:12"),
    (("Man City", "Chelsea"), "MCI o CHE", "DC:12"), (("América", "Chivas"), "América (F) o empate", "DC:1X"),
])
def test_doble_oportunidad_con_nombres_dificiles(leer, equipos, seleccion, codigo):
    _es(leer("Doble oportunidad", seleccion, equipos=equipos), codigo)


# ------------------------------------------------------------------ lo que no entra: otro periodo, otra variante u otro mercado
RECHAZADOS = [
    # el periodo
    ("1T Ganador", CRUZ, None), ("Ganador 1T", CRUZ, None), ("Resultado 1er tiempo", CRUZ, None), ("Resultado 1er. Tiempo", CRUZ, None), ("RESULTADO PRIMER TIEMPO", CRUZ, None), ("Resultado1erTiempo", CRUZ, None),
    ("Resultado\n1er tiempo", CRUZ, None), ("Ganador primera mitad", CRUZ, None), ("Ganador 1ª mitad", CRUZ, None), ("Resultado al descanso", "Empate", None), ("Resultado medio tiempo", CRUZ, None),
    ("Medio Tiempo", CRUZ, None), ("1X2 - 1ª Parte", CRUZ, None), ("1X2 1H", CRUZ, None), ("1X2 HT", CRUZ, None), ("Half Time Result", CRUZ, None), ("1st Half Winner", CRUZ, None), ("Resultado do 1º tempo", CRUZ, None),
    ("Resultado intervalo", CRUZ, None), ("Ganador 2T", CRUZ, None), ("Ganador segundo tiempo", CRUZ, None), ("Gana cualquier mitad", CRUZ, None), ("Gana ambos tiempos", CRUZ, None),
    ("Total de goles 1er tiempo", "Más", 1.5), ("Goles 1T", "Más 0.5", None), ("Goles 2a mitad", "Menos 1.5", 1.5), ("Goles - 1.ª mitad", "Más de 0.5", None), ("Más/Menos 1er Tiempo", "Más", 1.5),
    ("First Half Goals", "Over 0.5", None), ("Gols 1º tempo", "Mais de 0.5", None), ("Goles primeros 15 minutos", "Más 0.5", None), ("Total 1H", "Más 1.5", None),
    ("Ambos anotan 1er tiempo", "Sí", None), ("Ambos equipos anotan en ambos tiempos", "No", None), ("Ambos marcan 2T", "Sí", None), ("Doble oportunidad 1T", "1X", None), ("Doble oportunidad - Descanso", "Cruz Azul o empate", None),
    ("Cruz Azul anota en el 1er tiempo", "Sí", None), ("Cruz Azul anota en ambos tiempos", "Sí", None),
    # el tiempo extra y la clasificación
    ("Ganador incl. tiempo extra", CRUZ, None), ("Ganador (incluye prórroga)", CRUZ, None), ("Ganador del partido (con penales)", CRUZ, None), ("Resultado final con alargue", CRUZ, None), ("Ganador ET", CRUZ, None),
    ("Total de goles incluyendo tiempo extra", "Más 2.5", None), ("Match Winner incl. overtime", CRUZ, None), ("Ganador tiempo reglamentario y prórroga", CRUZ, None), ("Se clasifica", CRUZ, None), ("Para clasificar", CRUZ, None),
    ("Avanza a la siguiente ronda", CRUZ, None), ("Ganador de la eliminatoria", CRUZ, None), ("Ganador de la serie", CRUZ, None), ("Ganador de la final", CRUZ, None), ("To qualify", CRUZ, None), ("Classifica-se", CRUZ, None),
    ("Ganador del torneo", CRUZ, None), ("Gana la copa", CRUZ, None),
    # el empate no apuesta y otras variantes del ganador
    ("Ganador (empate anula apuesta)", CRUZ, None), ("Empate no apuesta", CRUZ, None), ("Empate no válido", CRUZ, None), ("Ganador sin empate", CRUZ, None), ("Ganador 2 vías", CRUZ, None), ("Draw No Bet", CRUZ, None),
    ("Empate anula", CRUZ, None), ("DNB", CRUZ, None), ("Gana a cero", CRUZ, None), ("Gana sin recibir gol", CRUZ, None), ("Win to nil", CRUZ, None), ("Gana y más de 2.5", CRUZ, None), ("Gana por 2 o más", CRUZ, None),
    ("Margen de victoria", CRUZ, None), ("No gana", CRUZ, None), ("Gana o empata", CRUZ, None), ("Ganador con pago anticipado", CRUZ, None), ("Gana remontando", CRUZ, None),
    # el hándicap
    ("Hándicap 1X2", CRUZ, None), ("Hándicap", CRUZ, -1), ("Hándicap del partido", "Cruz Azul (-1)", None), ("Hándicap resultado", CRUZ, None), ("Hándicap asiático", "Cruz Azul -0.5", -0.5), ("Hándicap europeo", "Cruz Azul (0:1)", None),
    ("Asian Handicap", CRUZ, -1.5), ("Handicap 3 way", CRUZ, None), ("Spread", "Cruz Azul -1.5", None), ("Ganador", CRUZ, -1), ("Ganador", CRUZ, 0.5), ("Ganador", CRUZ, 9), ("Ganador", CRUZ, 45), ("Ganador", "Cruz Azul (0)", 0), ("Ganador", "Cruz Azul -1", None), ("Ganador", "Cruz Azul (+1)", None),
    ("Ganador", "Cruz Azul (1)", None), ("Ganador", "Cruz Azul 0:1", None), ("Ganador", "(-1) Cruz Azul", None), ("Ganador", "Empate (+1)", None), ("Resultado", "Cruz Azul −1.5", None), ("1X2", "1 (-1)", None),
    # la variante puede venir en la selección
    ("Ganador", "Cruz Azul 1T", None), ("Ganador", "Cruz Azul al descanso", None), ("Ganador", "Cruz Azul a cero", None), ("Ganador", "Cruz Azul (empate no apuesta)", None), ("Ganador", "Empate no apuesta", None),
    ("Resultado", "Cruz Azul/Empate", None), ("Resultado final", "Cruz Azul o empate", None), ("Ganador", "1X", None), ("Resultado", "Empate 1-1", None), ("Resultado", "Cruz Azul 2-1", None), ("Ganador", "Cruz Azul: No", None), ("Ganador", "Cruz Azul + de 2.5", None), ("Ganador", "Victoria de Cruz Azul a cero", None), ("Ganador", "Cruz Azul y más de 2.5", None),
    ("Ganador", "Cruz Azul remontando", None), ("Ganador", "Cruz Azul 前半", None), ("Ganador", "Ninguno", None), ("Total de goles", "Más 1.5 1er tiempo", 1.5), ("Total de goles", "Más 1.5 1T", 1.5),
    ("Total de goles", "Más de 2.5 y ambos anotan", 2.5), ("Total de goles", "Más 2.5 Cruz Azul", 2.5), ("Total de goles", "Más 4.5 tarjetas", 4.5), ("Ambos anotan", "Sí y más de 2.5", None), ("Ambos anotan", "Sí 1T", None),
    ("Doble oportunidad", "1X y más de 1.5", None), ("Doble oportunidad", "Cruz Azul o empate 1T", None), ("ANOTA", "Cruz Azul 2+", None), ("ANOTA", "Cruz Azul primero", None),
    # dos resultados (descanso y final) con el mismo lado
    ("Resultado", "Cruz Azul/Cruz Azul", None), ("Resultado final", "Empate/Empate", None), ("Ganador", "X/X", None), ("Ganador", "1/1", None), ("1X2", "2-2", None), ("Ganador", "Local/Local", None), ("Resultado", "Draw - Draw", None),
    ("Ganador", "América - América", None), ("Ganador", "CRU/CRU", None), ("Ganador", "AME/AME", None), ("Ganador", "C. Azul / C. Azul", None), ("Resultado", "Cruz Azul FC/Cruz Azul", None), ("Resultado", "Gana Cruz Azul / Cruz Azul", None),
    ("Resultado", "Cruz Azul\nCruz Azul", None), ("Resultado", "1 - Cruz Azul/Cruz Azul", None), ("Doble oportunidad", "1X/1X", None), ("Doble oportunidad", "Cruz Azul/Cruz Azul", None), ("Doble oportunidad", "Cruz Azul o empate/Cruz Azul o empate", None),
    ("ANOTA", "Cruz Azul/Cruz Azul", None), ("Ambos anotan", "Sí/Sí", None),
    # el periodo o la variante pegados al nombre
    ("Ganador", "AméricaHT", None), ("Ganador", "AméricaPT", None), ("Ganador", "AméricaST", None), ("Ganador", "AméricaDNB", None), ("Ganador", "América1T", None), ("Ganador", "Cruz AzulHT", None), ("Ganador", "CruzAzulPT", None), ("Ganador", "AmércaHT", None),
    ("Ganador", "HTAmérica", None), ("Ganador", "DNBAmérica", None), ("Ganador", "América PT", None), ("ANOTA", "AméricaPT", None), ("AméricaPT anota", "Sí", None), ("Doble oportunidad", "AméricaHT o empate", None),
    # la liga o el partido junto al mercado no tapan lo demás
    ("Ganador - Liga MX - 1er tiempo", CRUZ, None), ("Cruz Azul vs América - 1er tiempo - Ganador", CRUZ, None), ("Cruz Azul vs América 1T - Ganador", CRUZ, None), ("América vs Cruz Azul - Ganador", CRUZ, None), ("Tigres vs América - Ganador", CRUZ, None),
    ("Cruz Azul - Total de goles", "Más 1.5", 1.5), ("Gana Cruz Azul vs América - Total de goles", "Más 1.5", 1.5), ("Cruz Azul vs América", CRUZ, None), ("Liga MX", CRUZ, None), ("Ganador Liga MX", CRUZ, None), ("Ganador de la Liga MX", CRUZ, None),
    ("Ganador - Champions League", CRUZ, None), ("Ganador - Liguilla", CRUZ, None), ("Ganador (sin penales)", CRUZ, None), ("Ganador (sin prórroga, con penales)", CRUZ, None),
    # una promoción dice cuánto o cuándo se paga, no qué mercado es
    ("Cuota mejorada", CRUZ, None), ("Pago anticipado", CRUZ, None), ("Ganador - Pago anticipado", CRUZ, None), ("Cuota mejorada", "Más 2.5", 2.5),
    # goles por equipo y otros mercados de goles
    ("Total de goles Cruz Azul", "Más 1.5", 1.5), ("Goles de Cruz Azul", "Más", 1.5), ("Goles del local", "Más", 0.5), ("Goles por equipo", "Más 1.5", None), ("Total del equipo local", "Más 1.5", None), ("Team Total Goals", "Over 1.5", None),
    ("Goles exactos", "2", None), ("Total exacto de goles", "Más 2.5", None), ("Goles par/impar", "Par", None), ("Rango de goles", "2-3", None), ("Multigoles", "2-3 goles", None), ("Marcador exacto", "2-1", None),
    ("Resultado exacto", "Empate 1-1", None), ("Resultado correcto", "1-0", None), ("Correct Score", "2-1", None), ("Goles en ambas mitades", "Más 1.5", None), ("Total de goles asiático", "Más 2.5", 2.5), ("Goles al 80'", "Más 2.5", None),
    ("Primer gol", CRUZ, None), ("Primer equipo en anotar", CRUZ, None), ("Último gol", CRUZ, None), ("Próximo gol", CRUZ, None), ("Anota primero", CRUZ, None), ("No anota", CRUZ, None), ("Equipo en anotar", CRUZ, None),
    ("Anota 2 o más goles", CRUZ, None), ("Cruz Azul anota un penal", "Sí", None), ("Portería a cero", CRUZ, None), ("Al menos un equipo anota", "Sí", None),
    # líneas que la app no conoce
    ("Total de goles", "Más 5.5", 5.5), ("Total de goles", "Más de 2", None), ("Total de goles", "Más 2.0", 2.0), ("Total de goles", "Más 3", 3), ("Total de goles", "Más 2.25", 2.25), ("Total de goles", "Más 2¾", None),
    ("Total de goles", "Más 2.5, 3.0", 2.75), ("Total de goles", "Más 2.5/3", 2.5), ("Total de goles", "Más 2.5", 3.5), ("Total de goles", "Más 1.55", None), ("Total de goles", "Más", "2.5, 3"), ("Total de goles", "Más", -2.5),
    ("Ambos anotan", "Sí", 2.5), ("Doble oportunidad", "1X", -0.5), ("ANOTA", "Cruz Azul Sí", 1.5),
    # córners, tarjetas, tiros y jugadores
    ("TIROS DE ESQUINA", "Más 7.5", 7.5), ("Total de córners", "Más 2.5", 2.5), ("Corners", "Más 4.5", 4.5), ("Escanteios", "Mais de 4.5", None), ("Tarjetas totales", "Menos 4.5", 4.5), ("Total de tarjetas", "Más", 3.5), ("Total Cards", "Over 3.5", None),
    ("Cartões", "Mais de 3.5", None), ("Tiros a puerta", "Más 3.5", None), ("Total de remates", "Más 4.5", None), ("Faltas", "Más 4.5", None), ("Ganador de córners", CRUZ, None), ("Ambos equipos reciben tarjeta", "Sí", None),
    ("Goles del jugador", "Más", 0.5), ("Anota", "Raúl Jiménez", None), ("Anota en cualquier momento", "Raúl Jiménez", None), ("Goleador", "Raúl Jiménez", None), ("Anytime Goalscorer", "Raúl Jiménez", None), ("Fueras de juego", "Más 2.5", 2.5),
    # combinados del mismo partido
    ("Ganador y total de goles", "Cruz Azul y más de 2.5", None), ("Resultado y ambos anotan", "Cruz Azul / Sí", None), ("Resultado + Total de goles", "Cruz Azul + Más 2.5", None), ("Resultado/Total de goles", "Más 2.5", None),
    ("Ambos anotan y más de 2.5", "Sí", None), ("Ambos anotan / Más-Menos", "Sí / Más 2.5", None), ("Doble oportunidad y ambos anotan", "1X / Sí", None), ("Descanso/Final", "Cruz Azul/Cruz Azul", None),
    ("Resultado descanso/final", CRUZ, None), ("Resultado Medio Tiempo/Tiempo Completo", CRUZ, None), ("HT/FT", CRUZ, None), ("Doble resultado", "1X", None), ("Crear apuesta", "Cruz Azul gana, más de 2.5 goles", None),
    ("Cruz Azul gana y anota", "Sí", None), ("Cruz Azul gana/anota", "Sí", None), ("Anota", "2 Cruz Azul", None), ("Resultado y", CRUZ, None),
    # el texto quedó cortado: falta saber qué más decía
    ("Total de goles de", "Más 2.5", 2.5), ("Total de goles en", "Más 2.5", 2.5), ("Total de goles y", "Más 2.5", 2.5), ("Total de goles", "Más 2.5 y", 2.5), ("Ganador del partido…", CRUZ, None), ("Ganador del partido...", CRUZ, None),
    ("Total de goles", "Más 2.5…", 2.5), ("Ambos anotan", "Sí y", None), ("Cruz Azul anota un", "Sí", None), ("Cruz Azul anota", "Sí y", None), ("Doble oportunidad en", "1X", None),
    # textos sin un mercado conocido
    ("Partido", CRUZ, None), ("Especiales del partido", CRUZ, None), ("", CRUZ, None), (None, CRUZ, None), ("Mercado especial", "Sí", None), ("Rendimiento", CRUZ, None), ("ガナドール", CRUZ, None), ("Ganador ★ súper", CRUZ, None),
    ("Gana el sorteo", CRUZ, None), ("Resultados combinados", CRUZ, None), ("Totales de tiros", "Más 2.5", 2.5),
]


@pytest.mark.parametrize("mercado,seleccion,linea", RECHAZADOS)
def test_lo_que_no_esta_en_la_lista_no_entra(leer, mercado, seleccion, linea):
    _no_entra(leer(mercado, seleccion, linea), mercado, seleccion)


@pytest.mark.parametrize("mercado,seleccion", [("1T Ganador", CRUZ), ("Gana a cero", CRUZ), ("Hándicap 1X2", CRUZ), ("Resultado 1er tiempo", CRUZ), ("Total de goles 1er tiempo", "Más 1.5"), ("Medio tiempo", "Empate")])
def test_medio_tiempo_no_es_1x2(leer, mercado, seleccion):
    _no_entra(leer(mercado, seleccion), mercado, seleccion)


@pytest.mark.parametrize("seleccion", [CRUZ, AME, "Empate", "1", "Cruz Azul gana"])
@pytest.mark.parametrize("mercado", ["Partido", "PARTIDO", "Del partido", "Especial del partido", "Partido completo"])
def test_partido_no_basta_para_ganador(leer, mercado, seleccion):
    _no_entra(leer(mercado, seleccion), mercado, seleccion)


@pytest.mark.parametrize("mercado,seleccion", [
    ("Resultado 1er tiempo", CRUZ), ("Resultado al descanso", "Empate"), ("Hándicap del partido", CRUZ), ("Hándicap resultado", CRUZ), ("Ganador primera mitad", CRUZ), ("Gana a cero", CRUZ), ("Gana cualquier mitad", CRUZ),
    ("Ganador (empate anula apuesta)", CRUZ), ("Resultado descanso/final", CRUZ), ("Ganador de la eliminatoria", CRUZ), ("Total de goles 1er tiempo", "Más 1.5"), ("Goles 2a mitad", "Menos 1.5"),
])
def test_normalizar_rechaza_periodos_y_variantes(mercado, seleccion):
    codigo, motivo = bo.normalizar(mercado, seleccion, None, CRUZ, AME)
    assert codigo is None and mercado in motivo


@pytest.mark.parametrize("cualquiera", ["especial", "súper", "1T", "2+", "gratis", "★", "前半", "1/4", "&", "%", "…", "..."])
def test_cualquier_palabra_que_sobra_deja_la_fila_fuera(leer, cualquiera):
    """La lista es de lo que se acepta: no hace falta prever lo que se rechaza."""
    for mercado, seleccion in (("Ganador", CRUZ), ("1X2", "Empate"), ("Total de goles", "Más 2.5"), ("Ambos equipos anotan", "Sí"), ("Doble oportunidad", "1X"), ("Cruz Azul anota", "Sí")):
        assert leer(mercado, seleccion)["estado"] == "ok"
        for m, s in ((f"{mercado} {cualquiera}", seleccion), (f"{cualquiera} {mercado}", seleccion), (mercado, f"{seleccion} {cualquiera}")):
            assert leer(m, s)["estado"] == "no_soportado", (m, s)


# ------------------------------------------------------------------ mercado conocido con un dato que falta: la persona lo completa
@pytest.mark.parametrize("mercado,seleccion,linea,equipos,fragmento", [
    ("Total de goles", "Más", None, None, "línea"), ("Total de goles", None, 2.5, None, "más o menos"), ("Más/Menos 2.5", "Más/Menos 2.5", None, None, "más o menos"), ("Más de 2.5 goles", "Menos", 2.5, None, "más o menos"),
    ("Ambos anotan", None, None, None, "sí"), ("Ambos anotan", "Ambos anotan", None, None, "sí"), ("Ganador", None, None, None, "equipo"), ("Ganador", "Manchester", None, ("Man City", "Man United"), "equipo"),
    ("Doble oportunidad", CRUZ, None, None, "doble oportunidad"), ("Doble oportunidad", None, None, None, "doble oportunidad"), ("Anota", "Sí", None, None, "equipo"), ("Cruz Azul anota", "América", None, None, "equipo"),
])
def test_falta_un_dato_de_un_mercado_conocido(leer, mercado, seleccion, linea, equipos, fragmento):
    g = leer(mercado, seleccion, linea, equipos=equipos or (CRUZ, AME))
    assert g["estado"] == "no_reconocido" and g["seleccion"] is None and fragmento in g["motivo"]
    assert mercado in g["motivo"]


# ------------------------------------------------------------------ el encabezado de la fila
@pytest.mark.parametrize("encabezado", [("Cruz Azul", "América 1er tiempo"), ("Cruz Azul (Córners)", "América (Córners)"), ("Cruz Azul - 1T", "América"), ("Cruz Azul -1", "América"), ("Cruz Azul", "América (tarjetas)"),
                                        ("Cruz Azul", "AméricaHT"), ("Cruz Azul", "América1T"), ("Cruz Azul", "HTAmérica"), ("Cruz Azul", "América PT"), ("Cruz AzulDNB", "América")])
def test_un_encabezado_de_otro_mercado_no_entra(leer, encabezado):
    for seleccion in (encabezado[0], "Cruz Azul"):
        g = leer("Ganador", seleccion, encabezado=encabezado)
        assert g["seleccion"] is None and g["estado"] in ("no_soportado", "sin_partido")
    assert leer("Total de goles", "Más 2.5", encabezado=encabezado)["seleccion"] is None


def test_al_elegir_el_partido_la_seleccion_sugerida_es_del_catalogo(leer):
    """Encabezado ambiguo: se sugiere una selección solo si se lee igual en todos los partidos posibles."""
    dos = {"partidos": [("Man City", "Chelsea"), ("Man United", "Chelsea")], "encabezado": ("MAN", "CHE")}
    for mercado, seleccion, sugerida in (("Ganador", "CHE", "1X2:2"), ("Ganador", "MAN", "1X2:1"), ("Ganador", "Chelsea", "1X2:2"), ("Total de goles", "Más 2.5", "OU:2.5:over"), ("Ganador", "Man City", None)):
        g = leer(mercado, seleccion, **dos)
        assert (g["estado"], g["seleccion_sugerida"], len(g["opciones"])) == ("sin_partido", sugerida, 2)


@pytest.mark.parametrize("mercado,seleccion", [("Ganador", "Chelsea 1T"), ("Ganador 1T", "CHE"), ("Total de goles 1T", "Más 1.5"), ("Total de goles 1er tiempo", "Más 1.5"), ("Gana a cero", "CHE"), ("Total de córners", "Más 7.5"), ("Resultado", "CHE/CHE")])
def test_un_mercado_que_no_entra_no_se_puede_elegir_aunque_falte_saber_el_partido(leer, mercado, seleccion):
    """Encabezado ambiguo o fecha que no coincide: la pantalla solo deja elegir el partido si la fila es de un mercado que la app conoce."""
    for bloque in ({"partidos": [("Man City", "Chelsea"), ("Man United", "Chelsea")], "encabezado": ("MAN", "CHE")},
                   {"equipos": ("Man City", "Chelsea"), "encabezado": ("Man City", "CHE"), "fecha": "20/11"}):
        assert leer("Total de goles", "Más 2.5", **bloque)["opciones"]
        g = leer(mercado, seleccion, **bloque)
        _no_entra(g, mercado, seleccion)
        assert g["partido_id"] is None and not g.get("opciones") and not g.get("seleccion_sugerida")


def test_un_partido_sin_selecciones_leidas_sale_como_fila_que_no_entra(monkeypatch):
    monkeypatch.setattr(bo.repo, "partidos_de_dias", lambda conn, dias: [{"id": 1, "local_id": 1, "visitante_id": 2, "local": CRUZ, "visitante": AME, "liga": "MX1", "inicio": AHORA + timedelta(hours=5)}])
    monkeypatch.setattr(bo.captura, "_nombres", lambda conn, _: {1: {CRUZ}, 2: {AME}})
    for vacias in ([], None, ["Más 2.5"]):
        r = bo.resolver(None, AHORA, ZoneInfo("America/Mexico_City"), {"partidos": [{"local": CRUZ, "visita": AME, "selecciones": vacias}]})
        assert (r["n_ok"], r["n_total"], r["legs"][0]["estado"]) == (0, 1, "no_soportado") and "No leí ninguna selección" in r["legs"][0]["motivo"]


def test_el_motivo_explica_el_rechazo(leer):
    for mercado, linea, fragmento in (("Total de córners", 7.5, "no cubre"), ("Resultado 1er tiempo", None, "90 minutos"), ("Primer gol", None, "Primer gol"), ("Hándicap asiático", -1.5, "línea"), ("Marcador exacto", None, "no reconocido"),
                                      ("Cuota mejorada", None, "promoción")):
        assert fragmento in leer(mercado, CRUZ, linea)["motivo"]
    assert "Línea 5.5 fuera del catálogo" in leer("Total de goles", "Más 5.5")["motivo"]


# ------------------------------------------------------------------ textos fuera de lo normal
@pytest.mark.parametrize("raro", [None, "", " ", 0, 1, 12, 2.5, True, "\n", "-", "+", "…", "a" * 50_000, "mas " * 20_000, "goles total " * 5_000, "o " * 20_000, "9" * 5_000, "½" * 3_000, "😀", "１Ｔ", "‮"])
def test_un_texto_raro_no_truena_ni_se_acepta(leer, raro):
    t0 = time.monotonic()
    for mercado, seleccion, linea in ((raro, CRUZ, None), (raro, raro, None), ("Ganador", f"Cruz Azul {raro}1T", None), ("Total de goles", "Más", raro if raro != 2.5 else "x")):
        g = leer(mercado, seleccion, linea)
        assert g["seleccion"] is None and len(g["motivo"]) < 600
    assert time.monotonic() - t0 < 2


def test_un_nombre_de_equipo_larguisimo_no_entra_ni_tarda(leer):
    t0 = time.monotonic()
    for largo in ("Cruz Azul " * 3_000, "a b c d " * 3_000, "Cruz Azul" + " " * 400 + "1er tiempo", "x" * 50_000):
        for encabezado in ((largo, AME), (CRUZ, largo)):
            g = leer("Ganador", AME, encabezado=encabezado)
            assert g["seleccion"] is None and len(g["texto"]) <= 300 and len(g["motivo"]) < 600
        g = leer("Ganador", AME, local_completo=largo)
        assert g["estado"] == "no_soportado" and g["seleccion"] is None
        bo.normalizar("Ganador", CRUZ, None, CRUZ, AME, nl={largo}, nv={largo})
    assert time.monotonic() - t0 < 3


def test_el_lector_pide_el_mercado_completo():
    """Lo que no se copia de la imagen no se puede revisar: el periodo y la variante deben llegar en el texto."""
    for parte in ("mercado_texto", "periodo", "variante", "1er tiempo", "hándicap"):
        assert parte in bo.PROMPT
