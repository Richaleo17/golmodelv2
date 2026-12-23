"""Qué claves de los dos YAML de reglas lee el código (lo usa tests/test_config_claves.py).

Lee el código sin ejecutarlo: sigue la configuración desde `cargar()` y `cargar_v3()` por variables, parámetros, atributos y valores devueltos,
hasta la clave que se pide. Entiende `c = cfg["crs"]`, `cfg.get("auto") or {}`, `for k in ("a", "b"): c[k]` y `{**cfg_v3, "x": …}`.
Una clave armada en ejecución (`c[estado]`) cuenta como lectura de todas las de esa sección."""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple


class Nodo(NamedTuple):
    """Un lugar de la configuración: el archivo y la ruta de claves."""
    archivo: str
    ruta: tuple[str, ...] = ()


class Txt(NamedTuple):
    v: str


class Tupla(NamedTuple):
    de: tuple                      # un conjunto de valores por posición


class Lectura(NamedTuple):
    donde: str                     # «archivo: función»
    linea: int
    nodo: Nodo
    defecto: ast.expr | None       # el valor por defecto que pone el código: `.get("k", X)` o `.get("k") or X`
    literal: bool                  # la clave está escrita tal cual; si no, se arma en ejecución


NADA = frozenset()


class _Ambito(dict):
    """Las variables de una función; lo que no es suyo se busca en el módulo."""
    def __init__(self, codigo, mod, propias=()):
        super().__init__(propias)
        self.codigo, self.mod = codigo, mod

    def copy(self):
        return _Ambito(self.codigo, self.mod, self)

IGUAL = {"dict", "deepcopy", "copy", "list", "tuple", "set", "sorted", "frozenset", "str", "reversed"}   # devuelven lo mismo que reciben


class Codigo:
    def __init__(self, raiz: Path, carpetas, raices: dict[str, str], sin_llamador, hijos):
        """`raices`: función de config.py -> archivo que devuelve. `hijos(Nodo)`: sus claves, o None si es una hoja. `sin_llamador(módulo,
        parámetro)`: qué archivo recibe un parámetro al que nadie le pasa la configuración a la vista, o None."""
        self.raices, self.hijos = raices, hijos
        self.funcs: dict[tuple[str, str], ast.AST] = {}
        self.alias: dict[str, dict[str, tuple[str, str | None]]] = {}
        self.params: dict[tuple, frozenset] = defaultdict(frozenset)
        self.devuelve: dict[tuple[str, str], frozenset] = defaultdict(frozenset)
        self.attrs: dict[str, frozenset] = defaultdict(frozenset)
        self.glob: dict[tuple[str, str], frozenset] = {}
        self.glob_de: dict[str, dict] = {}
        self.campos: dict[tuple[str, str], list[str]] = {}
        self.lecturas: set[Lectura] = set()
        self.locales: dict = {}
        self.sobre: dict = {}                       # {**a, "k": b}: `k` no está en `a`, sale de `b`
        self.usado: dict = {}                       # lo que consultó la última evaluación: si no cambió, no se repite
        self.fotos: dict = {}
        self.arboles = {}
        for c in carpetas:
            for f in sorted((raiz / c).rglob("*.py")):
                rel = f.relative_to(raiz).as_posix()
                mod = rel[:-3].removeprefix("src/").replace("/", ".").removesuffix(".__init__")
                if mod == "golmodel.config":
                    continue
                self.arboles[mod] = (rel, ast.parse(f.read_text(encoding="utf-8")))
        for mod, (_, arbol) in self.arboles.items():
            self._indexar(mod, arbol)
        self._seguir()
        for clave, f in self.funcs.items():        # nadie la llama a la vista (otro deporte, un módulo sin uso): se cree en el nombre del parámetro
            for p in f.args.args + f.args.kwonlyargs:
                archivo = sin_llamador(clave[0], p.arg)
                if archivo and not any(isinstance(v, Nodo) for v in self.params[(clave, p.arg)]):
                    self.params[(clave, p.arg)] = frozenset({Nodo(archivo)})
        self._seguir()

    def _seguir(self):
        while any([self._modulo(mod, arbol) for mod, (_, arbol) in self.arboles.items()]):
            pass

    def constante(self, donde: str, expr: ast.expr):
        """El valor de `expr` si es fijo (también el de una constante del módulo); None si sale de otra parte."""
        arbol = next(a for rel, a in self.arboles.values() if rel == donde.split(":")[0])
        if isinstance(expr, ast.Name):
            expr = next((n.value for n in arbol.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == expr.id for t in n.targets)), expr)
        try:
            return ast.literal_eval(expr)
        except ValueError:
            return None

    def _de(self, tabla, clave):
        """Consulta una tabla que otras funciones llenan, y apunta qué se consultó."""
        v = getattr(self, tabla).get(clave, NADA)
        self.usado[(tabla, clave)] = v
        return v

    def _al_dia(self, clave) -> bool:
        return clave in self.fotos and all(getattr(self, t).get(k, NADA) == v for (t, k), v in self.fotos[clave].items())

    def _indexar(self, mod, arbol):
        a = self.alias[mod] = {}
        for n in ast.walk(arbol):
            if isinstance(n, ast.ImportFrom) and n.module:
                base = n.module if not n.level else ".".join(mod.split(".")[:-n.level] + [n.module])
                for x in n.names:
                    a[x.asname or x.name] = (f"{base}.{x.name}", None) if f"{base}.{x.name}" in self.arboles else (base, x.name)
            elif isinstance(n, ast.Import):
                for x in n.names:
                    a[x.asname or x.name.split(".")[0]] = (x.name, None)
        def ver(cuerpo, pre=""):
            for n in cuerpo:
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.funcs[(mod, pre + n.name)] = n
                elif isinstance(n, ast.ClassDef):
                    self.campos[(mod, n.name)] = [x.target.id for x in n.body if isinstance(x, ast.AnnAssign) and isinstance(x.target, ast.Name)]
                    ver(n.body, n.name + ".")
        ver(arbol.body)

    # ---------------------------------------------------------------- recorrido
    def _modulo(self, mod, arbol):
        self.mod, self.rel = mod, self.arboles[mod][0]
        hizo = False
        if not self._al_dia((mod, "")):
            env, self.func, self.usado, hizo = self.glob_de.setdefault(mod, {}), "<módulo>", {}, True
            for _ in range(2):
                self._bloque(arbol.body, env, None)
            for k, v in env.items():
                self.glob[(mod, k)] = v
            self.fotos[(mod, "")] = self.usado
        for clave, f in self.funcs.items():
            if clave[0] == mod and not self._al_dia(clave):
                self.usado, hizo = {}, True
                self._funcion(f, _Ambito(self, mod), clave)
                self.fotos[clave] = self.usado
        return hizo

    def _funcion(self, f, env, clave):
        self.func = clave[1]
        a = f.args
        for p in a.posonlyargs + a.args + a.kwonlyargs:
            env[p.arg] = self._de("params", (clave, p.arg))
        for p, d in list(zip((a.posonlyargs + a.args)[::-1], a.defaults[::-1])) + [(p, d) for p, d in zip(a.kwonlyargs, a.kw_defaults) if d]:
            env[p.arg] |= self.val(d, env)
        for _ in range(2):
            self._bloque(f.body, env, clave)

    def _bloque(self, cuerpo, env, clave):
        for n in cuerpo:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for d in n.decorator_list:
                    self.val(d, env)
                if clave is not None:                      # función anidada: ve lo de afuera
                    k = (clave[0], f"{clave[1]}.<{n.name}>")
                    self.locales[(clave, n.name)] = (k, n)
                    f0 = self.func
                    self._funcion(n, env.copy(), k)
                    self.func = f0
                continue
            if isinstance(n, ast.ClassDef):
                continue
            if isinstance(n, ast.Assign):
                v = self.val(n.value, env, clave)
                for t in n.targets:
                    self._poner(t, v, env)
            elif isinstance(n, ast.AnnAssign) and n.value:
                self._poner(n.target, self.val(n.value, env, clave), env)
            elif isinstance(n, ast.AugAssign):
                self._poner(n.target, self.val(n.value, env, clave), env)
            elif isinstance(n, (ast.For, ast.AsyncFor)):
                self._recorre(n.iter, env, clave)
                self._poner(n.target, self.iterar(self.val(n.iter, env, clave)), env)
            elif isinstance(n, ast.Return) and n.value:
                v = self.val(n.value, env, clave)
                if clave:
                    self.devuelve[clave] |= v
            elif isinstance(n, (ast.With, ast.AsyncWith)):
                for w in n.items:
                    v = self.val(w.context_expr, env, clave)
                    if w.optional_vars:
                        self._poner(w.optional_vars, v, env)
            else:
                for x in ast.iter_child_nodes(n):
                    if isinstance(x, ast.expr):
                        self.val(x, env, clave)
            for campo in ("body", "orelse", "finalbody"):
                if isinstance(getattr(n, campo, None), list):
                    self._bloque(getattr(n, campo), env, clave)
            for h in getattr(n, "handlers", []):
                self._bloque(h.body, env, clave)
            for h in getattr(n, "cases", []):
                self._bloque(h.body, env, clave)

    def _poner(self, t, v, env):
        if isinstance(t, ast.Name):
            env[t.id] = env.get(t.id, NADA) | v
        elif isinstance(t, ast.Attribute):
            self.attrs[t.attr] |= frozenset(x for x in v if isinstance(x, Nodo))
        elif isinstance(t, (ast.Tuple, ast.List)):
            for i, x in enumerate(t.elts):
                self._poner(x, frozenset().union(*(y.de[i] for y in v if isinstance(y, Tupla) and i < len(y.de))), env)
        elif isinstance(t, ast.Subscript):
            self.val(t.value, env)

    def _recorre(self, it, env, clave):
        """`for k, v in seccion.items()` lee todas sus claves; pasar `.items()` a otra función, no."""
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr in ("items", "values"):
            self._leer(it, self.val(it.func.value, env, clave), (), None)

    def iterar(self, v):
        return frozenset().union(*(x for y in v if isinstance(y, Tupla) for x in y.de))

    # ---------------------------------------------------------------- expresiones
    def _leer(self, n, base, claves, defecto):
        out = set()
        for b in base:
            if not isinstance(b, Nodo) or self.hijos(b) is None:
                continue
            textos = [k.v for k in claves if isinstance(k, Txt)]
            for k in textos or self.hijos(b):
                h = Nodo(b.archivo, (*b.ruta, k))
                if h in self.sobre:
                    out |= self.sobre[h]
                    continue
                self.lecturas.add(Lectura(f"{self.rel}: {self.func}", n.lineno, h, defecto, bool(textos)))
                out.add(h)
        return frozenset(out)

    def val(self, n, env, clave=None) -> frozenset:
        V = lambda x: self.val(x, env, clave)                                                        # noqa: E731
        if n is None:
            return NADA
        if isinstance(n, ast.Constant):
            return frozenset({Txt(n.value)}) if isinstance(n.value, str) else NADA
        if isinstance(n, ast.Name):
            if n.id in env:
                return env[n.id]
            if n.id in self.glob_de.get(self.mod, {}):
                return self._de("glob", (self.mod, n.id))
            m, s = self.alias[self.mod].get(n.id, (None, None))
            return self._de("glob", (m, s)) if s else NADA
        if isinstance(n, ast.Attribute):
            V(n.value)
            if isinstance(n.value, ast.Name) and n.value.id not in env:
                m, s = self.alias[self.mod].get(n.value.id, (None, None))
                if m and s is None:
                    return self._de("glob", (m, n.attr))
            return self._de("attrs", n.attr)
        if isinstance(n, ast.Subscript):
            base, k = V(n.value), V(n.slice)
            tup = frozenset().union(*(y.de[n.slice.value] if isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, int)
                                      and -len(y.de) <= n.slice.value < len(y.de) else self.iterar({y}) for y in base if isinstance(y, Tupla)))
            return (self._leer(n, base, k, None) if isinstance(n.ctx, ast.Load) else NADA) | tup
        if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
            return frozenset({Tupla(tuple(V(x) for x in n.elts))})
        if isinstance(n, ast.Dict):
            out = NADA
            for k, v in zip(n.keys, n.values):
                x = V(v)
                if k is None:
                    out |= x
                else:
                    V(k)
                    for b in out:
                        if isinstance(b, Nodo) and isinstance(k, ast.Constant) and k.value not in (self.hijos(b) or ()):
                            self.sobre[Nodo(b.archivo, (*b.ruta, k.value))] = frozenset(y for y in x if isinstance(y, Nodo))
            return out | frozenset({Tupla(tuple(V(k) for k in n.keys if k is not None))}) if n.keys else NADA
        if isinstance(n, ast.BoolOp):
            vs = list(map(V, n.values))
            v0 = n.values[0]
            if isinstance(n.op, ast.Or) and len(vs) == 2 and (isinstance(v0, ast.Subscript) or
                                                              isinstance(v0, ast.Call) and isinstance(v0.func, ast.Attribute) and v0.func.attr == "get"):
                for b in vs[0]:                             # `seccion.get("k") or X`: X también es un valor por defecto
                    if isinstance(b, Nodo) and self.hijos(b) is None:
                        self.lecturas.add(Lectura(f"{self.rel}: {self.func}", n.lineno, b, n.values[1], True))
            todo = frozenset().union(*vs)
            return todo if all(vs) else frozenset(x for x in todo if not isinstance(x, Txt))      # `algo or "x"`: puede ser cualquier texto
        if isinstance(n, ast.IfExp):
            V(n.test)
            return V(n.body) | V(n.orelse)
        if isinstance(n, ast.BinOp):
            return V(n.left) | V(n.right)
        if isinstance(n, ast.NamedExpr):
            v = V(n.value)
            self._poner(n.target, v, env)
            return v
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            e = env.copy()
            for g in n.generators:
                self._recorre(g.iter, e, clave)
                self._poner(g.target, self.iterar(self.val(g.iter, e, clave)), e)
                for i in g.ifs:
                    self.val(i, e, clave)
            if isinstance(n, ast.DictComp):
                self.val(n.key, e, clave)
                self.val(n.value, e, clave)
                return NADA
            return frozenset({Tupla((self.val(n.elt, e, clave),))})
        if isinstance(n, ast.Lambda):
            e = env.copy()
            for p in n.args.args:
                e[p.arg] = NADA
            self.val(n.body, e, clave)
            return NADA
        if isinstance(n, ast.Call):
            return self._llamada(n, env, clave)
        for x in ast.iter_child_nodes(n):
            if isinstance(x, ast.expr):
                V(x)
        return NADA

    def _llamada(self, n, env, clave):
        V = lambda x: self.val(x, env, clave)                                                        # noqa: E731
        f = n.func
        nombre = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        base = V(f.value) if isinstance(f, ast.Attribute) else NADA
        args = [V(a) for a in n.args]
        kws = {k.arg: V(k.value) for k in n.keywords}
        if any(isinstance(b, Nodo) for b in base):
            if nombre == "get":
                d = n.args[1] if len(n.args) > 1 else None
                return self._leer(n, base, args[0], d) | (args[1] if len(args) > 1 else NADA)
            if nombre in ("items", "values"):
                hijos = frozenset(Nodo(b.archivo, (*b.ruta, k)) for b in base if isinstance(b, Nodo) and self.hijos(b) for k in self.hijos(b))
                return frozenset({Tupla(((frozenset({Tupla((NADA, hijos))})) if nombre == "items" else hijos,))})
            if nombre == "copy":
                return base
        if nombre in ("items", "keys", "values") and base:
            return base
        if nombre in self.raices and not (isinstance(f, ast.Name) and (self.mod, nombre) in self.funcs):
            destino = self.alias[self.mod].get(f.id if isinstance(f, ast.Name) else getattr(f.value, "id", ""), ("", None))[0]
            if destino in ("golmodel.config", "golmodel"):
                return frozenset({Nodo(self.raices[nombre])})
        # el ** de una sección completa la lee toda
        for k in n.keywords:
            if k.arg is None:
                self._leer(n, [b for b in kws[None] if isinstance(b, Nodo)], (), None)
        dest = self._destino(f, env, clave)
        if dest is None:
            if nombre in IGUAL or nombre == "enumerate":
                return frozenset().union(*args) if nombre != "enumerate" else frozenset({Tupla((frozenset({Tupla((NADA, self.iterar(args[0])))}),))})
            if nombre == "zip":
                return frozenset({Tupla((frozenset({Tupla(tuple(map(self.iterar, args)))}),))})
            return NADA
        k, nodo, salta = dest
        if nodo is None:                                    # dataclass o NamedTuple: sus campos
            for c, v in list(zip(self.campos[k], args)) + [(c, v) for c, v in kws.items() if c]:
                self.attrs[c] |= frozenset(x for x in v if isinstance(x, Nodo))
            return NADA
        a = nodo.args
        ps = [p.arg for p in a.posonlyargs + a.args][salta:]
        for p, v in list(zip(ps, args)) + [(c, v) for c, v in kws.items() if c]:
            self.params[(k, p)] |= v
        return self._de("devuelve", k)

    def _destino(self, f, env, clave):
        if isinstance(f, ast.Name):
            c = clave
            while c:
                if (c, f.id) in self.locales:
                    return (*self.locales[(c, f.id)], 0)
                c = (c[0], c[1].rpartition(".<")[0]) if ".<" in c[1] else None
            m, s = self.alias[self.mod].get(f.id, (self.mod, f.id))
            return self._buscar(m, s or "")
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name):
                if f.value.id in ("self", "cls") and clave and "." in clave[1]:
                    return self._buscar(self.mod, f"{clave[1].split('.')[0]}.{f.attr}", 1)
                m, s = self.alias[self.mod].get(f.value.id, (None, None))
                if m:
                    return self._buscar(m, f"{s}.{f.attr}" if s else f.attr)
            iguales = [k for k in self.funcs if k[1].endswith("." + f.attr) and k[1].count(".") == 1]
            if len(iguales) == 1:
                return (iguales[0], self.funcs[iguales[0]], 1)
        return None

    def _buscar(self, m, s, salta=0):
        if (m, s) in self.funcs:
            return ((m, s), self.funcs[(m, s)], salta)
        if (m, f"{s}.__init__") in self.funcs:
            return ((m, f"{s}.__init__"), self.funcs[(m, f"{s}.__init__")], 1)
        if (m, s) in self.campos:
            return ((m, s), None, 0)
        if s in self.alias.get(m, {}) and self.alias[m][s] != (m, s):      # reexportada
            m2, s2 = self.alias[m][s]
            return self._buscar(m2, s2 or "")
        return None
