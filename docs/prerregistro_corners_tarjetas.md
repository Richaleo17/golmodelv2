# Prerregistro · encogimiento, tendencia y dispersión de córners y tarjetas

Lo pide [ADR 0015](arquitectura/adr/0015-activar-solo-con-prueba-prerregistrada.md). Las secciones 1 a 4 se escribieron y se guardaron
**antes** de correr la medición; el resultado va en la sección 5.

## 1. Qué se prueba
| Parámetro | Hoy | Candidato | De dónde sale el candidato |
|---|---|---|---|
| `corners.l2` | 2 | 15 | Medición anterior con las 5 ligas de la app, del 2024-08-09 al 2026-11-23 |
| `tarjetas.l2` | 3 | 20 | La misma |
| Tendencia de las tarjetas | no hay | se elige aquí, en la ventana de elección | Un término por liga que sigue el cambio reciente del promedio |
| Dispersión del total de tarjetas | local y visitante independientes | una sola dispersión medida en el total | Las tarjetas de los dos lados van juntas |

## 2. Cómo se mide
- Walk-forward semanal con `modelos/corners.py`: cada partido se predice con un ajuste que solo usa lo jugado antes del lunes 00:00 UTC de
  su semana. Mínimo de partidos y olvido, los de `config/config.yaml`. Sin árbitro al predecir, como en la app.
- Líneas: las de `lineas_total` de cada mercado. **Pérdida** de un partido = promedio de la pérdida logarítmica de sus líneas.
- **Pendiente** de calibración = coeficiente de logit(p) en una regresión logística del resultado, con ordenada, sobre todas las líneas.
- Las líneas de un partido no son independientes: los intervalos salen de un bootstrap **por partido** (2,000 repeticiones) y la z, de la
  diferencia de pérdida por partido.

## 3. Ventanas
| Para | Datos |
|---|---|
| Probar los `l2` (no los eligieron) | EPL, LL, SA, L1 y POR del 2023-07-01 al 2024-06-30 y desde el 2026-11-24; BEL, BUN y ERE desde el 2023-07-01 |
| Elegir la tendencia | EPL, LL, SA, L1 y POR del 2022-07-01 al 2024-06-30 |
| Probar la tendencia y la dispersión | EPL, LL, SA, L1, POR, BEL, BUN y ERE desde el 2024-07-01 |

Candidatas de tendencia, con `tarjetas.l2` = 20: recta en el tiempo dentro del ajuste, con penalización 50, 200 u 800 sobre su pendiente
anual; o promedio reciente de la liga con olvido 0.004 o 0.008 por día. Se queda la de menor pérdida en la ventana de elección.

## 4. Cuándo se activa
- **Cada `l2`:** su pérdida mejora a la del valor de hoy con z ≥ 2.33 (un lado) **y** su pendiente queda entre 0.94 y 1.05.
- **Tendencia y dispersión, juntas:** mejoran la pérdida del modelo con `tarjetas.l2` = 20 y sin ellas con z ≥ 2.33 (un lado) **y** en los
  partidos de 2026 de las 5 ligas de la app la media esperada queda a menos de 0.05 tarjetas de la real.
- Lo que no pase se queda como está. No se prueban otros valores para que cuadre.

## 5. Resultado (2026-12-23, con los datos hasta el 2026-12-22)
| Prueba | Partidos | Pendiente: hoy → candidato [95%] | z de la mejora | Resultado |
|---|---|---|---|---|
| `corners.l2` 2 → 15 | 4,979 | 0.920 → 0.994 [0.947, 1.042] | 5.06 | Pasa: se activa |
| `tarjetas.l2` 3 → 20 | 4,979 | 0.871 → 0.917 [0.880, 0.955] | 4.39 | No pasa por la pendiente: sigue en 3 |
| Tendencia y dispersión de las tarjetas | 6,357 | 0.984 [0.952, 1.019] | 2.20 | No pasa por la z: siguen apagadas |

- **Tendencia elegida:** promedio reciente con olvido 0.008 por día (pérdida 0.58344 en 3,556 partidos; sin tendencia, 0.58624).
- **Media de las tarjetas en 2026**, 5 ligas de la app: el modelo con `l2` = 20 espera 0.14 de más; con la tendencia, 0.04.
- **Portugal, tarjetas:** es la liga peor calibrada. Lo que el Diario muestra con 73% se cumple 67%. Se rotula aparte.
- `modelos/corners.py` ya sabe ajustar la tendencia y la dispersión, pero nadie las pide.
