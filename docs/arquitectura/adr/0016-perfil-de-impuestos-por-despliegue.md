# ADR 0016 · Perfil de impuestos por despliegue

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  En el código: los puntos 1, 2, 3 y 6, y el 5 en los picks, el panel, el detalle y las piernas de parlay. Es objetivo lo demás
  del 4 y del 5: el parlay completo, los tickets, los boletos y la liquidación.
- **Fecha:** 2026-12-21
- **Reglas que toca:** R29 (la parte «neta»), R30 (de dónde sale el perfil)

## Contexto
- El EV, la cuota mínima, el stake y la ganancia se calculan con la cuota que publica la casa, sin impuestos.
- En la Ciudad de México la retención total es 7%: 1% de ISR y 6% local. Una apuesta puede parecer buena antes de
  impuestos y ser mala después.
- No está confirmado sobre qué se calcula: el pago bruto (apuesta más ganancia) o solo la ganancia.
- Cada despliegue puede estar en otro lugar, con otros impuestos.

## Decisión
1. **Perfiles en `config/casas.yaml`**, bajo `impuestos`. El primero es `mx_cdmx`: ISR 1% + local 6% = 7%, con
   `base: pago_bruto` y `base_estado: sin_resolver`.
2. **Cada despliegue elige** con la variable `GOLMODEL_IMPUESTOS`. Si no está puesta, vale `mx_cdmx`. Un perfil que no
   existe detiene la carga con un error claro; nunca se sustituye por «sin impuestos».
3. **Base: pago bruto, hasta verificarla con un boleto cobrado.** Es la opción prudente: con la misma tasa, nunca promete
   más que la otra. Con ella:
   - `cuota_neta(cuota) = cuota × (1 − 0.07)`; por ejemplo, `cuota_neta(1.50) = 1.395`;
   - el EV neto es `p_gana × (cuota_neta − 1) − p_pierde`;
   - la cuota neta mínima para un umbral `u` es la que deja ese EV en `u`: `1 + (u + p_pierde) / p_gana`, y la bruta es
     esa entre 0.93. Sin devolución posible, `p_pierde = 1 − p_gana` y la bruta se reduce a `(1 + u) / (p_gana × 0.93)`.
     Esa forma corta no sirve con devolución: con 0.50 de ganar, 0.30 de perder y `u` = 4% pediría 2.24, y la exacta es
     1.81.
4. **Una devolución (push) no lleva retención.** En un parlay, el impuesto se aplica **una vez por boleto**, sobre la
   cuota combinada, no por pierna.
5. **Una sola implementación**, en `motor/valor.py`. Ganancia, Kelly, umbral y liquidación la usan; ninguna pantalla la
   repite. La pantalla muestra la cuota bruta que hay que buscar en la casa y dice que el EV ya es neto.
6. **El perfil queda fuera de la huella del modelo** (no cambia ninguna probabilidad) y **dentro de la huella de las
   reglas** de decisión, para no mezclar regímenes al medir.
7. Cuando un boleto cobrado aclare la base, se cambia `base` y `base_estado` en el YAML, con la evidencia anotada en
   `docs/decisiones.md` y sin datos personales. Lo ya registrado no se modifica.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Seguir en bruto y anotar el impuesto al lado | Las decisiones (umbral, stake, dinero real) seguirían tomándose con un número que no se cobra |
| Suponer que grava solo la ganancia | Es el supuesto favorable y no está comprobado |
| Una tasa suelta en una variable de entorno | Un umbral no va en el entorno (ADR 0012): no quedaría versionado ni explicado |
| Un perfil por usuario | Hoy cada despliegue tiene una sola casa y un solo lugar |

## Consecuencias
- Habrá menos sugerencias: la cuota mínima sube alrededor de 7.5%.
- Si la base real resulta ser solo la ganancia, mientras tanto se habrán descartado apuestas buenas; es el costo
  aceptado.
- Los registros anteriores al cambio quedan en bruto y no se mezclan con los nuevos.
- No es asesoría fiscal: el perfil refleja lo que retiene la casa.
- Cambian `config.py`, `motor/valor.py`, `motor/bankroll.py`, `servicios/liquidacion.py` y las pantallas; se agrega
  `casas.py`.

## Cómo se comprueba
Pruebas con valores a mano: `cuota_neta(1.50) = 1.395`; a la cuota bruta mínima el EV neto es igual al umbral, con
devolución y sin ella (0.50 / 0.30 / 4% da 1.81); una devolución regresa lo apostado; un parlay paga impuesto una vez; un
perfil desconocido no carga; cambiar de perfil no cambia la huella del modelo. La lista de excepciones de R29, vacía.
