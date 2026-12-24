"""Lo que pinta `web/app.js`, corrido en Node sin navegador (`tests/pwa_sin_navegador.js`): los montos, el momio que teclea la persona y las cuotas justas.

Necesita Node, que ya viene en las máquinas del CI. En otra sin él se omite; en el CI, falla."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from golmodel.casas import perfil_activo
from golmodel.servicios import boleto
from golmodel.servicios import parlays_usuario as pu

RAIZ = Path(__file__).resolve().parents[1]
NODE = shutil.which("node") or shutil.which("node", path="/usr/local/bin:/opt/homebrew/bin")


def app(guion: str, **datos):
    """Lo que devuelve `guion` (el cuerpo de una función asíncrona de JavaScript) dentro de la app."""
    if NODE is None:
        assert not os.environ.get("CI"), "el CI tiene que correr estas pruebas y no encuentra Node"
        pytest.skip("Node no disponible")
    entrada = {"app": (RAIZ / "web/app.js").read_text(encoding="utf-8"), "guion": guion, "datos": datos}
    r = subprocess.run([NODE, str(RAIZ / "tests/pwa_sin_navegador.js")], input=json.dumps(entrada), capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout)


def vista(funcion: str, respuesta: dict) -> str:
    """El HTML de una vista que pide un solo dato a la API."""
    return app(f"const v = {funcion}(); await pedidos[0].contesta(datos.r); return (await v).html;", r=respuesta)


# ------------------------------------------------------------------ el dinero de un boleto
def _boleto(p: float = 0.512, n: int = 3) -> dict:
    """Un boleto como lo manda `/parlays_usuario`."""
    pierna = {"partido_id": 1, "dia_texto": "sáb 14/11", "hora": "15:00", "inicio": "2026-11-14T15:00:00-06:00", "liga": "Premier", "partido": "Local vs Visita",
              "tipo": "ganador", "jugada": "Gana Local", "detalle": "", "p": 0.8, "cuota_justa": 1.25, "cuota_min": 1.3978, "cuota_min_mostrar": 1.40, "momio_min": -250}
    return {"titulo": "Opción A", "n": n, "p": p, "uno_de_cada": 1 / p, "piernas": [pierna] * n, **pu.numeros_de_dinero(p, "Caliente", perfil_activo())}


TECLEA = """const x = datos.x, t = tarjeta({ ".dtk-monto": datos.monto });
const vuelve = montarPago(t, x);
const teclea = (s) => { t.escribe(".dtk-momio", s); venceElReloj(); };
const pinta = () => ({ gana: t.dice(".dtk-gan"), justo: t.dice(".dtk-justo"), nota: t.dice(".dtk-res"), clase: t.clase(".dtk-res") });
"""


@pytest.mark.parametrize("monto, momio, cobra, gana", [
    ("100", "4.00", "$372.00", "$272.00"),                      # paga 400, retiene 28
    ("100", "+300", "$372.00", "$272.00"),
    ("100", "−200", "$139.50", "$39.50"),
    ("33.33", "2.15", "$66.64", "$33.31"),                      # 33.33 · 2.15 · 0.93 = 66.643335
    ("1000", "12.5", "$11,625.00", "$10,625.00"),
    ("100", "1.05", "$97.65", "-$2.35"),                        # ni ganando se recupera lo apostado
], ids=["decimal", "americano", "americano_negativo", "centavos", "miles", "pierde_ganando"])
def test_los_montos_de_la_app_son_los_de_la_api(monto, momio, cobra, gana):
    pago = pu.pago_de_la_casa(momio, 0.512)
    r = app(TECLEA + "teclea(datos.momio); await pedidos[0].contesta(datos.pago); return pinta();", x=_boleto(), monto=monto, momio=momio, pago=pago)
    assert r["gana"] == gana and f"cobrarías {cobra}, con tu entrada incluida y después de impuestos" in r["nota"]
    en_pesos = lambda x: float(re.sub(r"[$,]", "", x))                               # noqa: E731
    assert en_pesos(gana) == pytest.approx(float(monto) * pago["ganancia_por_unidad"], abs=0.005) and en_pesos(cobra) == pytest.approx(en_pesos(gana) + float(monto))


def test_sin_el_momio_de_la_casa_no_hay_ganancia():
    r = app(TECLEA + "return { ...pinta(), pedidos: pedidos.length };", x=_boleto(), monto="100")
    assert r["gana"] == "—" and "Caliente" in r["nota"] and r["pedidos"] == 0
    assert r["justo"] == "$181.64"                                                   # 100 · 1.953125 · 0.93: aparte y con un solo impuesto


def test_al_teclear_se_borra_la_ganancia_anterior():
    """Mientras no llega el pago del momio nuevo no queda a la vista el del anterior."""
    r = app(TECLEA + """teclea("4.00"); await pedidos[0].contesta(datos.pago);
        const antes = pinta(); t.escribe(".dtk-momio", "4.0"); return [antes, pinta()];""", x=_boleto(), monto="100", pago=pu.pago_de_la_casa("4.00", 0.512))
    assert [x["gana"] for x in r] == ["$272.00", "—"] and "Escribe el momio" in r[1]["nota"]


def test_una_respuesta_tardia_no_pisa_a_la_nueva():
    r = app(TECLEA + """teclea("4.00"); teclea("9.00");
        await pedidos[1].contesta(datos.nueva); const nueva = pinta(); await pedidos[0].contesta(datos.vieja);
        return { nueva, despues: pinta(), rutas: pedidos.map((x) => x.ruta) };""",
            x=_boleto(), monto="100", vieja=pu.pago_de_la_casa("4.00", 0.512), nueva=pu.pago_de_la_casa("9.00", 0.512))
    assert [x.split("&")[0] for x in r["rutas"]] == ["/pago_boleto?momio=4.00", "/pago_boleto?momio=9.00"]
    assert r["nueva"]["gana"] == "$737.00" and r["despues"] == r["nueva"]


def test_una_respuesta_de_un_momio_ya_borrado_no_se_pinta():
    r = app(TECLEA + 'teclea("4.00"); teclea(""); await pedidos[0].contesta(datos.pago); return pinta();', x=_boleto(), monto="100", pago=pu.pago_de_la_casa("4.00", 0.512))
    assert r["gana"] == "—"


def test_un_momio_que_no_se_entiende_dice_por_que_y_no_da_ganancia():
    r = app(TECLEA + 'teclea("300"); await pedidos[0].contesta({ detail: "Escribe el momio: 4.00 o +300." }, 422); return pinta();', x=_boleto(), monto="100")
    assert r["gana"] == "—" and "+300" in r["nota"] and "no" in r["clase"].split()


def test_la_ganancia_sigue_al_monto_sin_preguntar_otra_vez():
    r = app(TECLEA + """teclea("4.00"); await pedidos[0].contesta(datos.pago); const salen = [];
        for (const m of ["50", "", "-5"]) { t.escribe(".dtk-monto", m); vuelve(); salen.push(pinta().gana); }
        return { salen, pedidos: pedidos.length };""", x=_boleto(), monto="100", pago=pu.pago_de_la_casa("4.00", 0.512))
    assert r == {"salen": ["$136.00", "—", "—"], "pedidos": 1}


def test_cada_boleto_dice_lo_minimo_que_tiene_que_pagar():
    """El mínimo del boleto completo, el que manda el servidor: 1 / (0.512 · 0.93) = 2.1001, hacia arriba."""
    html = app("return htmlParlay(datos.x);", x=_boleto())
    assert 'Solo conviene si el boleto paga ≥ 2.11 <small class="meta">(+111)</small>' in html
    assert "<span>Momio justo (no es lo que paga tu casa)</span><b>1.95x</b>" in html and "Momio que te da Caliente" in html
    assert "<span>Ganancia neta</span> " in html


def test_cada_pierna_rotula_su_momio_justo():
    html = app("return htmlPiernaDraftea(datos.x);", x=_boleto()["piernas"][0])
    assert '<span class="dtk-x">justo 1.25x</span>' in html and 'mete si paga ≥ 1.40 <small class="meta">(−250)</small>' in html


def test_la_cabecera_avisa_cuando_ningun_boleto_recupera_lo_apostado():
    datos = {"que_meter": [_boleto()], "piernas_disponibles": 3, "dias": ["2026-11-14"], "nota": "", "aviso_pago": pu._aviso_de_pago([_boleto()])}
    pinta = "return htmlSeccionParlays(datos.d, 'que_meter', '');"
    html = app(pinta, d=datos)
    assert datos["aviso_pago"] and html.index(datos["aviso_pago"]) < html.index('class="dtk"')
    assert "aviso-prov" not in app(pinta, d={**datos, "aviso_pago": None})


def test_las_minimas_del_boleto_leido_se_pintan_hacia_arriba():
    """1 / (0.5109 · 0.93) = 2.1047: a 2.10 ya se pierde, así que se lee 2.11, igual que en Parlays. Llegan hechas del servidor."""
    fila = {"partido": "Uno vs Dos", "p_mostrar": 0.5109, "selecciones": ["1X2:1", "OU:1.5:over"]}
    _, completo = boleto._bloque_independiente([(fila, None)], None, None, perfil=perfil_activo())
    conjunta = {"n_partidos": 1, "p_media": 0.6, "p_conservadora": 0.37, "p_independencia": 0.6, "cuota_justa_conservadora": 2.9061, "cuota_min_mostrar": 2.91}
    a = {"piernas": [], "avisos": [], "completo": completo, "conjunta": conjunta}
    kpi = lambda html, rotulo: re.search(rf'<div class="v">([^<]*)</div><div class="l">{re.escape(rotulo)}</div>', html)[1]              # noqa: E731
    rotulos = ("Cuota mín. con impuestos", "Cuota mín. conserv. con impuestos")
    html = app("return htmlBoletoResultado(datos.a);", a=a)
    assert completo["cuota_justa"] == pytest.approx(2.1047, abs=1e-4) and [kpi(html, r) for r in rotulos] == ["2.11", "2.91"]
    viejo = {**a, **{k: {n: v for n, v in a[k].items() if n != "cuota_min_mostrar"} for k in ("completo", "conjunta")}}
    assert [kpi(app("return htmlBoletoResultado(datos.a);", a=viejo), r) for r in rotulos] == ["—", "—"]                 # el servidor anterior no la manda


@pytest.mark.parametrize("x, texto", [(-6.07, "-$6.07"), (6.07, "$6.07"), (0, "$0.00"), (-0.001, "$0.00"), (-1234.5, "-$1,234.50"), (1234567.891, "$1,234,567.89")])
def test_un_monto_negativo_lleva_el_signo_antes_del_peso(x, texto):
    assert app("return pesos(datos.x);", x=x) == texto


# ------------------------------------------------------------------ las cuotas justas llegan hechas
# En cada respuesta la cuota justa NO es 1/p, a propósito: así se ve si la pantalla la pinta o la calcula.
CORNERS = {"local": "L", "visitante": "V", "avisos": [], "tarjetas": None,
           "corners": {"esperados_local": 5, "esperados_visitante": 4, "esperados_total": 9, "local": [], "visitante": [],
                       "total": [{"linea": 8.5, "mas": 0.5, "menos": 0.5, "cuota_justa_mas": 7.11}]},
           "jugadores": [{"nombre": "J", "lado": "local", "titularidad": 0.9, "p_anota": 0.5, "cuota_justa_anota": 7.22, "tiros_arco": None}]}
NBA = {"nota": "", "juegos": [{"id": "1", "estado": "programado", "dia_texto": "vie 20/11", "hora": "18:00", "local": {"nombre": "Halcones", "abrev": "ATL"},
       "visitante": {"nombre": "Abejas", "abrev": "CHA"}, "linea": {"spread_local": -7.5, "total": 218.5, "ml_local": 1.36, "ml_visitante": 3.27},
       "favorito": {"nombre": "Halcones", "p": 0.5}, "recomendadas": [{"tipo": "ml", "jugada": "Gana Halcones", "p": 0.5, "cuota_justa": 7.55}],
       "prob": {"gana_local": 0.5, "gana_visitante": 0.5, "margen_esperado": 7.5, "ml_mercado_local": 0.7, "cuota_justa_local": 7.33, "cuota_justa_visitante": 7.44}}]}
_TRAMO = {"gana_local": 0.5, "gana_visitante": 0.5, "x12": {"local": 0.4, "empate": 0.2, "visitante": 0.4}, "spreads_local": [], "totales": [], "total_esperado": 24}
NFL = {"aviso": "", "n_juegos_historico": 9, "sigma_margen": 13, "sigma_total": 13, "nombres": {}, "juegos": [
    {"semana": 12, "inicio": None, "local": "KC", "visitante": "BUF", "local_nombre": "Jefes", "visitante_nombre": "Bisontes",
     "modelo": {"mu_margen": 3, "margen_elo": 3, "margen_epa": None, "mu_total": 48},
     "mercados": [{"mercado": "Moneyline", "seleccion": "local", "linea": None, "p_modelo": 0.5, "p_push": 0, "p_final": 0.5, "cuota_justa": 7.66, "valor": False}],
     "derivados": {"equipos": {k: {"esperado": 24, "lineas": []} for k in ("local", "visitante")}, "1T": _TRAMO, "par_impar": {"impar": 0.53, "par": 0.47}},
     "recomendadas": [{"tipo": "equipo_total", "jugada": "Jefes: más de 17.5 puntos", "p": 0.5, "cuota_justa": 7.77}]}]}
TENIS = {"aviso": "", "n_historico": 9, "partidos": [
    {"id": "e1", "tour": "atp", "torneo": "Finales", "categoria": "ATP", "superficie": "Hard", "best_of": 3, "inicio": "2026-11-19T13:00:00-06:00",
     "jugador1": "Uno", "jugador2": "Dos", "elo1": 1, "elo2": 1, "partidos1": 90, "partidos2": 90, "p_modelo": 0.5, "p_mercado": 0.5, "p_final": 0.5, "cuota1": 1.7,
     "cuota2": 2.2, "casa": "pinnacle", "modelo_confiable": True, "fuente": "", "cuota_justa1": 7.88, "cuota_justa2": 1.12, "momio_americano1": 999, "momio_americano2": -888}]}


def _sin_dinero(x):
    """La misma respuesta sin los campos nuevos: la del servidor anterior, mientras termina un despliegue."""
    if isinstance(x, dict):
        return {k: _sin_dinero(v) for k, v in x.items() if not re.match(r"cuota_justa|momio_americano", k)}
    return [_sin_dinero(v) for v in x] if isinstance(x, list) else x


@pytest.mark.parametrize("funcion, respuesta, textos", [
    ("htmlMercadosExt", CORNERS, ["justa 7.11<", "(justa 7.22)"]),
    ("vNba", NBA, ["<td>7.33</td>", "<td>7.44</td>", "cuota justa 7.55<"]),
    ("vNfl", NFL, ["justa 7.66<", "cuota justa 7.77<"]),
    ("vTenis", TENIS, ['justa 7.88 <small class="meta">(+999)</small>', 'justa 1.12 <small class="meta">(−888)</small>']),
], ids=["corners_y_jugadores", "nba", "nfl", "tenis"])
def test_la_cuota_justa_se_pinta_como_llega(funcion, respuesta, textos):
    pinta = (lambda r: app("return htmlMercadosExt(datos.r);", r=r)) if funcion == "htmlMercadosExt" else (lambda r: vista(funcion, r))
    html = pinta(respuesta)
    assert [t for t in textos if t not in html] == []
    assert not re.search(r"justa 2\.00|<td>2\.00</td>|\+100\b", html)                 # la que saldría de 1/p
    anterior = pinta(_sin_dinero(respuesta))
    assert "justa —" in anterior or "<td>—</td>" in anterior
    assert not re.search(r"NaN|undefined|Infinity|7\.\d\d", anterior)


# ------------------------------------------------------------------ córners y tarjetas van rotulados
def _tarjeta(clave: str) -> dict:
    return {"clave": clave, "titulo": clave, "pick": "Más de 3.5", "p": 0.72, "nivel": "MEDIA", "cuota_min_mostrar": 1.62, "momio_min": -161,
            "origen_texto": "modelo propio"}


def _partido(liga: str = "EPL", *claves: str) -> dict:
    return {"partido_id": 1, "liga": liga, "local": "Local", "visitante": "Visita", "hora": "15:00", "estado": "programado", "prediccion": True, "fuente": "",
            "confianza": 6, "gana": {"favorito": "Local", "rival": "Visita", "p": 0.5, "empate": 0.3, "margen": 0.3, "lado": "local"},
            "primer_gol": {"equipo": "Local", "p": 0.5}, "otro_anota": {"equipo": "Visita", "p": 0.6}, "mercados": [_tarjeta(c) for c in claves]}


def test_el_diario_y_el_ranking_rotulan_corners_y_tarjetas():
    for clave, veces in (("corners", 1), ("tarjetas", 1), ("mas15", 0)):
        html = app("return tarjetaDiario(datos.p, {});", p=_partido("EPL", clave))
        assert html.count("provisional") == veces and "CUOTA MÍN. 1.62×" in html and "Portugal" not in html          # la cuota mínima se conserva
        fila = app("S.rkMercado = datos.k; return rankingFutbol([datos.p], {});", k=clave, p=_partido("EPL", clave)).split("rk-pie")[0]
        assert ("provisional" in fila) is bool(veces)


def test_las_tarjetas_de_portugal_se_rotulan_aparte():
    diario = "return tarjetaDiario(datos.p, {});"
    assert "en Portugal acierta menos" in app(diario, p=_partido("POR", "tarjetas")) and "en Portugal" not in app(diario, p=_partido("POR", "corners"))
    ranking = "S.rkMercado = 'tarjetas'; return rankingFutbol([datos.p], {});"
    assert "en Portugal acierta menos" in app(ranking, p=_partido("POR", "tarjetas"))


def test_el_detalle_de_corners_y_jugadores_va_rotulado():
    html = app("return htmlMercadosExt(datos.r);", r=CORNERS)
    assert html.count("Provisional") == 1
    assert "rovisional" not in app("return htmlMercadosExt(datos.r);", r={**CORNERS, "corners": None, "jugadores": [], "avisos": ["Córners: la fuente no publica esta liga."]})


def test_el_boleto_dice_que_pierna_es_provisional():
    x = _boleto()
    x["piernas"] = [{**x["piernas"][0], "provisional": "provisional: <x>", "alternativas": [{"jugada": "Córners: Más de 8.5", "p": 0.7, "provisional": "provisional: y"}]},
                    {**x["piernas"][0], "provisional": None, "alternativas": [{"jugada": "Más de 1.5", "p": 0.7}]}]
    html = app("return htmlParlay(datos.x);", x=x)
    assert html.count("provisional: &lt;x&gt;") == 1 and html.count("provisional") == 2 and html.count("mete si paga") == 2


def test_la_pestana_de_boletos_dice_que_trae_corners_y_tarjetas():
    html = vista("vBoletos", {"boletos": [], "piernas_disponibles": 0, "nota": "", "dias": []})
    assert "córners y tarjetas" in html and "provisionales" in html
