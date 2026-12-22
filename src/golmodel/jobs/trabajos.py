"""Los trabajos de fondo: aquí se lanzan (R12) y aquí toman su candado y dejan su fila en `ejecuciones` (R22).

Orden: candado → fila → trabajo → se cierra la fila → se suelta el candado. Con dos contenedores a la vez, el segundo no obtiene el candado: ni corre ni
deja fila. Si el proceso muere, la base suelta el candado y la fila la cierra el siguiente trabajo de ese candado o `vistas.limpiar_huerfanas`.

El fútbol conserva su camino: su fila la crea quien lo pide y su candado lo toma el pipeline.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future

import psycopg

from golmodel import db, repositorio as repo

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
    empezo: Future[int] = Future()

    def hilo() -> None:
        try:
            if correr(s, tipo, fn, disparada_por=disparada_por, al_empezar=empezo.set_result) is None:
                empezo.set_exception(db.Ocupado(f"Ya hay un trabajo «{tipo}» en curso"))
        except BaseException as e:                          # noqa: BLE001 — quien espera siempre recibe respuesta
            if empezo.done():
                raise
            empezo.set_exception(e)
    threading.Thread(target=hilo, name=f"golmodel-{tipo}", daemon=True).start()
    return empezo.result()


def lanzar_futbol(s, tipo: str, eid: int) -> None:
    """El botón del fútbol, con su fila ya creada."""
    def hilo() -> None:
        try:
            s.pipeline.ejecutar(tipo, ejecucion_id=eid)
        except db.Ocupado:
            with contextlib.closing(db.conectar(s.dsn)) as c:
                repo.marcar_error(c, eid)
                c.commit()
    threading.Thread(target=hilo, name="golmodel-futbol", daemon=True).start()
