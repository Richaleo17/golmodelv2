# ADR 0004 · Lo registrado no se modifica: inmutabilidad por triggers

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Describe el código.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R9

## Contexto
El proyecto promete que predicciones, picks, cuotas y decisiones ya registrados no cambian: es lo que permite medir
después si el sistema acertó y calcular el CLV sin sospecha de retoque. La promesa no puede depender de que cada
programador (o cada IA) se acuerde.

## Decisión
1. La base rechaza `UPDATE`, `DELETE` y `TRUNCATE` sobre las tablas de registro con triggers (`bloquear_mutacion` y
   `bloquear_mutacion_hijo`, en `db/schema.sql`). Son 18 tablas (lista en `03_datos.md`).
2. Un dato que cambia se guarda como fila nueva.
3. Toda tabla nueva que registre algo mostrado, sugerido, decidido o apostado nace con los triggers.
4. El código no intenta modificar esas tablas (R9): ni sentencias directas ni `ON CONFLICT DO UPDATE`.
5. **Única excepción: la purga de backtest.** Los triggers dejan borrar, nunca modificar, filas con `origen = 'backtest'`
   y sus hijas, solo si la sesión pone `golmodel.purga_backtest` en `on`. Existe porque un backtest genera muchas filas de
   prueba que no son registro de nada mostrado ni apostado. Una fila de producción no se borra ni con la bandera.
6. `parametros_liga` y `parametros_equipo` se protegen como hijas de `versiones_modelo` (`bloquear_mutacion_hijo`): son
   parte de una versión ya usada. `ingesta/normalizacion.py::fusionar_equipo` no las toca.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Disciplina en el código, sin triggers | Un solo `UPDATE` descuidado corrompe el historial sin dejar rastro |
| Permisos de PostgreSQL por rol | La app usa un solo usuario de base; habría que separar roles y conexiones |
| Tablas con versión (historial de cambios) | Más complejo; «fila nueva» ya da el historial |

## Consecuencias
- Las tablas crecen. El crecimiento se controla dejando de guardar repeticiones, no borrando lo guardado.
- Lo mal guardado se corrige hacia adelante, con filas nuevas, tablas hijas o asientos de ajuste.
- Quedan fuera, y son mutables: `partidos`, `dashboard_registro`, `calibracion_kpi` y las tablas de los otros deportes.
  Extender la inmutabilidad a alguna de ellas es un ADR nuevo.

## Cómo se comprueba
`tests/test_inmutabilidad_bd.py` compara la lista con el catálogo de la base, prueba cada rechazo tabla por tabla y que la purga
solo alcanza a las filas de backtest, y corre las pruebas de `db/tests/`. La prueba de arquitectura busca sentencias que
modifiquen estas tablas.
