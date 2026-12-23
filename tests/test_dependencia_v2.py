"""Pruebas de motor/dependencia_v2.py: la incertidumbre ensancha, no mueve el nivel; «dependencia» es solo lo que comparten las piernas.

Propiedad central: a más incertidumbre, la p conservadora baja o queda igual, y nunca pasa de la p de decisión. Vale en la pierna, la conjunta, el ticket y la
soñadora; el boleto se prueba en tests/test_boleto_analizar.py."""
import dataclasses
import itertools
import time

import numpy as np
import pytest

from golmodel.modelos.incertidumbre import FactorSamplerJerarquico
from golmodel.modelos.mercados import APTAS_PARLAY
from golmodel.motor import dependencia as dep
from golmodel.motor import dependencia_v2 as dv2
from golmodel.motor import sonadoras as sn
from tests.test_tickets import AHORA, _cand, _cfg, _run, _version

CFG = {"dependencia": {"n_draws": 20000, "percentil_conservador": 0.25, "ic": [0.025, 0.975]}}
CFG_4K = {"dependencia": {**CFG["dependencia"], "n_draws": 4000}}
SIN_FACTORES = FactorSamplerJerarquico(sigma_g=0.0, sigma_liga=0.0)
CON_FACTORES = FactorSamplerJerarquico(sigma_g=0.1, sigma_liga={"EPL": 0.2, "SA": 0.1})
TAUS = (0.0, 0.02, 0.1, 0.3, 0.65, 1.0)                                    # hasta `tau_max`
LAMBDAS = ((0.3, 0.3), (0.9, 0.7), (1.1, 0.9), (1.5, 1.1), (1.7, 1.0), (1.4, 1.4), (2.4, 0.55), (3.3, 0.35), (0.4, 2.6), (3.0, 1.6), (2.6, 2.2), (4.0, 3.0))
MERCADOS = [(s,) for s in sorted(APTAS_PARLAY)] + [("OU:1.5:over", "OU:3.5:under"), ("1X2:1", "OU:2.5:over"), ("DC:1X", "OU:3.5:under"), ("BTTS:si", "OU:3.5:under")]


def _pierna(i, sels, lam=(1.6, 1.1), tau=0.0, liga="EPL"):
    t = tau if isinstance(tau, tuple) else (tau, tau)
    return dep.Pierna(i, liga, *lam, -0.05, tuple(sels), *t)


def _p(sels, lam):
    return float(dep._p_pierna_vec(np.array([lam[0]]), np.array([lam[1]]), -0.05, dep._mascara_pierna(sels))[0])


# ------------------------------------------------------------------ la cota y la incertidumbre

@pytest.mark.parametrize("sampler", [SIN_FACTORES, CON_FACTORES], ids=["sin_factores", "con_factores"])
@pytest.mark.parametrize("sels", MERCADOS, ids="+".join)
def test_la_cota_de_la_pierna_baja_con_cada_tau_y_no_pasa_de_su_p(sels, sampler):
    f = dep.factores_compartidos(sampler, ["EPL"], 1000, 5)
    probadas = 0
    for lam in LAMBDAS:
        p = _p(sels, lam)
        if not 0.02 <= p <= 0.98:
            continue
        probadas += 1
        cota, media = {}, {}
        for t in itertools.product(TAUS, TAUS):
            pierna = _pierna(3, sels, lam, t)
            arr, p_ind = dv2.p_pierna_sorteos(pierna, f, 5)
            cota[t], media[t] = dv2.cota(pierna, arr, p_ind, 0.25), dv2.resumir_conjunta([arr], [p_ind], CFG, 5).p_media
        assert set(media.values()) == {p} and max(cota.values()) <= p + 1e-12                    # la p de decisión no se mueve, y la cota no la pasa
        de_hoy = float(np.quantile(dep.p_pierna_sorteos(_pierna(3, sels, lam), f, 5)[0], 0.25))
        assert cota[0.0, 0.0] == pytest.approx(min(de_hoy, p), rel=1e-12)
        for (a, b), c in cota.items():                                                   # sube un solo τ, el del local o el del visitante
            siguientes = [t for t in ((TAUS[min(TAUS.index(a) + 1, 5)], b), (a, TAUS[min(TAUS.index(b) + 1, 5)])) if t != (a, b)]
            assert all(cota[t] <= c + 1e-12 for t in siguientes), (lam, a, b)
        assert cota[1.0, 1.0] < p - 0.005                                                # y de verdad baja
    assert probadas >= 3


@pytest.mark.parametrize("sampler", [SIN_FACTORES, CON_FACTORES], ids=["sin_factores", "con_factores"])
def test_la_cota_de_la_conjunta_baja_con_cada_tau_y_no_pasa_de_su_media(sampler):
    rng = np.random.default_rng(4)
    for _ in range(40):
        piernas = []
        while len(piernas) < rng.integers(2, 7):
            sels, lam = MERCADOS[rng.integers(len(MERCADOS))], LAMBDAS[rng.integers(len(LAMBDAS))]
            if 0.02 <= _p(sels, lam) <= 0.98:
                piernas.append(_pierna(len(piernas) + 1, sels, lam, tuple(rng.uniform(0.05, 0.4, 2)), ("EPL", "SA")[rng.integers(2)]))

        def conjunta(ps):
            return dv2.probabilidad_conjunta(ps, sampler, CFG_4K, semilla=9)
        rs = [conjunta([dataclasses.replace(x, tau_local=x.tau_local * k, tau_visit=x.tau_visit * k) for x in piernas]) for k in (0.0, 0.5, 1.0, 2.5)]
        for x in range(len(piernas)):                                                    # una sola pierna con menos historial
            assert conjunta([dataclasses.replace(q, tau_visit=1.0) if i == x else q for i, q in enumerate(piernas)]).p_conservadora <= rs[2].p_conservadora * 1.0001
        assert len({r.p_media for r in rs}) == 1
        assert all(b.p_conservadora <= a.p_conservadora * 1.0001 for a, b in zip(rs, rs[1:])) and all(r.p_conservadora <= r.p_media for r in rs)


def test_con_menos_historial_el_ticket_no_mejora():
    """Dos «local o empate» muy probables. Con historial largo hay ticket; al bajar el de uno de ellos la cota baja, y sin historial suficiente no lo hay."""
    cfg, v = dv2.en_activo(_cfg(dependencia={"n_draws": 20000})), _version(c=2.016, sigma_liga=0.0, con="oos_real")

    def corre(peso, cuota=1.0):
        cands = [dataclasses.replace(_cand(i, f"L{i}", 2.4, 0.55, sel=("DC:1X",), peso=w), cuota=1.14 + cuota / 100) for i, w in ((1, peso), (2, 400.0))]
        return _run(cands, v, cfg, flag=False, semilla=7)
    cotas = []
    for peso in (400.0, 56.0, 20.0, 9.6, 4.0, 1.5, 0.1):
        s = corre(peso)
        p, cota = s.diagnostico["cotas"][1, ("DC:1X",)]
        assert cota < p
        cotas.append(cota)
    assert cotas == sorted(cotas, reverse=True) and cotas[-1] == cotas[-2] == cotas[-3]                # en el tope de τ ya no se mueve
    assert corre(400.0).ticket is not None and corre(9.6).ticket is corre(4.0).ticket is corre(1.5).ticket is None


def test_entre_partidos_iguales_se_prefiere_el_de_mas_historial():
    cfg, v = dv2.en_activo(_cfg()), _version(c=2.016, sigma_liga=0.0, con="oos_real")
    pool = [_cand(i, f"L{i}", 1.1, 0.9, sel=("OU:3.5:under",), peso=1.5 if i in (1, 2) else 56.0, edge=1.15) for i in range(1, 17)]
    s = _run(pool, v, cfg, flag=False)
    assert {r.partido_id for r in s.auditoria.rechazos_piernas if r.rechazos[0].constraint == "ev_cons_pierna"} == {1, 2}
    assert s.ticket is not None and not {1, 2} & set(s.ticket.partidos)


def test_la_sonadora_tambien_baja_con_la_incertidumbre():
    """Quince partidos parecidos: la combinada se arma igual con cualquier ancho, y solo cambia su cota."""
    cfg = dv2.en_activo(_cfg())
    pool = [_cand(100 + i, ["EPL", "MX1", "SA"][i % 3], 2.1, 1.7, edge=1.75) for i in range(10)]
    rs = [sn.generar_sonadoras(pool, _version(c=c, sigma_liga=0.0), cfg, semilla=3, ahora=AHORA, stake_u=0.1).sonadora for c in (0.01, 0.2, 0.5, 0.9)]
    assert all(r.n == 10 and r.p_media == r.p_independencia == rs[0].p_media for r in rs)
    cotas = [r.p_conservadora for r in rs]
    assert cotas == sorted(cotas, reverse=True) and cotas[0] < rs[0].p_media and cotas[-1] < 0.9 * cotas[0]
    assert all(a.p_conservadora > b.p_conservadora for x, y in zip(rs, rs[1:]) for a, b in zip(x.piernas, y.piernas))


# ------------------------------------------------------------------ nivel: la p queda en el centro y la media no se mueve

@pytest.mark.parametrize("sels", MERCADOS, ids="+".join)
def test_la_p_queda_en_la_mediana_de_los_sorteos(sels):
    f = dep.factores_compartidos(SIN_FACTORES, ["EPL"], 20000, 3)
    arr, p = dv2.p_pierna_sorteos(_pierna(5, sels, tau=0.3), f, 3)
    z = dep._rng(3, 2, 5).standard_normal(20000)
    assert arr.shape == (1, 20000) and arr.std() > 0.005 and 0.0 < arr.min() and arr.max() < 1.0
    assert dv2.cota(_pierna(5, sels, tau=0.3), arr, p, 0.25) == pytest.approx(np.quantile(arr[0], 0.25), abs=0.003)          # la fórmula y los sorteos dicen lo mismo
    assert np.mean(arr[0] <= p) == np.mean(z <= 0.0) == pytest.approx(0.5, abs=0.02)


def test_sin_factores_compartidos_no_hay_lift():
    r = dv2.probabilidad_conjunta([_pierna(i, ("OU:2.5:over",), tau=0.3) for i in range(5)], SIN_FACTORES, CFG, semilla=1)
    assert r.p_media == r.p_independencia and r.lift == r.lift_dependencia == r.lift_incertidumbre == 1.0
    assert r.metodo == "independencia_con_incertidumbre" and r.error_mc > 0 and r.ic[0] < r.p_conservadora < r.p_media < r.ic[1]


@pytest.mark.parametrize("tau", [1.0, 5.0, 60.0])
def test_un_tau_enorme_no_rompe_los_sorteos(tau):
    pierna = _pierna(1, ("DC:1X",), (2.4, 0.55), tau)
    arr, p = dv2.p_pierna_sorteos(pierna, dep.factores_compartidos(CON_FACTORES, ["EPL"], 20000, 1), 1)
    assert np.isfinite(arr).all() and arr.min() >= 0.0 and arr.max() <= 1.0 and 0.0 <= dv2.cota(pierna, arr, p, 0.25) < p


def test_una_seleccion_imposible_no_tiene_incertidumbre():
    arr, p = dv2.p_pierna_sorteos(_pierna(1, ("1X2:1", "1X2:2"), tau=0.5), dep.factores_compartidos(SIN_FACTORES, ["EPL"], 100, 1), 1)
    assert p == 0.0 and not arr.any() and dv2.resumir_conjunta([arr, arr], [p, p], CFG, 1).p_media == 0.0


def test_la_desviacion_crece_aunque_la_pendiente_sea_casi_cero():
    """«Dos o tres goles» cerca de su máximo: moverse un poco no cambia la p, así que la primera derivada sola daría cero incertidumbre."""
    s = [dv2.desviacion_logit(_pierna(1, ("OU:1.5:over", "OU:3.5:under"), (1.45, 1.0), t)) for t in TAUS]
    assert s[0] == 0.0 and all(b > a for a, b in zip(s, s[1:])) and s[3] > 0.05


# ------------------------------------------------------------------ sin ruido propio, el resultado de siempre

@pytest.mark.parametrize("sampler, esperado", [
    (SIN_FACTORES, (0.11925713142261919, 0.11925713142261919, 0.11925713142261919, 0.11925713142261919, 0.11925713142261919, 0.0)),
    (CON_FACTORES, (0.11781897571795884, 0.09562922670142199, 0.11925713142261919, 0.06035361131370323, 0.18144103409485746, 0.0004911948017067462))])
def test_con_tau_cero_el_resultado_es_el_de_la_version_que_se_muestra(sampler, esperado):
    """Valores del código anterior (e51ed92)."""
    piernas = [dep.Pierna(1, "EPL", 1.6, 1.1, -0.05, ("OU:2.5:over",)), dep.Pierna(2, "EPL", 1.9, 0.9, -0.05, ("DC:1X",)),
               dep.Pierna(3, "SA", 1.2, 1.3, -0.05, ("1X2:2", "OU:3.5:under"))]
    for modulo in (dep, dv2):
        r = modulo.probabilidad_conjunta(piernas, sampler, CFG_4K, semilla=7)
        assert (r.p_media, r.p_conservadora, r.p_independencia, *r.ic, r.error_mc) == pytest.approx(esperado, rel=1e-12, abs=1e-14)


@pytest.mark.parametrize("sels", MERCADOS, ids="+".join)
def test_la_p_con_un_factor_compartido_es_la_de_la_version_que_se_muestra(sels):
    """Sorteo por sorteo, por el camino rápido y por el que acota λ y ρ (el último σ los saca de su rango)."""
    for sigma in (0.1, 0.4, 1.5):
        f = dep.factores_compartidos(FactorSamplerJerarquico(sigma_g=sigma, sigma_liga=0.1), ["EPL"], 1000, 2)
        for lam in ((1.6, 1.1), (3.3, 0.35)):
            np.testing.assert_allclose(dv2.p_pierna_sorteos(_pierna(1, sels, lam), f, 2)[0][1], dep.p_pierna_sorteos(_pierna(1, sels, lam), f, 2)[0], rtol=1e-11, atol=1e-13)


# ------------------------------------------------------------------ factores compartidos: la dependencia

def test_el_lift_se_separa_en_incertidumbre_y_dependencia():
    piernas = [_pierna(i, ("OU:2.5:over",), tau=0.3) for i in (1, 2, 3)]
    r = dv2.probabilidad_conjunta(piernas, CON_FACTORES, CFG, semilla=1)
    f = dep.factores_compartidos(CON_FACTORES, ["EPL"], 20000, 1)
    medias = [dv2.p_pierna_sorteos(p, f, 1)[0][1].mean() for p in piernas]
    assert r.metodo == "montecarlo_jerarquico" and r.lift == pytest.approx(r.lift_incertidumbre * r.lift_dependencia) and r.lift != r.lift_dependencia
    assert r.lift_incertidumbre == pytest.approx(np.prod(medias) / r.p_independencia)
    assert r.lift_dependencia == pytest.approx(r.p_media / np.prod(medias)) and r.lift_dependencia > 1.03


def test_solo_cuentan_los_factores_de_las_ligas_del_boleto():
    s = FactorSamplerJerarquico(sigma_g=0.0, sigma_liga={"EPL": 0.2})
    f = dep.factores_compartidos(s, ["EPL", "MX1"], 4000, 1)
    assert f.actua_en(["EPL", "MX1"]) and f.actua_en(["EPL"]) and not f.actua_en(["MX1"])
    r = dv2.probabilidad_conjunta([_pierna(1, ("OU:2.5:over",), tau=0.3, liga="MX1"), _pierna(2, ("DC:1X",), tau=0.3, liga="MX1")], s, CFG_4K, semilla=1)
    assert r.p_media == r.p_independencia and r.metodo == "independencia_con_incertidumbre"
    # una cesta cuyas piernas no llevan factor, sorteada junto a otras que sí: da lo mismo
    arrs = [dv2.p_pierna_sorteos(_pierna(i, ("OU:2.5:over",), tau=0.3, liga="MX1"), f, 1) for i in (1, 2)]
    r = dv2.resumir_conjunta([a for a, _ in arrs], [p for _, p in arrs], CFG_4K, 1)
    assert arrs[0][0].shape == (2, 4000) and r.p_media == r.p_independencia and r.lift == 1.0


MUY_JUNTAS = FactorSamplerJerarquico(sigma_g=1.0, sigma_liga=0.0)


@pytest.mark.parametrize("sels, lam, limite", [(("OU:3.5:over",), (0.45, 0.35), "arriba"), (("OU:1.5:over",), (3.0, 1.6), "abajo")])
def test_la_media_respeta_lo_que_admite_cualquier_dependencia(sels, lam, limite):
    """Ni más que la p menor ni menos que Σp − (n−1). Con un factor compartido muy ancho los sorteos se salen de esos límites, y el límite es el resultado."""
    piernas = [_pierna(i, sels, lam) for i in (1, 2)]
    p = _p(sels, lam)
    f = dep.factores_compartidos(MUY_JUNTAS, ["EPL"], 4000, 1)
    cruda = float(np.prod([dv2.p_pierna_sorteos(x, f, 1)[0][1] for x in piernas], axis=0).mean())
    assert cruda > p if limite == "arriba" else cruda < 2 * p - 1
    r = dv2.probabilidad_conjunta(piernas, MUY_JUNTAS, CFG_4K, semilla=1)
    assert r.p_media == pytest.approx(p if limite == "arriba" else 2 * p - 1, rel=1e-12) and r.p_conservadora <= r.p_media


def test_la_cota_no_pasa_de_la_media_aunque_los_factores_empujen_a_un_solo_lado():
    # Pierna: con menos goles el empate es más probable, y con más ya no baja mucho; tres de cada cuatro sorteos quedan arriba de su p.
    pierna = _pierna(1, ("DC:1X",), (2.8, 7.0))
    arr, p = dv2.p_pierna_sorteos(pierna, dep.factores_compartidos(MUY_JUNTAS, ["EPL"], 4000, 1), 1)
    assert np.quantile(arr[0], 0.25) > p and dv2.cota(pierna, arr, p, 0.25) == p
    # Conjunta: unos pocos sorteos muy bajos dejan la media por debajo del cuantil 0.25.
    piernas = [_pierna(1, ("DC:X2",), (0.6, 1.3)), _pierna(2, ("AH:local:+1.5",), (4.6, 0.3))]
    f = dep.factores_compartidos(MUY_JUNTAS, ["EPL"], 4000, 1)
    acum = np.prod([dv2.p_pierna_sorteos(x, f, 1)[0][0] for x in piernas], axis=0)
    r = dv2.probabilidad_conjunta(piernas, MUY_JUNTAS, CFG_4K, semilla=1)
    assert np.quantile(acum, 0.25) > r.p_media == r.p_conservadora


# ------------------------------------------------------------------ interruptor y costo

def test_solo_la_palabra_exacta_la_activa():
    cfg = _cfg()
    assert cfg["dependencia"]["modo_ancho"] == "sombra" and dv2.segun(cfg) is dep and dv2.segun({}) is dep
    activo = dv2.en_activo(cfg)
    assert dv2.segun(activo) is dv2 and cfg["dependencia"]["modo_ancho"] == "sombra" and {k: v for k, v in activo.items() if k != "dependencia"} == {
        k: v for k, v in cfg.items() if k != "dependencia"}


def test_exige_partidos_distintos():
    for mal, dice in (([], "al menos una"), ([_pierna(1, ("1X2:1",))] * 2, "repetido")):
        with pytest.raises(ValueError, match=dice):
            dv2.probabilidad_conjunta(mal, SIN_FACTORES, CFG, 1)


def _cpu(fn):
    t = time.process_time()
    fn()
    return time.process_time() - t


def test_la_sombra_cuesta_menos_de_la_cuarta_parte_de_lo_que_se_muestra():
    """El tope es 50 ms por cesta de 6 piernas (test_dependencia.py::test_presupuesto_tiempo) y la versión que se muestra usa unos 40. Se compara contra ella en
    tiempo de CPU para no depender de la máquina."""
    piernas = [_pierna(i, ("OU:2.5:over",), tau=0.15) for i in range(6)]
    hoy, sombra = (min(_cpu(lambda: m.probabilidad_conjunta(piernas, SIN_FACTORES, CFG, k)) for k in range(5)) for m in (dep, dv2))
    assert sombra < 0.25 * hoy
