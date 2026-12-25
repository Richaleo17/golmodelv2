"""Lo que acompaña a una predicción (córners, tarjetas, bajas, forma y datos cargados a mano) usa solo lo que se sabía antes del partido, y
lo mostrado se puede volver a leer igual después. Con PostgreSQL real."""
from __future__ import annotations

import copy
import json
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import psycopg
import pytest

from golmodel import db, migraciones, repositorio as repo
from golmodel.api import lector
from golmodel.config import cargar
from golmodel.ingesta.normalizacion import ResolverEquipos, fusionar_equipo
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.integracion import mercados_extendidos as mx
from golmodel.modelos.matriz import matriz_marcadores
from golmodel.servicios import alineaciones, prediccion, sugerencias, vistas
from golmodel.servicios import pronostico_selecciones as ps
from tests.test_espn_alineaciones import FotMobFalsa, _montar_barca
from tests.test_inmutabilidad_bd import _carpeta, crear  # noqa: F401  (fixture: bases de prueba)

MIGRACION = "029_contexto_con_fecha.sql"
INICIO = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
AHORA = INICIO - timedelta(hours=6)
DIA = date(2026, 12, 5)
HORA, MIN = timedelta(hours=1), timedelta(minutes=1)
CFG = copy.deepcopy(cargar())
for _seccion in ("corners", "tarjetas"):
    CFG[_seccion]["min_partidos_liga"] = 60
RIGUROSO = "Árbitro Riguroso"


# ------------------------------------------------------------------ una liga pequeña con córners, tarjetas y árbitro
@pytest.fixture(scope="module")
def base(crear):  # noqa: F811
    """Ocho equipos, 112 partidos jugados y, en INICIO, Equipo 1 contra Equipo 2."""
    dsn = crear()
    azar = np.random.default_rng(84)
    with db.conectar(dsn) as c:
        ll = repo.ligas(c)["LL"]["id"]
        ids = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'España') RETURNING id", (f"Equipo {k}",)).fetchone()["id"] for k in range(1, 9)]
        cruces = [(a, b) for _ in range(2) for a in ids for b in ids if a != b]
        for n, (a, b) in enumerate(cruces):
            arbitro = RIGUROSO if n % 4 == 0 else "Árbitro Tranquilo"
            duro = 1.8 if arbitro == RIGUROSO else 1.0
            _jugado(c, ll, a, b, INICIO - timedelta(days=130 - n), tuple(azar.poisson((1.5, 1.1))), tuple(azar.poisson((5.6, 4.4))),
                    tuple(azar.poisson((2.0 * duro, 2.2 * duro))), arbitro)
        c.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2026-2027', %s, %s, %s)", (ll, INICIO, *ids[:2]))
    return dsn


@pytest.fixture
def bd(base):
    """Cada prueba trabaja en su transacción, que se deshace al final."""
    for cache in (mx._CACHE_CORNERS, mx._CACHE_TARJETAS):
        cache.clear()
    c = db.conectar(base)
    yield c
    c.rollback()
    c.close()


def _jugado(c, liga: int, local: int, visitante: int, inicio: datetime, goles, corners, amarillas, arbitro) -> int:
    pid = c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                       VALUES (%s, '2026-2027', %s, %s, %s, 'finalizado', %s, %s) RETURNING id""",
                    (liga, inicio, local, visitante, *map(int, goles))).fetchone()["id"]
    _estadisticas(c, pid, corners, amarillas, arbitro)
    return pid


def _estadisticas(c, pid: int, corners, amarillas, arbitro) -> None:
    c.execute("""INSERT INTO estadisticas_partido (partido_id, corners_local, corners_visitante, amarillas_local, amarillas_visitante, arbitro)
                 VALUES (%s, %s, %s, %s, %s, %s)""", (pid, *map(int, corners), *map(int, amarillas), arbitro))


def _partido(c) -> dict:
    return c.execute("SELECT * FROM partidos WHERE inicio = %s", (INICIO,)).fetchone()


def _recalcular(c, ahora: datetime, cfg: dict = CFG) -> dict:
    equipos = [r["id"] for r in c.execute("SELECT id FROM equipos WHERE nombre LIKE 'Equipo %'")]
    modelo = SimpleNamespace(peso_efectivo={str(e): 20.0 for e in equipos}, rho=-0.05,
                             matriz=lambda *a, gmax=10, **k: matriz_marcadores(1.6, 1.1, -0.05, gmax))
    version = c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config, config_hash,
                                                         codigo_version)
                           VALUES ('produccion', 'semanal', %s, 112, '{}', '{}', 'h', 'v') RETURNING id""", (ahora,)).fetchone()["id"]
    r = prediccion.recalcular(c, cfg, modelo, version, {}, [DIA], ahora)
    assert r["omitidos"] == []
    return r


def _diario(c, ahora: datetime, cfg: dict = CFG) -> dict:
    (p,) = sugerencias.panel(c, cfg, DIA, ahora)["partidos"]
    return p


def _extras(p: dict) -> dict[str, dict]:
    return {m["clave"]: m for m in p["mercados"] if m["clave"] in ("corners", "tarjetas")}


def _termina(c, pid: int) -> None:
    c.execute("UPDATE partidos SET estado = 'finalizado', goles_local = 4, goles_visitante = 0 WHERE id = %s", (pid,))
    _estadisticas(c, pid, (19, 17), (9, 8), RIGUROSO)


def _filas(c) -> list[dict]:
    return c.execute("SELECT * FROM mercados_extra_registro ORDER BY id").fetchall()


# ------------------------------------------------------------------ córners y tarjetas
def test_corners_de_un_dia_pasado_no_usan_el_propio_partido(bd):
    """Al día siguiente ya están sus estadísticas y su árbitro: el Diario sigue mostrando lo que se registró antes de empezar."""
    _recalcular(bd, AHORA)
    antes = _extras(_diario(bd, AHORA))
    assert set(antes) == {"corners", "tarjetas"}
    assert _extras(_diario(bd, INICIO + 30 * MIN)) == antes
    _termina(bd, _partido(bd)["id"])
    assert _extras(_diario(bd, INICIO + timedelta(days=1))) == antes


def test_cada_mercado_se_registra_con_la_version_de_su_modelo(bd):
    """El ajuste de las tarjetas no cambió: sus filas siguen con la versión que ya tenían, aunque la de los córners avance."""
    _recalcular(bd, AHORA)
    assert {f["mercado"]: f["version"] for f in _filas(bd)} == {"corners": "corners-nb-v2", "tarjetas": "corners-nb-v1"}


def test_cache_no_comparte_ajuste_entre_cortes_del_mismo_dia(bd):
    """Un partido jugado entre las dos consultas entra en la segunda, y la primera se puede rehacer igual. Sin datos nuevos no se reajusta."""
    p = _partido(bd)
    dia = INICIO.replace(hour=0) - timedelta(days=2)
    for ajustar in (lambda t: mx.modelo_corners(bd, p["liga_id"], CFG, t)[0], lambda t: mx.modelo_tarjetas(bd, p["liga_id"], CFG, t)):
        temprano = ajustar(dia + 10 * HORA)
        assert ajustar(dia + 11 * HORA) is temprano
        with bd.transaction(force_rollback=True):
            _jugado(bd, p["liga_id"], p["visitante_id"], p["local_id"], dia + 12 * HORA, (0, 0), (15, 0), (7, 0), RIGUROSO)
            tarde = ajustar(dia + 20 * HORA)
            assert tarde.n_partidos == temprano.n_partidos + 1 and tarde.mu(p["visitante_id"], p["local_id"]) != temprano.mu(p["visitante_id"], p["local_id"])
            assert ajustar(dia + 10 * HORA) == temprano


def test_al_fundir_un_equipo_duplicado_lo_suyo_sigue_y_el_ajuste_se_rehace(bd):
    """La fusión cambia de equipo a los partidos: las bajas y lo registrado van por partido y no se tocan; el ajuste guardado ya no sirve."""
    p = _partido(bd)
    pid, liga, duplicado = p["id"], p["liga_id"], p["local_id"]
    bd.execute("""INSERT INTO bajas_partido (partido_id, captura_partido_id, lado, jugador, tipo, fuente, capturado_en)
                  VALUES (%s, %s, 'local', 'Uno', 'lesion', 'fotmob', %s)""", (pid, pid, AHORA))
    bd.execute("""INSERT INTO mercados_extra_registro (partido_id, mercado, lado, linea, p, version, registrado_en)
                  VALUES (%s, 'corners', 'mas', 9.5, 0.5, 'x', %s)""", (pid, AHORA))

    def suyo():
        return [bd.execute(f"SELECT * FROM {t} WHERE partido_id = %s", (pid,)).fetchall() for t in ("bajas_partido", "mercados_extra_registro")]
    antes = suyo()
    assert mx.modelo_corners(bd, liga, CFG, AHORA)[0].conoce(duplicado) and mx.modelo_tarjetas(bd, liga, CFG, AHORA).conoce(duplicado)
    equipo = bd.execute("INSERT INTO equipos (nombre, pais) VALUES ('Equipo 1 FC', 'España') RETURNING id").fetchone()["id"]
    assert fusionar_equipo(bd, duplicado, equipo)["borrado"]
    assert [len(f) for f in antes] == [1, 1] and suyo() == antes
    for modelo in (mx.modelo_corners(bd, liga, CFG, AHORA)[0], mx.modelo_tarjetas(bd, liga, CFG, AHORA)):
        assert modelo.conoce(equipo) and not modelo.conoce(duplicado)


def test_se_registra_al_predecir_y_solo_cuando_cambia(bd):
    """Cada recálculo repite la cuenta; solo agrega fila si cambió lo que se ve."""
    p = _partido(bd)
    assert _recalcular(bd, AHORA)["mercados_extra"] == 2
    primeras = _filas(bd)
    assert [(f["partido_id"], f["mercado"], f["registrado_en"]) for f in primeras] == [(p["id"], m, AHORA) for m in ("corners", "tarjetas")]
    assert _recalcular(bd, AHORA + HORA)["mercados_extra"] == 0 and _filas(bd) == primeras
    for k in range(4):                                                         # llegan partidos jugados con muchos más córners y tarjetas
        _jugado(bd, p["liga_id"], p["local_id"], p["visitante_id"], AHORA - timedelta(days=20 + k), (1, 1), (14, 13), (6, 6), RIGUROSO)
    assert _recalcular(bd, AHORA + 2 * HORA)["mercados_extra"] == 2
    vistos = [_extras(_diario(bd, t)) for t in (AHORA + HORA, AHORA + 2 * HORA)]
    for clave, vieja, nueva in zip(("corners", "tarjetas"), primeras, _filas(bd)[2:]):
        assert [x[clave]["p"] for x in vistos] == [vieja["p"], nueva["p"]] and vieja["p"] != nueva["p"]          # a cada hora, lo de esa hora
        assert vistos[1][clave]["pick"] == f"{'Más' if nueva['lado'] == 'mas' else 'Menos'} de {float(nueva['linea'])}"


def test_empezado_el_partido_no_se_registra_ni_se_calcula(bd):
    """Sin nada registrado antes, el Diario no lo inventa después; y el detalle dice por qué no lo trae."""
    p = _partido(bd)
    _recalcular(bd, AHORA)
    antes = mx.mercados_partido(bd, p["id"], CFG, AHORA, con_jugadores=False)
    assert antes["corners"] and antes["tarjetas"] and antes["partido_ext"].corners
    bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (AHORA, p["id"]))                          # se adelantó: ya empezó a esa hora
    assert _extras(_diario(bd, AHORA + MIN)) == {}
    assert _recalcular(bd, AHORA + MIN)["mercados_extra"] == 0
    despues = mx.mercados_partido(bd, p["id"], CFG, AHORA + MIN)
    assert (despues["corners"], despues["tarjetas"], despues["jugadores"]) == (None, None, []) and any("ya empezó" in a for a in despues["avisos"])
    assert despues["partido_ext"].lambda_local == antes["partido_ext"].lambda_local and not despues["partido_ext"].corners


def test_si_no_se_puede_registrar_la_corrida_sigue_y_avisa(bd, monkeypatch):
    def falla(*a, **k):
        bd.execute("SELECT 1 / 0")
    monkeypatch.setattr(mx, "registrar", falla)
    r = _recalcular(bd, AHORA)
    (aviso,) = [a for a in r["avisos"] if "córners" in a]
    assert r["predicciones"] == 1 and aviso.startswith("1 partido ") and lector.frase(aviso) == aviso


# ------------------------------------------------------------------ bajas
class Fuente(FotMobFalsa):
    """FotMob con la lista que se le ponga. `al_responder` corre justo antes de contestar."""
    lista: dict = {}
    al_responder = staticmethod(lambda: None)

    def bajas(self, partido_id):
        self.pedidos += 1
        self.al_responder()
        return self.lista


def _baja(nombre: str, tipo: str = "lesión", regreso: str | None = None) -> dict:
    return {"id": "", "nombre": nombre, "tipo": tipo, "regreso": regreso}


def _nombres(bajas: dict) -> set[tuple]:
    return {(lado, b["nombre"], b["tipo"]) for lado in bajas for b in bajas[lado]}


def test_bajas_guardan_historial_y_se_leen_as_of(bd):
    pid, _ = _montar_barca(bd)
    inicio = bd.execute("SELECT inicio FROM partidos WHERE id = %s", (pid,)).fetchone()["inicio"]
    f, t1, t2 = Fuente(), inicio - 20 * HORA, inicio - 5 * HORA
    f.lista = {"local": [_baja("Rodri"), _baja("Pedri")], "visitante": []}
    alineaciones.sincronizar_fotmob(bd, f, t1)
    f.lista = {"local": [_baja("Rodri", "sanción")], "visitante": [_baja("Ayoze")]}
    assert alineaciones.sincronizar_fotmob(bd, f, t2)["bajas"] == 2
    ultima = {("local", "Rodri", "sanción"), ("visitante", "Ayoze", "lesión")}
    f.lista = {"local": [_baja("Gavi")], "visitante": []}
    alineaciones.sincronizar_fotmob(bd, f, inicio + 5 * MIN)                       # el partido ya empezó
    assert _nombres(alineaciones.bajas_confirmadas(bd, pid)) == ultima
    leer = lambda t: _nombres(alineaciones.bajas_confirmadas(bd, pid, t))          # noqa: E731
    assert leer(t1 - MIN) == set() and leer(t1) == leer(t2 - MIN) == {("local", "Rodri", "lesión"), ("local", "Pedri", "lesión")}
    assert leer(t2) == leer(inicio) == leer(inicio + HORA) == ultima
    assert alineaciones.analizar(bd, pid, t1)["previo"]["local"][0]["motivo"] == "lesión"
    assert alineaciones.analizar(bd, pid, t2)["previo"]["local"][0]["motivo"] == "sanción"


def test_una_baja_que_no_cambia_no_se_repite(bd):
    pid, _ = _montar_barca(bd)
    f, t = Fuente(), datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc)
    f.lista = {"local": [_baja("Rodri", regreso="Early December 2026")], "visitante": []}
    for k in range(4):
        alineaciones.sincronizar_fotmob(bd, f, t + k * 4 * HORA)
    assert f.pedidos == 4 and bd.execute("SELECT count(*) AS n, min(capturado_en) AS t FROM bajas_partido").fetchone() == {"n": 1, "t": t}


def test_las_bajas_llevan_la_hora_en_que_llegaron(bd):
    """La corrida empezó antes del partido y la respuesta llegó con el partido empezado: no es de antes."""
    pid, _ = _montar_barca(bd)
    inicio = bd.execute("SELECT inicio FROM partidos WHERE id = %s", (pid,)).fetchone()["inicio"]
    hora = [inicio - 2 * MIN]
    f = Fuente()
    f.lista = {"local": [_baja("Rodri")], "visitante": []}
    f.al_responder = lambda: hora.append(inicio + MIN)
    assert alineaciones.sincronizar_fotmob(bd, f, inicio - 10 * MIN, reloj=lambda: hora[-1])["bajas"] == 0
    assert bd.execute("SELECT count(*) AS n FROM bajas_partido").fetchone()["n"] == 0
    f.al_responder = lambda: hora.append(inicio - MIN)
    assert alineaciones.sincronizar_fotmob(bd, f, inicio - 10 * MIN, reloj=lambda: hora[-1])["bajas"] == 1
    assert bd.execute("SELECT capturado_en FROM bajas_partido").fetchone()["capturado_en"] == inicio - MIN


def test_una_baja_capturada_con_el_partido_empezado_no_se_lee(bd):
    """El partido se adelantó: la última lista llegó después de su inicio de ahora. Vale la que había antes."""
    pid, _ = _montar_barca(bd)
    inicio = bd.execute("SELECT inicio FROM partidos WHERE id = %s", (pid,)).fetchone()["inicio"]
    f = Fuente()
    for nombre, antes in (("Rodri", 5 * HORA), ("Pedri", 1 * HORA)):
        f.lista = {"local": [_baja(nombre)], "visitante": []}
        alineaciones.sincronizar_fotmob(bd, f, inicio - antes)
    assert _nombres(alineaciones.bajas_confirmadas(bd, pid)) == {("local", "Pedri", "lesión")}
    bd.execute("UPDATE partidos SET inicio = %s WHERE id = %s", (inicio - HORA, pid))
    for ahora in (None, inicio - HORA, inicio + HORA):
        assert _nombres(alineaciones.bajas_confirmadas(bd, pid, ahora)) == {("local", "Rodri", "lesión")}


@pytest.mark.parametrize("llega, guarda", [(MIN, 0), (-MIN, 1)])
def test_la_etapa_guarda_las_bajas_con_la_hora_en_que_llegaron(bd, llega, guarda):
    """La corrida empezó antes del partido; la hora de cada respuesta es la del reloj, no la del arranque."""
    pid, _ = _montar_barca(bd)
    inicio = bd.execute("SELECT inicio FROM partidos WHERE id = %s", (pid,)).fetchone()["inicio"]
    f = Fuente()
    f.lista = {"local": [_baja("Rodri")], "visitante": []}
    st = Estado(bd, CFG, inicio - 10 * MIN, ResolverEquipos(bd), repo.ligas(bd))
    r = Pipeline(CFG, {}, reloj=lambda: inicio + llega, fotmob=f)._etapa_alineaciones(st)
    assert (f.pedidos, r["fotmob"]["bajas"]) == (1, guarda)
    assert [b["capturado_en"] for b in bd.execute("SELECT capturado_en FROM bajas_partido")] == [inicio + llega] * guarda


# ------------------------------------------------------------------ forma
def test_forma_de_partido_jugado_no_incluye_su_resultado(bd):
    p = _partido(bd)
    _recalcular(bd, AHORA)
    antes = _diario(bd, AHORA)["forma"]
    assert len(antes["local"]) == len(antes["visitante"]) == 5
    _termina(bd, p["id"])
    _jugado(bd, p["liga_id"], p["visitante_id"], p["local_id"], INICIO + timedelta(days=4), (3, 0), (5, 5), (2, 2), None)
    assert _diario(bd, INICIO + timedelta(days=10))["forma"] == antes
    _jugado(bd, p["liga_id"], p["local_id"], p["visitante_id"], INICIO - timedelta(days=1), (2, 0), (5, 5), (2, 2), None)
    assert _diario(bd, AHORA)["forma"] == {"local": antes["local"][1:] + "G", "visitante": antes["visitante"][1:] + "P"}


# ------------------------------------------------------------------ lo que se carga a mano
CRUCE = "Equipo 1 vs Equipo 2"
A_MANO = {"cargar_bajas": {"local": [{"jugador": "Nueve", "rol": "delantero", "peso": "estrella"}]}, "cargar_motivacion": {"visitante": "necesita_ganar"}}
NOCHE = datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)                      # 5 de diciembre a las 20:00 en México


@pytest.mark.parametrize("cargador", sorted(A_MANO))
@pytest.mark.parametrize("fecha, aplica", [(date(2026, 12, 5), True), ("2026-12-05", True), (date(2026, 12, 6), False), (date(2025, 12, 5), False),
                                           ("05-12-2026", False), (None, False)])
def test_motivacion_y_bajas_manuales_exigen_fecha(monkeypatch, cargador, fecha, aplica):
    """Una entrada vale solo para el partido de su fecha, en el día de México. El mismo cruce de otra fecha no la hereda."""
    entrada = A_MANO[cargador] | ({} if fecha is None else {"fecha": fecha})
    for c in A_MANO:
        monkeypatch.setattr(ps, c, lambda e={CRUCE: entrada} if c == cargador else {}: e)
    club = prediccion._factores_club(CFG, {"local": "Equipo 1", "visitante": "Equipo 2", "inicio": NOCHE})
    seleccion = ps.pronosticar(None, CFG, "Equipo 1", "Equipo 2", inicio=NOCHE, lambda_mercado=(1.5, 1.2), sedes={})
    assert (club is not None) == bool(seleccion.factores.razones) == aplica
    sin_hora = ps.pronosticar(None, CFG, "Equipo 1", "Equipo 2", lambda_mercado=(1.5, 1.2), sedes={})
    assert sin_hora.factores.razones == []


def test_lo_manual_sin_fecha_se_avisa_y_no_detiene_la_corrida(bd, monkeypatch):
    assert ps.avisos_a_mano(CFG) == []                                      # los archivos del repo traen la suya
    limpio = _recalcular(bd, AHORA)["avisos"]
    monkeypatch.setattr(ps, "cargar_bajas", lambda: {CRUCE: A_MANO["cargar_bajas"], "A vs B": {"fecha": "ayer"}, "C vs D": {"fecha": DIA}, "E vs F": None})
    r = _recalcular(bd, AHORA + HORA)
    (aviso,) = [a for a in r["avisos"] if a not in limpio]
    assert r["predicciones"] == 1 and all(x in aviso for x in (CRUCE, "A vs B", "E vs F")) and "C vs D" not in aviso
    assert aviso in vistas.estado(bd, CFG, AHORA)["alertas"] and lector.frase(aviso) == aviso
    assert not _factores_guardados(bd)


def test_un_archivo_manual_que_no_se_puede_leer_se_avisa(bd, monkeypatch, tmp_path):
    malo = tmp_path / "motivacion.yaml"
    malo.write_text("partidos:\n  \"A vs B: {local", encoding="utf-8")
    leer = ps.cargar_motivacion
    monkeypatch.setattr(ps, "cargar_motivacion", lambda: leer(malo))
    (aviso,) = ps.avisos_a_mano(CFG)
    assert "Motivación" in aviso and aviso in _recalcular(bd, AHORA)["avisos"] and lector.frase(aviso) == aviso


# Un archivo de verdad, con una entrada buena (la del partido de la corrida) y una mal escrita, o ilegible completo.
ARCHIVO = {"cargar_bajas": "config/bajas.yaml", "cargar_motivacion": "config/motivacion.yaml"}
BUENA = {"cargar_bajas": f'  "{CRUCE}": {{fecha: 2026-12-05, local: [{{jugador: Nueve, rol: Delantero, peso: estrella}}]}}\n',
         "cargar_motivacion": f'  "{CRUCE}": {{fecha: 2026-12-05, visitante: necesita_ganar}}\n'}
ILEGIBLES = {                                                                 # (contenido, lo que dice el aviso)
    "ausente": (None, "no existe"), "vacío": (b"", "está vacío"), "solo comentarios": (b"# sin nada\n", "está vacío"),
    **{k: (v, "no se puede leer") for k, v in {
        "carpeta": ..., "Latin-1": 'partidos:\n  "Málaga vs Jaén": {}\n'.encode("latin-1"), "binario": b"\x00\x01", "dos documentos": b"partidos: {}\n---\npartidos: {}\n",
        "carácter imposible": b'partidos: {"A vs B\\U00110000": {}}\n', "carácter enorme": b'partidos: {"A vs B\\UFFFFFFFF": {}}\n', "anidado sin fin": b"partidos: " + b"[" * 5000}.items()},
    "sintaxis": (b'partidos:\n  "A vs B: {local', "renglón 2"), "tabulador": (b'partidos:\n\t"A vs B": {}\n', "renglón 2"),
    "una lista": (b"- partidos\n", "no trae «partidos»"), "un texto": (b"partidos\n", "no trae «partidos»"), "sin partidos": (b"partido: {}\n", "no trae «partidos»"),
    "partidos dos veces": (b"partidos: {}\npartidos: {}\n", "más de una vez"), "partidos es lista": (b'partidos:\n  - "A vs B"\n', "un mapa"),
    "partidos es texto": (b"partidos: A vs B\n", "un mapa"), "partidos se contiene": (b"partidos: &a [*a]\n", "un mapa")}
MALAS_DE_LAS_DOS = {
    "mes 14": "{fecha: 2026-14-05}", "30 de febrero": "{fecha: 2026-02-30}", "hora 25": "{fecha: 2026-12-05 25:00:00}", "día de tres cifras": "{fecha: 2026-12-051}",
    "sin fecha": "{local: }", "fecha en lista": "{fecha: [2026-12-05]}", "una lista": "[1, 2]", "un texto": "hola", "nada": "", "un número roto": "{fecha: 2026-12-05, local: 0b_}",
    "campo repetido": "{fecha: 2026-12-05, local: , local: }", "campo mal escrito": "{fecha: 2026-12-05, vistante: }", "campo que no es texto": "{fecha: 2026-12-05, [local]: }",
    "se contiene": "&a {fecha: 2026-12-05, local: [*a]}", "un mapa como lado": "{fecha: 2026-12-05, visitante: {jugador: Uno, rol: medio}}"}
MALAS = {
    "cargar_bajas": MALAS_DE_LAS_DOS | {k: f"{{fecha: 2026-12-05, local: {v}}}" for k, v in {
        "un nombre suelto": "Uno", "mapa vacío": "{}", "lista de nombres": "[Uno]", "jugador en lista": "[{jugador: [Uno], rol: medio}]", "sin jugador": "[{rol: medio}]",
        "rol que no existe": "[{jugador: Uno, rol: 7}]", "sin rol": "[{jugador: Uno}]", "peso que no existe": "[{jugador: Uno, rol: medio, peso: mucho}]",
        "un nombre que la base no guarda": '[{jugador: "U\\0no", rol: medio}]'}.items()},
    "cargar_motivacion": MALAS_DE_LAS_DOS | {"estado en lista": "{fecha: 2026-12-05, local: [necesita_ganar]}", "estado que no existe": "{fecha: 2026-12-05, local: 3}"}}
FACTOR = {"cargar_bajas": "Bajas de", "cargar_motivacion": "Motivación:"}


def _pon(monkeypatch, tmp_path, cargador: str, contenido) -> None:
    """`cargador` lee un archivo con ese contenido (None: no existe; ...: es una carpeta). El Equipo 1 tiene además un factor que no depende de él."""
    ruta, leer = tmp_path / "manual.yaml", getattr(ps, cargador)
    if contenido is ...:
        ruta.mkdir()
    elif contenido is not None:
        ruta.write_bytes(contenido.encode() if isinstance(contenido, str) else contenido)
    monkeypatch.setattr(ps, cargador, lambda: leer(ruta))
    monkeypatch.setitem(ps._CACHE, "sedes", {"Equipo 1": {"ambiente": 1.0}})


def _razones() -> tuple[str, str]:
    """Las de clubes y las de selecciones, que llegan a los archivos por dos caminos."""
    club = prediccion._factores_club(CFG, {"local": "Equipo 1", "visitante": "Equipo 2", "inicio": INICIO})
    seleccion = ps.pronosticar(None, CFG, "Equipo 1", "Equipo 2", inicio=INICIO, lambda_mercado=(1.5, 1.2), sedes=ps._CACHE["sedes"])
    return " ".join(club.razones), " ".join(seleccion.factores.razones)


@pytest.mark.parametrize("cargador", sorted(ARCHIVO))
@pytest.mark.parametrize("contenido, motivo", ILEGIBLES.values(), ids=ILEGIBLES)
def test_un_archivo_manual_ilegible_no_detiene_nada_y_se_avisa(bd, monkeypatch, tmp_path, cargador, contenido, motivo):
    _pon(monkeypatch, tmp_path, cargador, contenido)
    r, estado = _recalcular(bd, AHORA), vistas.estado(bd, CFG, AHORA)
    (aviso,) = [a for a in r["avisos"] if "a mano" in a]
    assert r["predicciones"] == 1 and ARCHIVO[cargador] in aviso and "no se aplica nada" in aviso and motivo in aviso
    assert aviso in estado["alertas"] and lector.frase(aviso) == aviso
    assert all("Ambiente" in x and FACTOR[cargador] not in x for x in _razones())                          # lo demás del partido sigue


@pytest.mark.parametrize("cargador, mala", [pytest.param(c, m, id=f"{c[7:]}-{k}") for c in sorted(MALAS) for k, m in MALAS[c].items()])
@pytest.mark.parametrize("al_final", [True, False])
def test_de_un_archivo_manual_se_descarta_solo_la_entrada_mal_escrita(monkeypatch, tmp_path, cargador, mala, al_final):
    entradas = [BUENA[cargador], f'  "Mala vs Otra": {mala}\n']
    _pon(monkeypatch, tmp_path, cargador, "partidos:\n" + "".join(entradas if al_final else reversed(entradas)))
    (aviso,) = ps.avisos_a_mano(CFG)
    assert ARCHIVO[cargador] in aviso and "Mala vs Otra" in aviso and CRUCE not in aviso and lector.frase(aviso) == aviso
    assert all("Ambiente" in x and FACTOR[cargador] in x for x in _razones())
    (tmp_path / "manual.yaml").write_text(f'partidos:\n  "{CRUCE}": {mala}\n', encoding="utf-8")           # y si la mala es la del partido
    assert CRUCE in ps.avisos_a_mano(CFG)[0] and all("Ambiente" in x and FACTOR[cargador] not in x for x in _razones())


@pytest.mark.parametrize("cargador", sorted(ARCHIVO))
def test_de_una_entrada_manual_repetida_no_se_elige_ninguna(monkeypatch, tmp_path, cargador):
    _pon(monkeypatch, tmp_path, cargador, f"partidos:\n{BUENA[cargador]}{BUENA[cargador]}")
    (aviso,) = ps.avisos_a_mano(CFG)
    assert f"{CRUCE}: está repetida" in aviso and all("Ambiente" in x and FACTOR[cargador] not in x for x in _razones())


@pytest.mark.parametrize("clave, fecha, sale", [("[Mala, Otra]", DIA, "renglón 3"), ("12", DIA, "12"), ("~", DIA, "~"), ("Mala - Otra", DIA, "Mala - Otra"),
                                                ('"Mala vs \\ud800Otra\\0\\n"', "ayer", "Mala vs ?Otra??")])
def test_una_entrada_manual_con_otra_clase_de_clave_se_avisa_y_el_aviso_se_puede_guardar(bd, monkeypatch, tmp_path, clave, fecha, sale):
    _pon(monkeypatch, tmp_path, "cargar_bajas", f"partidos:\n{BUENA['cargar_bajas']}  ? {clave}\n  : {{fecha: {fecha}}}\n")
    (aviso,) = ps.avisos_a_mano(CFG)
    assert f": {sale}: " in aviso and CRUCE not in aviso and lector.frase(aviso) == aviso and all("Nueve" in x for x in _razones())
    assert bd.execute("SELECT %s::jsonb ->> 0 AS a", (json.dumps([aviso]),)).fetchone()["a"] == aviso and aviso.encode()


@pytest.mark.parametrize("cargador, contenido", [(c, x) for c in sorted(ARCHIVO) for x in ("partidos:\n", "partidos: {}\n", "partidos: # hoy no hay\n")] + [
    ("cargar_motivacion", 'partidos: {"A vs B": {fecha: 2026-12-05, local: normal, visitante: }}\n'),
    ("cargar_bajas", 'partidos: {"A vs B": {fecha: "2026-12-05", local: [], visitante: [{jugador: 7, rol: medio}]}}\n')])
def test_un_archivo_manual_bien_escrito_no_avisa(monkeypatch, tmp_path, cargador, contenido):
    _pon(monkeypatch, tmp_path, cargador, contenido)
    assert ps.avisos_a_mano(CFG) == []


@pytest.mark.parametrize("cargador", sorted(ARCHIVO))
@pytest.mark.parametrize("mala", ["{fecha: 2026-12-05, local: *a5}", "{fecha: *f}", "*a1", "{<<: *f}", "{fecha: 2026-12-05, local: *nada}"])
def test_una_entrada_manual_que_copia_otro_dato_se_descarta_con_aviso(monkeypatch, tmp_path, cargador, mala):
    """Se escriben a mano: un dato que apunta a otro no se copia. Cinco listas, cada una con la anterior dos veces."""
    listas = "f: &f 2026-12-05\na0: &a0 [x]\n" + "".join(f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]\n" for i in range(1, 6))
    _pon(monkeypatch, tmp_path, cargador, f'{listas}partidos:\n{BUENA[cargador]}  "Mala vs Otra": {mala}\n')
    (aviso,) = ps.avisos_a_mano(CFG)
    assert "no se aplica: Mala vs Otra: usa «*»" in aviso and CRUCE not in aviso and lector.frase(aviso) == aviso
    assert all(FACTOR[cargador] in x for x in _razones())
    (tmp_path / "manual.yaml").write_text(f"{listas}partidos: *a5\n", encoding="utf-8")
    assert "no se aplica nada: el archivo usa «*»" in ps.avisos_a_mano(CFG)[0]


@pytest.mark.parametrize("cargador", sorted(ARCHIVO))
def test_un_archivo_manual_demasiado_grande_no_se_lee(monkeypatch, tmp_path, cargador):
    justo = f"partidos:\n{BUENA[cargador]}#".ljust(ps.TAMANO_MAX, ".")
    _pon(monkeypatch, tmp_path, cargador, justo)
    assert ps.avisos_a_mano(CFG) == [] and all(FACTOR[cargador] in x for x in _razones())
    with (tmp_path / "manual.yaml").open("ab") as f:
        f.write(b".")
    (aviso,) = ps.avisos_a_mano(CFG)
    assert "no se aplica nada: el archivo pesa más de" in aviso and lector.frase(aviso) == aviso
    with (tmp_path / "manual.yaml").open("ab") as f:
        f.truncate(200_000_000)
    tracemalloc.start()
    try:
        assert ps.avisos_a_mano(CFG) == [aviso] and tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("cargador", sorted(ARCHIVO))
def test_un_archivo_manual_anidado_de_mas_no_se_lee(monkeypatch, tmp_path, cargador):
    listas = ps.PROFUNDIDAD_MAX - 2                                                  # las otras dos: el archivo y «partidos»
    _pon(monkeypatch, tmp_path, cargador, f'partidos:\n{BUENA[cargador]}  "A vs B": {"[" * listas}{"]" * listas}\n')
    assert "no se aplica: A vs B: " in ps.avisos_a_mano(CFG)[0] and all(FACTOR[cargador] in x for x in _razones())
    (tmp_path / "manual.yaml").write_text(f'partidos:\n  "A vs B": {"[" * (listas + 1)}{"]" * (listas + 1)}\n', encoding="utf-8")
    (aviso,) = ps.avisos_a_mano(CFG)
    assert "no se aplica nada: el archivo no se puede leer" in aviso and "renglón 2" in aviso and lector.frase(aviso) == aviso


@pytest.mark.parametrize("trozo", ["a,", "[],", "{},", "? ,", "a: b,", "[", "{a: ", "!a ,", "&a ,", "*a,", "\n - a:", "\n - ", "\n a: ", "\n", " ", "#\n", "\\", "1_",
                                   "\u00a0", "é"], ids=ascii)
def test_ningun_archivo_manual_tarda(monkeypatch, tmp_path, trozo):
    _pon(monkeypatch, tmp_path, "cargar_bajas", "")
    for antes in ("", "partidos: {A vs B: [", "partidos: {", "partidos:\n A vs B:\n", 'partidos: {A vs B: "', "partidos:\n A vs B: >\n  "):
        relleno = (antes + trozo * ps.TAMANO_MAX).encode()[:ps.TAMANO_MAX].decode("utf-8", "ignore")
        (tmp_path / "manual.yaml").write_text(relleno, encoding="utf-8")
        inicio = time.process_time()                                                 # no cuenta lo que ocupen otros procesos
        avisos = ps.avisos_a_mano(CFG)
        assert time.process_time() - inicio < 1 and all(len(a) < 1500 for a in avisos), antes


@pytest.mark.parametrize("raro", ["\u00a0", "\u202f", "\u200b", "\ufeff", "\u2060"])
def test_lo_pegado_de_una_pagina_se_limpia(monkeypatch, tmp_path, raro):
    """Los espacios duros quedan como espacios y lo invisible se quita, también en los nombres con que se busca el partido."""
    e = raro if raro in "\u00a0\u202f" else raro + " "
    _pon(monkeypatch, tmp_path, "cargar_bajas", f"""partidos:
  "Equipo{e}1{raro} vs {e}Equipo{e}2{raro}":
   {e}fecha:{e}2026-12-05{raro}
    local: [{{jugador:{e}Juan{e}Pérez, rol: medio{raro}}}]
""")
    assert ps.avisos_a_mano(CFG) == [] and all("Bajas de Equipo 1: Juan Pérez" in x for x in _razones())
    motivacion, bajas = ps.a_mano(CFG, f"Equipo{e}1", f"Equipo 2{raro}", INICIO)                       # y si el nombre viene así en la base
    assert motivacion is None and bajas["local"][0]["jugador"] == "Juan Pérez"


@pytest.mark.parametrize("contenido, dice", [(..., "es una carpeta o falta permiso"), ("ñ".encode("latin-1"), "guárdalo"), (b"partidos: [", "está mal escrito"),
                                             (b"\x00", "está mal escrito")])
def test_por_que_no_se_puede_leer_se_dice_en_palabras_sencillas(monkeypatch, tmp_path, contenido, dice):
    _pon(monkeypatch, tmp_path, "cargar_bajas", contenido)
    (aviso,) = ps.avisos_a_mano(CFG)
    assert dice in aviso and "YAML" not in aviso


def test_un_aviso_de_lo_manual_no_crece_sin_tope(monkeypatch, tmp_path):
    """Dice las primeras y cuántas más hay. Un nombre o un campo larguísimo se corta."""
    _pon(monkeypatch, tmp_path, "cargar_bajas", "partidos:\n" + BUENA["cargar_bajas"] + "".join(f"  A{i} vs B:\n" for i in range(1000)))
    (aviso,) = ps.avisos_a_mano(CFG)
    assert "A0 vs B: " in aviso and aviso.endswith(f"; y {1000 - ps.ENTRADAS_EN_AVISO} más.") and lector.frase(aviso) == aviso
    assert aviso.count(" vs B: ") == ps.ENTRADAS_EN_AVISO and all("Nueve" in x for x in _razones())
    largo = "x" * 1000
    (tmp_path / "manual.yaml").write_text(f"partidos:\n  {{{largo}: , A vs B: {{{largo}: 1, {largo}: 2}}}}\n", encoding="utf-8")
    (aviso,) = ps.avisos_a_mano(CFG)
    assert len(aviso) < 500 and "xxx…" in aviso and "A vs B: «xxx" in aviso and "está repetido." in aviso


def _factores_guardados(c) -> list:
    return c.execute("SELECT cr_scores #> '{_bajas,local,factores}' AS f FROM predicciones ORDER BY id DESC LIMIT 1").fetchone()["f"]


def test_lo_manual_con_fecha_si_llega_a_la_prediccion(bd, monkeypatch):
    monkeypatch.setattr(ps, "cargar_bajas", lambda: {CRUCE: A_MANO["cargar_bajas"] | {"fecha": DIA}})
    _recalcular(bd, AHORA)
    assert any("Nueve" in r for r in _factores_guardados(bd))


# ------------------------------------------------------------------ la migración convive con la versión anterior
LISTA_ANTERIOR = "SELECT lado, jugador, tipo, regreso FROM bajas_partido WHERE partido_id = %s ORDER BY jugador"


def _guarda_la_anterior(c, pid: int, jugadores: dict[str, str], cuando: datetime) -> None:
    """Así reemplaza la lista de un partido la versión de antes de la migración."""
    c.execute("DELETE FROM bajas_partido WHERE partido_id = %s AND fuente = 'fotmob'", (pid,))
    for nombre, tipo in jugadores.items():
        c.execute("""INSERT INTO bajas_partido (partido_id, lado, jugador, externo_id, tipo, regreso, fuente, capturado_en)
                     VALUES (%s, 'local', %s, NULL, %s, NULL, 'fotmob', %s) ON CONFLICT DO NOTHING""", (pid, nombre, tipo, cuando))


def _lee_la_anterior(c, pid: int) -> dict[str, str]:
    return {f["jugador"]: f["tipo"] for f in c.execute(LISTA_ANTERIOR, (pid,))}


def test_la_version_anterior_sigue_leyendo_y_escribiendo_bajas(bd):
    """Durante un despliegue conviven, y se puede regresar a ella: ve una sola lista, sin repetidos, y no borra lo que ya es historial."""
    pid, _ = _montar_barca(bd)
    f, t = Fuente(), datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc)
    f.lista = {"local": [_baja("Rodri"), _baja("Pedri")], "visitante": []}
    alineaciones.sincronizar_fotmob(bd, f, t)
    f.lista = {"local": [_baja("Rodri", "sanción")], "visitante": []}
    alineaciones.sincronizar_fotmob(bd, f, t + 4 * HORA)
    assert _lee_la_anterior(bd, pid) == {"Rodri": "sanción"}
    _guarda_la_anterior(bd, pid, {"Rodri": "sanción", "Gavi": "lesión"}, t + 8 * HORA)
    _guarda_la_anterior(bd, pid, {"Gavi": "lesión"}, t + 9 * HORA)
    assert _lee_la_anterior(bd, pid) == {"Gavi": "lesión"}
    leer = lambda h: _nombres(alineaciones.bajas_confirmadas(bd, pid, t + h * HORA))                       # noqa: E731
    assert leer(0) == {("local", "Rodri", "lesión"), ("local", "Pedri", "lesión")} and leer(9) == {("local", "Gavi", "lesión")}
    f.lista = {"local": [_baja("Gavi"), _baja("Pedri")], "visitante": []}                                 # y la nueva sigue desde ahí
    alineaciones.sincronizar_fotmob(bd, f, t + 13 * HORA)
    assert _lee_la_anterior(bd, pid) == {"Gavi": "lesión", "Pedri": "lesión"} and leer(9) == {("local", "Gavi", "lesión")}


def test_una_baja_vigente_no_se_puede_repetir(bd):
    """Aunque quien la inserta no haya retirado la anterior: quien lee la lista vigente la ve una vez."""
    pid, _ = _montar_barca(bd)
    alta = """INSERT INTO bajas_partido (partido_id, lado, jugador, tipo, fuente, capturado_en) VALUES (%s, 'local', 'Rodri', 'lesión', 'fotmob', %s)"""
    t = datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc)
    bd.execute(alta, (pid, t))
    with pytest.raises(psycopg.errors.UniqueViolation), bd.transaction():
        bd.execute(alta, (pid, t + HORA))
    bd.execute(alta + " ON CONFLICT DO NOTHING", (pid, t + HORA))
    assert bd.execute("SELECT capturado_en FROM bajas_partido WHERE partido_id = %s", (pid,)).fetchall() == [{"capturado_en": t}]


def _espera(c, tabla: str) -> bool:
    e = c.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND relation = %s::regclass) AS e", (tabla,)).fetchone()["e"]
    c.rollback()
    return e


def test_la_029_no_estorba_a_una_corrida_de_la_version_anterior(crear, tmp_path):  # noqa: F811
    """La corrida ya escribió bajas y le falta escribir en `partidos`: cede la migración, que se vuelve a intentar. Y lo guardado se conserva."""
    dsn = crear(_carpeta(tmp_path / "sin_la_029", lambda nombre: nombre < MIGRACION))
    hasta = _carpeta(tmp_path / "hasta_la_029", lambda nombre: nombre <= MIGRACION)
    t = datetime(2026, 11, 21, 6, 0, tzinfo=timezone.utc)
    with db.conectar(dsn) as c:
        pid, _ = _montar_barca(c)
        _guarda_la_anterior(c, pid, {"Rodri": "lesión"}, t)
    with db.conectar(dsn) as corrida, db.conectar(dsn) as mira, db.conectar(dsn) as otra, ThreadPoolExecutor(1) as hilo:
        corrida.execute("SET statement_timeout = '5s'")
        corrida.commit()
        _guarda_la_anterior(corrida, pid, {"Rodri": "lesión", "Pedri": "sanción"}, t + HORA)
        inicio = time.monotonic()
        with pytest.raises(migraciones.Fallo) as fallo:
            migraciones.aplicar(otra, hasta)
        assert fallo.value.pasajero and time.monotonic() - inicio < 5                 # cede ella, y pronto: no agota la espera general (10 s)
        repo.marcar_bajas_revisadas(corrida, pid, t + HORA)                       # ahora la corrida tiene también `partidos`: la migración espera
        migra = hilo.submit(migraciones.aplicar, otra, hasta)
        limite = time.monotonic() + 8
        while not _espera(mira, "partidos"):
            assert time.monotonic() < limite and not migra.done()
            time.sleep(0.05)
        assert _lee_la_anterior(mira, pid) == {"Rodri": "lesión"}                 # mientras, quien solo lee no espera a nadie
        mira.rollback()
        _guarda_la_anterior(corrida, pid, {"Rodri": "lesión", "Pedri": "sanción"}, t + HORA)
        corrida.commit()
        assert migra.result(timeout=20) == [MIGRACION]
    with db.conectar(dsn) as c:
        despues = c.execute("SELECT * FROM bajas_partido ORDER BY jugador").fetchall()
        assert _lee_la_anterior(c, pid) == {"Rodri": "lesión", "Pedri": "sanción"} and {f["capturado_en"] for f in despues} == {t + HORA}
        assert _nombres(alineaciones.bajas_confirmadas(c, pid)) == {("local", "Rodri", "lesión"), ("local", "Pedri", "sanción")}
        c.execute((migraciones.DIRECTORIO / MIGRACION).read_text(encoding="utf-8"))                       # se puede repetir
        topes = {f["name"]: int(f["setting"]) for f in c.execute("SELECT name, setting FROM pg_settings WHERE name IN ('lock_timeout', 'deadlock_timeout')")}
        assert 0 < topes["lock_timeout"] < topes["deadlock_timeout"]               # ms: se rinde antes de que la base tenga que cortar a alguien
        assert c.execute("SELECT * FROM bajas_partido ORDER BY jugador").fetchall() == despues
