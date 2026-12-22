# ADR 0005 · Un dueño por tabla

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-21)
- **Fecha:** 2026-12-11
- **Reglas que toca:** R0, R10, R10b

## Contexto
- El SQL está repartido entre `servicios`, `repositorio.py`, `ingesta`, `api/main.py`, `jobs`, `cerebro2`,
  `integracion`, `usuarios.py` y los tres deportes.
- Once tablas reciben escrituras de archivos ajenos a su dueño.
- El resultado de un partido (del que dependen liquidación y aciertos) lo deciden **tres** archivos, cada uno con su
  propia regla de confirmación: `repositorio.py::upsert_partido`, `servicios/calendario_espn.py` y la ruta
  `api/main.py::post_conflicto`. Otros dos (`servicios/alineaciones.py` e `ingesta/pipeline.py`) escriben en
  `partidos`, pero solo identificadores y marcas de captura.
- Hay tablas sin ningún escritor y tablas sin lector: nadie llevaba la cuenta.

## Decisión
1. Cada tabla tiene **un dueño**: el archivo, o la lista cerrada de archivos, que puede escribirla. Los demás le piden al
   dueño llamando a una función suya.
2. La lista (`DUENO`) vive en `tests/test_arquitectura.py` (objetivo) y se explica en `03_datos.md`. Una tabla nueva sin
   dueño no se acepta.
3. **Una sola función** del dueño de `partidos` decide el resultado confirmado y el cancelado, con una sola política: la
   de la invariante 8 (R10b). (objetivo)
4. **No** se exige mover todo el SQL a `repositorio.py`: `servicios` puede ser dueño de sus tablas
   (p. ej. `servicios/prediccion.py` de `predicciones` y `picks`).
5. Las lecturas no se restringen.
6. Excepción aceptada: `ingesta/normalizacion.py::fusionar_equipo`, que reasigna un equipo duplicado en varias tablas.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Todo el SQL en una capa de repositorios | Es casi reescribir `servicios`; el riesgo real son las escrituras cruzadas, no dónde está el SQL |
| Dueño por paquete, no por archivo | `servicios` tiene muchos módulos: «lo escribe servicios» no evita dos reglas distintas para la misma tabla |
| No restringir | Es el estado actual: nadie puede decir con certeza quién cambia un resultado |

## Consecuencias
- Para saber quién puede cambiar un dato basta leer una tabla del documento.
- Las 18 escrituras ajenas de hoy son excepciones conocidas; arreglarlas es mover cada una a una función del dueño.
- La prueba ve sentencias con el nombre de la tabla escrito; no ve SQL con la tabla en una variable.

## Cómo se comprueba
La lista de excepciones de R10 vacía, y una prueba de que solo `repositorio.py` escribe `resultado_confirmado` y el
estado `cancelado`.
