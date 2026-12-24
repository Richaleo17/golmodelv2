"""Los partidos de «solo mercado» ya jugados se cierran aunque su competición deje de estar activa, y los que siguen sin marcador se ven."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from golmodel import repositorio as repo
from golmodel.api import lector
from golmodel.config import cargar
from golmodel.ingesta.pipeline import Estado, Pipeline
from golmodel.ingesta.proveedores.base import SinPresupuesto
from golmodel.ingesta.proveedores.espn import EventoESPN
from golmodel.ingesta.tipos import CuotaExterna, PartidoExterno
from golmodel.servicios import calendario_espn, vistas
from tests.test_config import BASE, _con
from tests.test_fase_partidos_bd import base, bd  # noqa: F401 (fixtures)

CFG = cargar()
AHORA = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
H, DIA = timedelta(hours=1), timedelta(days=1)
UCL, NATIONS, SERIE_B = "soccer_uefa_champs_league", "soccer_uefa_nations_league", "soccer_italy_serie_b"


@pytest.fixture(autouse=True)
def _sin_memoria():
    calendario_espn._ULTIMA.clear()
    yield
    calendario_espn._ULTIMA.clear()


def _partido(bd, clave, hace, k=0, estado="programado"):  # noqa: F811
    liga, cache = repo.asegurar_liga_mercado(bd, clave, clave), {}
    eq = [repo.equipo_mercado(bd, liga["id"], f"{lado} {clave[7:]} {k}", cache) for lado in ("Casa", "Fuera")]
    return bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, 'mercado', %s, %s, %s, %s)
                         RETURNING id""", (liga["id"], AHORA - hace, *eq, estado)).fetchone()["id"]


def _guardado(bd, pid):  # noqa: F811
    p = bd.execute("SELECT * FROM partidos WHERE id = %s", (pid,)).fetchone()
    return p["estado"], p["goles_local"], p["goles_visitante"], p["resultado_fuente"]


class _Odds:
    """The Odds API: /sports con las claves `activas` y /scores con los marcadores de `finales` (clave -> hace cuánto empezó, o el error que da)."""
    nombre, regiones, mercados, ligas_claves = "odds_api", ["eu"], ["h2h", "totals"], {}

    def __init__(self, activas=(), finales=None):
        self.activas, self.finales, self.pedidas = activas, finales or {}, []

    def deportes_futbol(self):
        return [{"key": k, "title": k, "active": True} for k in self.activas]

    def eventos_deporte(self, clave, hasta):
        return []

    def resultados_deporte(self, clave, dias):
        self.pedidas.append((clave, dias))
        hace = self.finales.get(clave)
        if isinstance(hace, Exception):
            raise hace
        return [] if hace is None else [PartidoExterno("odds_api", clave, AHORA - hace, f"Casa {clave[7:]} 0", f"Fuera {clave[7:]} 0", "finalizado",
                                                       goles_local=2, goles_visitante=1)]


def _etapa(bd, prov, tipo="", **mercado):  # noqa: F811
    cfg = CFG | {"competiciones_mercado": CFG["competiciones_mercado"] | mercado}
    pipe = Pipeline(cfg, {"x": SimpleNamespace(eslabones=[SimpleNamespace(proveedor=prov)])}, reloj=lambda: AHORA)
    st = Estado(bd, cfg, AHORA, None, {})
    if tipo:
        st.tipo = tipo
    r = pipe._etapa_cuotas(st)
    r["avisos"] = [a for a in r["avisos"] if not a.startswith("Sin partidos programados")]
    return r


class _ESPN:
    """La fuente de ESPN: `eventos` por slug, cada uno en su día de Nueva York."""

    def __init__(self, eventos=None):
        self.por_slug, self.dias = eventos or {}, []

    def eventos(self, slug, fecha):
        self.dias.append((slug, fecha.date()))
        return [e for e in self.por_slug.get(slug, []) if e.inicio.astimezone(calendario_espn.ET).date() == fecha.date()]


def _ev(clave, hace, k=0, goles=(3, 1)):
    return EventoESPN(f"e{clave}{k}", AHORA - hace, "finalizado", "1", f"Casa {clave[7:]} {k}", "2", f"Fuera {clave[7:]} {k}", *goles)


# ------------------------------------------------------------------ /scores
def test_pendiente_con_clave_inactiva_se_consulta(bd):  # noqa: F811
    pid = _partido(bd, SERIE_B, 20 * H)
    prov = _Odds(finales={SERIE_B: 20 * H})
    r = _etapa(bd, prov)
    assert prov.pedidas == [(SERIE_B, 3)] and _guardado(bd, pid) == ("finalizado", 2, 1, "odds_api")
    assert r["mercado"]["resultados"] == {"guardados": 1, "pendientes": 0, "sin_consultar": [], "errores": []} and r["avisos"] == []


def test_los_marcadores_de_una_liga_con_modelo_no_se_pagan_aqui(bd):  # noqa: F811
    """Tiene su propia cadena de resultados: aquí solo se pagan los de las competiciones sin modelo."""
    liga = repo.ligas(bd)["EPL"]
    eq = [bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'Inglaterra') RETURNING id", (n,)).fetchone()["id"] for n in ("Uno T54", "Dos T54")]
    bd.execute("UPDATE ligas SET activa = true, odds_api_sport_key = 'soccer_epl' WHERE id = %s", (liga["id"],))
    bd.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado) VALUES (%s, '2026', %s, %s, %s, 'programado')""",
               (liga["id"], AHORA - 20 * H, *eq))
    prov = _Odds()
    r = _etapa(bd, prov)["mercado"]["resultados"]
    assert prov.pedidas == [] and (r["pendientes"], r["sin_consultar"]) == (0, [])


def test_resultados_pendientes_se_reportan(bd):  # noqa: F811
    pid = _partido(bd, SERIE_B, 20 * H)
    r = _etapa(bd, _Odds([SERIE_B], {SERIE_B: TimeoutError("x")}))
    assert r["mercado"]["resultados"] == {"guardados": 0, "pendientes": 1, "sin_consultar": [], "errores": [f"{SERIE_B}: TimeoutError"]}
    assert r["avisos"] == ["1 partido de «solo mercado» ya jugado sigue sin resultado."] == [lector.frase(a) for a in r["avisos"]]
    assert r["mercado"]["avisos"] == []                    # ahí un aviso significa que faltó revisar una copa (prediccion._copas_a_la_vista)
    assert _guardado(bd, pid)[0] == "programado"


class _ConPartidos(_Odds):
    """Todas con un partido mañana. `fallan`: clave -> el error que da al pedir sus cuotas; `mal`: las que traen algo que no se puede guardar."""

    def __init__(self, activas, fallan=None, mal=(), finales=None):
        super().__init__(activas, finales)
        self.fallan, self.mal = fallan or {}, mal

    def eventos_deporte(self, clave, hasta):
        return [PartidoExterno("odds_api", clave, AHORA + DIA, f"{clave} A", f"{clave} B", "programado", id_externo=clave)]

    def cuotas_deporte(self, clave, hasta):
        if clave in self.fallan:
            raise self.fallan[clave]
        return [CuotaExterna("odds_api", "pinnacle", "1X2:1", "x" if clave in self.mal else 2.0, "actual", AHORA, f"{clave} A", f"{clave} B", AHORA + DIA, clave)]


COPA, TURQUIA, ARGENTINA = "soccer_spain_copa_del_rey", "soccer_turkey_super_league", "soccer_argentina_primera_division"


@pytest.mark.parametrize("caso, esperado", [
    ("todo bien", []), ("no contesta", [TURQUIA]), ("sin créditos", [TURQUIA]), ("no se puede guardar", [TURQUIA]), ("tope", [ARGENTINA, TURQUIA]),
    ("marcadores", [TURQUIA])])
def test_la_etapa_guarda_que_competiciones_no_se_revisaron(bd, monkeypatch, caso, esperado):  # noqa: F811
    """Por su clave: `prediccion._copas_a_la_vista` ve con ella de qué ligas es."""
    fallan = {"no contesta": {TURQUIA: TimeoutError("x")}, "sin créditos": {TURQUIA: SinPresupuesto("odds_api", "x")}}.get(caso)
    prov = _ConPartidos([TURQUIA, UCL, ARGENTINA, COPA], fallan, [TURQUIA] if caso == "no se puede guardar" else ())
    if caso == "marcadores":
        _partido(bd, TURQUIA, 20 * H)
        prov.finales = {TURQUIA: 20 * H}
        real = repo.upsert_partido
        def falla(conn, liga, ext, *a, **k):
            if ext.estado == "finalizado":
                raise ValueError("x")
            return real(conn, liga, ext, *a, **k)
        monkeypatch.setattr(repo, "upsert_partido", falla)
    mk = _etapa(bd, prov, **({"max_creditos_por_actualizacion": 4} if caso == "tope" else {}))["mercado"]
    assert mk["sin_revisar"] == esperado and bool(mk["avisos"] or mk["con_error"]) is bool(esperado)


def test_la_previa_tambien_avisa_de_los_pendientes(bd, monkeypatch):  # noqa: F811
    _partido(bd, SERIE_B, 4 * DIA)
    monkeypatch.setattr(Pipeline, "_previa_hace_general", lambda *a: False)
    monkeypatch.setattr(Pipeline, "_partidos_previa", lambda *a: [{"solo_mercado": True}])
    r = _etapa(bd, _Odds(), tipo="previa_partido")
    assert r["partidos_previa"] == 1 and r["avisos"] == ["1 partido de «solo mercado» ya jugado sigue sin resultado."]


def test_una_femenil_de_selecciones_solo_se_consulta_si_tiene_pendientes(bd):  # noqa: F811
    femenil = f"{NATIONS}_women"
    prov = _Odds([NATIONS, femenil])
    _etapa(bd, prov)
    assert [c for c, _ in prov.pedidas] == [NATIONS]
    _partido(bd, femenil, 20 * H)
    prov = _Odds([NATIONS, femenil])
    _etapa(bd, prov)
    assert [c for c, _ in prov.pedidas] == [femenil, NATIONS]


def test_no_se_paga_por_partidos_que_scores_ya_no_trae(bd):  # noqa: F811
    _partido(bd, SERIE_B, 4 * DIA)
    prov = _Odds()
    r = _etapa(bd, prov)["mercado"]["resultados"]
    assert prov.pedidas == [] and (r["pendientes"], r["sin_consultar"]) == (1, [SERIE_B])


def test_un_partido_que_quiza_no_termina_no_se_consulta_ni_cuenta(bd):  # noqa: F811
    _partido(bd, SERIE_B, 1.5 * H)
    prov = _Odds()
    assert _etapa(bd, prov)["mercado"]["resultados"]["pendientes"] == 0 and prov.pedidas == []


@pytest.mark.parametrize("falla", [None, TimeoutError("x")])
def test_el_tope_de_creditos_cuenta_cada_consulta_y_los_pendientes_van_primero(bd, falla):  # noqa: F811
    claves = [f"soccer_copa_{k}" for k in range(4)]
    for c in claves:
        _partido(bd, c, 20 * H)
    prov = _Odds([NATIONS], dict.fromkeys(claves, falla))
    r = _etapa(bd, prov, max_creditos_resultados=6)["mercado"]["resultados"]
    assert [c for c, _ in prov.pedidas] == claves[:3] and r["sin_consultar"] == claves[3:] and r["pendientes"] == 4


def test_una_liga_excluida_no_se_consulta(bd):  # noqa: F811
    _partido(bd, SERIE_B, 20 * H)
    bd.execute("UPDATE ligas SET activa = false WHERE odds_api_sport_key = %s", (SERIE_B,))
    prov = _Odds()
    assert _etapa(bd, prov)["mercado"]["resultados"]["pendientes"] == 0 and prov.pedidas == []


# ------------------------------------------------------------------ ESPN
def test_conciliar_mira_atras_para_pendientes_de_solo_mercado(bd):  # noqa: F811
    pid = _partido(bd, UCL, 9 * DIA)
    f = _ESPN({"uefa.champions": [_ev(UCL, 9 * DIA)]})
    r = calendario_espn.conciliar(bd, f, CFG, AHORA)
    assert _guardado(bd, pid) == ("finalizado", 3, 1, "espn") and r["resultados"] == 1
    assert len(f.dias) == r["consultas"] == 9 + 1 + CFG["calendario_espn"]["dias_adelante"]          # desde el pendiente más viejo, no los 14
    f2 = _ESPN()
    calendario_espn.conciliar(bd, f2, CFG, AHORA, forzar=True)
    assert f2.dias == []                                                                              # ya no hay nada pendiente


def test_conciliar_no_mira_mas_atras_del_limite_ni_en_ligas_con_modelo(bd):  # noqa: F811
    _partido(bd, UCL, 16 * DIA)
    _partido(bd, UCL, 9 * DIA, k=1, estado="pospuesto")
    mx = repo.ligas(bd)["MX1"]
    eq = [bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'México') RETURNING id", (n,)).fetchone()["id"] for n in ("Uno T99", "Dos T99")]
    bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'x', %s, %s, %s)", (mx["id"], AHORA - 9 * DIA, *eq))
    f = _ESPN()
    calendario_espn.conciliar(bd, f, CFG, AHORA)
    assert f.dias == []


def test_los_dias_atras_de_solo_mercado_van_de_0_a_30(tmp_path):
    clave = "calendario_espn.dias_atras_solo_mercado"
    for v in (0, 30):
        cargar(_con(BASE, tmp_path, (clave, v)))
    for v in (-1, 31, 2.5):
        with pytest.raises(ValueError, match=clave):
            cargar(_con(BASE, tmp_path, (clave, v)))


# ------------------------------------------------------------------ /estado
def test_estado_avisa_de_los_jugados_sin_resultado(bd):  # noqa: F811
    def alertas():
        return [a for a in vistas.estado(bd, CFG, AHORA)["alertas"] if "sin resultado" in a]
    _partido(bd, SERIE_B, 5 * H)                                     # hoy: todavía puede llegar en la siguiente actualización
    _partido(bd, SERIE_B, 3 * DIA, k=1, estado="cancelado")
    assert alertas() == []
    _partido(bd, SERIE_B, 3 * DIA, k=2)
    assert alertas() == ["1 partido jugado sin resultado."]
    _partido(bd, UCL, 30 * DIA)
    assert alertas() == ["2 partidos jugados sin resultado."] == [lector.frase(a) for a in alertas()]


# ------------------------------------------------------------------ barrido único
def _guion():
    ruta = Path(__file__).resolve().parents[1] / "scripts" / "cerrar_pendientes_solo_mercado.py"
    spec = importlib.util.spec_from_file_location("cerrar_pendientes_solo_mercado", ruta)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_el_barrido_cierra_los_viejos_y_repetirlo_no_cambia_nada(bd):  # noqa: F811
    viejo, sin_fuente = _partido(bd, UCL, 35 * DIA), _partido(bd, SERIE_B, 30 * DIA)
    guion, f = _guion(), _ESPN({"uefa.champions": [_ev(UCL, 35 * DIA)]})
    cerrados, quedan = guion.cerrar(bd, f, CFG, AHORA)
    assert [p["id"] for p in cerrados] == [viejo] and [p["id"] for p in quedan] == [sin_fuente]
    assert _guardado(bd, viejo) == ("finalizado", 3, 1, "espn") and _guardado(bd, sin_fuente)[0] == "programado"
    anotadas = "SELECT count(*) AS n FROM acciones_admin WHERE accion = 'pendientes_solo_mercado'"
    assert bd.execute(anotadas).fetchone()["n"] == 1
    otra_vez, quedan = guion.cerrar(bd, f, CFG, AHORA)
    assert otra_vez == [] and [p["id"] for p in quedan] == [sin_fuente] and bd.execute(anotadas).fetchone()["n"] == 1


def _fila(bd, pid):  # noqa: F811
    return bd.execute("SELECT * FROM partidos WHERE id = %s", (pid,)).fetchone()


def _finalizado(bd, pid, gl, gv):  # noqa: F811
    bd.execute("""UPDATE partidos SET estado = 'finalizado', goles_local = %s, goles_visitante = %s, resultado_fuente = 'odds_api',
                  resultado_confirmado = true WHERE id = %s""", (gl, gv, pid))


def test_el_barrido_solo_toca_los_pendientes_que_lista(bd):  # noqa: F811
    """Ni un pospuesto, ni uno por jugar, ni uno con otro marcador, ni uno de una liga con modelo, aunque ESPN traiga eventos suyos."""
    pend = _partido(bd, UCL, 12 * DIA)
    ajenos = [_partido(bd, UCL, 10 * DIA, k=1, estado="pospuesto"), _partido(bd, UCL, -5 * DIA, k=2), _partido(bd, UCL, 9 * DIA, k=3),
              _partido(bd, NATIONS, 10 * DIA, estado="pospuesto"),
              _partido(bd, UCL, 11 * DIA, estado="pospuesto")]                                     # mismo cruce que el pendiente
    _finalizado(bd, ajenos[2], 1, 1)
    mx = repo.ligas(bd)["MX1"]
    eq = [bd.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'México') RETURNING id", (n,)).fetchone()["id"] for n in ("Uno T99", "Dos T99")]
    ajenos.append(bd.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, 'x', %s, %s, %s) RETURNING id",
                             (mx["id"], AHORA - 3 * H, *eq)).fetchone()["id"])
    antes = [_fila(bd, i) for i in ajenos]
    f = _ESPN({"uefa.champions": [_ev(UCL, 12 * DIA), _ev(UCL, 10 * DIA, 1), _ev(UCL, 3 * DIA, 2), _ev(UCL, 9 * DIA, 3)],
               "mex.1": [EventoESPN("mx", AHORA - 3 * H, "finalizado", "1", "Uno T99", "2", "Dos T99", 2, 0)]})
    cambiados, quedan = _guion().cerrar(bd, f, CFG, AHORA)
    assert [p["id"] for p in cambiados] == [pend] and quedan == [] and _guardado(bd, pend) == ("finalizado", 3, 1, "espn")
    assert [_fila(bd, i) for i in ajenos] == antes
    assert bd.execute("SELECT count(*) AS n FROM conflictos_datos").fetchone()["n"] == 0
    assert {slug for slug, _ in f.dias} == {"uefa.champions"}                                        # sin pendientes no se pregunta


@pytest.mark.parametrize("estado, goles", [("pospuesto", None), ("finalizado", (3, 1))])
def test_el_evento_de_otro_partido_del_mismo_cruce_no_se_le_da_al_pendiente(bd, estado, goles):  # noqa: F811
    """El evento es del otro partido. Si ese ya tiene marcador, el pendiente es un repetido; si no, los dos se quedan como estaban."""
    pend, otro = _partido(bd, UCL, 12 * DIA), _partido(bd, UCL, 10 * DIA, estado="programado" if goles else estado)
    if goles:
        _finalizado(bd, otro, *goles)
    antes = _fila(bd, otro)
    cambiados, quedan = _guion().cerrar(bd, _ESPN({"uefa.champions": [_ev(UCL, 10 * DIA)]}), CFG, AHORA)
    assert _fila(bd, otro) == antes and _guardado(bd, pend) == ("cancelado" if goles else "programado", None, None, None)
    assert [p["id"] for p in cambiados] == ([pend] if goles else []) and [p["id"] for p in quedan] == ([] if goles else [pend])


def test_el_barrido_lista_tambien_el_que_cambia_y_sigue_pendiente(bd):  # noqa: F811
    """ESPN lo tiene a otra hora y todavía sin marcador: cambia la fila, así que sale en la lista y en la bitácora."""
    pid = _partido(bd, UCL, 12 * DIA)
    ev = EventoESPN("x", AHORA - 11 * DIA, "programado", "1", f"Casa {UCL[7:]} 0", "2", f"Fuera {UCL[7:]} 0")
    cambiados, quedan = _guion().cerrar(bd, _ESPN({"uefa.champions": [ev]}), CFG, AHORA)
    assert [p["id"] for p in cambiados] == [p["id"] for p in quedan] == [pid] and cambiados[0]["inicio"] == ev.inicio
    a = bd.execute("SELECT antes, despues FROM acciones_admin WHERE accion = 'pendientes_solo_mercado'").fetchone()
    assert (a["antes"][str(pid)]["espn_id"], a["despues"][str(pid)]["espn_id"]) == (None, "x")


def test_sin_aplicar_no_se_guarda_nada_y_aplicar_guarda_lo_que_se_mostro(admin_dsn, monkeypatch, capsys):
    """Contra una base propia, porque el guion confirma. Lo que dice en seco es lo que escribe con --aplicar."""
    import uuid

    import psycopg
    from golmodel import db, migraciones
    nombre, raiz = f"golmodel_t99_{uuid.uuid4().hex[:8]}", Path(__file__).resolve().parents[1]
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {nombre}")
        try:
            with psycopg.connect(dsn) as c:
                c.execute((raiz / "db/schema.sql").read_text())
                c.execute("SET search_path TO golmodel, public")
                c.execute((raiz / "db/seed.sql").read_text())
            with db.conectar(dsn) as c:
                migraciones.aplicar(c)
                pend, sin_fuente = _partido(c, UCL, 35 * DIA), _partido(c, SERIE_B, 30 * DIA)
                pospuesto = _partido(c, UCL, 34 * DIA, k=1, estado="pospuesto")
            guion = _guion()
            monkeypatch.setenv("DATABASE_URL", dsn)
            monkeypatch.setattr(guion, "FuenteESPN", lambda: _ESPN({"uefa.champions": [_ev(UCL, 35 * DIA), _ev(UCL, 34 * DIA, 1)]}))
            monkeypatch.setattr(guion, "datetime", SimpleNamespace(now=lambda tz: AHORA))

            def foto():
                with db.conectar(dsn) as c:
                    tablas = [r["tablename"] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'golmodel'")]
                    return {t: c.execute(f"SELECT x::text AS fila FROM {t} x ORDER BY 1").fetchall() for t in tablas}

            def correr(*args):
                monkeypatch.setattr(sys, "argv", ["x", *args])
                guion.main()
                return capsys.readouterr().out.splitlines()
            antes = foto()
            seco = correr()
            assert foto() == antes
            aplicado = correr("--aplicar")
            despues = foto()
            assert {t for t in antes if antes[t] != despues[t]} == {"partidos", "acciones_admin", "equipo_alias"}
            assert len(set(map(str, antes["partidos"])) ^ set(map(str, despues["partidos"]))) == 2                     # una fila, antes y después
            with db.conectar(dsn) as c:
                assert _guardado(c, pend) == ("finalizado", 3, 1, "espn") and _guardado(c, pospuesto)[0] == "pospuesto"
            assert [x.replace(" (sin guardar: falta --aplicar)", "") for x in seco] == aplicado and "sin guardar" in "".join(seco)
            assert nombre in seco[0] and any(f"#{pend} " in x for x in seco) and any(f"#{sin_fuente} " in x for x in seco)
        finally:
            admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")


@pytest.mark.parametrize("variable", [None, "postgresql://quien:secreto@otro.ejemplo:5432/golmodel"])
def test_el_guion_dice_a_que_base_apunta_sin_credenciales(monkeypatch, variable):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if variable:
        monkeypatch.setenv("DATABASE_URL", variable)
    dicho = _guion().destino(SimpleNamespace(host="otro.ejemplo", dbname="golmodel", user="quien", password="secreto"))
    assert "otro.ejemplo" in dicho and "golmodel" in dicho and "quien" not in dicho and "secreto" not in dicho
    assert ("DATABASE_URL" in dicho) is (variable is None)
