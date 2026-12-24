#!/usr/bin/env node
/* La PWA con el paso del tiempo, en un Chromium MÓVIL real (Playwright, reloj falso). Uso: node scripts/pwa_frescura.js <URL_BASE> <CLAVE_ADMIN>
   Comprueba que lo guardado caduca, que el encabezado avanza solo y al volver de segundo plano, y que sin señal se sigue viendo lo guardado.
   El inicio de sesión es el real; las respuestas con datos son fijas. Falla (código != 0) si algo no se cumple o hay errores de JS. */
const { chromium, devices } = require("playwright");

const [BASE, ADMIN] = process.argv.slice(2);
const fallos = [];
const ok = (c, msg) => { if (!c) fallos.push(msg); console.log((c ? "✓ " : "✗ ") + msg); };
const j = (cuerpo) => ({ status: 200, contentType: "application/json", body: JSON.stringify(cuerpo) });

(async () => {
  const b = await chromium.launch();
  const page = await (await b.newContext({ ...devices["iPhone 13"], locale: "es-MX" })).newPage();
  const errores = [];
  page.on("pageerror", (e) => errores.push("pageerror: " + e.message));
  await page.route(/fonts\.(googleapis|gstatic)\.com/, (r) => r.abort());
  await page.clock.install({ time: new Date("2026-11-28T03:40:00Z") });          // viernes 27, 21:40 en CDMX

  const pedidos = { panel: 0, estado: 0 };
  let senal = true, minutos = 5, hora = "27/11/2026 21:40", equipo = "Viernes FC";
  const sirve = (clave, cuerpo) => (r) => {
    if (clave) pedidos[clave] += 1;
    return senal ? r.fulfill(j(cuerpo())) : r.abort();
  };
  await page.route(/\/panel\/[\d-]+$/, sirve("panel", () => ({ resumen: {}, partidos: [{ partido_id: 1, liga: "EPL", local: equipo, visitante: "Rival", hora: "10:00",
    estado: "programado", marcador: null, prediccion: false, motivo: "Sin histórico", jugadas: [], forma: { local: "", visitante: "" } }] })));
  await page.route(/\/aciertos\?/, sirve(null, () => ({ grupos: { todos: { decision: { partidos: 0 }, mercado: {} } } })));
  await page.route(/\/estado$/, (r) => (r.request().url().includes("/auth/") ? r.fallback()
    : sirve("estado", () => ({ ahora_local: hora, frescura: { Cuotas: { minutos, hace: `hace ${minutos} min` } }, alertas: [] }))(r)));
  const lee = async () => ({ cabecera: await page.textContent("#sub-estado"), edad: await page.textContent("#edad-datos"), lista: await page.textContent("#lista-diario") });
  // de minuto en minuto cuando son pocos, para que las respuestas alcancen a llegar: lo que lleva un minuto sin contestar se da por colgado y se repite
  const pasan = async (min) => {
    const pasos = min > 60 ? 1 : min;
    for (let i = 0; i < pasos; i++) { await page.clock.runFor((min / pasos) * 60000); await new Promise((sigue) => setTimeout(sigue, 100)); }
    await new Promise((sigue) => setTimeout(sigue, 300));
  };
  const segundoPlano = (oculta) => page.evaluate((o) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => o });
    document.dispatchEvent(new Event("visibilitychange"));
  }, oculta);

  await page.goto(BASE + "/app/");
  await page.fill("#clave", ADMIN);
  await page.click("#login-form button[type=submit]");
  await page.waitForSelector("#lista-diario .mc");
  await page.click('#chips-rango [data-rango="1"]');
  await page.waitForSelector("#lista-diario .mc");
  const alEntrar = { ...pedidos };

  await pasan(3);
  let v = await lee();
  ok(/27\/11\/2026 21:4(2 · Cuotas: hace 7|3 · Cuotas: hace 8) min$/.test(v.cabecera), "el encabezado avanza solo, sin pedir nada: " + v.cabecera);
  await page.click('#chips-rango [data-rango="1"]');
  await page.waitForSelector("#lista-diario .mc");
  ok(pedidos.panel === alEntrar.panel && pedidos.estado === alEntrar.estado, "antes de 5 min se usa lo guardado");

  minutos = 1; hora = "27/11/2026 21:46"; equipo = "Nuevo FC";
  await pasan(3);
  await page.waitForFunction(() => /Nuevo FC/.test(document.querySelector("#lista-diario").textContent));
  v = await lee();
  ok(pedidos.panel === alEntrar.panel + 1 && pedidos.estado === alEntrar.estado + 1, "a los 5 min lo guardado caduca y se vuelve a pedir una vez");
  ok(/21:4[67] · Cuotas: hace [12] min$/.test(v.cabecera) && /hace [01] min\.$/.test(v.edad), "con lo nuevo cambian el encabezado y la pantalla: " + v.cabecera);

  senal = false;
  await pasan(20);
  v = await lee();
  ok(/Nuevo FC/.test(v.lista) && /^Sin conexión: esto es lo guardado hace 2\d min \(.+\)\. Puede haber cambiado\.$/.test(v.edad), "sin señal sigue lo guardado y dice de cuándo es: " + v.edad);
  ok(/Cuotas: hace 2\d min · sin conexión$/.test(v.cabecera), "sin señal el encabezado también avanza y lo dice: " + v.cabecera);
  await page.click('#chips-rango [data-rango="1"]');
  await page.waitForSelector("#lista-diario .mc");
  ok(/Nuevo FC/.test((await lee()).lista), "sin señal, al tocar otra vez la pantalla no queda en blanco");

  await segundoPlano(true);
  senal = true; minutos = 9; hora = "28/11/2026 10:00"; equipo = "Sábado FC";
  const antes = { ...pedidos };
  await pasan(720);
  ok(pedidos.panel === antes.panel && pedidos.estado === antes.estado, "en segundo plano no pide nada");
  await segundoPlano(false);
  await page.waitForFunction(() => /Sábado FC/.test(document.querySelector("#lista-diario").textContent));
  v = await lee();
  ok(/28\/11\/2026 10:00 · Cuotas: hace 9 min$/.test(v.cabecera) && /hace 0 min\.$/.test(v.edad), "al volver de segundo plano se pone al día: " + v.cabecera);

  ok(errores.length === 0, "sin errores de JavaScript " + errores.join(" | "));
  await b.close();
  console.log(fallos.length ? `${fallos.length} FALLO(S)` : "TODO OK");
  process.exit(fallos.length ? 1 : 0);
})().catch((e) => { console.log("✗ " + e.stack); process.exit(1); });
