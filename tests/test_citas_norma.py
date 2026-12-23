"""Lo que la norma cita existe: archivos, funciones y enlaces de `docs/arquitectura/`, `CLAUDE.md` y `AGENTS.md`.

En GitHub solo avisa: no bloquea un pull request ni un despliegue (docs/arquitectura/09_proceso_de_cambio.md, R25). Si falla, corrige la cita.
Se comprueba lo escrito entre comillas invertidas con carpeta (`servicios/modelo.py`) o con función (`db.py::bloqueo`), y los enlaces relativos.
"""
from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
CARPETAS = ("docs/", "db/", "config/", "scripts/", "tests/", "web/", "ui/", ".github/")            # las demás rutas son relativas a src/golmodel/
# Archivos que la norma anuncia y todavía no existen. Al crear uno, borra su línea.
POR_CREAR = {"servicios/actualizacion.py", "servicios/agenda.py", "servicios/banca.py", "servicios/cierre.py", "servicios/proteccion.py",
             "servicios/regla_dinero.py"}
CITA = re.compile(r"`([\w./-]+\.(?:py|ya?ml|sql|md|txt|sh|js|html|css|csv|json|toml))(?:::(\w+))?`")
ENLACE = re.compile(r"\]\((?!https?:|mailto:)([^)#\s]*)(?:#([^)\s]+))?\)")


def _documentos() -> list[Path]:
    return [*sorted((RAIZ / "docs/arquitectura").rglob("*.md")), RAIZ / "CLAUDE.md", RAIZ / "AGENTS.md"]


def _archivo(ruta: str) -> Path:
    return RAIZ / ruta if ruta.startswith(CARPETAS) or "/" not in ruta and (RAIZ / ruta).exists() else RAIZ / "src/golmodel" / ruta


@cache
def _nombres(archivo: Path) -> frozenset[str]:
    """Funciones, métodos, clases y constantes de módulo."""
    arbol = ast.parse(archivo.read_text(encoding="utf-8"))
    constantes = {n.id for a in arbol.body if isinstance(a, (ast.Assign, ast.AnnAssign)) for n in ast.walk(a) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    return frozenset(constantes | {n.name for n in ast.walk(arbol) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))})


@cache
def _titulos(doc: Path) -> frozenset[str]:
    """Las anclas que GitHub arma con cada título."""
    titulos = re.findall(r"^#+ (.+)$", doc.read_text(encoding="utf-8"), re.M)
    return frozenset(re.sub(r"[^\w\- ]", "", t.lower()).strip().replace(" ", "-") for t in titulos)


def test_citas_de_la_norma_existen():
    rotas = []
    for doc in _documentos():
        texto, aqui = doc.read_text(encoding="utf-8"), doc.relative_to(RAIZ)
        for ruta, funcion in CITA.findall(texto):
            if ("/" not in ruta and not funcion) or "NNN" in ruta or ruta in POR_CREAR:
                continue
            if not _archivo(ruta).is_file():
                rotas.append(f"{aqui}: `{ruta}` no existe")
            elif funcion and funcion not in _nombres(_archivo(ruta)):
                rotas.append(f"{aqui}: `{ruta}::{funcion}` no existe")
        for ruta, ancla in ENLACE.findall(texto):
            destino = doc.parent / ruta if ruta else doc
            if not destino.exists():
                rotas.append(f"{aqui}: el enlace {ruta} no existe")
            elif ancla and destino.suffix == ".md" and ancla not in _titulos(destino):
                rotas.append(f"{aqui}: el enlace {ruta}#{ancla} no lleva a ningún título")
    assert rotas == []


def test_lo_que_falta_por_crear_sigue_sin_existir():
    assert [r for r in sorted(POR_CREAR) if _archivo(r).exists()] == []
