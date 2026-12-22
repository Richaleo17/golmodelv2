"""El diagnóstico es de solo lectura, falla cerrado y cuenta partidos, no recálculos."""
import ast
import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from golmodel import diag, migraciones

RAIZ = Path(__file__).resolve().parents[1]


def test_sin_token_esta_desactivado(monkeypatch):
    monkeypatch.delenv("DIAG_TOKEN", raising=False)
    c = TestClient(diag.app)
    assert c.get("/diag/resumen").status_code == 503
    monkeypatch.setenv("DIAG_TOKEN", "corto")                      # token débil también se rechaza
    assert c.get("/diag/resumen", headers={"Authorization": "Bearer corto"}).status_code == 503


def test_token_incorrecto_y_consultas_contra_postgres(admin_dsn, monkeypatch):
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_dg_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    try:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute("SET search_path TO golmodel, public")
            c.execute((RAIZ / "db/seed.sql").read_text())
        monkeypatch.setenv("DATABASE_URL", dsn)
        monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
        cli = TestClient(diag.app)
        bueno = {"Authorization": "Bearer " + "x" * 24}
        assert cli.get("/diag/resumen", headers={"Authorization": "Bearer otro"}).status_code == 401
        assert cli.get("/salud").json() == {"ok": True}
        for ruta in ("/diag/resumen", "/diag/calibracion", "/diag/partido?q=Hoffenheim"):
            r = cli.get(ruta, headers=bueno)
            assert r.status_code == 200, (ruta, r.text)
    finally:
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
        admin.close()


# ------------------------------------------------------------------ con la base como en producción (esquema + migraciones)
INICIO = datetime(2026, 11, 20, 20, tzinfo=timezone.utc)
PERMISO = {"Authorization": "Bearer " + "x" * 24}


@pytest.fixture()
def bd(admin_dsn, monkeypatch):
    """Base con migraciones a la que apunta diag; entrega una conexión normal para sembrar datos."""
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombre = f"golmodel_dg_{uuid.uuid4().hex[:8]}"
    admin.execute(f"CREATE DATABASE {nombre}")
    dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
    try:
        with psycopg.connect(dsn, row_factory=dict_row) as c:
            c.execute((RAIZ / "db/schema.sql").read_text())
            c.execute("SET search_path TO golmodel, public")
            c.execute((RAIZ / "db/seed.sql").read_text())
            migraciones.aplicar(c)
            c.commit()
            monkeypatch.setenv("DATABASE_URL", dsn)
            monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
            yield c
    finally:
        admin.execute(f"DROP DATABASE {nombre} WITH (FORCE)")
        admin.close()


def _pedir(ruta):
    r = TestClient(diag.app).get(ruta, headers=PERMISO)
    assert r.status_code == 200, (ruta, r.text)
    return r.json()


def _partido(c, inicio, goles=None):
    """Partido nuevo de LaLiga con dos equipos propios; con `goles` queda finalizado."""
    eq = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'España') RETURNING id",
                    (f"Equipo {uuid.uuid4().hex[:8]}",)).fetchone()["id"] for _ in range(2)]
    gl, gv = goles or (None, None)
    return c.execute("""INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id, estado, goles_local, goles_visitante)
                        VALUES ((SELECT id FROM ligas WHERE codigo = 'LL'), '2026-2027', %s, %s, %s, %s, %s, %s) RETURNING id""",
                     (inicio, *eq, "finalizado" if goles else "programado", gl, gv)).fetchone()["id"]


def _version(c):
    return c.execute("""INSERT INTO versiones_modelo (origen, tipo_ajuste, datos_hasta, n_partidos, hiperparametros, config,
                                                      config_hash, codigo_version)
                        VALUES ('produccion', 'diario', %s, 100, '{}', '{}', 'h', 'v') RETURNING id""",
                     (INICIO - timedelta(days=30),)).fetchone()["id"]


def _prediccion(c, version, partido, creada_en, p_adj):
    pid = c.execute("""INSERT INTO predicciones (partido_id, version_id, origen, creada_en, info_hasta, lambda_local,
                                                 lambda_visitante, rho, matriz, masa_truncada)
                       VALUES (%s, %s, 'produccion', %s, %s, 1.4, 1.1, -0.05, %s, 0) RETURNING id""",
                    (partido, version, creada_en, min(creada_en, INICIO), [1 / 121] * 121)).fetchone()["id"]
    c.execute("""INSERT INTO predicciones_seleccion (prediccion_id, seleccion, origen, p_modelo, p_modelo_sin_ajuste, p_mercado,
                                                     metodo_devig, alpha, alpha_calibrado, p_adj)
                 VALUES (%s, '1X2:1', 'produccion', %s, %s, %s, 'shin', 0, true, %s)""", (pid, p_adj, p_adj, p_adj, p_adj))


def _cuotas(c, partido, casa, n, *, seleccion="1X2:1", tipo="actual"):
    """`n` capturas de la misma selección, una por minuto."""
    for i in range(n):
        c.execute("""INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote)
                     VALUES (%s, (SELECT id FROM casas_apuestas WHERE nombre = %s), %s, 2.0, %s, 'odds_api', %s, %s)""",
                  (partido, casa, seleccion, tipo, INICIO - timedelta(days=5, minutes=i), uuid.uuid4()))


def test_diag_no_puede_escribir(bd):
    gen = diag.conexion()
    conn = next(gen)
    escribir = "INSERT INTO migraciones (nombre) VALUES ('desde_diag')"
    try:
        for cerrar in (conn.rollback, conn.commit, conn.rollback):          # vale para toda la sesión, no para una transacción
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                conn.execute(escribir)
            cerrar()
        assert conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "15s"
        assert conn.execute("SELECT count(*) AS n FROM ligas").fetchone()["n"] > 0      # sigue leyendo el esquema de la app
        assert conn.execute("SHOW timezone").fetchone()["TimeZone"] == "UTC"
    finally:
        gen.close()
    assert bd.execute("SELECT count(*) AS n FROM migraciones WHERE nombre = 'desde_diag'").fetchone()["n"] == 0


def test_calibracion_cuenta_una_prediccion_por_partido(bd):
    v = _version(bd)
    p = _partido(bd, INICIO, (2, 0))
    for i in range(29):
        _prediccion(bd, v, p, INICIO - timedelta(hours=30 - i), 0.35)
    _prediccion(bd, v, p, INICIO, 0.65)                                     # la última que vale: hecha hasta el inicio
    bd.commit()
    una = [{"cubeta": 7, "n": 1, "p_prometida": 0.65, "frecuencia_real": 1.0}]
    numeros = lambda: [{k: float(x) for k, x in f.items()} for f in _pedir("/diag/calibracion")["1X2_local"]]   # noqa: E731
    assert numeros() == una
    _prediccion(bd, v, p, INICIO + timedelta(minutes=30), 0.95)             # con el partido empezado ya no cuenta
    bd.commit()
    assert numeros() == una
    otro = _partido(bd, INICIO, (0, 1))
    _prediccion(bd, v, otro, INICIO - timedelta(hours=1), 0.65)
    bd.commit()
    assert numeros() == [{"cubeta": 7, "n": 2, "p_prometida": 0.65, "frecuencia_real": 0.5}]


def test_cuotas_vigentes_no_cuenta_el_historico(bd):
    ahora = datetime.now(timezone.utc)
    terminado, empezado = _partido(bd, INICIO, (1, 1)), _partido(bd, ahora - timedelta(hours=1))
    por_jugar = _partido(bd, ahora + timedelta(days=2))
    _cuotas(bd, terminado, "Bet365", 5)
    _cuotas(bd, empezado, "Bet365", 2)
    for s in ("1X2:1", "1X2:X", "1X2:2"):
        _cuotas(bd, por_jugar, "Pinnacle", 4, seleccion=s)                  # 4 capturas: solo la última está vigente
    _cuotas(bd, por_jugar, "Bet365", 1, tipo="cierre")
    bd.commit()
    assert _pedir("/diag/resumen")["cuotas_vigentes_por_casa"] == [{"casa": "Pinnacle", "n": 3}]


def test_fechas_de_diag_en_zona_local(bd, monkeypatch):
    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):                                              # 23:30 del 28-nov en CDMX; en UTC ya es 29
            return datetime(2026, 11, 29, 5, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(diag, "datetime", Reloj, raising=False)
    m = _pedir("/diag/aciertos?dias=7")
    assert (m["desde"], m["hasta"]) == ("2026-11-21", "2026-11-28")
    d = _pedir("/diag/dashboard?dias=60")
    assert (d["desde"], d["hoy"]) == ("2026-09-29", "2026-11-28")
    assert _pedir("/diag/panel")["fecha"] == "2026-11-28"


def test_validar_prior_ya_no_existe(monkeypatch):
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
    assert TestClient(diag.app).get("/diag/validar_prior", headers=PERMISO).status_code == 404


# ------------------------------------------------------------------ entradas y errores
MARCA = "valor-que-mando-el-usuario"
ENTRADAS_MALAS = ["/diag/panel?fecha=abc", "/diag/panel?fecha=28-11-2026", "/diag/panel?fecha=2026-02-30", "/diag/panel?fecha=9999-12-31", "/diag/panel?fecha=0001-01-01",
                  "/diag/panel?fecha=" + MARCA, "/diag/aciertos?dias=" + MARCA, "/diag/aciertos?dias=1e999", "/diag/dashboard?dias=NaN", "/diag/dashboard?dias=" + "9" * 5000,
                  "/diag/partido", "/diag/partido?q=ab", "/diag/partido?q=" + MARCA * 3, "/diag/partido?q=" + MARCA + "%00"]


@pytest.mark.parametrize("ruta", ENTRADAS_MALAS)
def test_una_entrada_no_valida_da_422_sin_repetirla(bd, ruta):
    cli = TestClient(diag.app, raise_server_exceptions=False)
    r = cli.get(ruta, headers=PERMISO)
    assert r.status_code == 422 and MARCA not in r.text and "9999" not in r.text
    d = r.json()["detail"]
    assert d if isinstance(d, str) else d and all(set(e) == {"type", "loc", "msg"} for e in d)
    assert cli.get(ruta).status_code == 401                                 # sin permiso contesta el candado


def test_las_entradas_validas_siguen_igual(bd):
    hoy = diag._hoy(diag.cargar())
    for dias in (-400, 0, 400):
        d = (hoy + timedelta(days=dias)).isoformat()
        assert _pedir(f"/diag/panel?fecha={d}")["fecha"] == d
        assert _pedir(f"/diag/panel?fecha={d.replace('-', '')}")["fecha"] == d
    assert _pedir("/diag/panel?fecha=")["fecha"] == _pedir("/diag/panel?fecha=hoy")["fecha"] == hoy.isoformat()
    assert _pedir("/diag/partido?q=100%25") == {"coincidencias": []}
    for dias in ("-5", "0", "99999"):                                       # fuera de rango se ajusta, como siempre
        _pedir(f"/diag/aciertos?dias={dias}")
        _pedir(f"/diag/dashboard?dias={dias}")


def _error_generico(r, caplog, *internos):
    assert r.status_code == 500 and set(r.json()) == {"detail", "incidente"}
    assert not any(x in r.text for x in (*internos, "Traceback", ".py", "psycopg"))
    assert [x for x in caplog.records if r.json()["incidente"] in x.getMessage() and x.exc_info]


def test_un_error_interno_da_un_incidente_sin_detalle(bd, monkeypatch, caplog):
    from golmodel.servicios import sugerencias

    def truena(*a, **k):
        raise RuntimeError("detalle-interno")
    monkeypatch.setattr(sugerencias, "panel", truena)
    with caplog.at_level(logging.ERROR):
        _error_generico(TestClient(diag.app, raise_server_exceptions=False).get("/diag/panel", headers=PERMISO), caplog, "detalle-interno", "RuntimeError")


def test_sin_base_el_error_no_dice_a_donde_se_conecta(monkeypatch, caplog):
    monkeypatch.setenv("DIAG_TOKEN", "x" * 24)
    monkeypatch.setenv("DATABASE_URL", "postgresql:///x?host=/nonexistent&port=1")
    with caplog.at_level(logging.ERROR):
        _error_generico(TestClient(diag.app, raise_server_exceptions=False).get("/diag/resumen", headers=PERMISO), caplog, "nonexistent", "connection")


def _importa(archivo: str) -> set[str]:
    """Unidades del proyecto que importa un archivo de `src/golmodel`, también dentro de sus funciones."""
    modulos = set()
    for n in ast.walk(ast.parse((RAIZ / "src/golmodel" / archivo).read_text())):
        if isinstance(n, ast.Import):
            modulos |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            assert n.level == 0, "sin imports relativos"
            modulos |= {f"{n.module}.{a.name}" for a in n.names}
    return {m.split(".")[1] for m in modulos if m.startswith("golmodel.")}


def test_diag_no_depende_de_otra_entrada_y_lo_comun_es_de_la_capa_base():
    """R1 y R2 (docs/arquitectura/02_capas_y_dependencias.md): lo que comparten la API y diag vive en `limites`, que no importa nada del proyecto."""
    assert "limites" in _importa("diag.py") and not _importa("diag.py") & {"api", "jobs"}
    assert _importa("limites.py") == set()


def test_ninguna_ruta_lee_el_cuerpo(monkeypatch):
    """Por eso esta app no lleva tope de tamaño. Si algún día una ruta recibe cuerpo, esta prueba lo avisa."""
    monkeypatch.delenv("DIAG_TOKEN", raising=False)
    rutas = [r for r in diag.app.routes]
    assert rutas and all(r.methods <= {"GET", "HEAD"} and r.body_field is None for r in rutas)
    leidas, enviados = 0, []

    async def receive():
        nonlocal leidas
        leidas += 1
        return {"type": "http.request", "body": b"A" * 1024, "more_body": True}

    async def send(m):
        enviados.append(m)
    for metodo, esperado in (("GET", 200), ("POST", 405)):
        enviados.clear()
        asyncio.run(diag.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": metodo, "scheme": "http", "path": "/salud",
                              "raw_path": b"/salud", "root_path": "", "query_string": b"", "headers": [], "client": None, "server": ("prueba", 80)}, receive, send))
        assert enviados[0]["status"] == esperado and leidas == 0
