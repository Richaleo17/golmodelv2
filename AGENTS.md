# golmodelv2 · instrucciones para agentes de IA

Este archivo vale para cualquier agente (Codex, Cursor, Copilot, Gemini u otro). Las instrucciones completas son las
mismas de [`CLAUDE.md`](CLAUDE.md): léelo entero. Lo esencial:

1. **Antes de cambiar código, lee `docs/arquitectura/README.md`**, el documento del tema que vas a tocar y
   `docs/arquitectura/EN_OBRA.md`. Esa carpeta es la norma del proyecto. Para agregar algo, sigue
   `docs/arquitectura/guia_nueva_funcionalidad.md`.
2. **Sigue sus reglas.** `tests/test_arquitectura.py` las comprueba: debe pasar antes y después de tu cambio, sin agregar
   excepciones. Lo que no ve se repasa a mano (lista en `docs/arquitectura/09_proceso_de_cambio.md`).
3. **Si un cambio necesita romper una regla o un ADR, detente.** No escribas el código. Redacta un ADR con
   `docs/arquitectura/adr/0000-plantilla.md` y pide la aprobación del dueño. Un agente nunca aprueba un ADR, y un ADR
   «propuesto» no autoriza nada.
4. **Actualiza la documentación en el mismo commit** (tabla en `docs/arquitectura/09_proceso_de_cambio.md`).
5. **Lo nuevo va en la PWA** (`web/`), que será la única pantalla (objetivo). Streamlit está congelado.
6. **Informa con hechos:** qué cambiaste, qué pruebas corriste y con qué resultado. Si algo falló o no lo probaste, dilo.

La rama `main` es producción y Render la despliega: trabaja en una rama y abre un PR contra `main`; nunca hagas commit
directo. El repositorio es público: no escribas secretos ni expliques fallas de seguridad abiertas. La app se usa para
decidir apuestas con dinero real.
