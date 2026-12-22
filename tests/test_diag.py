"""El diagnóstico es de solo lectura, falla cerrado y cuenta partidos, no recálculos."""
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
