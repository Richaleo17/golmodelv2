"""Los trabajos de fondo: aquí se lanzan (R12) y aquí toman su candado y dejan su fila en `ejecuciones` (R22).

Orden: candado → fila → trabajo → se cierra la fila → se suelta el candado. Con dos contenedores a la vez, el segundo no obtiene el candado: ni corre ni
deja fila. Si el proceso muere, la base suelta el candado y la fila la cierra el siguiente trabajo de ese candado o `repositorio.cerrar_huerfanas`.

`correr` es para los trabajos de una sola etapa; el fútbol va por `correr_futbol`, porque sus etapas las corre y las anota el pipeline.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future

import psycopg

from golmodel import db, repositorio as repo
from golmodel.ingesta.pipeline import ETAPAS

log = logging.getLogger("golmodel.trabajos")
CANDADOS = {tipo: clave for tipo, clave in db.CANDADOS.items() if clave != db.CLAVE_BLOQUEO}


def correr(s, tipo: str, fn: Callable[[psycopg.Connection], dict | None], *, disparada_por: str = "job",
           al_empezar: Callable[[int], None] = lambda eid: None) -> int | None:
    """Corre `fn(conn)` en este hilo y confirma lo que hizo. Devuelve el id de su ejecución, o None si ya hay uno corriendo.
    Un error del trabajo no sale de aquí: queda en su fila. `al_empezar` se llama con el candado tomado y la fila guardada."""
    clave, eid = CANDADOS[tipo], None
    try:
        with db.bloqueo(s.dsn, clave) as guardia:
            with guardia.transaction():
                repo.cerrar_interrumpidas(guardia, [t for t, c in CANDADOS.items() if c == clave])      # con el candado en la mano, ninguna vive
                nueva = repo.nueva_ejecucion(guardia, tipo, [repo.ETAPA_TRABAJO], {}, disparada_por)
                repo.etapa(guardia, nueva, repo.ETAPA_TRABAJO, "en_curso")
            eid = nueva
            al_empezar(eid)
            _hacer(s, tipo, eid, fn)
    except db.Ocupado:
        return None
    except psycopg.Error:
        if eid is None:
            raise
        log.warning("%s: se cortó la conexión del candado durante la ejecución %s", tipo, eid)
    return eid


def _hacer(s, tipo: str, eid: int, fn: Callable) -> None:
    resumen, error = None, "el trabajo se detuvo a la mitad"
    repo.EJECUCION_ACTUAL.set(eid)
    try:
        with contextlib.closing(db.conectar(s.dsn)) as conn:
            resumen = fn(conn)
            conn.commit()
        error = None
    except Exception as e:                                  # noqa: BLE001 — se ve en la pantalla de su deporte
        log.exception("%s falló (ejecución %s)", tipo, eid)
        error = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        repo.EJECUCION_ACTUAL.set(None)
        _cerrar(s, tipo, eid, None if error else resumen, error)


def _cerrar(s, tipo: str, eid: int, resumen: dict | None, error: str | None) -> None:
    """Con una conexión nueva: la del candado pudo cortarse mientras el trabajo corría."""
    try:
        with contextlib.closing(db.conectar(s.dsn, autocommit=True)) as c:
            try:
                repo.cerrar_trabajo(c, eid, resumen=resumen, error=error)
            except (psycopg.DataError, TypeError, ValueError):       # un texto o un número que la base no guarda no deja la fila abierta
                log.exception("%s: no se pudo guardar el detalle de la ejecución %s", tipo, eid)
                repo.cerrar_trabajo(c, eid, error=None if error is None else "falló; el detalle está en el registro del servidor")
    except psycopg.Error:                                            # sin base: la cierra quien revise después que nadie tiene su candado
        log.exception("%s: no se pudo cerrar la ejecución %s", tipo, eid)


def lanzar(s, tipo: str, fn: Callable[[psycopg.Connection], dict | None], *, disparada_por: str = "usuario") -> int:
    """`correr` en un hilo. Vuelve cuando ya tiene su candado y su fila, con el id de la ejecución; `db.Ocupado` si ya hay uno corriendo."""
    return _en_hilo(tipo, lambda empezo: correr(s, tipo, fn, disparada_por=disparada_por, al_empezar=empezo))


def _en_hilo(nombre: str, corre: Callable[[Callable[[int], None]], object]) -> int:
    """Lo que `corre` le pasa a su argumento, en cuanto se lo pasa: el trabajo sigue en su hilo."""
    empezo: Future[int] = Future()

    def hilo() -> None:
        try:
            if corre(empezo.set_result) is None:
                empezo.set_exception(db.Ocupado(f"Ya hay un trabajo «{nombre}» en curso"))
        except BaseException as e:                          # noqa: BLE001 — quien espera siempre recibe respuesta
            if empezo.done():
                raise
            empezo.set_exception(e)
    threading.Thread(target=hilo, name=f"golmodel-{nombre}", daemon=True).start()
    return empezo.result()


def correr_futbol(s, tipo: str, *, etapas: list[str] | None = None, semanal: bool | None = None, disparada_por: str = "job",
                  toca: Callable[[psycopg.Connection], bool] = lambda conn: True, al_crear: Callable[[psycopg.Connection, int], None] = lambda conn, eid: None,
                  al_empezar: Callable[[int], None] = lambda eid: None) -> str:
    """Una corrida del fútbol en este hilo. Devuelve cómo terminó. `db.Ocupado`, y ni corre ni deja fila, si ya hay una o si con el candado en la mano
    ya no `toca`: otro contenedor acaba de hacerla. `al_crear` va en la transacción que crea la fila; `al_empezar`, cuando ya quedó guardada."""
    etapas = ETAPAS[tipo] if etapas is None else etapas
    costo = s.pipeline.costo_estimado(tipo, etapas)
    with db.bloqueo(s.dsn) as conn:
        with conn.transaction():
            repo.cerrar_interrumpidas(conn, db.TIPOS_FUTBOL, repo.GRACIA_MIN)
            if not toca(conn):
                raise db.Ocupado(f"Otro contenedor ya corrió «{tipo}»")
            eid = repo.nueva_ejecucion(conn, tipo, etapas, costo, disparada_por)
            al_crear(conn, eid)
        al_empezar(eid)
        s.pipeline.ejecutar(tipo, ejecucion_id=eid, conn=conn, etapas=etapas, semanal=semanal)
        return repo.estado_de(conn, eid)


def lanzar_futbol(s, tipo: str, al_crear: Callable[[psycopg.Connection, int], None]) -> int:
    """El botón del fútbol: `correr_futbol` en un hilo. Vuelve con el id de la corrida cuando ya empezó; si no va a empezar, lanza el motivo."""
    return _en_hilo("futbol", lambda empezo: correr_futbol(s, tipo, disparada_por="usuario", al_crear=al_crear, al_empezar=empezo))
