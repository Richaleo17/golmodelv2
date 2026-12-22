"""Todo valor que Streamlit (`ui/app.py`) pinta como HTML va escapado o es un número o un texto del código (docs/arquitectura/08_pantallas.md, R8.5).

Revisa lo que llega a `unsafe_allow_html` y todo texto con etiquetas que se arma en el archivo, con las mismas reglas de lugar que la PWA
(`js_plantillas.contextos`). Rechaza por defecto. Un valor solo puede ir ahí si tiene una de estas formas; cualquier otra sale en la lista:
* `esc(…)`;
* un número a la vista: con formato de número (`{x:.2f}`), una cuenta sin `+`, `*` ni `%`, una comparación, `len`, `int`, `float` o `round`;
  una resta, solo si a la vista uno de sus lados es un número (entre conjuntos da textos);
* un texto del código, o `a if c else b`, `a or b`, un f-string y `a + b` hechos de lo anterior;
* `"…".join(f(x) for x in …)`, y `.replace("…", x)` sobre un texto que se ve ahí mismo;
* una función del archivo, si todo lo que devuelve tiene estas formas (también se revisan `pct` y `num`);
* un nombre del que se ve todo lo que recibe: una variable, por cada `=` y `+=`; un parámetro, si a su función solo se la llama por su nombre; o lo
  que recorre un `for` sobre una lista de textos escrita en el código que no se usa en nada más.
Lo demás (`%`, `.format`, un campo, un elemento de una lista, lo que se desempaca…) lleva `esc(…)` o su formato de número.

Lo que no ve: el Markdown que traiga un texto escapado (Streamlit lo interpreta); el sentido del valor (un `esc()` sobre el dato equivocado pasa); lo que
se pinta sin HTML; y que el código cambie sus propios nombres sin escribirlos (`globals()`, `import *`)."""
from __future__ import annotations

import ast
import html
import re
from functools import lru_cache
from pathlib import Path

import pytest

from tests.js_plantillas import MARCA, SALE, contextos

APP = Path(__file__).resolve().parents[1] / "ui" / "app.py"
CODIGO = APP.read_text(encoding="utf-8")
_FUNCION = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_ENUMERA = (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
_DA_NUMERO = {"len", "int", "float", "round"}
_CUENTAS = (ast.Div, ast.FloorDiv, ast.Pow)                         # `*` y `%` también arman texto: llevan formato de número; `-`, ver `_es_cantidad`
_DE_NUMERO = re.compile(r"\+?,?(\.(\d+|\{\}))?[eEfFgG%dn]")         # con un texto, este formato truena
_PINTAN = {"markdown", "caption", "write"}


class _Nombre:
    """Todo lo que se le asigna a un nombre (None: no se sabe qué) y todas sus menciones."""

    def __init__(self):
        self.valores, self.menciones, self.param = [], [], None     # param: (función, posición)


class _Revisor:
    """`fallas` = {(línea, valor, qué tiene)}."""

    def __init__(self, codigo: str):
        self.arbol = ast.parse(codigo)
        self.padre = {h: n for n in ast.walk(self.arbol) for h in ast.iter_child_nodes(n)}
        self.nombres: dict[tuple, _Nombre] = {}                     # (dónde se define, nombre)
        self.fallas: set[tuple[int, str, str]] = set()
        self._vistos: set[tuple] = set()
        self._puestos: set[ast.AST] = set()                         # lo que un `.replace` mete en un texto
        nodos = list(ast.walk(self.arbol))
        for n in nodos:
            self._define(n)
        for n in nodos:
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and (b := self._busca(n)):
                b.menciones.append(n)
        for n in nodos:
            self._revisa(n)

    def _mal(self, e: ast.AST, que: str) -> None:
        self.fallas.add((e.lineno, ast.unparse(e)[:70], que))

    # --- nombres
    def _donde(self, n: ast.AST) -> ast.AST:
        while not isinstance(n, (ast.Module, *_FUNCION)):
            n = self.padre[n]
        return n

    def _define(self, n: ast.AST) -> None:
        def pon(nombre, valor, donde=None):
            self.nombres.setdefault((donde or self._donde(self.padre[n]), nombre), _Nombre()).valores.append(valor)
        if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load):
            hijo, p = n, self.padre[n]
            while isinstance(p, (ast.Tuple, ast.List, ast.Starred)):
                hijo, p = p, self.padre[p]
            valor = getattr(p, "value", None)
            if isinstance(p, ast.comprehension):
                pon(n.id, p, self.padre[p])
            elif isinstance(p, ast.For):
                pon(n.id, p)
            elif hijo is not n:                                     # a, b = 1, 2: cada uno lo suyo; lo demás no se sigue
                parejas = isinstance(p, ast.Assign) and n in hijo.elts and isinstance(valor, ast.Tuple) and len(valor.elts) == len(hijo.elts) \
                    and not any(isinstance(x, ast.Starred) for x in (*hijo.elts, *valor.elts))
                pon(n.id, valor.elts[hijo.elts.index(n)] if parejas else None)
            elif not isinstance(p, ast.AnnAssign) or valor:
                seguido = isinstance(p, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) or isinstance(p, ast.AugAssign) and isinstance(p.op, ast.Add)
                pon(n.id, valor if seguido else None)
        elif isinstance(n, _FUNCION):
            if not isinstance(n, ast.Lambda):
                pon(n.name, n)
            a = n.args
            for i, x in enumerate((*a.args, *a.posonlyargs, *a.kwonlyargs, a.vararg, a.kwarg)):
                if x is not None:
                    self.nombres.setdefault((n, x.arg), _Nombre()).param = (n, i)
        elif isinstance(n, (ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            pon(n.name, None)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            pon(n.rest, None)
        elif isinstance(n, ast.alias):
            pon((n.asname or n.name).split(".")[0], None)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):            # se asigna desde otra función: no se sigue, ni aquí ni afuera
            donde = self._donde(n)
            while donde:
                for x in n.names:
                    pon(x, None, donde)
                donde = self._donde(self.padre[donde]) if donde in self.padre else None

    def _busca(self, e: ast.Name) -> _Nombre | None:
        n, antes = self.padre[e], e
        while True:
            # los valores por defecto y los decoradores de una función se calculan afuera de ella
            afuera = isinstance(n, _FUNCION) and (antes is n.args or antes in getattr(n, "decorator_list", []))
            if isinstance(n, (ast.Module, *_FUNCION, *_ENUMERA)) and not afuera:
                if (n, e.id) in self.nombres:
                    return self.nombres[(n, e.id)]
                if isinstance(n, ast.Module):
                    return None
            antes, n = n, self.padre[n]

    # --- cada lugar donde se pinta HTML
    def _revisa(self, n: ast.AST) -> None:
        if self._es_texto(n) and not isinstance(n, ast.Constant) and not self._es_parte(n):
            if any(MARCA.search(t) for t in self._aplana(n)[0]):
                self._exige(n, "texto")
        elif isinstance(n, ast.Constant) and n.value == "unsafe_allow_html" or isinstance(n, ast.Attribute) and n.attr in _PINTAN \
                and not (isinstance(self.padre[n], ast.Call) and self.padre[n].func is n):
            self._mal(n, "se usa directo: st.markdown(…, unsafe_allow_html=True)")
        elif isinstance(n, ast.Call):
            permiso = next((k.value for k in n.keywords if k.arg == "unsafe_allow_html"), None)
            a_ciegas = isinstance(n.func, ast.Attribute) and n.func.attr in _PINTAN - {"write"} \
                and (len(n.args) > 1 or any(k.arg is None for k in n.keywords))    # el permiso por posición o dentro de `**`
            if a_ciegas or permiso is not None and not (isinstance(permiso, ast.Constant) and permiso.value is False):
                for a in [*n.args, *(k.value for k in n.keywords if k.arg == "body")] or [n]:
                    if not isinstance(a, ast.Constant):             # un texto entero del código, como la hoja de estilos, no lleva valores
                        self._exige(a, "texto")

    def _es_parte(self, n: ast.AST) -> bool:
        p = self.padre[n]
        return self._es_texto(p) or isinstance(p, ast.FormattedValue) and _tal_cual(p) or isinstance(p, ast.Attribute) and self._es_texto(self.padre[p])

    # --- un texto como una sola plantilla
    def _es_texto(self, e: ast.AST) -> bool:
        if isinstance(e, ast.Call):
            f = e.func
            return isinstance(f, ast.Attribute) and f.attr == "replace" and len(e.args) == 2 and not e.keywords and self._es_texto(f.value) \
                and isinstance(e.args[0], ast.Constant) and isinstance(e.args[0].value, str) and bool(e.args[0].value)
        return isinstance(e, ast.JoinedStr) or isinstance(e, ast.Constant) and isinstance(e.value, str) or isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add)

    def _aplana(self, e: ast.AST) -> tuple[list[str], list[ast.AST]]:
        """(textos fijos, valores que van entre ellos)."""
        if isinstance(e, ast.FormattedValue) and _tal_cual(e):
            e = e.value
        if not self._es_texto(e):
            return ["", ""], [e]
        if isinstance(e, ast.Constant):
            return [e.value], []
        textos, valores = [""], []
        for p in e.values if isinstance(e, ast.JoinedStr) else (e.left, e.right) if isinstance(e, ast.BinOp) else (e.func.value,):
            ts, vs = self._aplana(p)
            textos[-1] += ts[0]
            textos += ts[1:]
            valores += vs
        if isinstance(e, ast.Call):                                 # texto.replace("marca", x): `x` cae donde está la marca
            busca, pone = e.args[0].value, e.args[1]
            if not any(busca in t for t in textos):
                return ["", ""], [e.func]
            self._puestos.add(pone)
            juntos = [t.split(busca) for t in textos]
            valores = [x for v, ts in zip([*valores, None], juntos) for x in (*[pone] * (len(ts) - 1), v)][:-1]
            textos = [t for ts in juntos for t in ts]
        return textos, valores

    # --- ¿este valor puede ir ahí? Lo que no tiene una forma permitida es una falla.
    def _exige(self, e: ast.AST, modo: str) -> None:
        if (e, modo) in self._vistos:
            return
        self._vistos.add((e, modo))
        if modo == "nunca":
            self._mal(e, "un atributo sin comillas o el nombre de una etiqueta no llevan valores")
        elif self._es_texto(e):
            textos, valores = self._aplana(e)
            if modo == "texto":
                modos, mal = contextos(textos)
                self.fallas |= {(e.lineno, m, "texto fijo") for m in mal}
            else:
                modos = [modo] * len(valores)
                if any(SALE.get(modo, SALE["resto"]).search(t) for t in textos):
                    self._mal(e, f"un texto con esos signos no va en {modo}")
            for x, m in zip(valores, modos):
                self._exige(x, "atributo" if m == "texto" and x in self._puestos else m)
        elif modo != "nombre" and self._es_numero(e):
            pass
        elif isinstance(e, ast.IfExp):
            self._exige(e.body, modo)
            self._exige(e.orelse, modo)
        elif isinstance(e, ast.BoolOp) and isinstance(e.op, ast.Or):
            for x in e.values:
                self._exige(x, modo)
        elif isinstance(e, ast.Name):
            self._nombre(e, modo)
        elif not (isinstance(e, ast.Call) and self._llamada(e, modo)):
            self._mal(e, f"va en {modo}")

    def _es_numero(self, e: ast.AST) -> bool:
        if isinstance(e, ast.FormattedValue):
            formato = "".join(x.value if isinstance(x, ast.Constant) else "{}" for x in e.format_spec.values) if e.format_spec else ""
            return e.conversion == -1 and _DE_NUMERO.fullmatch(formato) is not None
        return isinstance(e, (ast.Constant, ast.Compare, ast.UnaryOp)) or isinstance(e, ast.BinOp) and isinstance(e.op, _CUENTAS) \
            or isinstance(e, ast.BinOp) and isinstance(e.op, ast.Sub) and (self._es_cantidad(e.left) or self._es_cantidad(e.right)) \
            or isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id in _DA_NUMERO and self._busca(e.func) is None

    def _es_cantidad(self, e: ast.AST) -> bool:
        """Un número a la vista. Un texto del código no lo es: con él, una resta puede dar un conjunto."""
        return self._es_numero(e) and not (isinstance(e, ast.Constant) and not isinstance(e.value, (int, float)))

    def _nombre(self, e: ast.Name, modo: str) -> None:
        b = self._busca(e)
        valores = [None] if b is None else list(b.valores)
        if b and b.param:
            f, i = b.param
            g = None if isinstance(f, ast.Lambda) else self.nombres[(self._donde(self.padre[f]), f.name)]
            llamadas = [self.padre[m] for m in g.menciones] if g and self._funcion(g) and i < len(f.args.args) else []
            sencillas = all(isinstance(c, ast.Call) and c.func is m and not any(isinstance(a, ast.Starred) for a in c.args) and all(k.arg for k in c.keywords)
                            for c, m in zip(llamadas, g.menciones if g else ()))
            if not llamadas or not sencillas or f.args.posonlyargs:
                valores = [None]
            else:
                for c in llamadas:
                    dado = c.args[i] if i < len(c.args) else next((k.value for k in c.keywords if k.arg == e.id), None)
                    valores.append(dado or self._por_defecto(f, i))
        for v in valores:
            fijos = self._fijos(v) if isinstance(v, (ast.For, ast.comprehension)) else [v]
            if not fijos or None in fijos or isinstance(v, _FUNCION):
                self._mal(e, f"va en {modo}")
            else:
                for x in fijos:
                    self._exige(x, modo)

    def _por_defecto(self, f: ast.FunctionDef, i: int) -> ast.AST | None:
        k = i - (len(f.args.args) - len(f.args.defaults))
        return f.args.defaults[k] if k >= 0 else None

    def _fijos(self, vuelta: ast.For | ast.comprehension) -> list[ast.AST]:
        """Los textos de la lista escrita en el código que recorre un `for`, sola o en un `zip`. Vacío si no está a la vista o se usa en algo más."""
        sal = []
        f = vuelta.iter.func if isinstance(vuelta.iter, ast.Call) else None
        es_zip = isinstance(f, ast.Name) and f.id == "zip" and self._busca(f) is None
        for l in vuelta.iter.args if es_zip else [vuelta.iter]:
            b = self._busca(l) if isinstance(l, ast.Name) else None
            if b and b.param is None and len(b.valores) == 1 and len(b.menciones) == 1:
                l = b.valores[0]
            if es_zip and isinstance(l, ast.Call) and ast.unparse(l.func) == "st.columns":
                continue                                            # columnas de la página, no texto
            if not isinstance(l, (ast.List, ast.Tuple)) or not all(isinstance(x, (ast.List, ast.Tuple, ast.Constant, ast.Load)) for x in ast.walk(l)):
                return []
            sal += [x for x in ast.walk(l) if isinstance(x, ast.Constant)]
        return sal

    def _funcion(self, b: _Nombre | None) -> ast.FunctionDef | None:
        """La función que nombra `b`, si es una sola, de este archivo y sin decoradores."""
        f = b.valores[0] if b and b.param is None and len(b.valores) == 1 else None
        return f if isinstance(f, ast.FunctionDef) and not f.decorator_list else None

    def _llamada(self, e: ast.Call, modo: str) -> bool:
        """¿Es una llamada permitida? Lo que devuelve se revisa aparte."""
        if isinstance(e.func, ast.Name):
            f = self._funcion(self._busca(e.func))
            if f is not None and f.name == "esc" and self.padre[f] is self.arbol:
                return modo in ("texto", "atributo")
            for x in ast.walk(f) if f else ():
                if isinstance(x, ast.Return) and x.value and self._donde(x) is f:
                    self._exige(x.value, modo)
            return f is not None
        if isinstance(e.func, ast.Attribute) and e.func.attr == "join" and len(e.args) == 1 and isinstance(e.args[0], (ast.GeneratorExp, ast.ListComp)):
            self._exige(e.func.value, modo)
            self._exige(e.args[0].elt, modo)
            return True
        return False


def _tal_cual(e: ast.FormattedValue) -> bool:
    return e.conversion in (-1, 115) and e.format_spec is None


def _fallas(codigo: str) -> list[str]:
    return [f"línea {l}: {v} · {que}" for l, v, que in sorted(_Revisor(codigo).fallas)]


@lru_cache
def _de_hoy() -> frozenset[str]:
    return frozenset(_fallas(CODIGO))


def _agrega(codigo: str) -> list[str]:
    """Lo que el revisor diría de `ui/app.py` si mañana se le agrega este código. `p` es una respuesta de la API."""
    return [f for f in _fallas(CODIGO + "\np = api('GET', '/x')[0]\n" + codigo) if f not in _de_hoy()]


def test_todo_valor_que_se_pinta_como_html_va_escapado():
    malas = _fallas(CODIGO)
    assert not malas, "valores sin esc() en el HTML\n" + "\n".join(malas)


@pytest.mark.parametrize("codigo", [
    "st.markdown(f'<b>{p[\"local\"]}</b>', unsafe_allow_html=True)",
    "st.markdown(p['local'], unsafe_allow_html=True)",
    "st.markdown('<b>' + p['local'] + '</b>', unsafe_allow_html=True)",
    "st.markdown(f'### {p[\"local\"]}', unsafe_allow_html=True)",
    "nota = p['nota']\nst.markdown(f'<b>{nota}</b>', unsafe_allow_html=True)",
    "nota = ''\nnota += p['nota']\nst.markdown(nota, unsafe_allow_html=True)",
    "for x in p['lista']:\n    st.markdown(f'<b>{x}</b>', unsafe_allow_html=True)",
    "st.markdown(''.join(f'<b>{x}</b>' for x in p['lista']), unsafe_allow_html=True)",
    "st.markdown(''.join(p['lista']), unsafe_allow_html=True)",
    "st.markdown(fila_ind('GANA', p['local'], 0.5), unsafe_allow_html=True)",
    "st.markdown(f'<b>{nombre(p[\"seleccion\"])}</b>', unsafe_allow_html=True)",
    "st.markdown(f'<b>{p[\"n\"]:>5}</b>', unsafe_allow_html=True)",
    "st.markdown(f'<b title={esc(p[\"nota\"])}>x</b>', unsafe_allow_html=True)",
    "st.markdown(f'<b style=\"color:{esc(p[\"color\"])}\">x</b>', unsafe_allow_html=True)",
    "st.markdown(f'<a href=\"{esc(p[\"url\"])}\">x</a>', unsafe_allow_html=True)",
    "a, b = 1, p['x']\nst.markdown(f'<b>{b}</b>', unsafe_allow_html=True)",
    "for a, b in zip(['x'], p['lista']):\n    st.markdown(f'<b>{b}</b>', unsafe_allow_html=True)",
    "sucio = lambda t: f'<b>{t}</b>'\nst.markdown(sucio(p['x']), unsafe_allow_html=True)",
    # otras maneras de armar un texto
    "st.markdown('<b>%s</b>' % p['local'], unsafe_allow_html=True)",
    "st.markdown('<b>%(local)s</b>' % p, unsafe_allow_html=True)",
    "st.markdown('<b>{}</b>'.format(p['local']), unsafe_allow_html=True)",
    "st.markdown(f'<b>{p[\"n\"] * 1}</b>', unsafe_allow_html=True)",
    "st.markdown(f'<b>{p[\"n\"] % 1}</b>', unsafe_allow_html=True)",
    "st.markdown(f\"<b>{set(p['a']) - set(p['b'])}</b>\", unsafe_allow_html=True)",
    "st.markdown(f\"<b>{set(p['a']) - set(p['b']) - set(p['c'])}</b>\", unsafe_allow_html=True)",
    "st.markdown(f\"<b>{p['a'].keys() - 'x'}</b>\", unsafe_allow_html=True)",
    "st.markdown(f'<b>{f\"{p[1]}\"}</b>', unsafe_allow_html=True)",
    "st.markdown(f'<b title=\"{esc(p[1])!r}\">x</b>', unsafe_allow_html=True)",
    "st.markdown(esc(p['a']).replace('&lt;', '<'), unsafe_allow_html=True)",
    "st.markdown('<b>X</b>'.replace('X', p['local']), unsafe_allow_html=True)",
    "st.markdown('<a href=\"X\">x</a>'.replace('X', esc(p['url'])), unsafe_allow_html=True)",
    "st.markdown(f'<b title=\"X\">{esc(p[1])}</b>'.replace('X', f'<i>{esc(p[2])}</i>'), unsafe_allow_html=True)",
    "st.markdown(''.join(f'<h3>{k}</h3>' for k in p['por_liga']), unsafe_allow_html=True)",
    "st.markdown(''.join(map(str, p['lista'])), unsafe_allow_html=True)",
    # el lugar cuenta también en un texto partido
    "st.markdown('<a href=\"' + esc(p['url']) + '\">x</a>', unsafe_allow_html=True)",
    "st.markdown('<b style=\"color:' + esc(p['color']) + '\">x</b>', unsafe_allow_html=True)",
    "st.markdown('<b title=' + esc(p['url']) + '>x</b>', unsafe_allow_html=True)",
    "st.markdown('<' + esc(p['etiqueta']) + '>', unsafe_allow_html=True)",
    "abre = '<a href=\"'\nst.markdown(abre + esc(p['url']) + '\">x</a>', unsafe_allow_html=True)",
    "h = '<a href=\"'\nh += esc(p['url'])\nh += '\">x</a>'\nst.markdown(h, unsafe_allow_html=True)",
    "st.markdown(f'<b title=\"{barra_p(0.5)}\">x</b>', unsafe_allow_html=True)",
    # una lista o una tabla que se toca en otro lado
    "xs = []\nxs.append(p['local'])\nst.markdown(''.join(xs), unsafe_allow_html=True)",
    "xs = [('a', 'b')]\nxs.append((p['a'], p['b']))\nfor t, d in xs:\n    st.markdown(f'<b>{t}</b>', unsafe_allow_html=True)",
    "xs = [('<a href=\"', 'b')]\nfor t, d in xs:\n    st.markdown(t + esc(p['url']) + '\">x</a>', unsafe_allow_html=True)",
    "ICONO_CRS.update(p)\nst.markdown(f'<b>{ICONO_CRS[\"ALTA\"]}</b>', unsafe_allow_html=True)",
    # funciones y nombres
    "def envuelve(t):\n    return f'<b>{t}</b>'\nst.markdown(envuelve(p['x']), unsafe_allow_html=True)",
    "def envuelve(t):\n    return f'<b>{t}</b>'\notra = envuelve\nst.markdown(otra(p['x']), unsafe_allow_html=True)",
    "def envuelve(t=p['x']):\n    return f'<b>{t}</b>'\nst.markdown(envuelve(), unsafe_allow_html=True)",
    "def envuelve(esc):\n    return f'<b>{esc(p[1])}</b>'\nst.markdown(envuelve(str), unsafe_allow_html=True)",
    "def envuelve():\n    len = str\n    return f'<b>{len(p[1])}</b>'\nst.markdown(envuelve(), unsafe_allow_html=True)",
    "nota = 'x'\ndef cambia():\n    global nota\n    nota = p['x']\ncambia()\nst.markdown(f'<b>{nota}</b>', unsafe_allow_html=True)",
    # el permiso de HTML escrito de otra forma
    "st.markdown(p['local'], True)",
    "st.markdown(p['local'], **{'unsafe_allow_html': True})",
    "st.markdown(body=p['local'], unsafe_allow_html=True)",
    "st.write('<b>x</b>', p['local'], unsafe_allow_html=True)",
    "pinta = st.markdown\npinta(p['local'], True)",
])
def test_el_revisor_senala_lo_que_falta_escapar(codigo):
    assert _agrega(codigo)


@pytest.mark.parametrize("codigo", [
    "st.markdown(f'<b title=\"{esc(p[1])}\">{esc(p[2])}</b> {p[\"x\"]:+.1%} {p[\"n\"] - 1} {pct(p[\"p\"])}', unsafe_allow_html=True)",
    "st.markdown(f'<b>{len(p[\"a\"]) - p[\"n\"]} {10 - p[\"n\"] - p[\"m\"]} {p[\"n\"] - p[\"m\"]:.1f}</b>', unsafe_allow_html=True)",
    "st.markdown('<b>' + esc(p['local']) + '</b>' + ('<i>x</i>' if p['x'] else ''), unsafe_allow_html=True)",
    "h = ''\nfor x in p['lista']:\n    h += f'<li style=\"color:{color_p(x[\"p\"])}\">{esc(x[\"a\"])}</li>'\nst.markdown(h, unsafe_allow_html=True)",
    "st.markdown(', '.join(esc(x) for x in p['lista']) or '<b>nada</b>', unsafe_allow_html=True)",
    "def envuelve(t, k='x'):\n    return f'<b class=\"{k}\">{t}</b>'\nst.markdown(envuelve('<i>x</i>') + envuelve(esc(p['x']), k='y'), unsafe_allow_html=True)",
    "for t, d in [('a', '<b>b</b>')]:\n    st.markdown(f'<b>{t}</b>{d}', unsafe_allow_html=True)",
    "st.markdown('<b>X</b>'.replace('X', esc(p['local'])), unsafe_allow_html=True)",
    "st.markdown(p['local'])\nst.markdown(p['local'], unsafe_allow_html=False)\nst.write('x', p['local'])",
])
def test_el_revisor_acepta_lo_que_ya_va_escapado(codigo):
    assert _agrega(codigo) == []


def test_esc_cambia_los_cinco_caracteres_que_abren_html():
    definicion = next(n for n in ast.walk(ast.parse(CODIGO)) if isinstance(n, ast.FunctionDef) and n.name == "esc")
    nombres = {"_html": html}
    exec(compile(ast.Module([definicion], []), "esc", "exec"), nombres)
    assert nombres["esc"]("&<>\"'") == "&amp;&lt;&gt;&quot;&#x27;" and nombres["esc"](None) == "None"


def test_streamlit_no_pinta_html_por_otro_lado():
    """El revisor vigila `unsafe_allow_html`; estas otras formas no las conoce, así que la pantalla no las usa."""
    assert not [n for n in ast.walk(ast.parse(CODIGO)) if isinstance(n, ast.Attribute) and n.attr in (
        "html", "iframe", "components", "link_button", "page_link", "LinkColumn", "ImageColumn", "image", "logo", "audio", "video")]
