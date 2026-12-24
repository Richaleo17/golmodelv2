/* Corre web/app.js en Node, sin navegador. Lo usa tests/test_pwa_sin_navegador.py.
   Lee por la entrada estándar {app, guion, datos}: `guion` es el cuerpo de una función asíncrona que ve todo lo de app.js, `datos` y
   los ayudantes de abajo. Escribe lo que devuelve, en JSON. El reloj y la red los mueve el guion: nada tarda ni sale de aquí. */
"use strict";
const vm = require("vm");

const pedidos = [];                                                         // cada fetch() de la app, en orden
const relojes = new Map();
let nRelojes = 0;
const caja = {
  console, URL, AbortController,
  localStorage: { _d: {}, getItem(k) { return this._d[k] ?? null; }, setItem(k, v) { this._d[k] = String(v); }, removeItem(k) { delete this._d[k]; } },
  document: { oye: {}, addEventListener(e, f) { this.oye[e] = f; }, querySelector: () => null, querySelectorAll: () => [] },
  navigator: {}, location: { protocol: "http:" }, oye: {}, addEventListener: (e, f) => { caja.oye[e] = f; },
  scrollY: 0, scrollTo: (x, y) => { caja.scrollY = typeof x === "object" ? x.top : y; },
  cadaRato: [], setInterval: (f, ms) => { caja.cadaRato.push({ f, ms }); return caja.cadaRato.length; },
  setTimeout: (f) => { relojes.set(++nRelojes, f); return nRelojes; },
  clearTimeout: (id) => relojes.delete(id),
  fetch: (ruta, con) => (caja.sinRed ? Promise.reject(new TypeError("Failed to fetch")) : new Promise((ok, mal) => (con && con.signal && con.signal.addEventListener("abort", () => mal(con.signal.reason)), pedidos.push({ ruta, contesta: async (cuerpo, estado = 200) => {
    ok({ ok: estado < 300, status: estado, json: async () => cuerpo });
    await caja.espera();
  }, seCorta: async () => { mal(new TypeError("Failed to fetch")); await caja.espera(); } })))),
  espera: () => new Promise((sigue) => setImmediate(sigue)),                // que la app termine de atender lo que llegó
  pedidos,
  venceElReloj: () => { const fs = [...relojes.values()]; relojes.clear(); fs.forEach((f) => f()); },
  sinRed: false,                                                            // con true, todo fetch() falla como sin señal
  /* La página, para probar la app entera: cada selector da siempre el mismo elemento. */
  pagina: () => {
    const el = {}, nuevo = () => ({ value: "", textContent: "", innerHTML: "", className: "", hidden: false, dataset: {}, focus() {}, addEventListener() {},
      setAttribute() {}, removeAttribute() {}, contains: () => false, querySelector: () => null, querySelectorAll: () => [] });
    caja.document.hidden = false;
    caja.document.querySelector = (s) => (el[s] ??= nuevo());
    return caja.document.querySelector;
  },
  /* La página de verdad (web/index.html), con los elementos que la app va pintando. */
  paginaReal: () => require("./pwa_pagina.js")(caja),
  /* Una tarjeta de boleto: cada selector da siempre el mismo elemento. */
  tarjeta: (valores) => {
    const el = {};
    const de = (s) => (el[s] ??= { value: valores[s] ?? "", textContent: "", className: "", oye: [], addEventListener(_, f) { this.oye.push(f); } });
    return { querySelector: de, escribe: (s, v) => { de(s).value = v; de(s).oye.forEach((f) => f()); }, dice: (s) => de(s).textContent, clase: (s) => de(s).className };
  },
};
caja.window = caja;

let entrada = "";
process.stdin.on("data", (x) => (entrada += x)).on("end", async () => {
  const { app, guion, datos } = JSON.parse(entrada);
  const arranque = /^iniciar\(\);$/m;                                        // la app no arranca sola: el guion llama lo que va a probar
  if (!arranque.test(app)) throw new Error("app.js ya no termina en iniciar();");
  vm.createContext(caja);
  vm.runInContext(app.replace(arranque, ""), caja, { filename: "app.js" });
  caja.datos = datos;
  const salida = await vm.runInContext(`(async () => {${guion}\n})()`, caja, { filename: "guion.js" });
  process.stdout.write(JSON.stringify(salida ?? null));
});
