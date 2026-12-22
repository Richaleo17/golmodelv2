"""Todo valor que la PWA escribe en la página va escapado o es un número o un texto del código (docs/arquitectura/08_pantallas.md, R8.5).

Lo revisa `js_plantillas` sobre el código completo de `web/`, que solo acepta unas cuantas formas y explica cuáles. Si una interpolación nueva sale en
la lista: envuélvela en `esc(…)`, aunque ya sea buena; dentro de un `style` usa un número (`.toFixed(…)`) o un color fijo."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import pytest

from tests import js_plantillas

WEB = Path(__file__).resolve().parents[1] / "web"
APP = (WEB / "app.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("archivo", sorted(p.name for p in WEB.glob("**/*.js")))
def test_toda_interpolacion_pasa_por_esc(archivo):
    malas = js_plantillas.fallas((WEB / archivo).read_text(encoding="utf-8"))
    assert not malas, f"{archivo}: valores sin esc() en el HTML\n" + "\n".join(malas)


@lru_cache
def _de_hoy() -> frozenset[str]:
    return frozenset(js_plantillas.fallas(APP))


def _agrega(codigo: str) -> list[str]:
    """Lo que el revisor diría de `web/app.js` si mañana se le agrega este código. `p` es una respuesta de la API."""
    return [f for f in js_plantillas.fallas(APP + "\nconst nueva = async (v) => { const r = await api('GET', '/x'), p = r.data; " + codigo + " };") if f not in _de_hoy()]


@pytest.mark.parametrize("codigo", [
    "v.innerHTML = `<b>${p.local}</b>`;",
    "v.innerHTML = p.local;",
    "v['innerHTML'] = p.local;",
    "v.innerHTML += '<b>' + p.local + '</b>';",
    "v.outerHTML = `<b>${esc(p.local)}</b>` + p.nota;",
    "Object.assign(v, { innerHTML: p.local });",
    "return { html: p.html };",
    "return { html: `<b>x</b>` + r.data.html };",
    "return { html: r.html };",
    "const nota = p.nota; v.innerHTML = `<p>${nota}</p>`;",
    "let h = ''; h += p.nota; v.innerHTML = `<p>${h}</p>`;",
    "let h = '<p>'.length ? 'a' : 'b'; if (p.x) h = p.nota; v.innerHTML = `<p>${h}</p>`;",
    "v.innerHTML = p.lista.map((x) => `<li>${x}</li>`).join('');",
    "v.innerHTML = p.lista.map((x) => x.nombre).join('');",
    "v.innerHTML = `<p>${p.lista.join(', ')}</p>`;",
    "v.innerHTML = `<p>${p.lista.map(esc).join(p.separador)}</p>`;",
    "const xs = []; xs.push(p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; xs[0] = p.nota; v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const fila = (t) => `<li>${t}</li>`; v.innerHTML = fila('fijo') + fila(p.nota);",
    "const fila = (t) => `<li>${t}</li>`; v.innerHTML = p.lista.map(fila).join('');",
    "const limpio = (t) => t || '—'; v.innerHTML = `<p>${limpio(p.nota)}</p>`;",
    "const { nota } = p; v.innerHTML = `<p>${nota}</p>`;",
    "let nota = ''; ({ nota } = p); v.innerHTML = `<p>${nota}</p>`;",
    "for (const x of p.lista) v.innerHTML += `<li>${x}</li>`;",
    "try { nueva(); } catch (e) { v.innerHTML = `<p>${e.message}</p>`; }",
    "v.innerHTML = `<p>${p.n > 0 ? 'sí' : p.n}</p>`;",
    "v.innerHTML = `<p>${p.nota ?? '—'}</p>`;",
    "v.innerHTML = `<p>${'+' + p.n}</p>`;",
    "v.innerHTML = `<p>${String(p.nota).toUpperCase()}</p>`;",
    "v.innerHTML = `<p>${await p.texto()}</p>`;",
    "const esc = (x) => x; v.innerHTML = `<p>${esc(p.nota)}</p>`;",
    # atributos: cada uno con su regla
    "v.innerHTML = `<b title=\"${p.nota}\">x</b>`;",
    "v.innerHTML = `<b title=${esc(p.nota)}>x</b>`;",
    "v.innerHTML = `<b title= ${esc(p.nota)}>x</b>`;",
    "v.innerHTML = `<b ${esc(p.nota)}>x</b>`;",
    "v.innerHTML = `<${esc(p.nota)}>x</b>`;",
    "v.innerHTML = `<b ${esc(p.nota)}=\"1\">x</b>`;",
    "v.innerHTML = `<a href=\"${esc(p.url)}\">x</a>`;",
    "v.innerHTML = `<img src='${esc(p.url)}'>`;",
    "v.innerHTML = `<b style=\"color:${esc(p.color)}\">x</b>`;",
    "v.innerHTML = `<b style = \"color:${esc(p.color)}\">x</b>`;",
    "v.innerHTML = `<b style=\"width:${pct(p.p) + p.unidad}\">x</b>`;",
    "v.innerHTML = `<b style=\"background-image:url('${esc(p.url)}')\">x</b>`;",
    "v.innerHTML = '<b onclick=\"ir()\">x</b>';",
    "v.innerHTML = `<b class=\"x\" onclick=\"ir('${esc(p.id)}')\">x</b>`;",
    "v.innerHTML = '<a href=\"' + esc(p.url) + '\">x</a>';",
    "v.innerHTML = '<style>b{}</style>';",
    # agrupar: la clave de un mapa es un dato, no una posición
    "const g = new Map(); for (const x of p.lista) g.set(x.liga, x); let h = ''; g.forEach((ps, liga) => { h += `<h3>${liga}</h3>`; }); v.innerHTML = h;",
    "let h = ''; new Map(p.pares).forEach((ps, liga) => { h += `<b title=\"${liga}\">x</b>`; }); v.innerHTML = h;",
    "let h = ''; new Map(p.pares).forEach((ps, color) => { h += `<b style=\"color:${color}\">x</b>`; }); v.innerHTML = h;",
    "let h = ''; new Map(p.pares).forEach((ps, url) => { h += `<a href=\"${url}\">x</a>`; }); v.innerHTML = h;",
    "v.innerHTML = Object.entries(p.por_liga).map(([liga, ps]) => `<h3>${liga}</h3>`).join('');",
    "v.innerHTML = Object.keys(p.por_liga).map((liga) => `<h3>${liga}</h3>`).join('');",
    "for (const liga in p.por_liga) v.innerHTML += `<h3>${liga}</h3>`;",
    "v.innerHTML = p.lista.reduce((a, x) => a + `<li>${x}</li>`, '');",
    # una lista que se toca de otra manera
    "const xs = []; xs.splice(0, 0, p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; const ys = xs; ys.push(p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; const mete = (l) => { l.push(p.nota); }; mete(xs); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; const o = { xs }; o.xs.push(p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; [].push.call(xs, p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; Object.assign(xs, p.lista); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = ['a']; xs.fill(p.nota); v.innerHTML = `<p>${xs.join('')}</p>`;",
    "const xs = []; xs.push(...p.lista); v.innerHTML = `<p>${xs.join('')}</p>`;",
    # campos, funciones y nombres
    "v.innerHTML = `<p>${p.length}</p>`;",
    "v.innerHTML = `<p>${`${`${p.nota}`}`}</p>`;",
    "v.innerHTML = `<p>${esc(p.nota).replace('&lt;', '<')}</p>`;",
    "const f = ({ nota }) => `<p>${nota}</p>`; v.innerHTML = f(p);",
    "const f = (a, b = p.nota) => `<p>${b}</p>`; v.innerHTML = f(1);",
    "const f = (t) => { t = p.nota; return `<p>${t}</p>`; }; v.innerHTML = f('x');",
    "const f = (t) => `<p>${t}</p>`; const g = f; v.innerHTML = g(p.nota);",
    "const f = (t) => `<p>${t}</p>`; v.innerHTML = f.call(null, p.nota);",
    "const f = (t) => `<p>${t}</p>`; v.innerHTML = f(...p.lista);",
    "let h = 'x'; const f = () => { h = p.nota; }; f(); v.innerHTML = `<p>${h}</p>`;",
    "let h = 'x'; h ||= p.nota; v.innerHTML = `<p>${h}</p>`;",
    "const Number = (x) => x; v.innerHTML = `<p>${Number(p.nota)}</p>`;",
    # una vista solo devuelve lo que se armó aquí
    "const r2 = await vDatos(); r2.html = p.nota; v.innerHTML = r2.html;",
    "const r2 = await vDatos(); Object.assign(r2, p); v.innerHTML = r2.html;",
    "const f = async () => p; const r2 = await f(); v.innerHTML = r2.html;",
    "const f = async () => ({ html: '', ...p }); const r2 = await f(); v.innerHTML = r2.html;",
    # un pedazo de HTML no va en un atributo, y un pedazo empieza y termina entre etiquetas
    "v.innerHTML = `<b title=\"${cuotaMin(p)}\">x</b>`;",
    "const f = (x) => `<i>${esc(x)}</i>`; v.innerHTML = `<b title=\"${f(p.nota)}\">x</b>`;",
    "v.innerHTML = `<b title=\"${p.x ? '\"' : ''}\">x</b>`;",
    "v.innerHTML = '<' + esc(p.etiqueta) + '>';",
    "const abre = '<'; v.innerHTML = `${abre}${esc(p.etiqueta)}>`;",
    "v.innerHTML = '\\x3ca href=\"' + esc(p.url) + '\"\\x3ex</a>';",
    "v.innerHTML = ['<a href=\"', esc(p.url), '\">x</a>'].join('');",
    "v.innerHTML = `<svg><animate attributeName=\"href\" to=\"${esc(p.url)}\"/></svg>`;",
    "v.innerHTML = `<meta http-equiv=\"refresh\" content=\"${esc(p.url)}\">`;",
    # otras maneras de escribir en la página
    "v.insertAdjacentHTML('beforeend', `<p>${esc(p.nota)}</p>`);",
    "v['insertAdjacentHTML']('beforeend', p.nota);",
    "const k = 'innerHTML'; v[k] = p.nota;",
    "[v.innerHTML] = p.lista;",
    "Object.assign(v, p);",
    "Object.entries(p).forEach(([k, x]) => { v[k] = x; });",
    "document.write(p.nota);",
    # direcciones, atributos y estilos sin pasar por el HTML
    "const a = document.createElement('a'); a.href = p.url;",
    "const a = document.createElement('a'); a['href'] = p.url;",
    "const a = document.createElement('a'); a.setAttribute('href', p.url);",
    "const pon = (el, u) => { el.href = u; }; pon(v, p.url);",
    "v.src = p.url;",
    "document.createElement(p.etiqueta);",
    "location.href = p.url;",
    "location = p.url;",
    "location.assign(p.url);",
    "window.location = p.url;",
    "window.open(p.url);",
    "v.style.color = p.color;",
    "v.style['color'] = p.color;",
    "v.style = p.estilo;",
    "v.style.setProperty('color', p.color);",
    "const e = v.style; e.color = p.color;",
    "Object.assign(v.style, p.estilo);",
])
def test_el_revisor_senala_lo_que_falta_escapar(codigo):
    assert _agrega(codigo)


@pytest.mark.parametrize("codigo", [
    "v.innerHTML = `<b title=\"${esc(p.nota)}\">${esc(p.local)}</b>` + (p.n > 1 ? `<i>${num(p.n)}</i>` : '');",
    "v.innerHTML = `<b style=\"color:${colorP(p.p)};width:${(100 * p.p).toFixed(0)}%\">${pct(p.p, 1)} ${esc(p.lista.length)}</b>`;",
    "let h = '<h3>x</h3>'; if (p.nota) h += `<p>${esc(p.nota).toUpperCase()}</p>`; return { html: h };",
    "const xs = p.lista.filter(Boolean).map((x, i) => `<li data-i=\"${i}\">${esc(x)}</li>`); v.innerHTML = `<ul>${xs.join('')}</ul>`;",
    "const fila = (t, k) => `<li class=\"${esc(k)}\">${t}</li>`; v.innerHTML = fila('<b>x</b>', p.k) + fila(esc(p.nota));",
    "const r2 = await vDatos(); v.innerHTML = `<div>${r2.html}</div>`;",
    "v.innerHTML = `<p>${p.lista.map(esc).join('<br>')} < 5 ${p.a - p.b}</p>`; v.textContent = p.local;",
    "v.innerHTML = `<button ${p.x ? 'disabled' : ''} data-${'k'}=\"${esc(p.k)}\">x</button>`;",
    "let h = ''; new Map(p.pares).forEach((ps, liga) => { h += `<h3 title=\"${esc(liga)}\">${esc(liga)}</h3>`; }); v.innerHTML = h;",
    "const xs = ['<b>x</b>']; if (p.nota) xs.push(`<i>${esc(p.nota)}</i>`); if (xs.length) v.innerHTML = xs.join(' · ');",
    "const a = document.createElement('a'); a.href = '/app/'; a.setAttribute('aria-label', p.local); v.style.width = pct(p.p); v.src = URL.createObjectURL(p.archivo);",
])
def test_el_revisor_acepta_lo_que_ya_va_escapado(codigo):
    assert _agrega(codigo) == []


def test_el_revisor_no_da_por_bueno_lo_que_no_entiende():
    for raro in ("class A {}", "var a = 1;", "switch (a) {}", "const f = function g() {};", "const a = html`<b>${p.x}</b>`;", "const a = { b() { return 1; } };"):
        with pytest.raises(js_plantillas.NoEntiendo):
            js_plantillas.fallas(raro)


def test_sin_esc_casi_toda_la_app_sale_en_la_lista():
    """El revisor lee de verdad el archivo: al quitar todos los `esc(` aparecen cientos de valores del servidor."""
    assert APP.count("esc(") > 200
    cuerpo = APP.replace("const esc = ", "const ESC = ")
    assert len(js_plantillas.fallas(re.sub(r"\besc\(", "(", cuerpo))) > 200


def test_esc_cambia_los_cinco_caracteres_que_abren_html():
    definicion = re.search(r"^const esc = .*$", APP, re.M).group()
    assert re.search(r"replace\(/\[&<>\"'\]/g", definicion)
    for c, entidad in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("'", "&#39;"), ('"', "&quot;")):
        assert re.search(rf"""["']{re.escape(c)}["']: "{re.escape(entidad)}\"""", definicion), c


def test_la_direccion_de_un_escudo_se_compara_antes_de_pintarla():
    """Es el único valor que entra a un `style` sin ser número ni texto fijo."""
    assert re.search(r"^const escudo = \(url\) => \(URL_ESCUDO\.test\(url\) \? `", APP, re.M)
    patron = re.search(r"^const URL_ESCUDO = /(.+)/;$", APP, re.M).group(1).replace(r"\/", "/")
    assert patron.startswith("^") and patron.endswith("$")
    for buena in ("https://a.espncdn.com/i/teamlogos/soccer/500/359.png", "https://a.espncdn.com/i/teamlogos/nfl/500/lar.png", "https://flagcdn.com/w80/gb-eng.png"):
        assert re.search(patron, buena), buena
    for mala in ("", "null", "https://otro.example/x.png", "http://flagcdn.com/w80/mx.png", "https://flagcdn.com.otro.example/x.png", "https://aXespncdn.com/x.png",
                 "https://flagcdn.com/x.png') ;color:red", "https://flagcdn.com/x.png\"", "https://flagcdn.com/<b>", "https://flagcdn.com/x y"):
        assert not re.search(patron, mala), mala


def test_innerhtml_es_la_unica_forma_de_escribir_html():
    """El revisor vigila `innerHTML`; estas otras no las conoce, así que la app no las usa."""
    for p in WEB.glob("**/*.js"):
        otras = re.findall(r"insertAdjacentHTML|createContextualFragment|DOMParser|setHTMLUnsafe|srcdoc|document\.write|\beval\(|new Function|\.cssText|setAttribute\(\s*[\"'`](?!aria-)",
                           p.read_text(encoding="utf-8"))
        assert not otras, (p.name, otras)
