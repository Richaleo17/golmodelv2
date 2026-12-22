# En obra

Qué cambios están abiertos, para que dos personas o dos agentes no toquen lo mismo a la vez.

**Cómo se usa**
1. Al abrir una rama, agrega una fila con los archivos que vas a tocar.
2. Si necesitas una migración, aparta aquí su número **antes** de escribirla. Un número apartado no se reutiliza, aunque
   el cambio se cancele.
3. Al unir el cambio, borra tu fila. El número usado pasa a ser historia en `db/migraciones/`.
4. El repositorio es público: describe el cambio en neutro. Si es de seguridad, pon solo la clave de la tarea y los
   archivos.

## Cambios abiertos

| Clave | Rama | Qué hace | Archivos que toca | Migración |
|---|---|---|---|---|
| T05 | `claude/t05-prueba-de-arquitectura` | La prueba de arquitectura y la de citas de la norma | `tests/test_arquitectura.py`, `tests/arquitectura_linea_base.json`, `tests/test_citas_norma.py`, `tests/test_api_rutas.py`, `tests/test_proceso.py`, `tests/suite_rapida.txt`, `api/main.py`, `api/rutas/`, `.github/`, `docs/arquitectura/`, `docs/operacion.md`, `CLAUDE.md`, `AGENTS.md` | no lleva |
| T21 | `claude/t21b-cuota-neta` | Segunda mitad: las cifras de dinero, netas de impuestos (ADR 0016) | `config.py`, `casas.py`, `motor/valor.py`, `motor/bankroll.py`, `servicios/prediccion.py`, `servicios/sugerencias.py`, `servicios/parlays_usuario.py`, `servicios/vistas.py`, `integracion/mercados_extendidos.py`, `motor_nfl/mercados.py`, `motor_nfl/servicio.py`, `api/lector.py`, `ui/app.py`, `web/app.js`, `scripts/pwa_e2e.js`, `config/casas.yaml`, `.env.example`, `docs/decisiones.md`, `docs/operacion.md`, sus pruebas | no lleva |
| T26 | `claude/t26-captura-sin-cruces` | Captura de cuotas por texto | `servicios/captura.py`, `config/config.yaml`, `docs/decisiones.md`, `docs/operacion.md`, `tests/test_captura.py`, `tests/test_integracion.py` | no lleva |
| T46 | `claude/t46-tipos-de-ejecucion` | Tipos de ejecución de los demás trabajos y candado con clave | `db.py`, `docs/arquitectura/`, `tests/test_db.py`, `tests/test_migracion_tipos.py` | 026 |

Durante la remodelación, las tareas se juntan en la rama `remodelacion` y llegan a `main` por PR, un lote a la vez.

## Números de migración

La última en `db/migraciones/` es la 026. El siguiente número libre es **027**.

| Número | Apartado por | Tema |
|---|---|---|
| — | — | ninguno apartado |
