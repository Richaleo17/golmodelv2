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
| T21 | por abrir | Segunda mitad: las cifras de dinero del fútbol, netas de impuestos (ADR 0016) | `servicios/prediccion.py`, `servicios/sugerencias.py`, `servicios/parlays_usuario.py`, `servicios/vistas.py`, `integracion/mercados_extendidos.py`, `api/main.py`, `config/casas.yaml`, `.env.example`, `docs/decisiones.md`, sus pruebas | no lleva |
| T26 | `claude/t26-captura-sin-cruces` | Captura de cuotas por texto | `servicios/captura.py`, `config/config.yaml`, `docs/decisiones.md`, `docs/operacion.md`, `tests/test_captura.py`, `tests/test_integracion.py` | no lleva |
| T14 | `claude/t14-codigos-y-bitacora` | Códigos personales con caducidad y bitácora del administrador (ADR 0018) | `usuarios.py`, `acceso.py`, `config.py`, `config/config.yaml`, `api/main.py`, `api/seguridad.py`, `api/rutas/`, `web/app.js`, `docs/arquitectura/`, `docs/operacion.md`, `docs/decisiones.md`, `tests/test_usuarios.py`, `tests/test_inmutabilidad_bd.py` | 025 |

Durante la remodelación, las tareas se juntan en la rama `remodelacion` y llegan a `main` por PR, un lote a la vez.

## Números de migración

La última en `db/migraciones/` es la 025. El siguiente número libre es **026**.

| Número | Apartado por | Tema |
|---|---|---|
| — | — | ninguno apartado |
