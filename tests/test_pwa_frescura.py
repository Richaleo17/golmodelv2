"""La edad de lo que se ve en la app, pantalla por pantalla, con `web/app.js` corriendo en Node sobre `web/index.html` (`tests/pwa_pagina.js`).

Cuatro reglas para todas: arriba se dice la edad de lo que está pintado; lo guardado se enseña enseguida y se cambia al llegar lo nuevo; lo caducado se
vuelve a pedir solo; y lo que la persona tiene abierto o a medio escribir no se toca."""
from __future__ import annotations

import json

import pytest

from tests.test_pwa_sin_navegador import CORNERS, NBA, NFL, TENIS, _boleto, _partido, app

_CARTERA = {"piernas_disponibles": 7, "nota": "", "dias": []}
_CERO = {"partidos": 0}
_NFL = {**NFL, "aviso": "MARCA", "semana_sel": 12,
        "semanas": [{"semana": n, "tipo": "REG", "inicio": "2026-11-26T12:00:00Z", "juegos": 1} for n in (12, 13)]}
# Lo que contesta cada ruta. «MARCA» cambia con cada respuesta: así se ve de cuál es lo pintado.
RUTAS = {
    "/panel/": {"resumen": {}, "partidos": [{**_partido("EPL"), "local": "MARCA"}, {**_partido("LL"), "partido_id": 2, "local": "Otro MARCA"}]},
    "/aciertos": {"grupos": {"todos": {"decision": {"partidos": 4, "kpis": {"MARCA": {"total": 4, "aciertos": 3, "pct": 0.75}}}, "mercado": {"kpis": {}}}}},
    "/mercados/": {**CORNERS, "avisos": ["MARCA"]},
    "/nfl/actualizar": {},
    "/nfl/semana": _NFL,
    "/nba/semana": {**NBA, "nota": "MARCA", "juegos": [{**NBA["juegos"][0], "lesiones": {"local": {"bajas": [{"jugador": "J", "estado": "Out"}]}}}]},
    "/tenis/semana": {**TENIS, "aviso": "MARCA"},
    "/dashboard": {"partidos": 1, "dias": [], "kpis": [{"titulo": "Gana", "pct": 0.5, "aciertos": 1, "total": 2, "rangos": [{"rango": "MARCA", "total": 2, "aciertos": 1, "pct": 0.5, "esperado": 0.5}]}]},
    "/nfl/dashboard": {"temporada": "MARCA", "desempeno": _CERO},
    "/tenis/dashboard": {"temporada": "MARCA", "desempeno": _CERO},
    "/nba/dashboard": {"n": 0, "referencia": {"juegos": 9, "modelo_vs_mercado": "MARCA", "favorito_por_spread": [{"spread": "0-3", "gana": 0.5}]}},
    "/parlays_usuario/": {**_CARTERA, **{k: [{**_boleto(), "titulo": "MARCA"}] for k in ("boletos", "que_meter", "sonadoras")}},
    "/parlays/": [{"fuente": "v3", "estado": "MARCA", "cuota_combinada": 2, "cuota_justa": 1.9, "p_parlay": 0.5, "ev": 0.1, "stake_motivo": "MARCA", "bloques": []}],
    "/pago_boleto": {"momio": 4, "ganancia_por_unidad": 2.72, "pago_por_unidad": 3.72, "ev_neto": 0.1, "llega_al_equilibrio": True},
    "/costo/": {"costo_estimado": {"MARCA": 3}},
    "/admin/usuarios": {"usuarios": [{"id": 1, "nombre": "MARCA", "codigo_dias": 90, "accesos_7d": 1}]},
    "/admin/accesos": {"accesos": []},
    "/admin/acciones": {"acciones": []},
}
PANTALLAS = {                                                                       # cómo se llega y qué ruta trae lo que se ve
    "diario": ("ir('diario')", "/panel/"),
    "boletos": ("S.ptab = 'boletos'; ir('parlays')", "/parlays_usuario/"),
    "que_meter": ("ir('meter')", "/parlays_usuario/"),
    "sonadoras": ("ir('sonadoras')", "/parlays_usuario/"),
    "nfl": ("ir('nfl')", "/nfl/semana"),
    "nba": ("ir('nba')", "/nba/semana"),
    "tenis": ("ir('tenis')", "/tenis/semana"),
    "dashboard": ("S.deporte = 'futbol'; ir('dashboard')", "/dashboard"),
    "dashboard_nfl": ("S.deporte = 'nfl'; ir('dashboard')", "/nfl/dashboard"),
    "dashboard_tenis": ("S.deporte = 'tenis'; ir('dashboard')", "/tenis/dashboard"),
    "dashboard_nba": ("S.deporte = 'nba'; ir('dashboard')", "/nba/dashboard"),
    "cuotas": ("ir('cuotas')", "/parlays/"),
    "datos": ("ir('datos')", "/estado"),
}
cada_pantalla = pytest.mark.parametrize("nombre", list(PANTALLAS))

GUION = """let ahora = 1.8e12;
Date.now = () => ahora;
const $p = paginaReal(), min = (n) => { ahora += n * 60000; };
const abiertos = () => pedidos.filter((x) => !x.listo);
const cuantos = (ruta) => pedidos.filter((x) => x.ruta.startsWith(ruta)).length;
const estado = (marca, minutos) => ({ ahora_local: "27/11/2026 21:40", frescura: { Cuotas: { minutos, local: marca } }, alertas: [], alias_pendientes: 0, conflictos_abiertos: 0 });
const cuerpo = (ruta, marca, minutos) => {
  if (ruta === "/auth/estado") return { modo: "abierto" };
  if (ruta === "/estado") return estado(marca, minutos);
  const k = Object.keys(datos.rutas).find((x) => ruta.startsWith(x));
  return JSON.parse(JSON.stringify(datos.rutas[k]).replaceAll("MARCA", marca));
};
const sirve = async (marca, minutos = 5, solo = "") => {                        // contesta todo lo pedido, y lo que se pida a raíz de eso
  for (let x; (x = abiertos().find((y) => y.ruta.startsWith(solo)));) { x.listo = true; await x.contesta(cuerpo(x.ruta, marca, minutos)); await espera(); }
};
const tic = async () => { cadaRato[0].f(); await espera(); };
const seVa = () => { document.hidden = true; document.oye.visibilitychange(); };
const vuelve = async () => { document.hidden = false; document.oye.visibilitychange(); await espera(); };
const toca = async (sel) => { $p(sel).pasa("click"); await espera(); };
const cabecera = () => $p("#sub-estado").textContent;
const edad = () => ($p("#edad-datos") || { textContent: "" }).textContent;
const ve = (texto) => $p("#vista").textContent.includes(texto);
const blanco = () => ve("Cargando…") && !ve("VIEJO") && !ve("NUEVO");
const va = async () => { %(va)s; await espera(); };
const otra = async () => { S.deporte = "futbol"; S.ptab = "boletos"; ir(datos.nombre === "nba" ? "nfl" : "nba"); await espera(); };
iniciar(); await espera(); await sirve("VIEJO");
"""


def corre(nombre: str, guion: str):
    va, ruta = PANTALLAS[nombre]
    return app(GUION % {"va": va} + guion, rutas=RUTAS, nombre=nombre, ruta=ruta)


# ------------------------------------------------------------------ 1 y 3 · arriba va la edad de lo pintado, y lo caducado se vuelve a pedir
@cada_pantalla
def test_al_volver_al_dia_siguiente_arriba_no_dice_que_es_reciente(nombre):
    r = corre(nombre, """await va(); await sirve("VIEJO"); const antes = cuantos(datos.ruta);
seVa(); min(740); await vuelve();
const pidio = cuantos(datos.ruta) > antes, sigue = ve("VIEJO") && !blanco(), dice = [cabecera(), edad()];
await sirve("NUEVO", 8, "/auth"); if (datos.ruta !== "/estado") await sirve("NUEVO", 8, "/estado");
const conEstadoNuevo = [cabecera(), edad(), ve("VIEJO")];
await sirve("NUEVO", 8);
return { pidio, sigue, dice, conEstadoNuevo, luego: [cabecera(), edad(), ve("NUEVO"), ve("VIEJO")] };""")
    assert r["pidio"] and r["sigue"]
    assert r["dice"][0].endswith("Cuotas: hace 12 h") and "hace 12 h" in r["dice"][1]
    cabecera, edad, viejo = r["conEstadoNuevo"]
    assert viejo and cabecera.endswith("Cuotas: hace 12 h") and "hace 12 h" in edad                # el encabezado nuevo no le presta su hora a lo de ayer
    cabecera, edad, nuevo, viejo = r["luego"]
    assert cabecera.endswith("Cuotas: hace 8 min") and "hace 0 min" in edad and nuevo and not viejo


@cada_pantalla
def test_con_la_app_a_la_vista_lo_caducado_se_pide_y_se_cambia_solo(nombre):
    r = corre(nombre, """await va(); await sirve("VIEJO"); const n = [cuantos(datos.ruta)];
min(4); await tic(); n.push(cuantos(datos.ruta)); min(1); await tic(); n.push(cuantos(datos.ruta));
await sirve("NUEVO"); return { n, nuevo: ve("NUEVO"), viejo: ve("VIEJO") };""")
    assert r["n"][0] == r["n"][1] < r["n"][2] and r["nuevo"] and not r["viejo"]


# ------------------------------------------------------------------ 2 · lo guardado se enseña enseguida
@cada_pantalla
def test_al_regresar_a_una_pantalla_se_ve_lo_guardado_mientras_llega_lo_nuevo(nombre):
    r = corre(nombre, """await va(); await sirve("VIEJO"); await otra(); await sirve("VIEJO"); min(6);
await va(); const alTocar = [blanco(), ve("VIEJO"), edad()];
venceElReloj(); await espera(); const alos10 = [blanco(), ve("VIEJO"), edad()];
min(3); await tic(); const colgada = [blanco(), ve("VIEJO")];
await sirve("NUEVO"); return { alTocar, alos10, colgada, luego: [ve("NUEVO"), ve("VIEJO"), edad()] };""")
    assert r["alTocar"][:2] == [False, True] and "hace 6 min" in r["alTocar"][2]
    assert r["alos10"][:2] == [False, True] and r["alos10"][2].startswith("El servidor tarda en contestar: esto es lo guardado hace 6 min")
    assert r["colgada"] == [False, True]
    assert r["luego"][:2] == [True, False] and "hace 0 min" in r["luego"][2]


@cada_pantalla
def test_sin_senal_se_ve_lo_guardado_con_su_edad(nombre):
    r = corre(nombre, """await va(); await sirve("VIEJO"); await otra(); await sirve("VIEJO"); min(20); sinRed = true;
await va(); await espera(); const sin = [blanco(), ve("VIEJO"), edad()];
sinRed = false; oye.online(); await espera(); await sirve("NUEVO"); return { sin, luego: [ve("NUEVO"), ve("VIEJO")] };""")
    assert r["sin"][:2] == [False, True] and r["sin"][2].startswith("Sin conexión: esto es lo guardado hace 20 min")
    assert r["luego"] == [True, False]


def test_pedir_mas_dias_no_borra_los_que_ya_estan():
    r = corre("diario", """await sirve("VIEJO"); await toca('[data-rango="7"]'); const espera7 = [blanco(), ve("VIEJO"), ve("Cargando")];
await sirve("NUEVO"); return { espera7, luego: [ve("NUEVO"), ve("Cargando")] };""")
    assert r == {"espera7": [False, True, True], "luego": [True, False]}


def test_otra_semana_de_la_nfl_no_deja_la_pantalla_en_blanco():
    r = corre("nfl", """await va(); await sirve("VIEJO"); await toca('[data-sem="13"]'); const pide = [blanco(), ve("VIEJO"), edad()];
sinRed = true; await abiertos().at(-1).contesta({ detail: "x" }, 503); const falla = [ve("VIEJO"), edad()];
abiertos().forEach((x) => { x.listo = true; }); sinRed = false; oye.online(); await espera(); await sirve("NUEVO");
return { pide, falla, luego: [ve("NUEVO"), pedidos.at(-1).ruta] };""")
    assert r["pide"][:2] == [False, True] and "Cargando" in r["pide"][2]
    assert r["falla"][0] and "El servidor no pudo contestar" in r["falla"][1]
    assert r["luego"] == [True, "/nfl/semana?semana=13"]


# ------------------------------------------------------------------ 3 · si la primera carga falla
@cada_pantalla
def test_si_la_primera_carga_falla_se_repite_sola_sin_insistir_sin_fin(nombre):
    r = corre(nombre, """Object.assign(S, { cache: {}, pintado: null }); sinRed = true; let n = 0; const red = fetch; fetch = (ruta, x) => { if (ruta.startsWith(datos.ruta)) n += 1; return red(ruta, x); };
await va(); await espera(); const error = [ve("Sin conexión"), blanco()], uno = n; n = 0;
for (let i = 0; i < 60; i++) { min(1); await tic(); } const enUnaHora = n / uno;
sinRed = false; oye.online(); await espera(); await sirve("NUEVO");
return { error, uno, enUnaHora, luego: [ve("NUEVO"), ve("Sin conexión")] };""")
    assert r["error"] == [True, False] and r["uno"] >= 1
    assert 3 <= r["enUnaHora"] <= 15                                                # pronto al principio y luego al ritmo de siempre
    assert r["luego"] == [True, False]


def test_si_la_app_abre_sin_senal_entra_sola_al_volver():
    r = app(GUION.split("iniciar();")[0] % {"va": ""} + """sinRed = true; iniciar(); await espera();
const sin = [$p("#login").hidden, $p("#login-error").textContent]; sinRed = false; oye.online(); await espera(); await sirve("NUEVO");
return { sin, luego: [$p("#login").hidden, $p("#app").hidden, ve("NUEVO")] };""", rutas=RUTAS)
    assert r["sin"][0] is False and "Sin conexión" in r["sin"][1] and r["luego"] == [True, False, True]


def test_una_peticion_colgada_se_corta_y_se_repite():
    r = corre("nba", """await va(); const una = cuantos("/nba"); await tic(); const igual = cuantos("/nba"); min(1); await tic(); const dos = cuantos("/nba");
abiertos().filter((x) => x.ruta.startsWith("/nba"))[0].listo = true; await sirve("NUEVO"); return [una, igual, dos, ve("NUEVO")];""")
    assert r == [1, 1, 2, True]


# ------------------------------------------------------------------ 4 · lo abierto y lo que está a medias no se toca
def test_el_detalle_abierto_la_busqueda_y_la_posicion_se_conservan():
    r = corre("diario", """await toca('[data-rango="1"]'); await sirve("VIEJO"); const d = $p('details[data-pid="1"]'); d.open = true; await espera(); await sirve("VIEJO");
const q = $p("#q"); q.teclea("vis"); q.selectionStart = 2; scrollY = 900; min(740);
await vuelve(); await sirve("NUEVO");
const d2 = $p('details[data-pid="1"]');
const luego = { nuevo: ve("NUEVO"), viejo: ve("VIEJO"), abierto: d2.open, detalle: d2.textContent.includes("NUEVO"), cerrado: $p('details[data-pid="2"]').open, y: scrollY,
  mismo: $p("#q") === q && document.activeElement === q, texto: $p("#q").value, donde: $p("#q").selectionStart, edad: edad() };
$p("#q").teclea("otro"); return { ...luego, filtra: [$p("#lista-diario").textContent.includes("Otro NUEVO"), $p("#lista-diario").textContent.includes("VIEJO"), document.activeElement === q] };""")
    assert r == {"nuevo": True, "viejo": False, "abierto": True, "detalle": True, "cerrado": False, "y": 900, "mismo": True, "texto": "vis",
                 "donde": 2, "edad": "Datos de esta pantalla: hace 0 min.", "filtra": [True, False, True]}


@pytest.mark.parametrize("nombre, cual", [("nba", "Lesiones"), ("nfl", "Más mercados"), ("dashboard", "Por rango")])
def test_lo_que_se_abrio_o_se_cerro_sigue_igual_al_llegar_lo_nuevo(nombre, cual):
    r = corre(nombre, """await va(); await sirve("VIEJO"); const el = () => $("#vista").querySelectorAll("details").find((x) => x.textContent.includes(%s));
const era = el().open; el().open = !era; scrollY = 700; min(6); await vuelve(); await sirve("NUEVO");
return [ve("NUEVO"), el().open === !era, scrollY];""" % json.dumps(cual))
    assert r == [True, True, 700]


def test_el_detalle_viejo_no_pasa_por_reciente():
    """Con el partido ya al día pero su detalle sin llegar, la edad de arriba es la del detalle."""
    r = corre("diario", """await toca('[data-rango="1"]'); await sirve("VIEJO"); $p('details[data-pid="1"]').open = true; await espera(); await sirve("VIEJO"); min(30); await vuelve();
await sirve("NUEVO", 1, "/panel"); await sirve("NUEVO", 1, "/estado"); await sirve("NUEVO", 1, "/aciertos"); const falta = [ve("NUEVO"), edad(), cabecera()]; await sirve("NUEVO", 1); return { falta, luego: edad() };""")
    assert r["falta"][0] and "hace 30 min" in r["falta"][1] and r["falta"][2].endswith("hace 30 min") and "hace 0 min" in r["luego"]


def test_el_momio_y_el_monto_a_medias_no_se_tocan_y_arriba_se_ve_la_edad():
    r = corre("boletos", """await va(); await sirve("VIEJO"); $p(".dtk-monto").teclea("250"); $p(".dtk-momio").teclea("+3"); min(30); await vuelve(); await sirve("NUEVO", 1);
const con = [$p(".dtk-momio").value, $p(".dtk-monto").value, ve("VIEJO"), edad(), cabecera()];
$p(".dtk-momio").teclea(""); $p("#vista").focus(); await tic(); await sirve("NUEVO", 1); return { con, sin: [ve("NUEVO"), $p(".dtk-monto").value] };""")
    assert r["con"][:4] == ["+3", "250", True, "Datos de esta pantalla: hace 30 min."] and r["con"][4].endswith("hace 30 min")
    assert r["sin"] == [True, "250"]


def test_en_cuotas_lo_escrito_se_queda_y_el_ticket_cambia():
    r = corre("cuotas", """await va(); await sirve("VIEJO"); const t = $p("#cuotas-texto"); t.teclea("Uno - Dos 2.10"); S.boleto = { legs: [], n_ok: 0, n_total: 0 };
min(740); await vuelve(); await sirve("NUEVO"); return [ve("NUEVO"), ve("VIEJO"), $p("#cuotas-texto") === t, t.value, document.activeElement === t, $p("#c-prev").oyen.click.length];""")
    assert r == [True, False, True, "Uno - Dos 2.10", True, 1]


def test_en_datos_lo_que_esta_a_medias_se_queda():
    """El código nuevo no se vuelve a mostrar: que se ponga al día la pantalla no lo borra. Y cada botón sigue con una sola orden."""
    r = corre("datos", """await va(); await sirve("VIEJO"); $p("#cat-q").teclea("bri"); $p("#acc-nombre").value = "Ana"; $p("#acc-crear").pasa("click"); await espera();
const x = abiertos().find((y) => y.ruta === "/admin/usuarios"); x.listo = true; await x.contesta({ nombre: "Ana", codigo: "ABCD-1234", codigo_caduca_en: null });
const yaEsta = ve("ABCD-1234"); await sirve("VIEJO"); min(740); await vuelve(); await sirve("NUEVO");
return [yaEsta, ve("ABCD-1234"), ve("NUEVO"), $p("#cat-q").value, $p('[data-tipo="recalcular"]').oyen.click.length];""")
    assert r == [True, True, True, "bri", 1]


# ------------------------------------------------------------------ 5 · lo que no se repinta conserva su edad
@pytest.mark.parametrize("escrito", ["Ana", ""])
def test_accesos_con_el_campo_a_medias_no_pasa_por_reciente(escrito):
    """De un día a otro: la lista se pone al día alrededor del campo, y arriba va la edad de la lista que se ve."""
    r = corre("datos", """await va(); await sirve("VIEJO"); const q = $p("#acc-nombre"); q.teclea(%s); seVa(); min(740); await vuelve();
const mira = () => [$p("#acc-panel").textContent.includes("VIEJO"), $p("#acc-panel").textContent.includes("NUEVO"), edad().match(/hace \\d+ \\w+/)[0]];
const antes = mira(); await sirve("NUEVO", 8, "/estado"); const aMedias = mira(); await sirve("NUEVO", 8);
return { antes, aMedias, luego: mira(), campo: [$p("#acc-nombre") === q, q.value, document.activeElement === q], ordenes: $p("#acc-crear").oyen.click.length };""" % json.dumps(escrito))
    assert r == {"antes": [True, False, "hace 12 h"], "aMedias": [True, False, "hace 12 h"], "luego": [False, True, "hace 0 min"],
                 "campo": [True, escrito, True], "ordenes": 1}


def test_accesos_tres_horas_a_la_vista_con_el_campo_a_medias():
    r = corre("datos", """await va(); await sirve("T0x"); const q = $p("#acc-nombre"); q.teclea("Ana"); const mal = []; let vieja = 0;
for (let i = 1; i <= 180; i++) {
  min(1); await tic(); await sirve(`T${i}x`);
  const lista = i - Number($p("#acc-panel").textContent.match(/T(\\d+)x/)[1]), dice = Number(edad().match(/hace (\\d+) min/)[1]);
  vieja = Math.max(vieja, lista); if (dice < lista) mal.push([i, lista, dice]);
}
return { mal, vieja, campo: [$p("#acc-nombre") === q, q.value, document.activeElement === q] };""")
    assert r["mal"] == [] and r["vieja"] <= 5 and r["campo"] == [True, "Ana", True]


CON_BLOQUE_FIJO = ["datos", "cuotas", "nfl", "nba", "tenis"]                      # las pantallas con algo que se queda en la página al repintar


@pytest.mark.parametrize("nombre", CON_BLOQUE_FIJO)
@pytest.mark.parametrize("otra_vez", [False, True])
def test_un_panel_que_no_se_deja_repintar_conserva_su_edad(nombre, otra_vez):
    """En cualquier pantalla: si `pinta` dice que ahora no, lo que sigue a la vista cuenta con la edad que tiene, se vuelva a montar o no."""
    r = corre(nombre, """let deja = true; const panel = () => pieza($("#vista").querySelector("[data-fijo]"), ["/costo/panel"], () => deja && undefined);
await va(); await sirve("VIEJO"); panel(); await sirve("VIEJO"); deja = false;
const pon0 = pon; if (datos.otra) pon = (html, rs, monta) => pon0(html, rs, (v) => { if (monta) monta(v); panel(); });
seVa(); min(740); await vuelve(); await sirve("NUEVO", 8); const no = [ve("NUEVO"), edad(), cabecera()];
deja = true; await tic(); return { no, si: edad(), cuantas: S.pintado.piezas.filter((x) => x.rutas.includes("/costo/panel")).length };""".replace("datos.otra", json.dumps(otra_vez)))
    assert r["no"][0] and "hace 12 h" in r["no"][1] and r["no"][2].endswith("Cuotas: hace 12 h")
    assert "hace 0 min" in r["si"] and r["cuantas"] == 1


def test_con_una_confirmacion_pendiente_nada_cambia_y_arriba_va_su_edad():
    r = corre("datos", """await va(); await sirve("VIEJO"); await toca('[data-cod="1"]'); seVa(); min(740); await vuelve(); await sirve("NUEVO", 8);
return [$p('[data-cod="1"]').textContent, $p("#acc-panel").textContent.includes("VIEJO"), edad(), cabecera().endsWith("hace 12 h")];""")
    assert r == ["Sí, cambiarlo", True, "Datos de esta pantalla: hace 12 h.", True]


@pytest.mark.parametrize("nombre, campo", [("diario", "#f-liga"), ("tenis", "#f-ttorneo")])
def test_la_lista_con_el_foco_tambien_se_pone_al_dia(nombre, campo):
    r = corre(nombre, """datos.rutas["/panel/"].resumen.nombres_liga = { EPL: "Liga MARCA" }; datos.rutas["/tenis/semana"].partidos[0].torneo = "Copa MARCA";
S.cache = {}; S.pintado = null; await va(); await sirve("VIEJO"); const f = $p(%s); f.focus(); min(740); await vuelve(); await sirve("NUEVO");
return [f === $p(%s), document.activeElement === f, f.textContent.includes("NUEVO"), f.textContent.includes("VIEJO"), f.value, edad()];""" % ((json.dumps(campo),) * 2))
    assert r == [True, True, True, False, "", "Datos de esta pantalla: hace 0 min."]


# ------------------------------------------------------------------ 6 · un código recién creado
CREAR = """await va(); await sirve("VIEJO"); const q = $p("#acc-nombre"); q.teclea("Ana"); $p("#acc-crear").pasa("click"); await espera();
const alta = pedidos.filter((x) => x.ruta === "/admin/usuarios").at(-1); alta.listo = true; min(1);
const llega = () => alta.contesta({ nombre: "Ana", codigo: "ABCD-1234", codigo_caduca_en: null });
"""


@pytest.mark.parametrize("otro", ["Beto", "Ana", ""])
def test_el_nombre_escrito_mientras_se_crea_un_codigo_no_se_borra(otro):
    """«Ana» ya se mandó: se limpia. Otro nombre se queda, con su foco, y el código también, aunque lleguen las listas."""
    r = corre("datos", CREAR + """q.teclea(%s); min(6); await tic(); await sirve("OTRO"); const enCamino = $p("#acc-crear").disabled; min(1); await llega(); const ya = [ve("ABCD-1234"), $p("#acc-nombre").value];
await sirve("NUEVO"); return { enCamino, ya, luego: [ve("ABCD-1234"), $p("#acc-nombre") === q, q.value, document.activeElement === q, $p("#acc-panel").textContent.includes("NUEVO")],
  boton: [$p("#acc-crear").disabled, $p("#acc-crear").oyen.click.length] };""" % json.dumps(otro))
    queda = "" if otro == "Ana" else otro
    assert r == {"enCamino": True, "ya": [True, queda], "luego": [True, True, queda, True, True], "boton": [False, 1]}


def test_si_no_se_puede_crear_el_codigo_el_motivo_y_el_nombre_se_quedan():
    r = corre("datos", CREAR + """await alta.contesta({ detail: "Ese nombre ya existe" }, 409); min(6); await tic(); await sirve("NUEVO");
const error = [$p("#acc-err").textContent, q.value, $p("#acc-crear").disabled, $p("#acc-panel").textContent.includes("NUEVO")];
$p("#acc-crear").pasa("click"); await espera(); const dos = pedidos.at(-1); dos.listo = true; await dos.contesta({ nombre: "Ana", codigo: "EFGH-5678", codigo_caduca_en: null });
return { error, luego: [$p("#acc-err").textContent, q.value, ve("EFGH-5678")] };""")
    assert r == {"error": ["Ese nombre ya existe", "Ana", False, True], "luego": ["", "", True]}


def test_el_codigo_se_borra_al_cambiar_de_pantalla():
    r = corre("datos", CREAR + """await llega(); await sirve("VIEJO"); const visto = ve("ABCD-1234"); await otra(); await sirve("VIEJO"); await va(); await sirve("VIEJO");
return [visto, ve("ABCD-1234"), ve("Nombre") || Boolean($p("#acc-nombre"))];""")
    assert r == [True, False, True]


def test_el_codigo_se_ve_aunque_al_volver_haya_una_confirmacion_pendiente():
    r = corre("datos", CREAR + """await otra(); await sirve("VIEJO"); await va(); await sirve("VIEJO"); $p("#acc-err").textContent = "x"; await toca('[data-cod="1"]'); await llega();
return [ve("ABCD-1234"), $p("#acc-err").textContent];""")
    assert r == [True, ""]


def test_el_codigo_que_llega_estando_en_otra_pantalla_se_ve_al_volver_una_vez():
    r = corre("datos", CREAR + """await otra(); await sirve("VIEJO"); await llega(); await sirve("VIEJO"); const afuera = ve("ABCD-1234");
await va(); await sirve("VIEJO"); const alVolver = ve("ABCD-1234"); await otra(); await va(); await sirve("VIEJO"); return [afuera, alVolver, ve("ABCD-1234")];""")
    assert r == [False, True, False]


# ------------------------------------------------------------------ 7 · lo que contesta el servidor después de cerrar la sesión
TARDE = {                                                                         # qué se pidió antes de salir, y lo que contesta
    "crear_codigo": ("datos", """$p("#acc-nombre").teclea("Ana"); $p("#acc-crear").pasa("click");""", {"nombre": "Ana", "codigo": "ABCD-1234"}),
    "codigo_nuevo": ("datos", """await toca('[data-cod="1"]'); $p('[data-cod="1"]').pasa("click");""", {"nombre": "Ana", "codigo": "ABCD-1234"}),
    "bloquear": ("datos", """$p('[data-bloq="1"]').pasa("click");""", {"ok": True}),
    "actualizar": ("datos", """$p('[data-tipo="recalcular"]').pasa("click");""", {"ejecucion_id": 7}),
    "competiciones": ("datos", """$p("#comp-rev").pasa("click");""", {}),
    "nfl": ("nfl", """$p("#nfl-act").pasa("click");""", {}),
    "captura": ("cuotas", """$p("#cuotas-texto").teclea("Uno - Dos 2.10"); $p("#c-guardar").pasa("click");""", {"guardadas": 1, "lineas": []}),
    "lista": ("diario", "min(6); await tic();", {}),
}


@pytest.mark.parametrize("caso", list(TARDE))
@pytest.mark.parametrize("estado", [200, 401, 403, 500, 0])                       # 0: se cortó la red
@pytest.mark.parametrize("entra_otro", [False, True])
def test_lo_que_llega_despues_de_cerrar_sesion_no_hace_nada(caso, estado, entra_otro):
    nombre, hace, cuerpo = TARDE[caso]
    cuerpo = cuerpo if estado == 200 else {"detail": "TARDE", "sesion": "cerrada"}
    r = corre(nombre, """await va(); await sirve("VIEJO"); const n = pedidos.length; %s await espera(); const tarde = pedidos.slice(n); tarde.forEach((x) => { x.listo = true; });
const antes = S.cache; cerrarSesion(); localStorage.setItem("golmodel.token", "admin.otro"); if (%s) { entrar(); await espera(); await sirve("NUEVO"); }
const foto = () => [$p("#login").hidden, $p("#app").hidden, $p("#login-error").textContent, localStorage.getItem("golmodel.token"), pedidos.length, S.cambio, S.codigo, S.cache === antes, $p("#vista").textContent].join("|");
const como = foto(); for (const x of tarde) await (%d ? x.contesta(%s, %d) : x.seCorta()); await espera(); return [tarde.length > 0, como, foto()];""" % (hace, json.dumps(entra_otro), estado, json.dumps(cuerpo), estado))
    assert r[0] and r[1] == r[2]


def test_una_actualizacion_en_curso_no_dice_que_la_sesion_vencio_despues_de_salir():
    """Se sale mientras la app espera para volver a preguntar: la pregunta que sigue ya no lleva sesión."""
    r = corre("datos", """await va(); await sirve("VIEJO"); $p('[data-tipo="recalcular"]').pasa("click"); await espera(); const x = pedidos.at(-1); x.listo = true; await x.contesta({ ejecucion_id: 7 });
cerrarSesion(); venceElReloj(); await espera(); for (const y of abiertos()) { y.listo = true; await y.contesta({ detail: "x" }, 401); } await espera();
return [$p("#login").hidden, $p("#login-error").textContent];""")
    assert r == [False, ""]


# ------------------------------------------------------------------ la edad se cuenta bien
@pytest.mark.parametrize("nombre", [n for n in PANTALLAS if n != "datos"])      # Datos usa lo que ya pidió el encabezado
def test_la_edad_cuenta_desde_que_se_pidio(nombre):
    """Lo que contesta el servidor ya tiene los minutos que tardó en llegar."""
    r = corre(nombre, """S.cache = {}; await va(); min(2); await sirve("NUEVO"); return [ve("NUEVO"), edad()];""")
    assert r[0] and "hace 2 min" in r[1]


def test_la_edad_es_la_del_dato_mas_viejo():
    r = corre("diario", """S.rango = 1; S.cache = {}; ir("diario"); await sirve("VIEJO"); min(3); await toca('[data-rango="3"]'); await sirve("NUEVO");
return [ve("VIEJO"), ve("NUEVO"), edad()];""")
    assert r == [True, True, "Datos de esta pantalla: hace 3 min."]


@cada_pantalla
def test_con_el_reloj_hacia_atras_lo_guardado_no_se_da_por_reciente(nombre):
    r = corre(nombre, """await va(); await sirve("VIEJO"); const n = cuantos(datos.ruta); min(-600); await tic(); const pide = cuantos(datos.ruta) > n;
await sirve("NUEVO"); return [pide, ve("NUEVO")];""")
    assert r == [True, True]


def test_al_terminar_una_actualizacion_se_pide_todo_de_nuevo_sin_borrar():
    r = corre("nfl", """await va(); await sirve("VIEJO"); min(1); $p("#nfl-act").pasa("click"); await espera(); await sirve("VIEJO", 5, "/nfl/actualizar"); const b = $p("#nfl-act").disabled;
venceElReloj(); await espera(); const x = abiertos().at(-1); x.listo = true; await x.contesta({ actualizacion: { estado: "ok" } }); const sigue = [blanco(), ve("VIEJO")];
await sirve("NUEVO"); return { b, sigue, luego: [ve("NUEVO"), ve("VIEJO"), $p("#nfl-act").disabled] };""")
    assert r == {"b": True, "sigue": [False, True], "luego": [True, False, False]}
