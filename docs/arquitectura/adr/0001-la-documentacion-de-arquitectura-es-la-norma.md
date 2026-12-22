# ADR 0001 · La documentación de arquitectura es la norma y se vigila con pruebas

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-21)
- **Fecha:** 2026-12-11
- **Reglas que toca:** todas (publica las reglas de `docs/arquitectura/README.md`)

## Contexto
- El código creció rápido, buena parte hecho por IA.
- El único documento de estructura, `docs/estructura.md`, no mencionaba `servicios/` (el paquete más grande),
  `integracion/`, `cerebro2/`, los tres deportes ni la PWA, y describía una carpeta `api/rutas/` que no existe.
- No había `CLAUDE.md` ni `AGENTS.md`: cada IA que entraba al repo decidía por su cuenta dónde poner el código.
- Resultado: 12 paquetes forman un solo ciclo contando imports diferidos, 11 tablas tienen escritores ajenos y la API
  lleva SQL e hilos.

## Decisión
1. `docs/arquitectura/` es la norma del proyecto. Toda funcionalidad nueva se apega a ella.
2. Toda persona o IA la lee antes de cambiar código (`CLAUDE.md` y `AGENTS.md` en la raíz lo exigen).
3. Las reglas que se pueden comprobar leyendo el código se comprueban en `tests/test_arquitectura.py`. (objetivo)
4. La deuda que existe el día de publicación queda en listas de **excepciones conocidas que solo pueden encogerse**: la
   prueba falla con una violación nueva y también cuando una excepción deja de existir y no se borra.
5. Romper una regla o agregar una excepción exige un ADR aprobado por escrito por el dueño.
6. Los documentos dicen la verdad el día que se publican: lo que aún no se cumple se marca «(objetivo)». Las reglas de
   acceso, secretos, gasto y diagnóstico no publican su estado, porque el repositorio es público.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Solo documentos, sin pruebas | Ya pasó: `docs/estructura.md` quedó desactualizado en tres semanas |
| Herramienta externa (`import-linter` u otra) | Agrega una dependencia; `ast` de la biblioteca estándar basta y además vigila SQL, hilos y estado en memoria |
| Exigir cero violaciones desde el primer día | Obligaría a reescribir antes de poder publicar la norma |

## Consecuencias
- Un cambio que rompe una capa falla en segundos, antes de desplegar.
- Hay que mantener las listas: cada arreglo borra su línea.
- Las reglas que la prueba no ve dependen de la revisión a mano (lista en `09_proceso_de_cambio.md`).

## Cómo se comprueba
`python -m pytest -q tests/test_arquitectura.py` pasa en `main`.
