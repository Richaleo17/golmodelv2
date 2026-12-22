"""Las dos pantallas pintan la misma probabilidad: tarjeta «Gana» de Streamlit contra el mosaico «Ganador» de la PWA, con el mismo /panel."""
from __future__ import annotations

import html
import os
import re

import httpx
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from golmodel.servicios import calibracion_kpi  # noqa: E402
from tests.test_ui_smoke import (APP, bd, cadenas, cargado, cfg, dsn, entorno, mundo, poblada)  # noqa: E402,F401


def test_gana_de_streamlit_igual_que_pwa(entorno, monkeypatch):  # noqa: F811
    subrama = {"version": 21, "a": 0.349, "b": 1.022, "estado": "activa"}
    monkeypatch.setattr(calibracion_kpi, "vigentes", lambda *a, **k: {"Ganador": dict(subrama)})
    pan = httpx.request("GET", f"http://localhost:8000/panel/{os.environ['GOLMODEL_FECHA']}").json()
    # la PWA pinta mercados[clave=ganador].p (web/app.js, función `mosaico`)
    pwa = {f"{p['local']} vs {p['visitante']}": f"{next(m for m in p['mercados'] if m['clave'] == 'ganador')['p']:.0%}"
           for p in pan["partidos"] if p["prediccion"]}
    assert pwa

    at = AppTest.from_file(APP, default_timeout=60).run(timeout=60)                       # abre en «Diario»
    assert not at.exception, [e.value for e in at.exception]
    streamlit = {}
    for t in (m.value for m in at.markdown if m.value.startswith('<div class="mc">')):
        gana = re.search(r'>GANA<.*?class="pct"[^>]*>(\d+%)<', t, re.S)
        if gana:
            streamlit[html.unescape(re.search(r'class="mc-eq">(.*?)</div>', t).group(1))] = gana.group(1)
    assert streamlit == pwa
