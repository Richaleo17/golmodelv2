"""Revisor del HTML que arma la PWA: lee `web/*.js` y dice qué se escribe en la página sin escapar. Lo usa tests/test_pwa_escapes.py.

Rechaza por defecto. Un valor solo puede ir en el HTML si tiene una de estas formas; cualquier otra sale en la lista, aunque el valor sea bueno:
* `esc(…)`, y eso mismo en mayúsculas o minúsculas;
* un número a la vista: una cuenta (menos `+`), una comparación, `Number(…)`, `Math.…(…)`, `x.toFixed(…)` o la posición en `.map((x, i) => …)`;
* un texto del código, o `c ? a : b`, `a || b`, `a ?? b`, `c && a` y `a + b` hechos de lo anterior;
* `lista.map(f).join("…")`, si lo que devuelve `f` tiene estas formas;
* una función de este archivo, si todo lo que devuelve las tiene. No hay excepción para `pct`, `num` o `colorP`: también se revisan;
* un nombre del que se ve todo lo que recibe: una variable, por cada `=` y `+=`; un parámetro, si a su función solo se la llama por su nombre; una
  lista, si el archivo solo le hace `push`, `join` y `length`. Con cualquier otro uso (pasarla a otra función, `splice`, un alias…) deja de valer.
Los campos de un objeto (también `length`), los elementos de una lista y lo que se desestructura o se recorre no se siguen: llevan `esc()`.

Además depende de DÓNDE cae (`contextos`): entre etiquetas; en un atributo de `_CON_DATOS`, `data-` o `aria-` entre comillas (ahí no entra HTML); en
`style` (número o texto fijo); en los demás atributos, como `href` (igual); en el nombre de un atributo (texto fijo) o sin comillas (nada).
Hay dos excepciones: `URL.createObjectURL(…)` vale en una dirección (`src`, `href`), porque da un `blob:` de la foto que eligió la persona; y el
parámetro `url` de `escudo` vale en `style`, porque esa función lo compara antes contra `URL_ESCUDO` (`_CSS_COMPARADO`).

La app escribe HTML solo con `x.innerHTML = …` y la propiedad `html` de sus vistas. A `x.href = …`, `x.src = …` y `x.style.y = …` se les pide lo mismo
que al atributo, y la app no cambia de página. Las demás formas de escribir se señalan por su nombre (`_NO_SE_USA`), igual que un campo con clave calculada.

Lo que no ve: una forma de escribir en la página que no esté en esas listas, o un campo que solo cambia el aspecto (`className`, `hidden`); si el dato
que lleva `esc()` es el correcto; `web/index.html`; un texto que se ejecuta como código (`setTimeout("…")`: lo impide la política de contenido); y que
alguien cambie los objetos de JavaScript o dé a un objeto suyo un `map`, `join` o `toFixed` distinto. Una sintaxis que no conoce lanza `NoEntiendo`."""
from __future__ import annotations

import re
from collections.abc import Iterator


class NoEntiendo(Exception):
    """El archivo usa una sintaxis que este analizador no conoce: hay que enseñársela, no saltársela."""


class N:
    """Nodo del árbol: `t` es el tipo, `l` la línea; los demás campos dependen del tipo."""

    def __init__(self, t: str, l: int, **campos):
        self.t, self.l, self.amb, self.padre = t, l, None, None
        self.campos = tuple(campos)
        self.__dict__.update(campos)

    def hijos(self) -> Iterator[N]:
        for c in self.campos:
            v = getattr(self, c)
            for x in v if isinstance(v, (list, tuple)) else (v,):
                if isinstance(x, N):
                    yield x


# ------------------------------------------------------------------ de texto a piezas
_PIEZA = re.compile(r"""(?P<blanco>\s+|//[^\n]*|/\*.*?\*/)|(?P<num>0[xX][0-9a-fA-F]+|(?:\d[\d_]*\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)|(?P<id>[A-Za-z_$][\w$]*)
    |(?P<cad>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')
    |(?P<p>\.\.\.|=>|===|!==|\*\*=|&&=|\|\|=|\?\?=|==|!=|<=|>=|&&|\|\||\?\?|\?\.(?!\d)|\+\+|--|\+=|-=|\*=|/=|%=|\*\*|[{}()\[\];,<>+\-*/%&|^!~?:=.])""", re.S | re.X)
_REGEX = re.compile(r"/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
_ANTES_DE_REGEX = {"return", "typeof", "case", "in", "of", "delete", "void", "await"}


def _piezas(js: str, i: int = 0, linea: int = 1, hasta_llave: bool = False) -> tuple[list[tuple], int, int]:
    """[(clase, valor, línea)]. Con `hasta_llave`, para en la `}` que cierra un `${`. Una plantilla vale (textos fijos, expresiones)."""
    sal, hondo = [], 0
    while i < len(js):
        previa = sal[-1] if sal else ("p", "", 0)
        if js[i] == "`":
            inicio, textos, exprs, i, actual = linea, [], [], i + 1, ""
            while js[i] != "`":
                if js[i] == "\\":
                    actual, i = actual + js[i:i + 2], i + 2
                elif js.startswith("${", i):
                    dentro, i, linea = _piezas(js, i + 2, linea, hasta_llave=True)
                    textos.append(actual)
                    exprs.append(_Lector(dentro, linea).solo_expresion())
                    actual = ""
                else:
                    linea += js[i] == "\n"
                    actual, i = actual + js[i], i + 1
            sal.append(("tpl", ([*textos, actual], exprs), inicio))
            i += 1
            continue
        if js[i] == "/" and js[i + 1] not in "/*" and (previa[0] == "p" and previa[1] not in (")", "]", "}") or previa[1] in _ANTES_DE_REGEX):
            m = _REGEX.match(js, i)
            clase = "re"
        else:
            m = _PIEZA.match(js, i)
            clase = m.lastgroup if m else ""
        if not m:
            raise NoEntiendo(f"línea {linea}: {js[i:i + 40]!r}")
        v = m.group()
        if clase == "p" and hasta_llave:
            hondo += (v == "{") - (v == "}")
            if hondo < 0:
                return sal, i + 1, linea
        if clase != "blanco":
            sal.append((clase, v, linea))
        linea += v.count("\n")
        i = m.end()
    return sal, i, linea


# ------------------------------------------------------------------ de piezas a árbol
_NIVEL = {"??": 1, "||": 2, "&&": 3, "|": 4, "^": 5, "&": 6, "==": 7, "!=": 7, "===": 7, "!==": 7, "<": 8, ">": 8, "<=": 8, ">=": 8, "in": 8,
          "instanceof": 8, "+": 10, "-": 10, "*": 11, "/": 11, "%": 11, "**": 12}
_ASIGNA = {"=", "+=", "-=", "*=", "/=", "%=", "**=", "&&=", "||=", "??="}
_RESERVADAS = {"class", "with", "yield", "import", "export", "debugger", "var", "switch", "case", "default", "do"}
_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|u\{([0-9a-fA-F]+)\}|(.))", re.S)


def _texto(crudo: str) -> str:
    """El texto que vale una cadena o un pedazo de plantilla: `\\n`, `\\"`, `\\x3c`…"""
    return _ESCAPE.sub(lambda m: chr(int(m[1] or m[2] or m[3], 16)) if m[4] is None else {"n": "\n", "t": "\t", "r": "\r", "\n": ""}.get(m[4], m[4]), crudo)


class _Lector:
    def __init__(self, piezas: list[tuple], linea: int = 1):
        self.p, self.i, self.fin = piezas, 0, ("fin", "", linea)

    def ve(self, k: int = 0) -> tuple:
        return self.p[self.i + k] if self.i + k < len(self.p) else self.fin

    def es(self, *valores: str) -> bool:
        return self.ve()[0] in ("p", "id") and self.ve()[1] in valores

    def toma(self, *valores: str) -> tuple:
        if valores and not self.es(*valores):
            raise NoEntiendo(f"línea {self.ve()[2]}: esperaba {' o '.join(valores)} y hay {self.ve()[1]!r}")
        self.i += 1
        return self.p[self.i - 1]

    def si(self, *valores: str) -> bool:
        if self.es(*valores):
            self.i += 1
            return True
        return False

    def lista(self, cierra: str, uno) -> list:
        sal = []
        while not self.es(cierra):
            if self.es(","):                                   # hueco de un arreglo: [, x]
                self.toma()
                continue
            sal.append(uno())
            if not self.es(cierra):
                self.toma(",")
        self.toma(cierra)
        return sal

    # --- instrucciones
    def programa(self) -> N:
        sal = []
        while self.ve()[0] != "fin":
            sal.append(self.instruccion())
        return N("bloque", 1, cuerpo=sal)

    def solo_expresion(self) -> N:
        e = self.expresion()
        if self.ve()[0] != "fin":
            raise NoEntiendo(f"línea {self.ve()[2]}: sobra {self.ve()[1]!r}")
        return e

    def bloque(self) -> N:
        l = self.toma("{")[2]
        sal = []
        while not self.es("}"):
            sal.append(self.instruccion())
        self.toma("}")
        return N("bloque", l, cuerpo=sal)

    def termina(self) -> None:
        if not self.si(";") and not self.es("}") and self.ve()[0] != "fin" and self.ve()[2] == self.p[self.i - 1][2]:
            raise NoEntiendo(f"línea {self.ve()[2]}: no termina la instrucción antes de {self.ve()[1]!r}")

    def instruccion(self) -> N:
        clase, v, l = self.ve()
        if clase == "id" and v in _RESERVADAS:
            raise NoEntiendo(f"línea {l}: {v}")
        if v == "{" and clase == "p":
            return self.bloque()
        if self.si(";"):
            return N("bloque", l, cuerpo=[])
        if clase == "id" and v in ("const", "let"):
            d = self.declaracion()
            self.termina()
            return d
        if clase == "id" and (v == "function" or v == "async" and self.ve(1)[1] == "function"):
            f = self.funcion()
            return N("declara", l, pares=[N("par", l, patron=N("patron", l, nombre=f.nombre, partes=[], defecto=None), valor=f)])
        if clase == "id" and v == "if":
            self.toma()
            self.toma("(")
            c = self.expresion()
            self.toma(")")
            a = self.instruccion()
            return N("si", l, cond=c, cuerpo=[a] + ([self.instruccion()] if self.si("else") else []))
        if clase == "id" and v in ("return", "throw"):
            self.toma()
            e = None if self.es(";", "}") or self.ve()[2] != l else self.expresion()
            self.termina()
            return N("regresa" if v == "return" else "lanza", l, valor=e)
        if clase == "id" and v in ("break", "continue"):
            self.toma()
            self.termina()
            return N("bloque", l, cuerpo=[])
        if clase == "id" and v == "while":
            self.toma()
            self.toma("(")
            c = self.expresion()
            self.toma(")")
            return N("si", l, cond=c, cuerpo=[self.instruccion()])
        if clase == "id" and v == "for":
            return self.para()
        if clase == "id" and v == "try":
            self.toma()
            sal = [self.bloque()]
            if self.si("catch"):
                error = []
                if self.si("("):
                    error = [N("declara", l, pares=[N("par", l, patron=self.patron(), valor=N("raro", l))])]
                    self.toma(")")
                sal.append(N("bloque", l, cuerpo=[*error, self.bloque()]))
            if self.si("finally"):
                sal.append(self.bloque())
            return N("bloque", l, cuerpo=sal)
        e = self.expresion()
        self.termina()
        return N("suelta", l, valor=e)

    def para(self) -> N:
        l = self.toma("for")[2]
        self.toma("(")
        partes = []
        if self.es("const", "let"):
            k = 1
            while self.ve(k)[1] not in ("of", "in", ";", "="):
                k += 1
            if self.ve(k)[1] in ("of", "in"):
                self.toma()
                partes = [N("declara", l, pares=[N("par", l, patron=self.patron(), valor=N("raro", l))])]
                self.toma("of", "in")
                partes.append(self.expresion())
                self.toma(")")
                return N("bloque", l, cuerpo=[*partes, self.instruccion()])
            partes = [self.declaracion()]
        elif not self.es(";"):
            partes = [self.expresion()]
        self.toma(";")
        for cierra in (";", ")"):
            if not self.es(cierra):
                partes.append(self.expresion())
            self.toma(cierra)
        return N("bloque", l, cuerpo=[*partes, self.instruccion()])

    def declaracion(self) -> N:
        l = self.toma("const", "let")[2]
        pares = []
        while True:
            p = self.patron(con_defecto=False)
            pares.append(N("par", p.l, patron=p, valor=self.asignacion() if self.si("=") else None))
            if not self.si(","):
                return N("declara", l, pares=pares)

    def patron(self, con_defecto: bool = True) -> N:
        """Un nombre (`nombre`) o una desestructuración (`partes`: los patrones de adentro)."""
        clase, v, l = self.toma()
        nombre, partes = None, []
        if clase == "id":
            nombre = v
        elif v == "...":
            partes = [self.patron()]
        elif v == "[":
            partes = self.lista("]", self.patron)
        elif v == "{":
            def campo():
                if self.ve(1)[1] == ":" and self.ve()[0] == "id":
                    self.toma()
                    self.toma(":")
                return self.patron()
            partes = self.lista("}", campo)
        else:
            raise NoEntiendo(f"línea {l}: patrón {v!r}")
        return N("patron", l, nombre=nombre, partes=partes, defecto=self.asignacion() if con_defecto and self.si("=") else None)

    # --- expresiones
    def expresion(self) -> N:
        e = self.asignacion()
        while self.es(","):
            l = self.toma()[2]
            e = N("coma", l, izq=e, der=self.asignacion())
        return e

    def _es_flecha(self) -> bool:
        k = 1 if self.es("async") and self.ve(1)[1] != "=>" else 0
        if self.ve(k)[0] == "id":
            return self.ve(k + 1)[1] == "=>"
        if self.ve(k)[1] != "(" or self.ve(k)[0] != "p":
            return False
        hondo = 0
        while self.ve(k)[0] != "fin":
            if self.ve(k)[0] == "p":
                hondo += (self.ve(k)[1] in "([{") - (self.ve(k)[1] in ")]}")
            k += 1
            if not hondo:
                return self.ve(k)[1] == "=>"
        return False

    def funcion(self) -> N:
        l = self.ve()[2]
        self.si("async")
        nombre = None
        if self.si("function"):
            if self.ve()[0] == "id":
                nombre = self.toma()[1]
            self.toma("(")
            params = self.lista(")", self.patron)
            return N("funcion", l, nombre=nombre, params=params, cuerpo=self.bloque(), regresa=None)
        params = [self.patron(con_defecto=False)] if not self.si("(") else self.lista(")", self.patron)
        self.toma("=>")
        if self.es("{"):
            return N("funcion", l, nombre=None, params=params, cuerpo=self.bloque(), regresa=None)
        return N("funcion", l, nombre=None, params=params, cuerpo=None, regresa=self.asignacion())

    def asignacion(self) -> N:
        if self._es_flecha():
            return self.funcion()
        e = self.condicional()
        if self.ve()[0] == "p" and self.ve()[1] in _ASIGNA:
            _, op, l = self.toma()
            return N("asigna", l, op=op, destino=e, valor=self.asignacion())
        return e

    def condicional(self) -> N:
        c = self.binaria(0)
        if not self.es("?"):
            return c
        l = self.toma()[2]
        a = self.asignacion()
        self.toma(":")
        return N("cond", l, cond=c, si=a, no=self.asignacion())

    def binaria(self, minimo: int) -> N:
        izq = self.unaria()
        while self.ve()[0] in ("p", "id") and _NIVEL.get(self.ve()[1], 0) > minimo:
            _, op, l = self.toma()
            izq = N("bin", l, op=op, izq=izq, der=self.binaria(_NIVEL[op] - (op == "**")))
        return izq

    def unaria(self) -> N:
        if self.es("!", "~", "+", "-", "++", "--", "typeof", "void", "delete", "await"):
            _, op, l = self.toma()
            return N("uni", l, op=op, de=self.unaria())
        e = self.miembro()
        if self.es("++", "--"):
            _, op, l = self.toma()
            return N("uni", l, op=op, de=e)
        return e

    def miembro(self) -> N:
        if self.es("new"):
            l = self.toma()[2]
            e = N("nuevo", l, de=self.primaria(), args=self.argumentos() if self.es("(") else [])
        else:
            e = self.primaria()
        while True:
            clase, v, l = self.ve()
            if clase == "tpl":
                raise NoEntiendo(f"línea {l}: plantilla con etiqueta de función")
            if self.si(".") or self.es("?.") and self.toma():
                if v == "?." and self.es("("):
                    e = N("llama", l, de=e, args=self.argumentos())
                elif v == "?." and self.es("["):
                    continue
                else:
                    e = N("campo", l, de=e, nombre=self.toma()[1])
            elif self.si("["):
                clave = self.expresion()
                self.toma("]")
                e = N("campo", l, de=e, nombre=clave.valor) if clave.t == "cad" else N("indice", l, de=e, clave=clave)
            elif self.es("("):
                e = N("llama", l, de=e, args=self.argumentos())
            else:
                return e

    def argumentos(self) -> list[N]:
        self.toma("(")
        return self.lista(")", self.elemento)

    def elemento(self) -> N:
        l = self.ve()[2]
        return N("esparce", l, de=self.asignacion()) if self.si("...") else self.asignacion()

    def primaria(self) -> N:
        if self.es("async", "function") and (self.es("function") or self.ve(1)[1] == "function"):
            f = self.funcion()
            if f.nombre:
                raise NoEntiendo(f"línea {f.l}: función con nombre dentro de una expresión")
            return f
        clase, v, l = self.toma()
        if clase in ("num", "re"):
            return N(clase, l, valor=v)
        if clase == "cad":
            return N("cad", l, valor=_texto(v[1:-1]))
        if clase == "tpl":
            return N("tpl", l, textos=[_texto(t) for t in v[0]], exprs=v[1])
        if clase == "id" and v not in _RESERVADAS and v not in _NIVEL:
            return N("id", l, nombre=v)
        if v == "(":
            e = self.expresion()
            self.toma(")")
            return e
        if v == "[":
            return N("arreglo", l, items=self.lista("]", self.elemento))
        if v == "{":
            return N("objeto", l, props=self.lista("}", self.propiedad))
        raise NoEntiendo(f"línea {l}: {v!r}")

    def propiedad(self) -> N:
        l = self.ve()[2]
        if self.si("..."):
            return N("esparce", l, de=self.asignacion())
        if self.si("["):
            clave, nombre = self.expresion(), None
            self.toma("]")
        else:
            clase, v, _ = self.toma()
            clave, nombre = None, _texto(v[1:-1]) if clase == "cad" else v
        if self.si(":"):
            return N("prop", l, clave=clave, nombre=nombre, valor=self.asignacion())
        if self.es("(") or not self.es(",", "}"):
            raise NoEntiendo(f"línea {l}: método o captador en un objeto")
        return N("prop", l, clave=None, nombre=nombre, valor=N("id", l, nombre=nombre))


# ------------------------------------------------------------------ dónde cae cada valor
MARCA = re.compile(r"<[a-zA-Z/!?]")
_ETIQUETA = re.compile(r"</?[\w-]*|<[!?]")
_PROHIBIDAS = {"<script", "<style", "<iframe", "<object", "<embed", "<base", "<link", "<meta", "<!", "<?"}
_CON_DATOS = {"class", "id", "title", "alt", "for", "value", "placeholder"}
_BLANCO = " \n\t\r\f"
# signos que un texto fijo no puede traer si va dentro de una etiqueta: la cerrarían o empezarían otro atributo
SALE = {"nombre": re.compile(r"[^\w\s-]"), "resto": re.compile(r"[<>\"'`]")}


def contextos(textos: list[str]) -> tuple[list[str], list[str]]:
    """(el modo de cada valor que va entre un texto fijo y el siguiente, lo que está mal en los textos fijos).
    Modos: 'texto' (entre etiquetas), 'atributo', 'css' (`style`), 'fijo' (`href` y todo atributo que no está en `_CON_DATOS`), 'nombre' (de un
    atributo) o 'nunca' (atributo sin comillas, nombre de etiqueta). Un pedazo empieza y termina entre etiquetas: así se pueden juntar varios."""
    modos, mal, estado, nombre, comilla, separado = [], [], "texto", "", "", False
    for k, t in enumerate(textos):
        i = 0
        while i < len(t):
            c = t[i]
            if estado == "texto":
                if MARCA.match(t, i):
                    m = _ETIQUETA.match(t, i)
                    if m.group().lower() in _PROHIBIDAS:
                        mal.append(f"{m.group()}: la app no inserta esta etiqueta")
                    estado, nombre, separado, i = "etiqueta", "", False, m.end()
                    continue
            elif estado == "etiqueta":
                if c == ">":
                    estado = "texto"
                elif c == "=":
                    if nombre.lower().startswith("on"):
                        mal.append(f"{nombre}=: los manejadores se ponen con addEventListener")
                    estado = "abre"
                elif c in _BLANCO + "/":
                    separado = True
                else:
                    nombre, separado = c if separado else nombre + c, False
            elif estado == "abre":
                if c not in _BLANCO:
                    estado, comilla = "valor", c if c in "\"'" else ""
                    if not comilla:
                        continue
            elif c == comilla if comilla else c in _BLANCO + ">":
                estado, nombre = "etiqueta", ""
                if not comilla:
                    continue
            i += 1
        if k == len(textos) - 1:
            break
        if estado == "texto":
            modos.append("nunca" if t.endswith("<") else "texto")
        elif estado == "etiqueta":
            modos.append("nombre")
            nombre, separado = ("\0" if separado else nombre + "\0"), False
        elif estado == "abre" or not comilla:
            modos.append("nunca")
            estado, comilla = "valor", ""
        else:
            n = nombre.lower()
            modos.append("css" if n == "style" else "atributo" if n in _CON_DATOS or n.startswith(("data-", "aria-")) else "fijo")
    if estado != "texto" or textos[-1].endswith("<"):
        mal.append("deja una etiqueta abierta: se cierra en el mismo texto")
    return modos, mal


# ------------------------------------------------------------------ quién vale qué
class _Nombre:
    """Lo que se sabe de un nombre: todo lo que se le asigna y todas sus menciones."""

    def __init__(self, nombre: str):
        self.nombre, self.valores, self.menciones = nombre, [], []
        self.param = None                       # (función, posición) si es un parámetro


class _Ambito(dict):
    def __init__(self, padre: _Ambito | None):
        super().__init__()
        self.padre = padre

    def busca(self, nombre: str) -> _Nombre | None:
        a = self
        while a is not None:
            if nombre in a:
                return a[nombre]
            a = a.padre
        return None


_CONSTANTES = {"undefined", "null", "true", "false", "NaN"}
_DA_NUMERO = {"Number", "parseInt", "parseFloat"}
_CUENTAS = {"-", "*", "/", "%", "**", "==", "!=", "===", "!==", "<", ">", "<=", ">="}
_SOLO_AQUI = {"innerHTML", "html"}                # los únicos campos donde se escribe HTML
_A_OTRA_PAGINA = {"href", "src", "srcset", "action", "formAction", "poster", "background", "ping"}
_NO_SE_USA = {"outerHTML", "insertAdjacentHTML", "createContextualFragment", "parseFromString", "setHTML", "setHTMLUnsafe", "srcdoc", "write", "writeln",
              "execCommand", "cssText", "setProperty", "insertRule", "setAttributeNS", "setAttributeNode", "createElementNS",
              "createAttribute", "attributes", "replaceSync", "eval", "Function", "Reflect", "DOMParser", "defineProperty", "defineProperties", "__proto__"}
_DE_LA_DIRECCION = {"protocol", "origin", "host", "pathname"}
_DE_LA_VENTANA = {"scrollTo", "addEventListener", "skipWaiting", "clients"}
_TABLAS = {"S.cache"}                             # objetos de datos donde se guarda con una clave calculada
# El único valor que entra a un `style` sin ser número ni texto fijo: la dirección de un escudo, que `escudo` compara contra `URL_ESCUDO`.
# `test_la_direccion_de_un_escudo_se_compara_antes_de_pintarla` fija esa comparación.
_CSS_COMPARADO = ("escudo", "url")


class Revisor:
    """`Revisor(js).fallas` = {(línea, qué)}: lo que llega a la página sin una de las formas permitidas. Vacío = todo en orden."""

    def __init__(self, js: str):
        self.raiz = _Lector(_piezas(js)[0]).programa()
        self.global_ = _Ambito(None)
        self.nodos: list[N] = []
        self.fallas: set[tuple[int, str]] = set()
        self._funcion_de: dict[int, _Nombre] = {}
        self._vistos: set[tuple] = set()
        self._recorre(self.raiz, self.global_)
        for n in self.nodos:
            self._anota(n)
        for n in self.nodos:
            self._revisa(n)

    def _mal(self, e: N, que: str) -> None:
        self.fallas.add((e.l, f"{_como_se_ve(e)} · {que}"))

    # --- primer paso: nombres, lo que reciben y dónde se usan
    def _declara(self, amb: _Ambito, patron: N, valor: N | None, param: tuple | None = None) -> None:
        for x in patron.partes:
            self._declara(amb, x, N("raro", patron.l))
        if patron.nombre is None:
            return
        b = amb.setdefault(patron.nombre, _Nombre(patron.nombre))
        b.param = param
        b.valores += [v for v in (valor, patron.defecto) if v is not None]
        if valor is not None and valor.t == "funcion":
            self._funcion_de[id(valor)] = b

    def _recorre(self, n: N, amb: _Ambito) -> None:
        n.amb = amb
        self.nodos.append(n)
        if n.t == "funcion":
            amb = _Ambito(amb)
            for i, p in enumerate(n.params):
                self._declara(amb, p, None, (n, i))
        elif n.t == "bloque" and n is not self.raiz:
            amb = _Ambito(amb)
        elif n.t == "declara":
            for par in n.pares:
                self._declara(amb, par.patron, par.valor)
        for h in n.hijos():
            h.padre = n
            self._recorre(h, amb)

    def _anota(self, n: N) -> None:
        if n.t == "id" and (b := n.amb.busca(n.nombre)):
            b.menciones.append(n)
        elif n.t == "asigna":
            if n.destino.t == "id" and (b := n.destino.amb.busca(n.destino.nombre)):
                b.valores.append(n.valor)
            elif n.destino.t in ("arreglo", "objeto"):            # desestructura sobre nombres que ya existen
                self._desarma(n.destino)

    def _desarma(self, d: N) -> None:
        for x in d.hijos():
            if x.t == "id" and (b := x.amb.busca(x.nombre)):
                b.valores.append(N("raro", x.l))
            elif x.t in ("arreglo", "objeto", "prop", "esparce"):
                self._desarma(x)
            else:
                self._mal(x, "desestructura sobre algo que no es una variable")

    # --- segundo paso: cada lugar donde se escribe en la página
    def _revisa(self, n: N) -> None:
        if _es_texto(n):
            if not (n.padre and _es_texto(n.padre)) and any(MARCA.search(t) for t in _aplana(n)[0]):
                self._exige(n, "texto")
        elif n.t == "asigna":
            self._escribe(n)
        elif n.t == "prop":
            self._campo(n.nombre, n.valor)
        elif n.t == "llama":
            self._llama(n)
        if n.t in ("campo", "id", "prop"):
            self._menciona(n, n.nombre, n.padre)

    def _menciona(self, n: N, nombre: str | None, arriba: N) -> None:
        """Los nombres con los que se escribe en la página solo se usan de una manera: ni se guardan ni se pasan."""
        suelto = n.t == "id" and n.amb.busca(nombre) is None
        if nombre in _NO_SE_USA or nombre == "open" and (suelto or n.t == "campo" and _es_llamada(n) and _como_se_ve(n.de) != "caches"):
            self._mal(n, "la app no escribe así en la página")
        elif nombre == "location" and not (arriba.t == "campo" and arriba.nombre in _DE_LA_DIRECCION and not _es_destino(arriba)):
            self._mal(n, "la app no cambia de página")
        elif suelto and nombre in ("window", "self", "globalThis") and not (arriba.t == "campo" and arriba.nombre in _DE_LA_VENTANA):
            self._mal(n, "la app no usa la ventana para esto")
        elif nombre == "innerHTML" and not (n.t == "campo" and _es_destino(n)) \
                or n.t == "campo" and nombre == "style" and not (_es_destino(n) or arriba.t == "campo" and _es_destino(arriba)) \
                or n.t == "campo" and nombre in ("setAttribute", "assign", "createElement") and not _es_llamada(n):
            self._mal(n, "solo se usa directo: `x.campo = …` o `x.metodo(…)`")

    def _escribe(self, n: N) -> None:
        d = n.destino
        if d.t == "id" and d.amb.busca(d.nombre) is None:
            self._mal(d, "se asigna a un nombre que no se declara")
        elif d.t == "indice" and d.clave.t != "num" and _como_se_ve(d.de) not in _TABLAS:
            self._mal(d, "se asigna con una clave calculada")
        elif d.t == "campo":
            self._campo("style" if d.de.t == "campo" and d.de.nombre == "style" else d.nombre, n.valor)

    def _campo(self, nombre: str | None, valor: N) -> None:
        if nombre in _SOLO_AQUI:
            self._exige(valor, "texto")
        elif nombre == "style":
            self._exige(valor, "css")
        elif nombre in _A_OTRA_PAGINA:
            self._exige(valor, "fijo")

    def _llama(self, n: N) -> None:
        d, a = n.de, n.args
        if d.t != "campo":
            return
        if d.nombre == "setAttribute" and not (a and a[0].t == "cad" and a[0].valor.startswith(("aria-", "data-"))):
            self._mal(d, "solo se ponen así atributos aria- y data-")
        elif d.nombre == "createElement" and not (a and a[0].t == "cad" and "<" + a[0].valor.lower() not in _PROHIBIDAS):
            self._mal(d, "la etiqueta se escribe en el código")
        elif d.nombre == "assign":                               # Object.assign: sobre un objeto de datos del archivo, o con los campos a la vista
            b = a[0].amb.busca(a[0].nombre) if a and a[0].t == "id" else None
            de_datos = b is not None and b.param is None and len(b.valores) == 1 and b.valores[0].t == "objeto"
            if not de_datos and not all(x.t == "objeto" and _a_la_vista(x) for x in a[1:]):
                self._mal(d, "copia campos que no se ven")

    # --- ¿este valor puede ir ahí? Lo que no tiene una forma permitida es una falla.
    def _exige(self, e: N | None, modo: str) -> None:
        if e is None or (id(e), modo) in self._vistos:
            return
        self._vistos.add((id(e), modo))
        numero = modo not in ("nombre", "nunca")
        if modo == "nunca":
            self._mal(e, "un atributo sin comillas o el nombre de una etiqueta no llevan valores")
        elif _es_texto(e):
            textos, valores = _aplana(e)
            if modo == "texto":
                modos, mal = contextos(textos)
                self.fallas |= {(e.l, m) for m in mal}
            else:
                modos = [modo] * len(valores)
                if any(SALE.get(modo, SALE["resto"]).search(t) for t in textos):
                    self._mal(e, f"un texto con esos signos no va en {modo}")
            for x, m in zip(valores, modos):
                self._exige(x, m)
        elif numero and (e.t == "num" or e.t == "bin" and e.op in _CUENTAS or e.t == "uni" and e.op != "await"):
            pass
        elif e.t == "bin" and e.op in ("||", "??", "&&"):
            for x in (e.izq, e.der)[e.op == "&&":]:
                self._exige(x, modo)
        elif e.t == "cond":
            self._exige(e.si, modo)
            self._exige(e.no, modo)
        elif e.t == "id":
            self._nombre(e, modo)
        elif e.t == "llama" and self._llamada(e, modo, numero):
            pass
        elif e.t == "campo" and e.nombre == "html" and modo == "texto" and self._es_vista(e.de):
            pass
        else:
            self._mal(e, f"va en {modo}")

    def _nombre(self, e: N, modo: str) -> None:
        b = e.amb.busca(e.nombre)
        valores = b.valores if b else []
        if b is None and e.nombre in _CONSTANTES:
            return
        if b is None or any(v.t in ("raro", "funcion") for v in valores):
            return self._mal(e, f"va en {modo}")
        if b.param:
            funcion, i = b.param
            f = self._funcion_de.get(id(funcion))
            if f is None and i == 1 and not valores and modo not in ("nombre", "nunca") and _de_map(funcion):
                return                                           # la posición
            if modo == "css" and not valores and f is not None and f is self.global_.get(_CSS_COMPARADO[0]) and b.nombre == _CSS_COMPARADO[1]:
                return
            if f is None or not f.menciones or not all(_es_llamada(m) and all(a.t != "esparce" for a in m.padre.args) for m in f.menciones):
                return self._mal(e, f"va en {modo}")
            valores = [m.padre.args[i] for m in f.menciones if i < len(m.padre.args)] + valores
        for v in valores:
            self._exige(v, modo)

    def _funcion(self, e: N) -> N | None:
        """La función que nombra `e`, si es una sola y de este archivo."""
        if e.t == "funcion":
            return e
        b = e.amb.busca(e.nombre) if e.t == "id" else None
        return b.valores[0] if b and b.param is None and len(b.valores) == 1 and b.valores[0].t == "funcion" else None

    def _es_esc(self, e: N) -> bool:
        return e.t == "id" and e.nombre == "esc" and e.amb.busca("esc") is self.global_.get("esc") and self._funcion(e) is not None

    def _llamada(self, e: N, modo: str, numero: bool) -> bool:
        """¿Es una llamada permitida? Lo que devuelve se revisa aparte."""
        d = e.de
        if d.t == "id" and d.amb.busca(d.nombre) is None:
            return d.nombre in _DA_NUMERO and numero
        if d.t == "campo" and d.nombre == "toFixed" or d.t == "campo" and d.de.t == "id" and d.de.nombre == "Math" and d.amb.busca("Math") is None:
            return numero
        if modo == "fijo" and d.t == "campo" and d.nombre == "createObjectURL":
            return True                                          # `blob:…`, la foto que eligió la persona
        if d.t == "campo" and d.nombre in ("toUpperCase", "toLowerCase"):
            self._exige(d.de, modo)
            return True
        if d.t == "campo" and d.nombre == "join":
            self._lista(d.de, modo)
            for a in e.args:
                self._exige(a, modo)
            return True
        return self._devuelve(d, modo)

    def _devuelve(self, d: N, modo: str) -> bool:
        if self._es_esc(d):
            return modo in ("texto", "atributo")
        f = self._funcion(d)
        for r in _regresos(f) if f else ():
            self._exige(r, modo)
        return f is not None

    def _lista(self, e: N, modo: str) -> None:
        """Los elementos de una lista que se une con `join`."""
        if e.t == "arreglo":
            for x in e.items:
                self._lista(x.de, modo) if x.t == "esparce" else self._exige(x, modo)
            return
        if e.t == "llama" and e.de.t == "campo" and len(e.args) == 1:
            a = e.args[0]
            if e.de.nombre == "map" and self._devuelve(a, modo):
                return
            if e.de.nombre == "filter" and a.t == "id" and a.nombre == "Boolean" and a.amb.busca("Boolean") is None:
                return self._lista(e.de.de, modo)
        b = e.amb.busca(e.nombre) if e.t == "id" else None
        if b is None or b.param or not b.valores:
            return self._mal(e, f"lista que va en {modo}")
        if ("lista", id(b), modo) in self._vistos:
            return
        self._vistos.add(("lista", id(b), modo))
        for v in b.valores:
            self._lista(v, modo)
        for m in b.menciones:
            p = m.padre
            if p.t == "campo" and p.nombre == "push" and _es_llamada(p):
                for x in p.padre.args:
                    self._lista(x.de, modo) if x.t == "esparce" else self._exige(x, modo)
            elif not (p.t == "campo" and p.nombre in ("join", "length") or p.t == "asigna" and p.destino is m and p.op == "="):
                self._mal(m, "a una lista que va en el HTML solo se le hace push, join y length")

    # --- las vistas: `const r = await vista()` y luego `r.html`
    def _es_vista(self, e: N) -> bool:
        """¿`e` es lo que devolvió una vista de este archivo? Toda propiedad `html` se revisa donde se arma; lo que responde la API no cuenta."""
        b = e.amb.busca(e.nombre) if e.t == "id" else None
        return b is not None and b.param is None and bool(b.valores) and all(v.t == "uni" and v.op == "await" and self._da_vista(v.de) for v in b.valores)

    def _da_vista(self, e: N | None) -> bool:
        if e is None:
            return False
        if e.t == "objeto":
            return _a_la_vista(e) and any(p.nombre == "html" for p in e.props)
        if e.t == "cond":
            return self._da_vista(e.si) and self._da_vista(e.no)
        if e.t == "uni" and e.op == "await":
            return self._da_vista(e.de)
        fs = self._funciones(e.de) if e.t == "llama" else []
        return bool(fs) and all(rs and all(self._da_vista(r) for r in rs) for rs in map(_regresos, fs))

    def _funciones(self, e: N) -> list[N]:
        """Las funciones del archivo que puede valer `e`: un nombre, `a || b` o una tabla escrita ahí mismo. Vacío si no se sabe."""
        if (f := self._funcion(e)) is not None:
            return [f]
        if e.t == "id":
            b = e.amb.busca(e.nombre)
            return self._funciones(b.valores[0]) if b and b.param is None and len(b.valores) == 1 else []
        if e.t == "bin" and e.op == "||":
            juntas = [self._funciones(e.izq), self._funciones(e.der)]
        elif e.t == "indice" and e.de.t == "objeto" and _a_la_vista(e.de):
            juntas = [self._funciones(p.valor) for p in e.de.props]
        else:
            return []
        return [f for fs in juntas for f in fs] if all(juntas) else []


def _es_texto(e: N) -> bool:
    return e.t in ("cad", "tpl") or e.t == "bin" and e.op == "+"


def _aplana(e: N) -> tuple[list[str], list[N]]:
    """Una cadena, una plantilla o una suma como una sola plantilla: (textos fijos, valores que van entre ellos)."""
    if e.t == "cad":
        return [e.valor], []
    if not _es_texto(e):
        return ["", ""], [e]
    partes = [N("cad", e.l, valor=e.textos[0])] if e.t == "tpl" else [e.izq, e.der]
    if e.t == "tpl":
        for x, t in zip(e.exprs, e.textos[1:]):
            partes += [x, N("cad", e.l, valor=t)]
    textos, valores = [""], []
    for p in partes:
        ts, vs = _aplana(p)
        textos[-1] += ts[0]
        textos += ts[1:]
        valores += vs
    return textos, valores


def _es_llamada(e: N) -> bool:
    return e.padre.t == "llama" and e.padre.de is e


def _es_destino(e: N) -> bool:
    return e.padre.t == "asigna" and e.padre.destino is e


def _de_map(funcion: N) -> bool:
    p = funcion.padre
    return p.t == "llama" and p.args[0] is funcion and len(p.args) == 1 and p.de.t == "campo" and p.de.nombre == "map"


def _a_la_vista(objeto: N) -> bool:
    """¿Todos los campos de `{…}` están escritos ahí?"""
    return all(p.t == "prop" and p.nombre is not None for p in objeto.props)


def _regresos(f: N) -> list[N]:
    if f.regresa is not None:
        return [f.regresa]
    sal, pila = [], [f.cuerpo]
    while pila:
        x = pila.pop()
        if x.t == "regresa" and x.valor is not None:
            sal.append(x.valor)
        pila.extend(h for h in x.hijos() if h.t != "funcion")
    return sal


def _como_se_ve(e: N) -> str:
    """El valor, como para reconocerlo en el código."""
    if e.t in ("id", "prop"):
        return str(e.nombre)
    if e.t == "campo":
        return f"{_como_se_ve(e.de)}.{e.nombre}"
    if e.t == "indice":
        return f"{_como_se_ve(e.de)}[…]"
    if e.t == "llama":
        return f"{_como_se_ve(e.de)}(…)"
    return {"tpl": "una plantilla", "cad": "un texto", "nuevo": "new …"}.get(e.t, f"({e.t})")


def fallas(js: str) -> list[str]:
    return [f"línea {l}: {q}" for l, q in sorted(Revisor(js).fallas)]
