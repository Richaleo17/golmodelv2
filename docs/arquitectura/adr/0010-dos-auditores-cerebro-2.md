# ADR 0010 · Dos auditores distintos llamados «Cerebro 2»

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Registra lo que hay en el código y fija nombres.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R1, R10 (sin cambios)

## Contexto
El paquete `cerebro2/` contiene dos componentes sin código común que las pantallas y los documentos llaman igual:

| | Auditor de riesgo del ticket | Auditor de piernas |
|---|---|---|
| Código | `cerebro2/riesgo.py::evaluar`, `benchmark_mercado.py`, `decision.py` | `cerebro2/parlays.py` (`consenso`, `veredicto`) |
| Cuándo corre | En cada recálculo de fútbol, solo si hay ticket | Al armar los parlays del usuario, por pierna |
| Qué audita | El Ticket V3 completo, con compuertas | Cada pierna de fútbol contra la mediana de 3 o más casas |
| Umbrales | `config/v3_umbrales.yaml` | Veto y reservas en `config/config.yaml`, `parlays_usuario.cerebro2` |
| Qué comparten | `cerebro2.consenso_mercado`, en `config/v3_umbrales.yaml` | el mismo bloque |
| Dónde deja rastro | `auditoria_decisiones`, `evaluaciones_riesgo` | Cada pierna de `parlays_registro` |

`docs/v3_cerebro2_diseno.md` describe solo al auditor de riesgo del ticket.

## Decisión
1. Son dos componentes. Se nombran siempre **auditor de riesgo del ticket** y **auditor de piernas** en código nuevo,
   documentos y textos de pantalla.
2. Los dos viven en `cerebro2/`, que no importa `servicios`, `integracion` ni las entradas.
3. Cada uno conserva su versión y su fuente de umbrales; un umbral nuevo va en el archivo de su auditor, no en el del
   otro.
4. No se fusionan ni se crea un tercer auditor sin ADR.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Fusionarlos en uno | Auditan cosas distintas con datos distintos; sería reescribir sin evidencia de mejora |
| Mover el auditor de piernas fuera de `cerebro2/` | Rompería imports y pruebas sin aclarar más que un buen nombre |
| Retirar el auditor de riesgo del ticket | Es una decisión de producto que depende de validar el Ticket V3, no de esta norma |

## Consecuencias
- `docs/v3_cerebro2_diseno.md` debe decir que cubre solo a uno de los dos.
- La pantalla debe distinguirlos cuando muestre un veredicto.

## Cómo se comprueba
R1 (imports de `cerebro2`) y R10 (solo `cerebro2/persistencia.py` escribe `auditoria_decisiones` y
`evaluaciones_riesgo`).
