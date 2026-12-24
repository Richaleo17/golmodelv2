/* Una página mínima para correr web/app.js en Node: lee el HTML, busca con los selectores que usa la app y lleva foco, avisos abiertos y valores.
   No es un navegador: no hay estilos ni medidas. Al quitar algo de #vista la posición se va a cero, que es lo peor que le puede pasar a quien lee. */
"use strict";

const VACIOS = new Set(["input", "br", "img", "meta", "link", "hr"]);
const SIGNOS = { amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'", nbsp: " " };
const lee = (t) => t.replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (_, x) => SIGNOS[x]);
const escribe = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const PIEZA = /<!--[\s\S]*?-->|<!doctype[^>]*>|<(\/?)([a-zA-Z][\w-]*)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>|[^<]+|</gi;
const ATRIBUTO = /([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
const guion = (k) => "data-" + k.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());

module.exports = (caja) => {
  let activo = null;

  class Nodo {
    remove() {
      if (!this.parentNode) return;
      if (activo && this.contains(activo)) activo = null;                    // el navegador quita el foco a lo que sale de la página
      if (this.parentNode.id === "vista") caja.scrollY = 0;
      const h = this.parentNode.childNodes;
      h.splice(h.indexOf(this), 1);
      this.parentNode = null;
    }
    contains(x) { for (; x; x = x.parentNode) if (x === this) return true; return false; }
    get isConnected() { return raiz.contains(this); }
  }
  class Texto extends Nodo {
    constructor(t) { super(); this.t = t; }
    get textContent() { return this.t; }
    get html() { return escribe(this.t); }
  }
  class Elemento extends Nodo {
    constructor(tag) {
      super();
      Object.assign(this, { tagName: tag.toUpperCase(), attrs: {}, childNodes: [], oyen: {} });
      this.dataset = new Proxy(this, { get: (e, k) => e.attrs[guion(String(k))], set: (e, k, v) => { e.attrs[guion(k)] = String(v); return true; } });
    }
    get children() { return this.childNodes.filter((x) => x instanceof Elemento); }
    get parentElement() { return this.parentNode; }
    get id() { return this.attrs.id || ""; }
    get className() { return this.attrs.class || ""; }
    set className(x) { this.attrs.class = x; }
    get classList() { return { contains: (c) => this.className.split(/\s+/).includes(c) }; }
    get textContent() { return this.childNodes.map((x) => x.textContent).join(""); }
    set textContent(t) { this.vacia(); this.insertBefore(new Texto(String(t)), null); }
    get innerHTML() { return this.childNodes.map((x) => x.html).join(""); }
    set innerHTML(t) { this.vacia(); arma(this, String(t)); }
    get html() {
      const tag = this.tagName.toLowerCase(), a = Object.entries(this.attrs).map(([k, v]) => (v === "" ? " " + k : ` ${k}="${escribe(v)}"`)).join("");
      return `<${tag}${a}>` + (VACIOS.has(tag) ? "" : `${this.innerHTML}</${tag}>`);
    }
    get value() {
      if (this.escrito !== undefined) return this.escrito;
      if (this.tagName !== "SELECT") return this.attrs.value || "";
      const o = this.querySelectorAll("option"), x = o.find((y) => y.hasAttribute("selected")) || o[0];
      return x ? x.attrs.value : "";
    }
    set value(x) { this.escrito = String(x); }
    get open() { return "open" in this.attrs; }
    set open(x) {
      if (Boolean(x) === this.open) return;
      if (x) this.attrs.open = ""; else delete this.attrs.open;
      setImmediate(() => caja.document.oye.toggle({ target: this }));
    }
    hasAttribute(k) { return k in this.attrs; }
    getAttribute(k) { return this.attrs[k] ?? null; }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    removeAttribute(k) { delete this.attrs[k]; }
    vacia() { [...this.childNodes].forEach((x) => x.remove()); }
    insertBefore(x, antes) {
      x.remove();
      this.childNodes.splice(antes ? this.childNodes.indexOf(antes) : this.childNodes.length, 0, x);
      x.parentNode = this;
    }
    todos() { return this.children.flatMap((x) => [x, ...x.todos()]); }
    matches(s) { return s.split(",").some((x) => cumple(this, x.trim())); }
    closest(s) { for (let x = this; x; x = x.parentNode) if (x.matches(s)) return x; return null; }
    querySelectorAll(s) { return this.todos().filter((x) => x.matches(s)); }
    querySelector(s) { return this.querySelectorAll(s)[0] || null; }
    addEventListener(e, f) { (this.oyen[e] ??= []).push(f); }
    focus() { activo = this; }
    /* Lo que hace la persona: dispara lo que la app puso en ese elemento, de una forma o de la otra. */
    pasa(e) {
      const ev = { target: this, preventDefault() {} };
      (this.oyen[e] || []).forEach((f) => f(ev));
      if (this["on" + e]) this["on" + e](ev);
    }
    teclea(texto) { this.focus(); this.value = texto; this.pasa("input"); }
  }
  for (const k of ["hidden", "disabled", "checked"]) {
    Object.defineProperty(Elemento.prototype, k, { get() { return k in this.attrs; }, set(x) { if (x) this.attrs[k] = ""; else delete this.attrs[k]; } });
  }

  function arma(donde, texto) {
    let en = donde;
    for (const [todo, cierra, tag, atributos, solo] of texto.matchAll(PIEZA)) {
      if (!tag) {
        if (!todo.startsWith("<!")) en.insertBefore(new Texto(lee(todo)), null);
      } else if (cierra) {
        for (let x = en; x !== donde.parentNode && x; x = x.parentNode) if (x.tagName === tag.toUpperCase() && x !== donde) { en = x.parentNode; break; }
      } else {
        const x = new Elemento(tag);
        for (const [, k, a, b, c] of (atributos || "").matchAll(ATRIBUTO)) x.attrs[k] = lee(a ?? b ?? c ?? "");
        en.insertBefore(x, null);
        if (!solo && !VACIOS.has(tag.toLowerCase())) en = x;
      }
    }
  }
  function simple(x, s) {
    for (const [, tag, id, clase, k, v] of s.matchAll(/^([\w]+)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g)) {
      if (tag && x.tagName !== tag.toUpperCase() || id && x.id !== id || clase && !x.className.split(/\s+/).includes(clase)) return false;
      if (k && (!(k in x.attrs) || v !== undefined && x.attrs[k] !== v)) return false;
    }
    return true;
  }
  function cumple(x, s) {
    const partes = s.split(/\s+(?![^[]*\])/);
    if (!simple(x, partes.pop())) return false;
    for (let y = x.parentNode; partes.length; y = y.parentNode) {
      if (!y) return false;
      if (simple(y, partes.at(-1))) partes.pop();
    }
    return true;
  }

  const raiz = new Elemento("html");
  caja.HTMLDetailsElement = { [Symbol.hasInstance]: (x) => x instanceof Elemento && x.tagName === "DETAILS" };
  Object.assign(caja.document, { hidden: false, querySelector: (s) => raiz.querySelector(s), querySelectorAll: (s) => raiz.querySelectorAll(s), createElement: (t) => new Elemento(t) });
  Object.defineProperty(caja.document, "activeElement", { get: () => activo });
  arma(raiz, require("fs").readFileSync(require("path").join(__dirname, "../web/index.html"), "utf8"));
  return caja.document.querySelector;
};
