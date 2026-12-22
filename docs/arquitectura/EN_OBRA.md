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
| T26 | `claude/t26-captura-sin-cruces` | Captura de cuotas por texto | `servicios/captura.py`, `config/config.yaml`, `docs/decisiones.md`, `docs/operacion.md`, `tests/test_captura.py`, `tests/test_integracion.py` | no lleva |
| T65 | `claude/t65-configuracion-validada` | La configuración se valida al cargar | `config.py`, `tests/test_config.py`, `tests/suite_rapida.txt`, `docs/decisiones.md`, `docs/arquitectura/05_proveedores_y_configuracion.md` | no lleva |

Durante la remodelación, las tareas se juntan en la rama `remodelacion` y llegan a `main` por PR, un lote a la vez.

## Números de migración

La última en `db/migraciones/` es la 026. El siguiente número libre es **027**.

| Número | Apartado por | Tema |
|---|---|---|
| — | — | ninguno apartado |
