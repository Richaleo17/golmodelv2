# ADR 0015 · Nada que cambie una probabilidad mostrada o un stake se activa sin prueba prerregistrada

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Todo es objetivo.
- **Fecha:** 2026-12-21
- **Reglas que toca:** R32 (nueva)

## Contexto
- Varios parámetros se eligen hoy probando una rejilla de valores y quedándose con el de menor error: el peso del modelo
  frente al mercado, α (`servicios/modelo.py::calibrar_alpha`), y el olvido de los partidos viejos, ξ, junto con el peso
  de los goles esperados, `w_xg` (`servicios/modelo.py::calibrar`).
- Otros son valores fijos de `config/config.yaml` puestos antes de esta norma. El que más pesa es el α de selecciones
  nacionales, `selecciones_modelo.alpha`: vale 0.35, está activo y no está calibrado.
- El mínimo de una rejilla siempre existe, también cuando el parámetro no aporta nada. Elegirlo no prueba que mejore, y
  medir la mejora con los mismos datos que lo eligieron la exagera.
- α decide cuánto se aparta la app del mercado: si es mayor que 0 sin fundamento, aparecen apuestas que no tienen valor.
- En clubes, sin un α medido (de la liga o agrupado) `mercado.alpha_por_defecto` es 0 y manda el mercado. En selecciones
  nacionales con modelo propio no: ahí vale el α fijo.

## Decisión
1. **Prueba escrita antes de mirar.** Un parámetro que cambia una probabilidad mostrada o un stake se activa solo si pasa
   una prueba registrada antes de correrla: métrica, datos, umbral y qué se hará con cada resultado.
2. **Unilateral y fuera de muestra.** Se prueba «mejora frente a no usarlo» con datos que no eligieron el valor. Para α el
   umbral es z ≥ 2.33 y el valor que se usa es la **cota inferior** de su intervalo, no el centro.
3. **Ventanas separadas.** La que elige el valor no es la que reporta su resultado.
4. **Histéresis.** El valor vigente no cambia si el nuevo cae dentro del intervalo del anterior.
5. **Modo sombra por defecto.** Mientras no pase, el parámetro se calcula y se guarda, pero no cambia lo que se muestra
   ni el stake.
6. **α > 0 exige además una licencia:** CLV neto contra el cierre con cota inferior mayor que 0 en 500 o más partidos con
   cierre. Se mide con las **selecciones en sombra** que habría elegido el α candidato, porque con α = 0 casi no hay
   picks reales con qué medirlo.
7. **Alcance:** α (de clubes y de selecciones nacionales), ξ, `w_xg`, Elo, calibración por KPI, regularización, factores de
   partido, método para quitar el margen y córners, sus equivalentes en los otros deportes, y cualquier parámetro futuro
   del mismo tipo.
8. **Lo que ya estaba activo sin esta prueba el día que se publicó la norma** es excepción conocida, con su lista en
   `07_decision.md`: pasa la prueba o vuelve a modo sombra. Si a la lista le falta algo que ya estaba activo ese día, se
   anota; **activar algo nuevo sin la prueba no se permite**.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Seguir con el mínimo de la rejilla | Activa parámetros por azar y no deja saber cuáles sirven |
| Exigir solo un número mínimo de partidos | Más datos no corrigen elegir y medir con la misma ventana |
| Decidir caso por caso al ver el resultado | Quien ya vio el resultado encuentra razones para activarlo |
| Una prueba de dos lados | La pregunta es si mejora; empeorar o no cambiar llevan a lo mismo: no activarlo |

## Consecuencias
- Es probable que el α de clubes siga en 0 mucho tiempo. En ese caso la app muestra la probabilidad del
  mercado y sugiere poco.
- Hay que guardar las selecciones en sombra y su cierre.
- Una mejora real tarda más en activarse.
- Cambian `servicios/modelo.py`, `servicios/calibracion_kpi.py`, `modelos/elo_clubes.py` y
  `servicios/pronostico_selecciones.py`; el prerregistro de cada parámetro se guarda en el repo.

## Cómo se comprueba
Cada calibrador tiene una prueba con datos simulados sin información: el parámetro queda apagado en al menos 99 de cada
100 corridas. Otra, con información conocida, comprueba que sí la encuentra. Las dos pruebas viven en el repo.
