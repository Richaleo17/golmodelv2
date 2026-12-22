# ADR 0009 · Tres probabilidades por partido; la casa de referencia no es la de ejecución

- **Estado:** propuesto. Los puntos 1 a 4 describen el código; 5 a 7 son objetivo. El dueño ya decidió el punto 5
  (21-dic-2026); falta su firma en el ADR.
- **Fecha:** 2026-12-11, con enmienda del 2026-12-21 (R30)
- **Reglas que toca:** R30

## Contexto
Para un mismo partido conviven:
- la **matriz del modelo** (Dixon-Coles), que usan el Ticket V3 y la conjunta de boletos;
- **`p_modelo`**, que en 1X2 puede llevar el ensamble con Elo;
- **`p_adj` = α·p_modelo + (1−α)·p_mercado**, la p de decisión, que usan Diario, Ranking, parlays y el EV de los picks.

Y dos papeles de casa de apuestas en `config/config.yaml`:
- **casa de referencia** (`mercado.casa_referencia`): de ella salen `p_mercado` sin margen y el cierre para el CLV;
- **casa de ejecución**: contra su cuota se mide el EV. Hoy sale de `mercado.casa_ejecucion`, que vale lo mismo que la
  de referencia, y una cuota capturada a mano la sustituye si está vigente
  (`servicios/prediccion.py::cuotas_ejecucion`).

Medir el valor de una apuesta contra la misma casa que define la probabilidad no dice nada: el margen hace que salga
negativo por construcción.

## Decisión
1. Los tres nombres (matriz del modelo, `p_modelo`, `p_adj`) son los únicos. Código, documentos y pantallas dicen cuál
   usan.
2. No se crea una cuarta probabilidad ni otra fórmula de mezcla sin ADR.
3. `p_mercado` solo sale de `servicios/prediccion.py::probs_mercado`, siempre sin margen, y nunca incluye la cuota de la
   casa donde se apuesta capturada a mano.
4. Toda comparación con una cuota dice contra qué casa es y de qué momento.
5. **La casa de referencia nunca es la de ejecución (R30).** `mercado.casa_ejecucion: pinnacle` se retira; Pinnacle queda
   solo como `mercado.casa_referencia`. (objetivo)
6. La casa de ejecución de cada despliegue sale de la variable `GOLMODEL_CASA`. Toda cuota manual, pick, boleto
   registrado y liquidación lleva el `casa_id` de una casa real, y el literal `manual` como casa solo vive en
   `casas.py`. Mientras no exista `GOLMODEL_CASA`, se admite la fila `manual`. (objetivo)
7. La casa y los impuestos quedan fuera de la huella del modelo y dentro de la huella de las reglas de decisión.
   (objetivo)

Este ADR no cambia `mercado.casa_manual_nombre` ni el valor de α.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Unificar ya en una sola probabilidad | Es una decisión de modelo que depende de mediciones fuera de esta norma |
| Tomar la mejor cuota entre muchas casas | Elige el error más favorable y sesga el EV hacia arriba |
| Dejar la casa de ejecución en el YAML | Cada despliegue apuesta en otra casa; obligaría a cambiar el repo |

## Consecuencias
- Cualquier cambio de «qué probabilidad usa X» es visible: toca `07_decision.md`.
- Sin cuota de la casa de ejecución no hay pick. La de referencia se muestra rotulada como referencia.
- Queda abierto si el Ticket V3 debe seguir usando la matriz del modelo mientras α = 0.

## Cómo se comprueba
Una prueba de que con solo la casa de referencia no nace ningún pick; la lista de excepciones de R30 vacía; revisión a
mano contra la tabla de `07_decision.md`.
