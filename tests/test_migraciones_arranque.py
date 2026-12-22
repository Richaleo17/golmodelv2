"""Arranque: la base queda lista y al día antes de que sirva cualquier proceso; si no se puede, nada arranca.

Las pruebas marcadas «proceso» corren los guiones de verdad (scripts/arranque_nube.sh, uvicorn) sobre una copia del proyecto."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import psycopg
import pytest
import yaml

from golmodel import db, migraciones, repositorio
from golmodel.api import main as api

RAIZ = Path(__file__).resolve().parents[1]
DIR = RAIZ / "db" / "migraciones"
ARCHIVOS = sorted(p.name for p in DIR.glob("*.sql"))
HUELLA = next((n for n in ARCHIVOS if n.startswith("023_")), "023_")
CANDADO = 727101
CLAVE = "clave-inventada-7"


# ------------------------------------------------------------------ preparación
@pytest.fixture
def crear(admin_dsn):
    """Crea bases: vacía, con esquema, con semilla y con las migraciones de un directorio. Se borran al final."""
    admin = psycopg.connect(admin_dsn, autocommit=True)
    nombres = []

    def nueva(*, esquema=True, semilla=True, directorio: Path | None = None) -> str:
        nombre = f"golmodel_arr_{uuid.uuid4().hex[:8]}"
        admin.execute(f"CREATE DATABASE {nombre}")
        nombres.append(nombre)
        dsn = admin_dsn.replace("/postgres?", f"/{nombre}?")
        with psycopg.connect(dsn, autocommit=True) as c:
            if esquema:
                c.execute((RAIZ / "db/schema.sql").read_text())
            if esquema and semilla:
                c.execute((RAIZ / "db/seed.sql").read_text())
        if directorio is not None:
            with db.conectar(dsn) as c:
                migraciones.aplicar(c, directorio)
        return dsn

    yield nueva
    for n in nombres:
        admin.execute(f"DROP DATABASE {n} WITH (FORCE)")
    admin.close()


@pytest.fixture
def hasta_022(tmp_path) -> Path:
    """Las migraciones que ya existían antes de guardar la huella."""
    d = tmp_path / "hasta_022"
    d.mkdir()
    for n in ARCHIVOS:
        if n < "023":
            shutil.copy(DIR / n, d / n)
    return d


@pytest.fixture
def todas(tmp_path) -> Path:
    """Copia de db/migraciones que la prueba puede cambiar."""
    return Path(shutil.copytree(DIR, tmp_path / "todas"))


def _cargar_script():
    spec = importlib.util.spec_from_file_location("iniciar_nube", RAIZ / "scripts/iniciar_nube.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def iniciar(monkeypatch):
    """`scripts/iniciar_nube.py::main` contra una base, con esperas cortas y, si se pide, otro directorio de migraciones."""
    for v in ("RENDER", "UI_BIND", "APP_PASSWORD", "APP_VIEWER_PASSWORD", "APP_SECRET"):
        monkeypatch.delenv(v, raising=False)

    def correr(dsn: str, directorio: Path | None = None, **constantes) -> int:
        m = _cargar_script()
        for k, v in {"ESPERA_BASE_S": 1, "ESPERA_TURNO_S": 1, "PAUSA_S": 0.1, **constantes}.items():
            monkeypatch.setattr(m, k, v, raising=False)
        monkeypatch.setenv("DATABASE_URL", dsn)
        if directorio is not None:
            monkeypatch.setattr(migraciones, "DIRECTORIO", directorio)
        return m.main()
    return correr


def _uno(dsn: str, sql: str, *args):
    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute(sql, args or None).fetchone()[0]


def _registro(dsn: str) -> dict[str, str | None]:
    with psycopg.connect(dsn, autocommit=True) as c:
        return dict(c.execute("SELECT nombre, huella FROM golmodel.migraciones"))


def _sha(archivo: Path) -> str:
    return hashlib.sha256(archivo.read_bytes()).hexdigest()


@contextlib.contextmanager
def _otra_sesion(dsn: str, *ordenes: str):
    """Otra sesión que deja una transacción abierta después de esas órdenes."""
    c = psycopg.connect(dsn)
    try:
        for o in ordenes:
            c.execute(o)
        yield c
    finally:
        c.close()


def _con_reloj(dsn: str):
    """Conexión normal con tope por orden: si el código esperara sin límite, la prueba falla en vez de colgarse."""
    c = db.conectar(dsn)
    c.execute("SET statement_timeout = '8s'")
    c.commit()
    return c


# ------------------------------------------------------------------ iniciar_nube: qué deja y con qué código sale
def test_migracion_rota_detiene_el_arranque(crear, iniciar, todas, capsys):
    dsn = crear(directorio=DIR)
    (todas / "900_rota.sql").write_text("CREATE TABLE a_medias (id int);\nSELECT * FROM tabla_que_no_existe;")
    (todas / "901_siguiente.sql").write_text("CREATE TABLE no_debe_existir (id int);")
    assert iniciar(dsn, todas) != 0
    assert "900_rota.sql" in capsys.readouterr().err
    assert _uno(dsn, "SELECT to_regclass('golmodel.a_medias') IS NULL AND to_regclass('golmodel.no_debe_existir') IS NULL")
    assert sorted(_registro(dsn)) == ARCHIVOS                                    # ni la rota ni la siguiente quedan anotadas
    (todas / "900_rota.sql").write_text("CREATE TABLE a_medias (id int);")       # corregida: el siguiente arranque sigue donde iba
    assert iniciar(dsn, todas) == 0
    assert {"900_rota.sql", "901_siguiente.sql"} <= set(_registro(dsn))


def test_iniciar_nube_migra_con_esquema_ya_creado(crear, iniciar):
    dsn = crear()
    assert _uno(dsn, "SELECT to_regclass('golmodel.migraciones') IS NULL")
    assert iniciar(dsn) == 0
    assert _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}


def test_base_vacia_queda_completa_y_repetir_no_cambia_nada(crear, iniciar):
    dsn = crear(esquema=False)
    assert iniciar(dsn) == 0
    foto = _contenido(dsn)
    assert foto["ligas"] == 12 and foto["casas_apuestas"] == 5 and foto["migraciones"] == len(ARCHIVOS)
    assert iniciar(dsn) == 0
    assert _contenido(dsn) == foto


def _contenido(dsn: str) -> dict[str, object]:
    with psycopg.connect(dsn, autocommit=True) as c:
        d = {t: c.execute(f"SELECT count(*) FROM golmodel.{t}").fetchone()[0] for t in ("ligas", "casas_apuestas", "migraciones")}
        return d | {"filas": c.execute("SELECT nombre, aplicada_en, xmin::text FROM golmodel.migraciones ORDER BY 1").fetchall()}


@pytest.mark.parametrize("migrada,casa_suelta", [(False, None), (True, None), (True, "pinnacle"), (True, "manual")],
                         ids=["solo_esquema", "con_migraciones", "con_una_casa_de_la_ingesta", "con_la_casa_manual_de_una_captura"])
def test_seed_se_completa_si_murio_a_medias(crear, iniciar, migrada, casa_suelta):
    dsn = crear(semilla=False, directorio=DIR if migrada else None)
    if casa_suelta == "manual":
        with db.conectar(dsn) as c:
            repositorio.casa_id(c, "manual")
        assert _uno(dsn, "SELECT count(*) FROM golmodel.ligas") == 7              # las que agregan las migraciones
    elif casa_suelta:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO golmodel.casas_apuestas (nombre, clave, rol) VALUES ('pinnacle', 'pinnacle', 'agregado')")
    assert iniciar(dsn) == 0
    with psycopg.connect(dsn, autocommit=True) as c:
        ligas = {r[0] for r in c.execute("SELECT codigo FROM golmodel.ligas")}
        casas = [r[0] for r in c.execute("SELECT clave FROM golmodel.casas_apuestas ORDER BY 1")]
    assert ligas == {"EPL", "SA", "MX1", "MLS", "BR1", "LL", "BUN", "L1", "ERE", "BEL", "POR", "MXF"}
    assert casas == ["bet365", "manual", "maximo", "pinnacle", "promedio"]


def test_lo_que_se_revisa_es_lo_que_trae_la_semilla(crear):
    dsn = crear()
    with psycopg.connect(dsn, autocommit=True) as c:
        for (tabla, columna), claves in _cargar_script().SEMILLA.items():
            assert sorted(claves) == [r[0] for r in c.execute(f'SELECT {columna} COLLATE "C" FROM golmodel.{tabla} ORDER BY 1')]


def test_los_datos_iniciales_no_pisan_los_que_ya_cambiaron(crear, iniciar):
    dsn = crear(directorio=DIR)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("UPDATE golmodel.casas_apuestas SET nombre = 'Otro nombre' WHERE clave = 'manual'")
        c.execute("UPDATE golmodel.ligas SET activa = false WHERE codigo = 'EPL'")
    assert iniciar(dsn) == 0
    assert _uno(dsn, "SELECT nombre FROM golmodel.casas_apuestas WHERE clave = 'manual'") == "Otro nombre"
    assert _uno(dsn, "SELECT activa FROM golmodel.ligas WHERE codigo = 'EPL'") is False


# ------------------------------------------------------------------ la huella
def test_archivo_editado_se_detecta(crear, todas, caplog):
    dsn = crear(directorio=todas)
    antes = _registro(dsn)
    editado = todas / "012_tarjetas_y_proveedores.sql"
    editado.write_text(editado.read_text() + "\nCREATE TABLE de_la_edicion (id int);\n")
    with db.conectar(dsn) as c:
        r = migraciones.aplicar(c, todas)
    assert r == [] and r.editadas == [editado.name]
    assert editado.name in caplog.text
    assert _uno(dsn, "SELECT to_regclass('golmodel.de_la_edicion') IS NULL")     # se avisa; no se vuelve a aplicar
    assert _registro(dsn) == antes                                               # y la huella sigue siendo la de lo que se aplicó
    (todas / "900_nueva.sql").write_text("CREATE TABLE de_la_nueva (id int);")
    with db.conectar(dsn) as c:
        r = migraciones.aplicar(c, todas)
    assert r == ["900_nueva.sql"] and r.editadas == [editado.name]               # el aviso no estorba a las que faltan ni se apaga con ellas
    assert _registro(dsn) == antes | {"900_nueva.sql": _sha(todas / "900_nueva.sql")}
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c, DIR).editadas == []


def test_la_huella_de_las_ya_aplicadas_se_rellena_una_sola_vez(crear, hasta_022):
    dsn = crear(directorio=hasta_022)
    antes = _uno(dsn, "SELECT array_agg((nombre, aplicada_en)::text ORDER BY nombre) FROM golmodel.migraciones")
    with db.conectar(dsn) as c:
        r = migraciones.aplicar(c)
    assert r == [n for n in ARCHIVOS if n >= "023"] and r[0] == HUELLA and r.editadas == []
    assert _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}
    assert _uno(dsn, "SELECT array_agg((nombre, aplicada_en)::text ORDER BY nombre) FROM golmodel.migraciones WHERE nombre < '023'") == antes
    foto = _contenido(dsn)
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c) == []
    assert _contenido(dsn) == foto                                               # xmin: ninguna fila se volvió a escribir


def _catalogo(dsn: str) -> dict[str, list]:
    consultas = {
        "columnas": """SELECT table_name, ordinal_position, column_name, data_type, udt_name, is_nullable, column_default
                       FROM information_schema.columns WHERE table_schema = 'golmodel'""",
        "restricciones": """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint
                            WHERE connamespace = 'golmodel'::regnamespace""",
        "indices": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'golmodel'",
        "triggers": """SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE NOT tgisinternal""",
        "funciones": "SELECT proname, pg_get_functiondef(oid) FROM pg_proc WHERE pronamespace = 'golmodel'::regnamespace",
        "vistas": "SELECT viewname, definition FROM pg_views WHERE schemaname = 'golmodel'",
        "fuera_del_esquema": "SELECT relname, relkind::text FROM pg_class WHERE relnamespace = 'public'::regnamespace",
    }
    with psycopg.connect(dsn, autocommit=True) as c:
        return {k: sorted(map(repr, c.execute(q).fetchall())) for k, q in consultas.items()}


def test_una_base_nueva_y_una_que_ya_tenia_las_22_quedan_iguales(crear, iniciar, hasta_022):
    nueva, vieja, sin_registro = crear(esquema=False), crear(directorio=hasta_022), crear()
    assert [iniciar(d) for d in (nueva, vieja, sin_registro)] == [0, 0, 0]
    cat = _catalogo(nueva)
    assert cat["columnas"] and cat["triggers"] and cat["fuera_del_esquema"] == []
    assert _catalogo(vieja) == cat and _catalogo(sin_registro) == cat


def test_ninguna_migracion_nueva_trae_begin_commit():
    nuevas = [n for n in ARCHIVOS if n >= "023"]
    assert nuevas                                                                # si no hay ninguna, la prueba no vigila nada
    patron = re.compile(r"^\s*(BEGIN|COMMIT|ROLLBACK)\s*;", re.I | re.M)
    assert [n for n in nuevas if patron.search((DIR / n).read_text(encoding="utf-8"))] == []


# ------------------------------------------------------------------ el turno para migrar y los topes de espera
def test_migrar_no_espera_para_siempre(crear, monkeypatch):
    monkeypatch.setattr(migraciones, "LOCK_TIMEOUT", "500ms", raising=False)
    dsn = crear()
    with _otra_sesion(dsn, f"SELECT pg_advisory_xact_lock({CANDADO})"), _con_reloj(dsn) as c:
        inicio = time.monotonic()
        with pytest.raises(migraciones.Fallo) as e:
            migraciones.aplicar(c)
        assert time.monotonic() - inicio < 5 and e.value.pasajero
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c) == ARCHIVOS                                # libre el turno, sigue como si nada


def test_el_tope_de_espera_es_razonable():
    assert migraciones.LOCK_TIMEOUT == "10s"
    m = _cargar_script()
    assert m.ESPERA_BASE_S == 60 and m.ESPERA_TURNO_S == 300


def test_una_tabla_ocupada_no_cuelga_la_migracion_ni_a_los_que_leen(crear, todas, monkeypatch):
    monkeypatch.setattr(migraciones, "LOCK_TIMEOUT", "500ms", raising=False)
    dsn = crear(directorio=DIR)
    (todas / "900_columna.sql").write_text("ALTER TABLE partidos ADD COLUMN IF NOT EXISTS de_prueba text;")
    with _otra_sesion(dsn, "SELECT count(*) FROM golmodel.partidos"), _con_reloj(dsn) as c:
        with pytest.raises(migraciones.Fallo) as e:
            migraciones.aplicar(c, todas)
        assert e.value.pasajero and "900_columna.sql" in str(e.value)
        assert _uno(dsn, "SELECT count(*) FROM golmodel.partidos") == 0
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c, todas) == ["900_columna.sql"]


def test_el_arranque_espera_su_turno_y_reintenta(crear, iniciar, monkeypatch, capsys):
    monkeypatch.setattr(migraciones, "LOCK_TIMEOUT", "200ms", raising=False)
    dsn = crear()
    with _otra_sesion(dsn, f"SELECT pg_advisory_xact_lock({CANDADO})") as otra:
        assert iniciar(dsn) == 1                                                 # el turno nunca llega: sale con error
        assert _uno(dsn, "SELECT to_regclass('golmodel.migraciones') IS NULL")
        t = threading.Timer(1, otra.commit)
        t.start()
        assert iniciar(dsn, ESPERA_TURNO_S=30) == 0                              # llega un segundo después: sigue
        t.join()
    assert sorted(_registro(dsn)) == ARCHIVOS


@pytest.mark.parametrize("tramos,codigo,desde,hasta", [
    ([(65, "ocupada"), (4, "caida")], 0, 65, 75),                                # un reinicio corto después de esperar turno
    ([(10, "caida"), (65, "ocupada"), (4, "caida")], 0, 75, 85),
    ([(9999, "caida")], 1, 60, 65),
    ([(9999, "ocupada")], 1, 300, 305),
    ([(65, "ocupada"), (9999, "caida")], 1, 120, 130),                           # si ya no vuelve, el minuto se cuenta desde que dejó de contestar
    ([(50, "caida"), (5, "ocupada")] * 99, 1, 300, 365),                         # y aunque vaya y venga, termina
], ids=["reinicio_tras_esperar", "dos_caidas", "nunca_contesta", "siempre_ocupada", "se_cae_y_no_vuelve", "va_y_viene"])
def test_cada_espera_lleva_su_propia_cuenta(iniciar, monkeypatch, tramos, codigo, desde, hasta):
    """5 minutos en total si algo está ocupado; 1 minuto seguido si la base no contesta. Aquí dormir solo adelanta el reloj."""
    ahora = 0.0

    def dormir(s):
        nonlocal ahora
        ahora += s

    def estado():
        t = ahora
        for dura, que in tramos:
            if t < dura:
                return que
            t -= dura
        return "lista"

    def conectar(dsn):
        if estado() == "caida":
            raise psycopg.OperationalError("connection refused")
        return types.SimpleNamespace(close=lambda: None)

    def aplicar(conn):
        if estado() == "ocupada":
            raise migraciones.Fallo("otra sesión ocupa una tabla", pasajero=True)
        return []
    monkeypatch.setattr(db, "conectar", conectar)
    m = _cargar_script()
    monkeypatch.setattr(m, "preparar", aplicar)
    monkeypatch.setattr(m, "time", types.SimpleNamespace(monotonic=lambda: ahora, sleep=dormir))
    monkeypatch.setenv("DATABASE_URL", "postgresql:///x")
    assert m.main() == codigo
    assert desde <= ahora <= hasta


def _cortar(dsn: str, conn) -> None:
    """La base cierra esa conexión, como en un reinicio."""
    assert _uno(dsn, "SELECT pg_terminate_backend(%s, 5000)", conn.info.backend_pid)


def test_si_se_corta_la_conexion_al_soltar_el_turno_se_puede_reintentar(crear):
    dsn = crear()
    with db.conectar(dsn) as c, pytest.raises(migraciones.Fallo) as e, migraciones.turno(c):
        _cortar(dsn, c)
    assert e.value.pasajero


def test_el_arranque_sigue_si_se_corta_la_conexion_al_terminar_de_migrar(crear, iniciar, monkeypatch):
    dsn, paso, cortes = crear(), migraciones.paso, []

    @contextlib.contextmanager
    def paso_y_corte(conn, que):
        with paso(conn, que):
            yield
        if que == "guardar la huella de las migraciones" and not cortes:         # el último: lo que sigue es soltar el turno
            cortes.append(que)
            _cortar(dsn, conn)
    monkeypatch.setattr(migraciones, "paso", paso_y_corte)
    assert iniciar(dsn, ESPERA_TURNO_S=30) == 0
    assert cortes and _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}


def _estado_sesion(c) -> tuple:
    r = c.execute("""SELECT current_setting('lock_timeout') AS tope, (SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'
                     AND database = (SELECT oid FROM pg_database WHERE datname = current_database())) AS candados""").fetchone()
    return r["tope"], r["candados"]


def test_la_conexion_queda_como_estaba(crear, todas):
    dsn = crear()
    with db.conectar(dsn) as c:
        migraciones.aplicar(c, todas)
        assert _estado_sesion(c) == ("0", 0)
        c.commit()
        (todas / "900_rota.sql").write_text("SELECT 1/0;")
        with pytest.raises(migraciones.Fallo):
            migraciones.aplicar(c, todas)
        assert c.info.transaction_status == psycopg.pq.TransactionStatus.IDLE    # se puede seguir usando
        assert _estado_sesion(c) == ("0", 0)


def test_el_turno_dura_aunque_un_archivo_traiga_su_commit(crear, todas):
    """La 004 y la 005 traen COMMIT propio y no se editan: el turno para migrar no se suelta a la mitad."""
    dsn = crear()
    cuenta = f"SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND objid = {CANDADO} AND pid = pg_backend_pid()"
    for n in ARCHIVOS:
        (todas / n).unlink()
    (todas / "004_x.sql").write_text(f"BEGIN; CREATE TABLE propia (id int); COMMIT; CREATE TABLE vistos AS {cuenta};")
    with db.conectar(dsn) as c:
        assert migraciones.aplicar(c, todas) == ["004_x.sql"]
    assert _uno(dsn, "SELECT n FROM golmodel.vistos") == 1


def test_con_la_base_al_dia_solo_lee(crear):
    """Ni permiso de escribir ni turno: una base al día no puede dejar de arrancar por eso."""
    dsn = crear(directorio=DIR)
    with _otra_sesion(dsn, f"SELECT pg_advisory_xact_lock({CANDADO})"), _con_reloj(dsn) as c:
        c.execute("SET default_transaction_read_only = on")
        c.commit()
        inicio = time.monotonic()
        assert migraciones.aplicar(c) == []
        assert time.monotonic() - inicio < 2


def test_sin_permiso_de_escribir_y_con_algo_pendiente_sale_con_error(crear, iniciar, hasta_022, capsys):
    dsn = crear(directorio=hasta_022)
    assert iniciar(dsn + "&options=-c%20default_transaction_read_only%3Don", ESPERA_TURNO_S=30) == 1
    assert "ARRANQUE DETENIDO" in capsys.readouterr().err
    assert _uno(dsn, "SELECT count(*) FROM golmodel.migraciones") == len([n for n in ARCHIVOS if n < "023"])


def test_sin_archivos_de_migracion_no_se_da_por_buena(crear, tmp_path):
    dsn = crear()
    with db.conectar(dsn) as c, pytest.raises(migraciones.Fallo):
        migraciones.aplicar(c, tmp_path / "no_existe")


# ------------------------------------------------------------------ lo que queda en el registro del servidor
def test_el_error_no_lleva_datos_de_las_filas(crear, iniciar, todas, capsys):
    dsn = crear(directorio=DIR)
    (todas / "900_repetida.sql").write_text("INSERT INTO equipos (nombre, pais) VALUES ('Fulano Perengano', 'x'), ('Fulano Perengano', 'x');")
    assert iniciar(dsn, todas) == 1
    s = capsys.readouterr()
    assert "900_repetida.sql" in s.err and "duplicate key" in s.err and "Perengano" not in s.err + s.out


@pytest.mark.parametrize("dsn", [
    f"postgresql://persona-x:{CLAVE}@127.0.0.1:1/base-x",
    f"postgresql://persona-x:{CLAVE}@servidor-x.invalid/base-x",
    f"postgresql://persona-x:{CLAVE}/mas@servidor-x/base-x",                     # la clave sin codificar rompe la URL
    f"postgresql://persona-x:{CLAVE}@mas@servidor-x.invalid/base-x",
    f"host=servidor-x.invalid user=persona-x password={CLAVE} dbname",
])
def test_una_base_que_no_responde_sale_con_error_sin_mostrar_la_url(iniciar, capsys, dsn):
    inicio = time.monotonic()
    assert iniciar(dsn) == 1
    assert time.monotonic() - inicio < 30
    s = capsys.readouterr()
    assert "ARRANQUE DETENIDO" in s.err
    assert not any(x in s.err + s.out for x in ("persona-x", "servidor-x", "base-x", "inventada", "127.0.0.1"))


def test_una_base_que_acepta_y_no_contesta_no_cuelga_el_arranque(iniciar, capsys):
    with socket.create_server(("127.0.0.1", 0)) as s:                            # acepta la conexión y nunca responde
        inicio = time.monotonic()
        assert iniciar(f"postgresql://persona-x:{CLAVE}@127.0.0.1:{s.getsockname()[1]}/base-x", ESPERA_CONEXION_S=2) == 1
    assert time.monotonic() - inicio < 15
    assert "no contestó a tiempo" in capsys.readouterr().err


# ------------------------------------------------------------------ la API
def test_la_api_no_se_construye_con_una_migracion_rota(crear, todas, monkeypatch):
    dsn = crear(directorio=DIR)
    monkeypatch.setattr(migraciones, "DIRECTORIO", todas)
    assert api.Servicio(cadenas={}, dsn=dsn).dsn == dsn
    (todas / "900_rota.sql").write_text("SELECT * FROM tabla_que_no_existe;")
    with pytest.raises(migraciones.Fallo, match="900_rota.sql"):
        api.Servicio(cadenas={}, dsn=dsn)


def test_la_api_aplica_lo_pendiente_si_arranca_sin_pasar_por_el_script(crear, hasta_022):
    dsn = crear(directorio=hasta_022)
    api.Servicio(cadenas={}, dsn=dsn)
    assert _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}


def test_un_tropiezo_al_ordenar_las_ligas_no_impide_arrancar(crear, monkeypatch, caplog):
    dsn = crear(directorio=DIR)
    monkeypatch.setenv("DATABASE_URL", dsn)

    def falla(conn, cfg):
        conn.execute("SELECT * FROM tabla_que_no_existe")
    monkeypatch.setattr(api.repo, "sincronizar_ligas", falla)
    assert api.Servicio(dsn=dsn).registrador is not None
    assert "ligas" in caplog.text and "migraciones" not in caplog.text


# ------------------------------------------------------------------ procesos de verdad
@pytest.fixture
def copia(tmp_path) -> Path:
    """El proyecto como queda en la imagen, para poder agregarle una migración."""
    d = tmp_path / "app"
    for carpeta in ("src", "scripts", "config", "db", "web"):
        shutil.copytree(RAIZ / carpeta, d / carpeta, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    return d


def _entorno(raiz: Path, dsn: str, **mas: str) -> dict[str, str]:
    fuera = ("RENDER", "UI_BIND", "APP_", "GOLMODEL_", "DIAG_", "PYTEST_", "API_FOOTBALL", "ODDS_API", "FOOTBALL_DATA", "ANTHROPIC", "PG")
    env = {k: v for k, v in os.environ.items() if not k.startswith(fuera)}
    nada = "http://127.0.0.1:9"                                                  # si algo quisiera salir a la red, no llega a ningún lado
    return env | {"PATH": f"{Path(sys.executable).parent}:{env.get('PATH', '')}", "PYTHONPATH": str(raiz / "src"), "DATABASE_URL": dsn,
                  "HTTP_PROXY": nada, "HTTPS_PROXY": nada, "http_proxy": nada, "https_proxy": nada, "PYTHONDONTWRITEBYTECODE": "1"} | mas


def _puerto() -> int:
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


@contextlib.contextmanager
def _proceso(orden: list[str], raiz: Path, env: dict[str, str], salida: Path):
    with salida.open("w") as f:
        p = subprocess.Popen(orden, cwd=raiz, env=env, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield p
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)                                 # también el proceso de cierre que lanza el guion
            p.wait()


def _responde(puerto: int, ruta: str) -> int | None:
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{puerto}{ruta}", timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def _esperar(p: subprocess.Popen, puerto: int, ruta: str, salida: Path) -> int:
    limite = time.monotonic() + 90
    while time.monotonic() < limite and p.poll() is None:
        if (codigo := _responde(puerto, ruta)) is not None:
            return codigo
        time.sleep(0.2)
    pytest.fail(f"no llegó a servir (código {p.poll()}):\n{salida.read_text()[-3000:]}")


def test_proceso_el_guion_de_arranque_sirve_con_una_base_sana(crear, hasta_022, copia, tmp_path):
    dsn, puerto, salida = crear(directorio=hasta_022), _puerto(), tmp_path / "salida.txt"
    with _proceso(["sh", "scripts/arranque_nube.sh"], copia, _entorno(copia, dsn, PORT=str(puerto)), salida) as p:
        assert _esperar(p, puerto, "/_stcore/health", salida) == 200
        assert _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}            # cuando la app contesta, la base ya está al día


def test_proceso_el_guion_de_arranque_se_detiene_con_una_migracion_rota(crear, copia, tmp_path):
    dsn, puerto, salida = crear(directorio=DIR), _puerto(), tmp_path / "salida.txt"
    (copia / "db/migraciones/900_rota.sql").write_text("SELECT * FROM tabla_que_no_existe;")
    with _proceso(["sh", "scripts/arranque_nube.sh"], copia, _entorno(copia, dsn, PORT=str(puerto), RENDER="true"), salida) as p:
        assert p.wait(timeout=90) != 0
        assert _responde(puerto, "/_stcore/health") is None
    texto = salida.read_text()
    assert "900_rota.sql" in texto and "Uvicorn running" not in texto and dsn not in texto


def test_proceso_la_api_en_render_no_queda_sirviendo_con_una_migracion_rota(crear, copia, tmp_path):
    """Aunque alguien la arranque sin pasar por iniciar_nube.py."""
    dsn, puerto, salida = crear(directorio=DIR), _puerto(), tmp_path / "salida.txt"
    (copia / "db/migraciones/900_rota.sql").write_text("SELECT * FROM tabla_que_no_existe;")
    orden = [sys.executable, "-m", "uvicorn", "golmodel.api.main:app", "--host", "127.0.0.1", "--port", str(puerto)]
    with _proceso(orden, copia, _entorno(copia, dsn, RENDER="true"), salida) as p:
        assert p.wait(timeout=90) != 0
        assert _responde(puerto, "/salud") is None
    assert "900_rota.sql" in salida.read_text() and dsn not in salida.read_text()


def test_proceso_dos_arranques_a_la_vez_sobre_una_base_vacia(crear, tmp_path):
    dsn = crear(esquema=False)
    orden = [sys.executable, "scripts/iniciar_nube.py"]
    with contextlib.ExitStack() as pila:
        ps = [pila.enter_context(_proceso(orden, RAIZ, _entorno(RAIZ, dsn), tmp_path / f"{i}.txt")) for i in range(3)]
        codigos = [p.wait(timeout=90) for p in ps]
    assert codigos == [0, 0, 0], [(tmp_path / f"{i}.txt").read_text()[-1500:] for i in range(3)]
    assert _registro(dsn) == {n: _sha(DIR / n) for n in ARCHIVOS}
    assert _uno(dsn, "SELECT count(*) FROM golmodel.ligas") == 12


def test_proceso_el_diagnostico_no_migra(crear, tmp_path):
    dsn, puerto, salida = crear(), _puerto(), tmp_path / "salida.txt"
    token = "token-de-prueba-del-diagnostico"
    with _proceso(["sh", "scripts/arranque_diag.sh"], RAIZ, _entorno(RAIZ, dsn, PORT=str(puerto), DIAG_TOKEN=token, RENDER="true"), salida) as p:
        assert _esperar(p, puerto, "/salud", salida) == 200
    assert _uno(dsn, "SELECT to_regclass('golmodel.migraciones') IS NULL")


# ------------------------------------------------------------------ quién espera a quién
def test_compose_migra_antes_de_arrancar_la_api_y_el_worker():
    servicios = yaml.safe_load((RAIZ / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    migrar = servicios["migrar"]
    assert migrar["command"] == "python scripts/iniciar_nube.py" and migrar.get("restart", "no") == "no"
    assert migrar["image"] == servicios["api"]["image"] and migrar["depends_on"]["db"] == {"condition": "service_healthy"}
    assert migrar["environment"]["DATABASE_URL"] == servicios["api"]["environment"]["DATABASE_URL"]
    for s in ("api", "worker"):
        assert servicios[s]["depends_on"]["migrar"] == {"condition": "service_completed_successfully"}


def test_el_guion_de_la_nube_migra_primero_y_se_detiene_si_falla():
    ordenes = [l for l in (RAIZ / "scripts/arranque_nube.sh").read_text().splitlines() if l and not l.startswith("#")]
    assert ordenes.index("set -e") < ordenes.index("python scripts/iniciar_nube.py") < min(i for i, l in enumerate(ordenes) if "golmodel." in l)
