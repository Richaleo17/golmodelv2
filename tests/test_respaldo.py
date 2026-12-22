"""Respaldo y restauración (scripts/respaldar.py, scripts/restaurar.py) contra bases efímeras con datos INVENTADOS."""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest

RAIZ = Path(__file__).resolve().parents[1]
sys.path.append(str(RAIZ / "scripts"))

import respaldar  # noqa: E402
import restaurar  # noqa: E402

CINCO = ("equipos", "partidos", "cuotas", "parlays_registro", "usuarios_app")
AHORA = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
CLAVE = "clave-inventada"


def _falta_cliente(motivo: str) -> None:
    """Sin psql, pg_dump y pg_restore la prueba se omite; donde la base es obligatoria (GitHub), falla, igual que `admin_dsn`."""
    if os.environ.get("GOLMODEL_REQUIRE_DB", "") not in ("", "0"):
        pytest.fail(f"{motivo} y GOLMODEL_REQUIRE_DB lo exige", pytrace=False)
    pytest.skip(motivo)


# ------------------------------------------------------------------ puro
def _dumps(carpeta: Path) -> list[str]:
    return sorted(p.name for p in carpeta.glob("*.dump"))


def test_la_clave_viaja_por_el_entorno_y_no_en_la_orden():
    url = f"postgresql://ana:{CLAVE}@db.ejemplo:5432/golmodel?sslmode=require"
    for cliente in (respaldar.Cliente(18, docker=False), respaldar.Cliente(18, docker=True)):
        orden, entorno = cliente.orden("pg_dump", url, "-Fc")
        assert CLAVE not in " ".join(orden) and entorno["PGPASSWORD"] == CLAVE
        assert "postgresql://ana@db.ejemplo:5432/golmodel?sslmode=require" in orden and orden[-1] == "-Fc"
    _, entorno = respaldar.Cliente(18, docker=False).orden("pg_dump", "postgresql://ana:a%40b@h/x")
    assert entorno["PGPASSWORD"] == "a@b"                                  # viene codificada en la URL


def test_una_url_que_no_es_de_postgresql_se_rechaza_sin_repetirla():
    with pytest.raises(respaldar.Error) as e:
        respaldar.separar_clave(f"mysql://ana:{CLAVE}@h/x")
    assert CLAVE not in str(e.value)


def test_cliente_en_docker_llega_a_la_base_de_esta_maquina(monkeypatch):
    url = "postgresql://golmodel@localhost:5432/golmodel"
    monkeypatch.setattr(respaldar.sys, "platform", "linux")
    orden, _ = respaldar.Cliente(18, docker=True).orden("psql", url)
    assert orden[:2] == ["docker", "run"] and "postgres:18" in orden and orden[orden.index("--network") + 1] == "host" and url in orden
    monkeypatch.setattr(respaldar.sys, "platform", "darwin")
    orden, _ = respaldar.Cliente(18, docker=True).orden("psql", url)
    assert "postgresql://golmodel@host.docker.internal:5432/golmodel" in orden


@pytest.mark.parametrize("local, servidor, docker, exacto, esperado", [
    (18, 18, True, False, (18, False)),      # el instalado sirve
    (16, 18, True, False, (18, True)),       # más viejo que el servidor: Docker con la versión del servidor
    (None, 18, True, False, (18, True)),
    (18, 16, True, False, (16, True)),       # se prefiere la misma versión, para poder restaurar ahí mismo
    (18, 16, False, False, (18, False)),     # para respaldar, uno más nuevo también sirve
    (18, 16, False, True, None),             # para restaurar, no
    (16, 18, False, False, None),
    (None, 18, False, False, None),
])
def test_eleccion_del_cliente(monkeypatch, local, servidor, docker, exacto, esperado):
    monkeypatch.setattr(respaldar, "_mayor_instalado", lambda: local)
    monkeypatch.setattr(respaldar, "_hay_docker", lambda: docker)
    monkeypatch.setattr(respaldar, "version_servidor", lambda cliente, url: servidor)
    if esperado is None:
        with pytest.raises(respaldar.SinCliente):
            respaldar.elegir_cliente("postgresql://h/x", exacto=exacto)
    else:
        assert respaldar.elegir_cliente("postgresql://h/x", exacto=exacto) == respaldar.Cliente(*esperado)


def test_no_guarda_dentro_del_repo():
    with pytest.raises(respaldar.Error, match="repositorio"):
        respaldar.respaldar("postgresql://no-se-usa/x", RAIZ / "reports")


def test_rotar_conserva_los_ultimos_de_su_tipo_y_no_toca_otros_archivos(tmp_path):
    for dia in range(1, 6):
        for tipo in ("completo", "compartible"):
            f = tmp_path / f"golmodel_{tipo}_202612{dia:02d}T100000Z.dump"
            f.touch()
            respaldar.manifiesto_de(f).touch()
    (tmp_path / "golmodel_completo_antes_de_migrar.dump").touch()          # nombre puesto a mano
    respaldar.rotar(tmp_path, "completo", 2)
    assert _dumps(tmp_path) == sorted([f"golmodel_compartible_202612{d:02d}T100000Z.dump" for d in range(1, 6)]
                                      + ["golmodel_completo_20261204T100000Z.dump", "golmodel_completo_20261205T100000Z.dump",
                                         "golmodel_completo_antes_de_migrar.dump"])
    assert len(list(tmp_path.glob("*.json"))) == 7
    with pytest.raises(respaldar.Error):
        respaldar.rotar(tmp_path, "completo", 0)


@pytest.mark.parametrize("script, variable", [("respaldar.py", "DATABASE_URL"), ("restaurar.py", "RESTAURAR_URL")])
def test_sin_url_termina_con_error_claro(script, variable, tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "RESTAURAR_URL")}
    if script == "restaurar.py":
        env["DATABASE_URL"] = "postgresql://produccion/x"                  # restaurar nunca toma la base de la app
    args = ["--destino", str(tmp_path)] if script == "respaldar.py" else [str(tmp_path / "x.dump"), "--simulacro"]
    r = subprocess.run([sys.executable, str(RAIZ / "scripts" / script), *args], env=env, capture_output=True, text=True)
    assert r.returncode == 1 and variable in r.stderr and "Traceback" not in r.stderr


# ------------------------------------------------------------------ con base de datos
@pytest.fixture(scope="module")
def servidor(admin_dsn):
    import psycopg
    dsn = admin_dsn
    try:
        respaldar.elegir_cliente(dsn, exacto=True)
    except respaldar.SinCliente as e:
        _falta_cliente(str(e))
    admin = psycopg.connect(dsn, autocommit=True)
    creadas: list[str] = []

    class Servidor:
        url = dsn

        def nombre(self) -> str:
            creadas.append(f"golmodel_resp_{uuid.uuid4().hex[:8]}")
            return creadas[-1]

        def url_de(self, base: str) -> str:
            return dsn.replace("/postgres?", f"/{base}?")

        def conectar(self, base: str):
            from golmodel import db
            return db.conectar(self.url_de(base))

        def sql(self, orden: str) -> None:
            admin.execute(orden)

        def bases(self) -> set[str]:
            """Las que solo pueden venir de aquí, porque otros archivos de pruebas pueden estar creando las suyas en el mismo servidor: las
            de estas pruebas y las que crea el script, por su nombre o por su número (lo elige él, de 2^30 en adelante)."""
            return {r[0] for r in admin.execute("SELECT datname FROM pg_database WHERE oid >= 1073741824 "
                                                "OR datname ~ '^golmodel_(resp|simulacro|retirada)_'").fetchall()}

        def crear_vacia(self) -> str:
            n = self.nombre()
            admin.execute(f"CREATE DATABASE {n}")
            return n

    yield Servidor()
    for n in creadas:
        admin.execute(f"DROP DATABASE IF EXISTS {n} WITH (FORCE)")
    admin.close()


@pytest.fixture(scope="module")
def origen(servidor):
    """Base con esquema, semilla, migraciones y datos inventados."""
    from golmodel import migraciones
    base = servidor.crear_vacia()
    with servidor.conectar(base) as c:
        c.execute((RAIZ / "db/schema.sql").read_text())
        c.execute("SET search_path TO golmodel, public")
        c.execute((RAIZ / "db/seed.sql").read_text())
        migraciones.aplicar(c)
        ids = [c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'Inventado') RETURNING id",
                         (f"Equipo ñ {i}",)).fetchone()["id"] for i in range(4)]
        liga = c.execute("SELECT min(id) AS id FROM ligas").fetchone()["id"]
        casa = c.execute("SELECT min(id) AS id FROM casas_apuestas").fetchone()["id"]
        for i, (a, b) in enumerate([(0, 1), (2, 3), (1, 2)]):
            p = c.execute("INSERT INTO partidos (liga_id, temporada, inicio, local_id, visitante_id) VALUES (%s, '2627', %s, %s, %s) "
                          "RETURNING id", (liga, AHORA + timedelta(days=i), ids[a], ids[b])).fetchone()["id"]
            lote = uuid.uuid4()
            for sel, cuota in (("1X2:1", 2.1), ("1X2:X", 3.3), ("1X2:2", 3.7)):
                c.execute("INSERT INTO cuotas (partido_id, casa_id, seleccion, cuota, tipo, fuente, capturada_en, lote) "
                          "VALUES (%s, %s, %s, %s, 'actual', 'manual', %s, %s)", (p, casa, sel, cuota, AHORA, lote))
        c.execute("INSERT INTO parlays_registro (dia, capturado_en, disparado_por, seccion, titulo, n, p, piernas, firma) "
                  "VALUES ('2026-12-21', now(), 'prueba', 'boletos', 'Inventado', 2, 0.3, '[]', 'f1')")
        u = c.execute("INSERT INTO usuarios_app (nombre, codigo_hash) VALUES ('Persona Inventada', 'huella-inventada') RETURNING id"
                      ).fetchone()["id"]
        c.execute("INSERT INTO accesos_app (usuario_id, quien, evento, ip) VALUES (%s, 'Persona Inventada', 'login', '192.0.2.7')", (u,))
    return base


def _conteos(servidor, base, tablas) -> dict[str, int]:
    with servidor.conectar(base) as c:
        return {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in tablas}


def test_respaldo_se_restaura_y_cuenta_igual(servidor, origen, tmp_path):
    import psycopg

    from golmodel import migraciones
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path / "copias", ahora=AHORA)
    assert archivo.name == "golmodel_completo_20261221T100000Z.dump"
    assert [p.name for p in archivo.parent.iterdir() if p.suffix not in (".dump", ".json")] == []
    for p in (archivo, respaldar.manifiesto_de(archivo)):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    copia = servidor.nombre()
    restaurar.restaurar(archivo, servidor.url, base=copia)

    antes = _conteos(servidor, origen, CINCO)
    assert all(antes.values()) and _conteos(servidor, copia, CINCO) == antes
    with servidor.conectar(origen) as a, servidor.conectar(copia) as b:
        todo = "SELECT * FROM cuotas ORDER BY id"
        assert b.execute(todo).fetchall() == a.execute(todo).fetchall()
        assert migraciones.aplicar(b) == []                                 # la copia arranca sin migrar nada
        for sql in ("UPDATE cuotas SET cuota = 9", "DELETE FROM parlays_registro"):
            with pytest.raises(psycopg.errors.RestrictViolation):           # sigue siendo inmutable
                b.execute(sql)
            b.rollback()
        maximo = b.execute("SELECT max(id) AS m FROM equipos").fetchone()["m"]
        assert b.execute("INSERT INTO equipos (nombre, pais) VALUES ('Nuevo', 'X') RETURNING id").fetchone()["id"] > maximo


def test_respaldo_compartible_no_lleva_datos_de_personas(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path, compartible=True, ahora=AHORA)
    assert archivo.name.startswith("golmodel_compartible_")
    copia = servidor.nombre()
    restaurar.restaurar(archivo, servidor.url, base=copia)
    assert _conteos(servidor, copia, ("usuarios_app", "accesos_app")) == {"usuarios_app": 0, "accesos_app": 0}
    assert _conteos(servidor, copia, CINCO[:4]) == _conteos(servidor, origen, CINCO[:4])
    manifiesto = respaldar.manifiesto_de(archivo).read_text()
    assert "Persona" not in manifiesto and {"golmodel.usuarios_app", "golmodel.accesos_app"} <= set(json.loads(manifiesto)["sin_datos"])


def test_una_tabla_nueva_con_datos_de_personas_tambien_queda_fuera(servidor, tmp_path):
    base = servidor.crear_vacia()
    with servidor.conectar(base) as c:
        c.execute("CREATE SCHEMA golmodel")
        c.execute("CREATE TABLE golmodel.bitacora_nueva AS SELECT 1 AS id, '192.0.2.7'::text AS ip")
        c.execute("CREATE TABLE golmodel.parametros_acceso AS SELECT 'x'::text AS secreto")
        c.execute("CREATE TABLE golmodel.normal AS SELECT 1 AS id")
    m = json.loads(respaldar.manifiesto_de(respaldar.respaldar(servidor.url_de(base), tmp_path, compartible=True)).read_text())
    assert m["conteos"] == {"golmodel.bitacora_nueva": 0, "golmodel.parametros_acceso": 0, "golmodel.normal": 1}


def test_los_conteos_son_de_la_misma_foto_que_el_archivo(servidor, origen, tmp_path, monkeypatch):
    """La app sigue escribiendo mientras se respalda: lo que entra a media copia no cuenta ni aparece."""
    original = respaldar._volcar

    def con_escritura_en_medio(*a, **kw):
        with servidor.conectar(origen) as c:
            c.execute("INSERT INTO equipos (nombre, pais) VALUES (%s, 'Tarde')", (uuid.uuid4().hex,))
        return original(*a, **kw)

    monkeypatch.setattr(respaldar, "_volcar", con_escritura_en_medio)
    antes = _conteos(servidor, origen, ("equipos",))["equipos"]
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    copia = servidor.nombre()
    restaurar.restaurar(archivo, servidor.url, base=copia)
    assert _conteos(servidor, copia, ("equipos",))["equipos"] == antes
    assert _conteos(servidor, origen, ("equipos",))["equipos"] == antes + 1


def test_simulacro_no_deja_bases_y_reporta(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes = servidor.bases()
    r = restaurar.restaurar(archivo, servidor.url)
    assert servidor.bases() == antes
    assert r["tablas"] > 20 and r["filas"] > 0 and r["triggers"] > 20


def test_nunca_pisa_una_base_con_datos(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes = _conteos(servidor, origen, CINCO)
    with pytest.raises(respaldar.Error, match="ya existe"):
        restaurar.restaurar(archivo, servidor.url, base=origen)
    with pytest.raises(respaldar.Error, match="no está vacía"):
        restaurar.restaurar(archivo, servidor.url_de(origen), en_base_vacia=True)
    assert _conteos(servidor, origen, CINCO) == antes


def test_restaura_en_una_base_vacia_ya_creada(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva = servidor.crear_vacia()                                          # como la base recién creada en Render
    restaurar.restaurar(archivo, servidor.url_de(nueva), en_base_vacia=True)
    assert _conteos(servidor, nueva, CINCO) == _conteos(servidor, origen, CINCO)


def test_un_archivo_danado_o_sin_manifiesto_no_se_restaura(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes = servidor.bases()
    datos = bytearray(archivo.read_bytes())
    datos[len(datos) // 2] ^= 0xFF
    archivo.write_bytes(datos)
    with pytest.raises(respaldar.Error, match="huella"):
        restaurar.restaurar(archivo, servidor.url)
    respaldar.manifiesto_de(archivo).unlink()
    with pytest.raises(respaldar.Error, match="manifiesto"):
        restaurar.restaurar(archivo, servidor.url)
    assert servidor.bases() == antes


def _editar_manifiesto(archivo: Path, **cambios) -> None:
    m = respaldar.manifiesto_de(archivo)
    m.write_text(json.dumps({**json.loads(m.read_text()), **cambios}))


def test_un_servidor_mas_viejo_que_el_respaldo_se_rechaza_antes_de_crear_nada(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes = servidor.bases()
    _editar_manifiesto(archivo, postgres_minimo=99)
    with pytest.raises(respaldar.Error, match="PostgreSQL 99"):
        restaurar.restaurar(archivo, servidor.url)
    assert servidor.bases() == antes


def test_un_servidor_donde_no_se_puede_crear_la_base_se_dice_antes(servidor, origen, tmp_path, monkeypatch):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva, vacia = servidor.nombre(), servidor.crear_vacia()
    _editar_manifiesto(archivo, postgres_minimo=14)
    monkeypatch.setattr(restaurar, "mayor_de", lambda s: 14)
    with pytest.raises(respaldar.Error, match="--en-base-vacia"):
        restaurar.restaurar(archivo, servidor.url, base=nueva)
    assert nueva not in servidor.bases()
    assert restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)["filas"] > 0


def test_si_los_conteos_no_cuadran_falla_y_retira_la_base_que_creo(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    conteos = json.loads(respaldar.manifiesto_de(archivo).read_text())["conteos"]
    _editar_manifiesto(archivo, conteos={**conteos, "golmodel.cuotas": 1_000_000})
    copia = servidor.nombre()
    with pytest.raises(respaldar.Error, match="golmodel.cuotas"):
        restaurar.restaurar(archivo, servidor.url, base=copia)
    assert copia not in servidor.bases()


def test_si_falta_un_trigger_la_copia_no_se_acepta(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    _editar_manifiesto(archivo, triggers=json.loads(respaldar.manifiesto_de(archivo).read_text())["triggers"] + 1)
    with pytest.raises(respaldar.Error, match="triggers"):
        restaurar.restaurar(archivo, servidor.url)


def test_un_respaldo_fallido_no_deja_archivo_ni_borra_los_anteriores(servidor, origen, tmp_path, monkeypatch):
    bueno = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA)

    def falla(cliente, url, destino, *a, **kw):
        destino.write_bytes(b"a medias")
        raise respaldar.Error("se cortó la conexión")

    monkeypatch.setattr(respaldar, "_volcar", falla)
    with pytest.raises(respaldar.Error, match="se cortó"):
        respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA + timedelta(days=7))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([bueno.name, respaldar.manifiesto_de(bueno).name])


def test_una_base_sin_tablas_no_se_da_por_respaldada(servidor, tmp_path):
    with pytest.raises(respaldar.Error, match="no tiene tablas"):
        respaldar.respaldar(servidor.url_de(servidor.crear_vacia()), tmp_path)
    assert _dumps(tmp_path) == []


def test_con_las_herramientas_dentro_de_docker(servidor, origen, tmp_path, monkeypatch):
    """Docker simulado: descarta sus opciones, ensucia stderr como cuando baja la imagen y corre la herramienta instalada.
    Donde la instalada es de otra versión (GitHub) no se puede simular, y se usa el Docker de verdad."""
    if respaldar._mayor_instalado() == respaldar.MAYOR_DOCKER:
        falso = tmp_path / "bin" / "docker"
        falso.parent.mkdir()
        falso.write_text('#!/bin/sh\necho "Unable to find image locally; Pulling" >&2\n'
                         'while [ "${1#postgres:}" = "$1" ]; do shift; done\nshift\nexec "$@"\n')
        falso.chmod(0o755)
        monkeypatch.setenv("PATH", f"{falso.parent}{os.pathsep}{os.environ['PATH']}")
    elif not respaldar._hay_docker():
        _falta_cliente("requiere Docker, o el cliente de PostgreSQL instalado para simularlo")
    monkeypatch.setattr(respaldar, "_mayor_instalado", lambda: None)
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path / "copias")
    assert restaurar.restaurar(archivo, servidor.url)["filas"] > 0


def test_sin_conexion_se_dice_por_que(tmp_path):
    if respaldar._mayor_instalado() is None:
        _falta_cliente("requiere el cliente de PostgreSQL instalado")
    with pytest.raises(respaldar.Error, match="No se pudo consultar") as e:
        respaldar.respaldar(f"postgresql://ana:{CLAVE}@/x?host={tmp_path}", tmp_path / "copias")
    assert CLAVE not in str(e.value) and str(tmp_path) in str(e.value)


def test_linea_de_comandos_de_punta_a_punta(servidor, origen, tmp_path):
    def correr(script, *args, **env):
        return subprocess.run([sys.executable, str(RAIZ / "scripts" / script), *args], env={**os.environ, **env},
                              capture_output=True, text=True)

    r = correr("respaldar.py", "--destino", str(tmp_path), DATABASE_URL=servidor.url_de(origen))
    assert r.returncode == 0, r.stderr
    archivo = tmp_path / _dumps(tmp_path)[0]
    assert archivo.name in r.stdout
    r = correr("restaurar.py", str(archivo), "--simulacro", RESTAURAR_URL=servidor.url)
    assert r.returncode == 0 and "Coincide" in r.stdout, r.stderr


# ------------------------------------------------------------------ la URL se lee igual que en la app (libpq)
USUARIO = "usr_inventado"
LITERALES = ["#", "?", "[", "]", "[x]", ":", "ñ", "＃", "€", "'", '"', "\\", "&", "=", "+", "$", ";", ",", "|", "!", "?a=b", "&sslmode=x"]
SIGNOS = [*LITERALES, "%", "%41", "%zz", "%00", "@", "/", " ", "\t", "\n", "@/", "/@", "://", "/x?a=", "@[", "＠", "／"]


def _claves(signo: str) -> list[str]:
    return [f"Zq9{signo}Kx7w", f"{signo}Kx7w", f"Zq9{signo}"]


@pytest.mark.parametrize("signo", LITERALES)
def test_una_clave_que_funciona_en_la_app_funciona_aqui_sin_codificarla(signo):
    from psycopg.conninfo import conninfo_to_dict
    for clave in _claves(signo):
        url = f"postgresql://{USUARIO}:{clave}@h.ejemplo:5432/golmodel?sslmode=require"
        assert conninfo_to_dict(url)["password"] == clave                   # así la lee la app
        orden, entorno = respaldar.Cliente(18, docker=False).orden("psql", url)
        assert entorno["PGPASSWORD"] == clave
        assert f"postgresql://{USUARIO}@h.ejemplo:5432/golmodel?sslmode=require" in orden


def test_una_clave_codificada_siempre_se_entiende():
    from psycopg.conninfo import conninfo_to_dict
    for clave in (k for s in SIGNOS for k in _claves(s)):
        limpia, leida = respaldar.separar_clave(f"postgresql://{quote(clave, safe='')}:{quote(clave, safe='')}@h/x")
        assert leida == clave
        assert conninfo_to_dict(limpia) == {"user": clave, "host": "h", "dbname": "x"}


CORTADAS = ["postgresql://u:{k}@", "postgresql://u:{k}@h", "postgresql://u:{k}@h:5432"]           # sin la base: se perdió el final al copiarla


@pytest.mark.parametrize("plantilla", [
    *CORTADAS,
    "postgresql://u:{k}@h.ejemplo:5432/x", "postgres://u:{k}@/x?host=/var/tmp&port=5433", "postgresql://{k}@h/x", "postgresql://u@h/{k}",
    "postgresql://u:{k}@[::1]:5432/x?ssl=true", "postgresql://u:{k}@h1:1,h2/x?sslmode=require&",
    "postgresql://u:{k}@%2Fvar%2Ftmp?dbname=y&user=z", "postgresql://:{k}@/x", "postgresql://u:{k}@h/a?dbname=b&dbname=c",
])
def test_nunca_se_lee_distinto_que_libpq(plantilla):
    """O sale lo mismo que en la app o se rechaza con un mensaje que no repite nada."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    aceptadas = 0
    for clave in ["sencilla", *(k for s in SIGNOS for k in _claves(s))]:
        url = plantilla.format(k=clave)
        try:
            limpia, leida = respaldar.separar_clave(url)
        except respaldar.Error as e:
            assert "Zq9" not in str(e) and "Kx7w" not in str(e) and url not in str(e)
            continue
        aceptadas += 1
        try:
            app = conninfo_to_dict(url.strip())
        except psycopg.Error:
            pytest.fail(f"libpq no acepta {clave!r} en {plantilla}")
        assert {**conninfo_to_dict(limpia), "password": leida or ""} == {"password": "", **app}
    assert bool(aceptadas) != (plantilla in CORTADAS)


def test_un_parametro_con_un_secreto_no_se_pone_en_la_orden():
    for nombre in ("password", "sslpassword", "scram_client_key", "oauth_client_secret", "no_existe"):
        with pytest.raises(respaldar.Error) as e:
            respaldar.separar_clave(f"postgresql://ana@h/x?{nombre}={CLAVE}")
        assert CLAVE not in str(e.value) and f"{nombre}=" not in str(e.value)


@pytest.fixture
def archivo_cualquiera(tmp_path) -> Path:
    """Un .dump con su manifiesto en regla: basta para llegar a la conexión."""
    a = tmp_path / "golmodel_completo_20261221T100000Z.dump"
    a.write_bytes(b"inventado")
    respaldar.manifiesto_de(a).write_text(json.dumps({"sha256": respaldar.huella(a), "postgres_minimo": 1}))
    return a


def _principal(script: str, archivo: Path, *extra: str) -> tuple[object, list[str], str]:
    """(main, argumentos, variable de la URL) de cada script."""
    if script == "respaldar":
        return respaldar.main, ["--destino", str(archivo.parent / "copias"), *extra], "DATABASE_URL"
    return restaurar.main, [str(archivo), "--simulacro", *extra], "RESTAURAR_URL"


@pytest.mark.parametrize("script", ["respaldar", "restaurar"])
def test_ningun_error_muestra_la_url_el_usuario_ni_un_trozo_de_la_clave(script, archivo_cualquiera, tmp_path, monkeypatch, capfd):
    instalado = respaldar._mayor_instalado()
    if instalado is None:
        _falta_cliente("requiere el cliente de PostgreSQL instalado")
    monkeypatch.setattr(respaldar, "_mayor_instalado", lambda: instalado)                               # no preguntarlo cada vez
    main, args, variable = _principal(script, archivo_cualquiera)
    urls = []
    for signo in SIGNOS:
        clave = f"Zq9{signo}Kx7w"
        urls += [f"postgresql://{USUARIO}:{k}@/x?host={tmp_path}/no" for k in (clave, quote(clave, safe=""))]
        urls += [f"postgresql://{USUARIO}:{clave}",                                                     # cortada dentro de la clave
                 f"postgresql://{USUARIO}@/x?host={tmp_path}/no&password={clave}",
                 f"postgresql://{USUARIO}:{clave}@h:no_es_puerto/x",
                 f"host={tmp_path}/no user={USUARIO} password={clave}",                                 # formato clave=valor: no se acepta
                 f"{USUARIO}:{clave}@h/x"]
    for url in urls:
        monkeypatch.setenv(variable, url)
        with pytest.raises(SystemExit) as e:
            main(args)
        salida = "".join(capfd.readouterr())
        assert e.value.code == 1 and salida.startswith("✗ "), url
        for secreto in (url, USUARIO, "Zq9", "Kx7w", "Traceback"):
            assert secreto not in salida, url


@pytest.mark.parametrize("script", ["respaldar", "restaurar"])
def test_un_error_inesperado_dice_donde_fue_sin_repetir_su_texto(script, archivo_cualquiera, monkeypatch, capfd):
    main, args, variable = _principal(script, archivo_cualquiera)
    url = f"postgresql://{USUARIO}:{CLAVE}@h/x"
    monkeypatch.setenv(variable, url)

    def falla(url, **_):
        raise ValueError(f"algo salió mal con {url}")

    monkeypatch.setattr(sys.modules[script], "elegir_cliente", falla)
    with pytest.raises(SystemExit) as e:
        main(args)
    salida = "".join(capfd.readouterr())
    assert e.value.code == 1 and "ValueError" in salida and f"{script}.py:" in salida
    assert CLAVE not in salida and USUARIO not in salida and "Traceback" not in salida


@pytest.mark.parametrize("script, args", [
    ("respaldar", ["{url}"]), ("respaldar", ["--conservar", "{url}"]), ("respaldar", ["--url={url}"]), ("restaurar", ["{url}", "--simulacro"]),
    ("restaurar", ["usr_inventado:clave-inventada@h/x", "--simulacro"]),
    ("restaurar", ["x.dump", "--base", "{url}"]), ("restaurar", ["x.dump", "--simulacro", "user=usr_inventado password=clave-inventada"]),
])
def test_la_url_no_se_acepta_en_la_orden_ni_se_repite(script, args, capfd):
    with pytest.raises(SystemExit) as e:
        sys.modules[script].main([a.format(url=f"postgresql://{USUARIO}:{CLAVE}@h/x") for a in args])
    salida = "".join(capfd.readouterr())
    assert e.value.code == 2 and "--pedir-url" in salida
    assert CLAVE not in salida and USUARIO not in salida


def test_el_servidor_rechaza_al_usuario_y_el_error_no_lo_nombra(servidor, tmp_path):
    for usuario in (USUARIO, "peña#1"):                                     # no existen en el servidor
        url = re.sub(r"//.*?@", f"//{quote(usuario)}:{CLAVE}@", servidor.url, count=1)
        with pytest.raises(respaldar.Error, match="No se pudo consultar") as e:
            respaldar.respaldar(url, tmp_path)
        assert usuario not in str(e.value) and quote(usuario) not in str(e.value) and "***" in str(e.value)


# ------------------------------------------------------------------ la base de destino es la que se dijo
def test_restaurar_crea_y_llena_solo_la_base_nueva_aunque_la_url_traiga_dbname(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    ajena = servidor.crear_vacia()
    with servidor.conectar(ajena) as c:
        c.execute("CREATE TABLE public.ajena AS SELECT 1 AS id")
    url = f"{servidor.url}&dbname={ajena}"
    nueva = servidor.nombre()
    restaurar.restaurar(archivo, url, base=nueva)
    restaurar.restaurar(archivo, url)                                       # simulacro
    with servidor.conectar(ajena) as c:
        assert [r["t"] for r in c.execute("SELECT schemaname || '.' || tablename AS t FROM pg_tables WHERE schemaname NOT IN "
                                          "('pg_catalog', 'information_schema')").fetchall()] == ["public.ajena"]
    assert _conteos(servidor, nueva, CINCO) == _conteos(servidor, origen, CINCO)
    with pytest.raises(respaldar.Error, match="no está vacía"):
        restaurar.restaurar(archivo, f"{servidor.url_de(servidor.crear_vacia())}&dbname={ajena}", en_base_vacia=True)


def test_un_nombre_de_base_vacio_no_se_toma_como_simulacro(archivo_cualquiera, monkeypatch, capfd):
    monkeypatch.setenv("RESTAURAR_URL", "postgresql://no-se-usa/x")
    with pytest.raises(SystemExit) as e:
        restaurar.main([str(archivo_cualquiera), "--base", ""])
    salida = "".join(capfd.readouterr())
    assert e.value.code == 1 and "nombre de la base" in salida and "Coincide" not in salida


# ------------------------------------------------------------------ interrupciones
class Lento:
    """Un script corriendo con un pg_dump/pg_restore simulado que escribe algo y se queda a medias."""

    def __init__(self, tmp_path: Path, servidor, script: str, *args: str, **env: str):
        if respaldar._mayor_instalado() is None:
            _falta_cliente("requiere el cliente de PostgreSQL instalado")
        mayor = respaldar.version_servidor(respaldar.Cliente(respaldar._mayor_instalado(), docker=False), servidor.url)
        bin_, listo = tmp_path / f"bin_{uuid.uuid4().hex}", tmp_path / f"listo_{uuid.uuid4().hex}"
        bin_.mkdir()
        for h in ("pg_dump", "pg_restore"):
            (bin_ / h).write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo "{h} (PostgreSQL) {mayor}.0"; exit; fi\n'
                                  f"echo a-medias\ntouch {shlex.quote(str(listo))}\nexec sleep 60\n")
            (bin_ / h).chmod(0o755)
        self.p = subprocess.Popen([sys.executable, str(RAIZ / "scripts" / script), *args], start_new_session=True, text=True,
                                  env={**os.environ, **env, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        fin = time.monotonic() + 30
        while not listo.exists():
            assert self.p.poll() is None and time.monotonic() < fin, self.p.stderr.read()
            time.sleep(0.02)

    def __enter__(self) -> Lento:
        return self

    def __exit__(self, *_: object) -> None:
        try:
            os.killpg(self.p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        self.p.communicate()


def test_respaldar_interrumpido_no_deja_nada_a_medias(servidor, origen, tmp_path):
    copias = tmp_path / "copias"
    with Lento(tmp_path, servidor, "respaldar.py", "--destino", str(copias), DATABASE_URL=servidor.url_de(origen)) as lento:
        assert [p.suffix for p in copias.iterdir()] == [".parcial"]
        lento.p.send_signal(signal.SIGTERM)
        _, err = lento.p.communicate(timeout=20)
    assert lento.p.returncode == 1 and "✗ Interrumpido" in err and "Traceback" not in err
    assert list(copias.iterdir()) == []


def test_al_interrumpir_no_se_espera_a_que_termine_la_consulta(servidor):
    if respaldar._mayor_instalado() is None:
        _falta_cliente("requiere el cliente de PostgreSQL instalado")
    inicio = time.monotonic()
    with pytest.raises(respaldar.Interrumpido), respaldar.Sesion(respaldar.Cliente(18, docker=False), servidor.url) as s:
        s.filas("SELECT 1;")
        s._p.stdin.write("SELECT pg_sleep(20);\n")
        s._p.stdin.flush()
        raise respaldar.Interrumpido
    assert time.monotonic() - inicio < 15


def test_restaurar_interrumpido_retira_la_base_que_creo(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path / "copias")
    nueva = servidor.nombre()
    with Lento(tmp_path, servidor, "restaurar.py", str(archivo), "--base", nueva, RESTAURAR_URL=servidor.url) as lento:
        assert nueva in servidor.bases()
        lento.p.send_signal(signal.SIGTERM)
        _, err = lento.p.communicate(timeout=20)
    assert lento.p.returncode == 1 and "Traceback" not in err
    assert nueva not in servidor.bases()


def test_lo_que_dejo_un_corte_de_golpe_se_retira_y_se_avisa_en_el_siguiente(servidor, origen, tmp_path, capfd):
    copias = tmp_path / "copias"
    with Lento(tmp_path, servidor, "respaldar.py", "--destino", str(copias), DATABASE_URL=servidor.url_de(origen)) as lento:
        parcial, = copias.glob("*.parcial")
        respaldar.respaldar(servidor.url_de(origen), copias, ahora=AHORA)                 # otro a la vez: el primero sigue vivo y no se toca
        assert parcial.exists() and parcial.name not in "".join(capfd.readouterr())
        lento.p.kill()
        lento.p.wait()
    assert parcial.exists()
    respaldar.manifiesto_de(parcial).touch()                                              # el corte pudo ser justo antes de terminar
    ajeno = copias / "notas.parcial"
    ajeno.touch()
    bueno = respaldar.respaldar(servidor.url_de(origen), copias, conservar=1, ahora=AHORA + timedelta(days=7))
    assert parcial.name in "".join(capfd.readouterr())
    assert sorted(copias.iterdir()) == sorted([bueno, respaldar.manifiesto_de(bueno), ajeno])


# ------------------------------------------------------------------ ✓ solo sobre una copia que sí se puede restaurar
@pytest.fixture(scope="module")
def otra_base(servidor) -> str:
    """Comprimida pasa de 1 MB: se copia y se relee en varias partes."""
    base = servidor.crear_vacia()
    with servidor.conectar(base) as c:
        c.execute("CREATE SCHEMA golmodel")
        c.execute("CREATE TABLE golmodel.otra AS SELECT g AS id, string_agg(md5(g || '-' || i), '') AS t "
                  "FROM generate_series(1, 5000) g, generate_series(1, 20) i GROUP BY g")
    return base


def _a_media_copia(monkeypatch, cuando: str, accion) -> None:
    """Hace `accion(destino)` una sola vez, justo antes o justo después de que pg_dump escriba el primer archivo."""
    original, hecho = respaldar._volcar, []

    def volcar(cliente, url, destino, *a, **kw):
        primera = not hecho
        hecho.append(1)
        if primera and cuando == "antes":
            accion(destino)
        original(cliente, url, destino, *a, **kw)
        if primera and cuando == "después":
            accion(destino)

    monkeypatch.setattr(respaldar, "_volcar", volcar)


@pytest.mark.parametrize("cuando", ["antes", "después"])
def test_dos_respaldos_del_mismo_segundo_quedan_los_dos_y_sirven(servidor, origen, otra_base, tmp_path, monkeypatch, cuando):
    """Dos líneas de cron a la misma hora, en la misma carpeta y con bases distintas."""
    previa = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA - timedelta(days=7))
    segundo = []
    _a_media_copia(monkeypatch, cuando, lambda _: segundo.append(
        respaldar.respaldar(servidor.url_de(otra_base), tmp_path, conservar=1, ahora=AHORA)))
    primero = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA)
    assert _dumps(tmp_path) == sorted([primero.name, segundo[0].name]) and primero != segundo[0] and not previa.exists()
    assert restaurar.restaurar(primero, servidor.url)["tablas"] > 20
    assert restaurar.restaurar(segundo[0], servidor.url)["filas"] == 5000
    assert [p for p in tmp_path.iterdir() if p.suffix not in (".dump", ".json")] == []


def test_el_nombre_de_una_copia_terminada_no_se_vuelve_a_usar(servidor, origen, otra_base, tmp_path):
    primero = respaldar.respaldar(servidor.url_de(origen), tmp_path, ahora=AHORA)
    antes = primero.read_bytes()
    segundo = respaldar.respaldar(servidor.url_de(otra_base), tmp_path, ahora=AHORA)
    assert segundo.stat().st_size > 1 << 20
    assert primero.read_bytes() == antes and _dumps(tmp_path) == sorted([primero.name, segundo.name])
    assert restaurar.restaurar(segundo, servidor.url)["filas"] == 5000


def test_la_rotacion_no_quita_copias_de_otra_base_ni_la_recien_hecha(servidor, origen, otra_base, tmp_path, monkeypatch):
    otra = respaldar.respaldar(servidor.url_de(otra_base), tmp_path, conservar=1, ahora=AHORA)
    nueva = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA + timedelta(days=1))
    assert _dumps(tmp_path) == sorted([otra.name, nueva.name])
    atrasada = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA - timedelta(days=9))          # el reloj se movió
    assert atrasada.exists() and nueva.exists()
    lento = []
    _a_media_copia(monkeypatch, "antes", lambda _: lento.append(                                                              # terminó antes el más nuevo
        respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA + timedelta(days=3))))
    tarde = respaldar.respaldar(servidor.url_de(origen), tmp_path, conservar=1, ahora=AHORA + timedelta(days=2))
    assert _dumps(tmp_path) == sorted([otra.name, tarde.name, lento[0].name])


@dataclass
class Partes:
    """Dónde empieza y acaba cada parte de un archivo de `pg_dump -Fc`: cabecera, índice y un bloque por tabla."""
    cabecera: int                                                           # dónde acaba
    indice: int
    bloques: list[tuple[int, int]]                                          # (dónde empieza, dónde acaba)

    @property
    def mayor(self) -> tuple[int, int]:
        return max(self.bloques, key=lambda b: b[1] - b[0])


def _partes(datos: bytes) -> Partes:
    """Lee la estructura como pg_restore (formato 1.16, el de PostgreSQL 17 y 18; ver pg_backup_archiver.c y pg_backup_custom.c)."""
    assert datos[:8] == b"PGDMP\x01\x10\x00", "otra versión del formato: hay que revisar esta función"
    entero, posicion, p = datos[8], datos[9], 12                            # cuánto miden; siguen el formato y la compresión

    def numero() -> int:
        nonlocal p
        p += 1 + entero
        return int.from_bytes(datos[p - entero:p], "little") * (-1 if datos[p - entero - 1] else 1)

    def texto() -> bool:
        nonlocal p
        largo = numero()
        p += max(largo, 0)
        return largo >= 0

    def varios(leer, n: int) -> None:
        for _ in range(n):
            leer()

    varios(numero, 7)                                                       # la fecha
    varios(texto, 3)                                                        # la base y las dos versiones
    cabecera, con_datos = p, 0
    for _ in range(numero()):
        varios(numero, 2)
        varios(texto, 4)
        numero()
        varios(texto, 6)
        numero()
        varios(texto, 2)
        while texto():                                                      # de qué otras entradas depende
            pass
        con_datos += datos[p] != 3                                          # 3: esa entrada no tiene bloque
        p += 1 + posicion
    indice, bloques = p, []
    for _ in range(con_datos):
        inicio, p = p, p + 1
        assert datos[inicio] == 1                                           # 1: datos de una tabla
        numero()
        while trozo := numero():
            p += trozo
        bloques.append((inicio, p))
    return Partes(cabecera, indice, bloques)


# Un corte en cada parte del archivo. Se calculan de su estructura: lo que mide cada parte cambia con la versión y la compresión.
CORTES = {
    "vacío": lambda x: 0,
    "a media cabecera": lambda x: x.cabecera // 2,
    "a medio índice": lambda x: (x.cabecera + x.indice) // 2,
    "sin ningún bloque": lambda x: x.indice,
    "a medio bloque": lambda x: sum(x.mayor) // 2,
    "al acabar un bloque": lambda x: x.mayor[1],
    "sin el último bloque": lambda x: x.bloques[-1][0],
    "sin el último byte": lambda x: x.bloques[-1][1] - 1,
}


def _alterar(datos: bytes, donde: int) -> bytes:
    return datos[:donde] + bytes([datos[donde] ^ 1]) + datos[donde + 1:]


@pytest.mark.parametrize("dano", [*CORTES, "bytes de más", "índice alterado", "bloque alterado", "de otra base"])
def test_si_lo_que_quedo_en_el_disco_no_es_lo_que_entrego_pg_dump_no_se_da_por_bueno(servidor, origen, otra_base, tmp_path, monkeypatch, dano):
    """pg_dump terminó sin error, pero lo que quedó en el disco no es lo que dice el manifiesto."""
    ajena = respaldar.respaldar(servidor.url_de(otra_base), tmp_path / "ajena")
    copias = tmp_path / "copias"
    buena = respaldar.respaldar(servidor.url_de(origen), copias, conservar=1, ahora=AHORA)

    def danar(destino: Path) -> None:
        datos = destino.read_bytes()
        partes = _partes(datos)
        if dano in CORTES:
            datos = datos[:CORTES[dano](partes)]
        elif dano == "bytes de más":
            datos += b"\0"
        elif dano == "de otra base":
            datos = ajena.read_bytes()
        else:
            datos = _alterar(datos, datos.index(b"CREATE TABLE") if dano == "índice alterado" else sum(partes.mayor) // 2)
        destino.write_bytes(datos)

    _a_media_copia(monkeypatch, "después", danar)
    with pytest.raises(respaldar.Error, match="no es lo que entregó pg_dump"):
        respaldar.respaldar(servidor.url_de(origen), copias, conservar=1, ahora=AHORA + timedelta(days=7))
    assert sorted(copias.iterdir()) == sorted([buena, respaldar.manifiesto_de(buena)])


def test_si_pg_dump_entrega_menos_y_dice_que_termino_bien_no_se_da_por_bueno(servidor, origen, tmp_path, monkeypatch):
    completo = respaldar.respaldar(servidor.url_de(origen), tmp_path / "completo").read_bytes()
    entregado, copias, original = tmp_path / "entregado", tmp_path / "copias", respaldar.Cliente.orden
    monkeypatch.setattr(respaldar.Cliente, "orden", lambda self, herramienta, *a: (["cat", str(entregado)], dict(os.environ))
                        if herramienta == "pg_dump" else original(self, herramienta, *a))
    for nombre, corte in CORTES.items():
        entregado.write_bytes(completo[:corte(_partes(completo))])
        with pytest.raises(respaldar.Error, match="pg_restore no pudo leer"):
            pytest.fail(f"{nombre}: {respaldar.respaldar(servidor.url_de(origen), copias)}")
        assert list(copias.iterdir()) == [], nombre
    entregado.write_bytes(completo)
    assert respaldar.respaldar(servidor.url_de(origen), copias).read_bytes() == completo


def test_una_copia_que_no_trae_lo_que_se_conto_no_se_da_por_buena(servidor, origen, tmp_path, monkeypatch):
    original = respaldar.contar
    monkeypatch.setattr(respaldar, "contar", lambda s: {**original(s), "golmodel.cuotas": 1_000_000})
    with pytest.raises(respaldar.Error, match="golmodel.cuotas: se contaron 1000000 y trae 9"):
        respaldar.respaldar(servidor.url_de(origen), tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("modo", ["r+b", "ab"])
def test_el_archivo_acaba_con_su_ultimo_bloque(servidor, origen, tmp_path, monkeypatch, modo):
    """Después no queda nada, porque ahí un corte no se notaría. Tampoco donde todo lo que se escribe va al final («ab»), y lo que pg_dump
    quisiera reescribir al terminar quedaría como una cola."""
    abrir, veces = Path.open, []

    def open_(ruta, mode="r", *a, **kw):
        if ruta.suffix == ".parcial" and mode == "r+b":
            veces.append(mode)
            mode = modo
        return abrir(ruta, mode, *a, **kw)

    monkeypatch.setattr(Path, "open", open_)
    datos = respaldar.respaldar(servidor.url_de(origen), tmp_path).read_bytes()
    assert veces and _partes(datos).bloques[-1][1] == len(datos)


def test_restaurar_rechaza_un_archivo_cortado_alterado_o_con_bytes_de_mas_antes_de_conectarse(archivo_cualquiera, monkeypatch):
    monkeypatch.setattr(restaurar, "elegir_cliente", lambda *a, **kw: pytest.fail("no debió conectarse"))
    bueno = archivo_cualquiera.read_bytes()
    for malo in [*(bueno[:n] for n in range(len(bueno))), *(_alterar(bueno, n) for n in range(len(bueno))), bueno + b"\0", bueno * 2]:
        archivo_cualquiera.write_bytes(malo)
        with pytest.raises(respaldar.Error, match="huella"):
            restaurar.restaurar(archivo_cualquiera, "postgresql://no-se-usa/x")


def test_una_copia_compartible_se_restaura_aunque_otras_tablas_dependan_de_las_personas(servidor, tmp_path):
    base = servidor.crear_vacia()
    with servidor.conectar(base) as c:
        c.execute("CREATE SCHEMA golmodel")
        c.execute("CREATE TABLE golmodel.usuarios_app (id int PRIMARY KEY, nombre text)")
        c.execute("INSERT INTO golmodel.usuarios_app VALUES (1, 'Persona Inventada')")
        c.execute("CREATE TABLE golmodel.notas (id int PRIMARY KEY, usuario_id int REFERENCES golmodel.usuarios_app, texto text)")
        c.execute("INSERT INTO golmodel.notas VALUES (1, 1, 'nota-inventada')")
        c.execute("CREATE TABLE golmodel.respuestas AS SELECT 1 AS id, 1 AS nota_id")
        c.execute("ALTER TABLE golmodel.respuestas ADD FOREIGN KEY (nota_id) REFERENCES golmodel.notas")
        c.execute("CREATE TABLE golmodel.\"Bitácora.Nueva\" AS SELECT 1 AS id, '192.0.2.7'::text AS ip")
        c.execute("CREATE TABLE golmodel.normal AS SELECT 1 AS id")
        c.execute("CREATE TABLE golmodel.normal_con_ip (ip text) INHERITS (golmodel.normal)")
        c.execute("INSERT INTO golmodel.normal_con_ip VALUES (2, '192.0.2.8')")
    archivo = respaldar.respaldar(servidor.url_de(base), tmp_path, compartible=True)
    m = json.loads(respaldar.manifiesto_de(archivo).read_text(encoding="utf-8"))
    assert m["conteos"] == {"golmodel.usuarios_app": 0, "golmodel.notas": 0, "golmodel.respuestas": 0, "golmodel.Bitácora.Nueva": 0,
                            "golmodel.normal": 1, "golmodel.normal_con_ip": 0}
    copia = servidor.nombre()
    restaurar.restaurar(archivo, servidor.url, base=copia)
    assert _conteos(servidor, copia, ('golmodel."Bitácora.Nueva"', "golmodel.normal")) == {'golmodel."Bitácora.Nueva"': 0, "golmodel.normal": 1}


def test_si_se_interrumpe_al_retirar_las_viejas_se_dice_que_la_nueva_quedo(servidor, origen, tmp_path, monkeypatch, capfd):
    def corta(*_, **__):
        raise respaldar.Interrumpido

    monkeypatch.setattr(respaldar, "rotar", corta)
    monkeypatch.setenv("DATABASE_URL", servidor.url_de(origen))
    with pytest.raises(SystemExit):
        respaldar.main(["--destino", str(tmp_path)])
    nueva, = _dumps(tmp_path)
    salida = "".join(capfd.readouterr())
    assert nueva in salida and "a medias se retiró" not in salida
    assert restaurar.restaurar(tmp_path / nueva, servidor.url)["filas"] > 0


def test_si_otro_respaldo_mas_nuevo_ya_retiro_la_copia_se_dice(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("DATABASE_URL", "postgresql://no-se-usa/x")
    monkeypatch.setattr(respaldar, "respaldar", lambda *a, **kw: tmp_path / "golmodel_completo_20261221T100000Z.dump")
    with pytest.raises(SystemExit):
        respaldar.main(["--destino", str(tmp_path)])
    salida = "".join(capfd.readouterr())
    assert "más nuevo" in salida and "✓" not in salida


# ------------------------------------------------------------------ restaurar solo escribe y borra en la base que creó o que se le dijo
@pytest.mark.parametrize("url", [
    "postgresql://ana@h1,h2/x", "postgresql://ana@h1:5432,h2:5433/x?target_session_attrs=read-write", "postgresql://ana@/x?host=h1,h2",
    "postgresql://ana@h1/x?hostaddr=192.0.2.1,192.0.2.2", "postgresql://ana@h1,h2/x?load_balance_hosts=random", "postgresql://ana@/x",
])
@pytest.mark.parametrize("modo", [{}, {"base": "nueva"}, {"en_base_vacia": True}])
def test_restaurar_pide_un_solo_servidor(url, modo, archivo_cualquiera, monkeypatch):
    monkeypatch.setenv("PGHOST", "h1,h2")                                   # la última URL no dice el servidor: sale de aquí
    monkeypatch.setattr(restaurar, "elegir_cliente", lambda *a, **kw: pytest.fail("no debió conectarse"))
    with pytest.raises(respaldar.Error, match="un solo servidor"):
        restaurar.restaurar(archivo_cualquiera, url, **modo)


@pytest.fixture
def ventanilla(servidor):
    """Una sola dirección que cambia de servidor a media corrida, como puede pasar con un balanceador o al resolver un nombre.
    El «otro servidor» es el mismo, pero ahí el nombre de la base lleva a otra que ya existía (los dos nombres miden lo mismo)."""
    from psycopg.conninfo import conninfo_to_dict
    p = conninfo_to_dict(servidor.url)
    entrada = socket.create_server(("127.0.0.1", 0))

    def abrir(cuando: bytes, base: str, ajena: str, *, cortar: bool) -> str:
        cambio = threading.Event()

        def pasar(de, a, ida: bool, otro: bool) -> None:
            try:
                while datos := de.recv(65536):
                    if ida and cuando in datos:
                        cambio.set()
                    a.sendall(datos.replace(base.encode(), ajena.encode()) if ida and otro else datos)
                    if not ida and not otro and cortar and cambio.is_set():
                        break
            except OSError:
                pass
            for s in (de, a):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def atender() -> None:
            while True:
                try:
                    cliente, _ = entrada.accept()
                except OSError:
                    return
                if p["host"].startswith("/"):
                    real = socket.socket(socket.AF_UNIX)
                    real.connect(f"{p['host']}/.s.PGSQL.{p['port']}")
                else:
                    real = socket.create_connection((p["host"], int(p["port"])))
                otro = cambio.is_set()
                for de, a, ida in ((cliente, real, True), (real, cliente, False)):
                    threading.Thread(target=pasar, args=(de, a, ida, otro), daemon=True).start()

        threading.Thread(target=atender, daemon=True).start()
        quien = quote(p["user"]) + (f":{quote(p['password'], safe='')}" if p.get("password") else "")
        return f"postgresql://{quien}@127.0.0.1:{entrada.getsockname()[1]}/postgres?sslmode=disable&gssencmode=disable"

    yield abrir
    entrada.close()


def _tablas(servidor, base: str) -> list[str]:
    with servidor.conectar(base) as c:
        return [r["t"] for r in c.execute("SELECT schemaname || '.' || tablename AS t FROM pg_tables "
                                          "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1").fetchall()]


def _con_datos(servidor, base: str) -> str:
    with servidor.conectar(base) as c:
        c.execute("CREATE TABLE public.ajena AS SELECT 1 AS id")
    return base


@pytest.mark.parametrize("cortar", [False, True])
@pytest.mark.parametrize("tablas", [["public.ajena"], []])
def test_si_la_conexion_cambia_de_servidor_no_se_toca_la_base_del_otro(servidor, origen, tmp_path, ventanilla, tablas, cortar):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva, ajena = servidor.nombre(), servidor.crear_vacia()
    if tablas:
        _con_datos(servidor, ajena)
    with pytest.raises(respaldar.Error):
        restaurar.restaurar(archivo, ventanilla(b"CREATE DATABASE", nueva, ajena, cortar=cortar), base=nueva)
    assert ajena in servidor.bases() and _tablas(servidor, ajena) == tablas
    assert nueva not in servidor.bases()


def test_en_base_vacia_carga_en_la_misma_conexion_en_que_comprobo(servidor, origen, tmp_path, ventanilla):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    vacia, ajena = servidor.crear_vacia(), _con_datos(servidor, servidor.crear_vacia())
    url = ventanilla(b"'conteo'", vacia, ajena, cortar=False).replace("/postgres?", f"/{vacia}?")
    restaurar.restaurar(archivo, url, en_base_vacia=True)
    assert _tablas(servidor, ajena) == ["public.ajena"]
    assert _conteos(servidor, vacia, CINCO) == _conteos(servidor, origen, CINCO)


def test_si_otro_reemplaza_la_base_a_media_corrida_no_se_toca_la_suya(servidor, origen, tmp_path, monkeypatch):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva, original, hecho = servidor.nombre(), respaldar.con_base, []

    def reemplaza(url, base):
        if not hecho:
            hecho.append(1)
            servidor.sql(f"DROP DATABASE {base} WITH (FORCE)")
            servidor.sql(f"CREATE DATABASE {base}")
            _con_datos(servidor, base)
        return original(url, base)

    monkeypatch.setattr(restaurar, "con_base", reemplaza)
    with pytest.raises(respaldar.Error, match=nueva):
        restaurar.restaurar(archivo, servidor.url, base=nueva)
    assert hecho and _tablas(servidor, nueva) == ["public.ajena"]


def test_dos_restauraciones_a_la_vez_con_el_mismo_nombre(servidor, origen, tmp_path, monkeypatch):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva, original = servidor.nombre(), respaldar.con_base

    def a_la_vez(url, base):
        monkeypatch.setattr(restaurar, "con_base", original)
        with pytest.raises(respaldar.Error, match="ya existe"):
            restaurar.restaurar(archivo, servidor.url, base=base)
        return original(url, base)

    monkeypatch.setattr(restaurar, "con_base", a_la_vez)
    restaurar.restaurar(archivo, servidor.url, base=nueva)
    assert _conteos(servidor, nueva, CINCO) == _conteos(servidor, origen, CINCO)


def test_si_otro_crea_la_base_justo_antes_no_se_borra_la_suya(servidor, origen, tmp_path, monkeypatch):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva, original = servidor.nombre(), respaldar.Sesion.filas

    def filas(self, sql):
        if sql.startswith("CREATE DATABASE"):
            servidor.sql(f"CREATE DATABASE {nueva}")
            _con_datos(servidor, nueva)
        return original(self, sql)

    monkeypatch.setattr(respaldar.Sesion, "filas", filas)
    with pytest.raises(respaldar.Error, match=nueva):
        restaurar.restaurar(archivo, servidor.url, base=nueva)
    assert _tablas(servidor, nueva) == ["public.ajena"]


def test_dos_restauraciones_a_la_vez_en_la_misma_base_vacia(servidor, origen, tmp_path, monkeypatch):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    vacia, original, errores = servidor.crear_vacia(), respaldar.leer_archivo, []

    def segunda() -> None:
        try:
            restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)
        except respaldar.Error as e:
            errores.append(str(e))

    otra = threading.Thread(target=segunda)

    def a_la_vez(*a):
        if "--list" in a:                                                   # todavía no empieza a cargar
            return original(*a)
        monkeypatch.setattr(restaurar, "leer_archivo", original)
        otra.start()
        with servidor.conectar("postgres") as c:
            fin = time.monotonic() + 60
            while not c.execute("SELECT 1 FROM pg_stat_activity WHERE datname = %s AND wait_event = 'advisory'", (vacia,)).fetchone():
                assert otra.is_alive() and time.monotonic() < fin
                time.sleep(0.02)
                c.rollback()                                                # una transacción nueva: si no, siempre se ve lo mismo
        return original(*a)

    monkeypatch.setattr(restaurar, "leer_archivo", a_la_vez)
    restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)
    otra.join(60)
    assert len(errores) == 1 and "no está vacía" in errores[0]
    assert _conteos(servidor, vacia, CINCO) == _conteos(servidor, origen, CINCO)


@pytest.mark.parametrize("dano", ["conteos", "archivo cortado"])
def test_en_base_vacia_no_deja_nada_si_algo_no_cuadra(servidor, origen, tmp_path, dano):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    vacia, completo = servidor.crear_vacia(), archivo.read_bytes()
    bueno = json.loads(respaldar.manifiesto_de(archivo).read_text(encoding="utf-8"))
    for corte in CORTES.values() if dano == "archivo cortado" else [None]:
        if corte:                                                           # aunque la huella no lo hubiera notado
            archivo.write_bytes(completo[:corte(_partes(completo))])
            _editar_manifiesto(archivo, sha256=respaldar.huella(archivo))
        else:
            _editar_manifiesto(archivo, conteos={**bueno["conteos"], "golmodel.cuotas": 1_000_000})
        with pytest.raises(respaldar.Error, match="pg_restore no pudo leer" if corte else "golmodel.cuotas"):
            restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)
        assert _tablas(servidor, vacia) == []
    archivo.write_bytes(completo)
    _editar_manifiesto(archivo, **bueno)
    restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)                # y se puede repetir en la misma
    assert _conteos(servidor, vacia, CINCO) == _conteos(servidor, origen, CINCO)


def test_los_objetos_grandes_solo_se_restauran_en_una_base_nueva(servidor, tmp_path):
    """Al cargarlos se guarda por partes: en una base que ya existía, una falla la dejaría a medias."""
    con_objeto, vacia, nueva = servidor.crear_vacia(), servidor.crear_vacia(), servidor.nombre()
    with servidor.conectar(_con_datos(servidor, con_objeto)) as c:
        c.execute("SELECT lo_from_bytea(0, 'inventado')")
    archivo = respaldar.respaldar(servidor.url_de(con_objeto), tmp_path)
    with pytest.raises(respaldar.Error, match="--base"):
        restaurar.restaurar(archivo, servidor.url_de(vacia), en_base_vacia=True)
    assert _tablas(servidor, vacia) == []
    restaurar.restaurar(archivo, servidor.url, base=nueva)
    with servidor.conectar(nueva) as c:
        assert c.execute("SELECT lo_get(oid) AS d FROM pg_largeobject_metadata").fetchone()["d"] == b"inventado"


class Creando:
    """`restaurar.py` detenido a la mitad de CREATE DATABASE: otra sesión tiene apartada la plantilla hasta `soltar()`."""

    def __init__(self, servidor, archivo: Path, *args: str):
        import psycopg
        self.candado = psycopg.connect(servidor.url)
        self.candado.execute("COMMENT ON DATABASE template0 IS 'apartada por una prueba'")
        self.p = subprocess.Popen([sys.executable, str(RAIZ / "scripts/restaurar.py"), str(archivo), *args], start_new_session=True,
                                  env={**os.environ, "RESTAURAR_URL": servidor.url}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.servidor, fin = servidor, time.monotonic() + 60
        while not self.creando("wait_event_type = 'Lock'"):
            assert self.p.poll() is None and time.monotonic() < fin
            time.sleep(0.02)

    def creando(self, condicion: str) -> bool:
        with self.servidor.conectar("postgres") as c:
            return bool(c.execute("SELECT 1 FROM pg_stat_activity WHERE query LIKE 'CREATE DATABASE%TEMPLATE template0%' AND state = 'active' "
                                  f"AND {condicion}").fetchone())

    def soltar(self) -> None:
        self.candado.rollback()

    def terminar(self) -> str:
        """Lo que dijo el script, cuando el servidor ya acabó de crear lo que tuviera pendiente."""
        _, err = self.p.communicate(timeout=60)
        self.soltar()
        fin = time.monotonic() + 30
        while self.creando("true"):
            assert time.monotonic() < fin
            time.sleep(0.02)
        return err

    def __enter__(self) -> Creando:
        return self

    def __exit__(self, *_: object) -> None:
        self.candado.close()
        if self.p.poll() is None:
            self.p.kill()
        self.p.communicate()


@pytest.mark.parametrize("senal, al_grupo", [(signal.SIGTERM, False), (signal.SIGINT, False), (signal.SIGINT, True)])
@pytest.mark.parametrize("modo", ["--base", "--simulacro"])
def test_una_senal_mientras_se_crea_la_base_no_la_deja_olvidada(servidor, origen, tmp_path, senal, al_grupo, modo):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes, nueva = servidor.bases(), servidor.nombre()
    with Creando(servidor, archivo, *([modo, nueva] if modo == "--base" else [modo])) as r:
        if al_grupo:
            os.killpg(r.p.pid, senal)                                       # Ctrl-C en la terminal le llega a todo el grupo
        else:
            r.p.send_signal(senal)
        time.sleep(0.5)
        r.soltar()
        err = r.terminar()
    assert r.p.returncode == 1 and "✗ Interrumpido" in err and "se retiró" in err and "Traceback" not in err
    assert servidor.bases() == antes
    if modo == "--base":
        assert restaurar.restaurar(archivo, servidor.url, base=nueva)["filas"] > 0           # y el nombre sigue libre


def test_si_no_se_pudo_retirar_la_base_se_avisa_cual_es(servidor, origen, tmp_path):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    nueva = servidor.nombre()
    with Creando(servidor, archivo, "--base", nueva) as r:
        for _ in range(2):                                                  # la segunda señal: no se quiso esperar
            r.p.send_signal(signal.SIGTERM)
            time.sleep(0.5)
        err = r.terminar()
    assert r.p.returncode == 1 and nueva in err and "se retiró" not in err and "Traceback" not in err


def test_una_senal_mientras_se_borra_la_copia_de_prueba_no_la_deja(servidor, origen, tmp_path, monkeypatch, capfd):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    antes, original, hecho = servidor.bases(), respaldar.Sesion.filas, []

    def filas(self, sql):
        if sql.startswith("DROP DATABASE") and not hecho:
            hecho.append(1)
            self._p.stdin.write(f"{sql}\n")                                 # la orden ya salió cuando llega la señal
            self._p.stdin.flush()
            raise respaldar.Interrumpido
        return original(self, sql)

    monkeypatch.setattr(respaldar.Sesion, "filas", filas)
    monkeypatch.setenv("RESTAURAR_URL", servidor.url)
    with pytest.raises(SystemExit):
        restaurar.main([str(archivo), "--simulacro"])
    assert hecho and "se retiró" in "".join(capfd.readouterr())
    assert servidor.bases() == antes


def test_retirar_busca_la_base_por_su_numero_y_dice_si_no_la_encuentra(servidor):
    propia, ajena = servidor.crear_vacia(), _con_datos(servidor, servidor.crear_vacia())
    cliente = respaldar.elegir_cliente(servidor.url, exacto=True)
    with servidor.conectar("postgres") as c:
        numero = c.execute("SELECT oid FROM pg_database WHERE datname = %s", (propia,)).fetchone()["oid"]
    with servidor.conectar(propia), respaldar.Sesion(cliente, servidor.url) as s:            # aunque alguien siga conectado a ella
        assert restaurar._retirar(s, cliente, servidor.url, ajena, numero, True) == ""
        assert propia not in servidor.bases() and ajena in servidor.bases()
        assert ajena in restaurar._retirar(s, cliente, servidor.url, ajena, numero, True)
        s._p.kill()                                                         # y si se perdió la conexión, no se da por hecho
        assert ajena in restaurar._retirar(s, cliente, servidor.url, ajena, numero, False)
    assert _tablas(servidor, ajena) == ["public.ajena"]


@pytest.mark.parametrize("modo", ["--base", "--en-base-vacia"])
def test_si_se_interrumpe_ya_guardado_no_se_dice_que_se_retiro(servidor, origen, tmp_path, monkeypatch, capfd, modo):
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    destino = servidor.nombre() if modo == "--base" else servidor.crear_vacia()
    monkeypatch.setenv("RESTAURAR_URL", servidor.url if modo == "--base" else servidor.url_de(destino))
    original = respaldar.Sesion.__exit__

    def cierra(self, tipo, *a):
        original(self, tipo, *a)
        if tipo is None and self._url == os.environ["RESTAURAR_URL"] and destino in servidor.bases() and _tablas(servidor, destino):
            raise KeyboardInterrupt                                         # al cerrar la última conexión

    monkeypatch.setattr(respaldar.Sesion, "__exit__", cierra)
    with pytest.raises(SystemExit):
        restaurar.main([str(archivo), *([modo, destino] if modo == "--base" else [modo])])
    salida = "".join(capfd.readouterr())
    assert "Interrumpido" in salida and "completa" in salida and "se retiró" not in salida
    monkeypatch.undo()
    assert _conteos(servidor, destino, CINCO) == _conteos(servidor, origen, CINCO)


# ------------------------------------------------------------------ donde la base es obligatoria, no se salta nada
@pytest.mark.parametrize("exigida, resultado", [("1", "error"), ("0", "skipped")])
def test_sin_cliente_de_postgresql_se_omite_o_falla_segun_se_exija(servidor, tmp_path, exigida, resultado):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"{Path(__file__)}::test_una_base_sin_tablas_no_se_da_por_respaldada"],
                       cwd=RAIZ, env={**env, "PATH": str(tmp_path), "GOLMODEL_REQUIRE_DB": exigida}, capture_output=True, text=True)
    assert resultado in r.stdout.strip().splitlines()[-1], r.stdout[-2000:]


# ------------------------------------------------------------------ lo que dice docs/operacion.md, sección 18
def _modo(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def _documento() -> str:
    return (RAIZ / "docs/operacion.md").read_text(encoding="utf-8").split("\n## 18.")[1]


def test_las_carpetas_que_crea_son_solo_del_usuario(servidor, origen, tmp_path, monkeypatch):
    casa = tmp_path / "respaldos_golmodel"
    monkeypatch.setattr(respaldar, "DESTINO", casa)
    respaldar.respaldar(servidor.url_de(origen), casa / "local")                          # el ejemplo de la base local
    assert (_modo(casa), _modo(casa / "local")) == (0o700, 0o700)
    casa.chmod(0o755)                                                                     # la creó una versión anterior de la línea de cron
    respaldar.respaldar(servidor.url_de(origen), casa)
    assert _modo(casa) == 0o700
    otra = tmp_path / "compartida"
    otra.mkdir(mode=0o755)
    otra.chmod(0o755)
    respaldar.respaldar(servidor.url_de(origen), otra)                                    # una carpeta que ya tenía el usuario no se le cambia
    assert _modo(otra) == 0o755


def test_la_linea_de_cron_del_documento_deja_todo_solo_para_el_usuario(servidor, origen, tmp_path):
    linea, = re.findall(r"^0 4 \* \* 0 (.+)$", _documento(), re.M)
    casa, bin_ = tmp_path / "casa", tmp_path / "bin"
    casa.mkdir()
    bin_.mkdir()
    (casa / "golmodelv2").symlink_to(RAIZ)
    (casa / ".golmodel_respaldo.env").write_text(f"DATABASE_URL='{servidor.url_de(origen)}'\n")
    (bin_ / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (bin_ / "python3").chmod(0o755)
    env = {**os.environ, "HOME": str(casa), "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}
    r = subprocess.run(["/bin/sh", "-c", f"umask 022; {linea}"], env=env, capture_output=True, text=True)
    copias = casa / "respaldos_golmodel"
    assert r.returncode == 0 and "✓" in (copias / "respaldo.log").read_text(encoding="utf-8")
    assert _modo(copias) == 0o700 and {_modo(p) for p in copias.iterdir()} == {0o600} and len(_dumps(copias)) == 1


def test_el_documento_dice_como_dejar_en_uso_la_base_local_restaurada(servidor, origen, tmp_path):
    """Compose siempre usa la base `golmodel`: la restaurada toma ese nombre y la otra se conserva aparte."""
    archivo = respaldar.respaldar(servidor.url_de(origen), tmp_path)
    cambios = re.findall(r"ALTER DATABASE (\w+) RENAME TO (\w+)", _documento())
    assert cambios == [("golmodel", "golmodel_anterior"), ("golmodel_restaurada", "golmodel")] and "--base golmodel_restaurada" in _documento()
    en_uso = servidor.crear_vacia()
    with servidor.conectar(en_uso) as c:                                    # la que compose acaba de crear con esquema y semilla
        c.execute((RAIZ / "db/schema.sql").read_text())
    real = {"golmodel": en_uso, "golmodel_anterior": servidor.nombre(), "golmodel_restaurada": servidor.nombre()}
    with pytest.raises(respaldar.Error, match="no está vacía"):
        restaurar.restaurar(archivo, servidor.url_de(en_uso), en_base_vacia=True)
    restaurar.restaurar(archivo, servidor.url, base=real["golmodel_restaurada"])
    with servidor.conectar("postgres") as c:
        for de, a in cambios:
            c.execute(f"ALTER DATABASE {real[de]} RENAME TO {real[a]}")
    assert _conteos(servidor, en_uso, CINCO) == _conteos(servidor, origen, CINCO)
    assert _conteos(servidor, real["golmodel_anterior"], CINCO[:1]) == {"equipos": 0}
