# ADR 0017 · La regla de dinero real usa CLV neto, por casa, en hitos fijos y con estado «No»

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Todo es objetivo.
- **Fecha:** 2026-12-21
- **Reglas que toca:** la invariante 13 de `07_decision.md`; se apoya en R29 y R30

## Contexto
- La app dice cuándo hay evidencia para pasar de apuestas de práctica a dinero real. Hoy lo hace
  `servicios/vistas.py::clv`: 300 o más partidos (`operacion.picks_min_paper`) y cota inferior al 95% del CLV medio mayor
  que 0.
- Ese cálculo usa el CLV antes de impuestos, no separa casas ni reglas, se puede consultar cualquier día y solo distingue
  «listo» de «todavía no».
- Mirar muchas veces una prueba pensada para mirarse una vez aumenta la probabilidad de un «sí» por azar.
- Los partidos de una misma semana comparten modelo y mercado: no son del todo independientes.

## Decisión
1. **CLV neto** de impuestos (ADR 0016), contra el cierre sin margen de la casa de referencia. Si la referencia no cotizó
   ese mercado, se usa el consenso sin margen de 3 o más casas al cierre, guardado como tal. **Los picks
   cuyo cierre se midió con el consenso no cuentan para el veredicto:** es una vara más blanda, y se reportan aparte. Si
   tampoco hay consenso, el pick queda «sin CLV» y no cuenta.
2. **Una casa y un conjunto de reglas.** Solo cuentan los picks de la casa de ejecución activa y con la huella de reglas
   vigente. Mientras esa huella no se guarde, cuentan los creados desde la fecha `regla_dinero.desde`.
3. **Hitos fijos:** 300, 450, 600, 800 y 1000 partidos. Entre hitos se muestra el veredicto del último alcanzado; no se
   recalcula cada día.
4. **Umbral corregido por mirar varias veces.** Con cinco hitos, z ≈ 2.10 en lugar de 1.645, de modo que con CLV neto real
   de 0 la probabilidad de un «Sí» en toda la serie no pase de 5%.
5. **Error agrupado por semana.** Un partido cuenta una vez, aunque tenga varios picks.
6. **Los parlays cuentan por boleto**, no por pierna: `P_c × cuota_neta(Q) − 1`, donde `P_c` es la probabilidad del boleto
   con los cierres sin margen y `Q` la cuota tomada. Si a una pierna le falta el cierre, el boleto no cuenta: no se
   imputa.
7. **Tres respuestas:** «Sí» (la cota inferior es mayor que 0 en un hito), «No» (se completó el último hito sin lograrlo)
   y «Todavía no» (falta muestra). «No» no se convierte en «Todavía no» agregando hitos.
8. Los valores viven en `config/config.yaml` (`regla_dinero.hitos`, `regla_dinero.z`, `regla_dinero.desde`). Cambiar
   uno reinicia la cuenta y exige ADR.
9. La regla informa. La app no apuesta por nadie.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Dejar la regla de hoy | Puede decir «listo» con un CLV que desaparece después de impuestos |
| Mirar solo una vez, al final | Es lo más limpio, pero obliga a esperar todo aunque la ventaja sea clara |
| Usar la ganancia en lugar del CLV | Tiene mucha más varianza: harían falta miles de apuestas |
| Juntar todas las casas para tener más muestra | Mezcla precios que no se pueden tomar en el mismo lugar |

## Consecuencias
- El «Sí» será más difícil y tardará más.
- Cambiar de casa, de impuestos o de reglas empieza una cuenta nueva.
- Hace falta guardar el cierre de cada pick y de cada pierna.
- La lógica pasa de `servicios/vistas.py::clv` a `servicios/regla_dinero.py`, y la PWA muestra el veredicto con su
  explicación.

## Cómo se comprueba
Pruebas con valores a mano: 299 partidos no alcanzan; un CLV positivo antes de impuestos y negativo después no da «Sí»;
entre hitos el veredicto no cambia; no se mezclan casas ni reglas; al completar el último hito sin cota positiva dice
«No». Una simulación con CLV neto 0 da «Sí» en 5% de las series o menos.
