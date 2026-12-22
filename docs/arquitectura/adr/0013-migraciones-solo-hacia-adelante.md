# ADR 0013 · Esquema base más migraciones numeradas, solo hacia adelante

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Describe el código.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R19

## Contexto
- El esquema nace de `db/schema.sql` + `db/seed.sql` y crece con `db/migraciones/NNN_tema.sql`. `migraciones.py::aplicar`
  aplica las pendientes en orden, con un candado, y las anota en la tabla `migraciones`.
- Hay dos archivos con el número 004, ya aplicados. Algunos comentarios de la 004 y la 005 dicen que no están aplicadas;
  eso ya no es cierto.
- Cuando se escribió, las migraciones las aplicaba la API al construir su `Servicio`.
- Existe `db/migraciones_down/` con 2 archivos; ningún código los usa.

## Decisión
1. Todo cambio de esquema posterior al esquema base es una migración nueva, con el siguiente número, que solo agrega (no
   borra tablas, columnas ni filas, ni toca filas de una tabla inmutable) y es compatible con el código anterior. Ampliar
   un `CHECK`, sumar un trigger, cambiar un índice o una llave, o corregir un dato de una tabla mutable sí cabe.
2. Solo hacia adelante: para deshacer se escribe otra migración. `db/migraciones_down/` no se amplía.
3. Una migración aplicada en producción no se edita ni se renombra (por eso las dos `004` se quedan).
4. `db/schema.sql` no se modifica: una base nueva se arma con esquema, semilla y migraciones, y así se prueba.
5. Las migraciones se aplican en un solo punto (`scripts/iniciar_nube.py`), antes de arrancar cualquier proceso. **Una
   que falla detiene el arranque.**
6. Cada migración guarda su huella, no trae `BEGIN` ni `COMMIT` propios (salvo la 004 y la 005) y espera el candado con un
   tope.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Alembic u otra herramienta | Dependencia nueva; el mecanismo actual funciona |
| Fundir las migraciones en `schema.sql` cada cierto tiempo | Rompe la correspondencia con la tabla `migraciones` de producción |
| Migraciones reversibles obligatorias | Con tablas inmutables y una sola base de producción, revertir es casi siempre otra migración hacia adelante |

## Consecuencias
- El número de archivos crece; es el historial del esquema.
- Renumerar las `004` queda descartado.
- Antes de una migración sobre tablas con datos hace falta un respaldo probado.

## Cómo se comprueba
La prueba de números sin repetir (R19) y una base armada desde el repo que coincide con el catálogo de producción.
