# ADR 0014 · Pruebas antes de desplegar a producción

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-21)
- **Fecha:** 2026-12-11, con el contexto puesto al día el 2026-12-21
- **Reglas que toca:** R25, R26

## Contexto
- Cuando se propuso este ADR, cada commit a la rama de producción se desplegaba solo y ninguna prueba corría antes.
- Desde entonces la rama de producción es `main`. En cada PR y en `main` corren `pruebas`, con la suite completa, y
  `rapida` (`.github/workflows/pruebas.yml`), y Render espera a que pasen (`autoDeployTrigger: checksPass`, en
  `render.yaml`). Cada noche corre la suite completa, como aviso (`.github/workflows/nocturna.yml`).
- Un despliegue reinicia el contenedor y borra el estado en memoria.
- La suite completa tarda varios minutos; la prueba de arquitectura, segundos.
- Algunas pruebas dependen de la velocidad de la máquina o de la igualdad exacta de decimales.

## Decisión
1. Todo cambio entra por rama y pull request hacia `main`; no hay commits directos.
2. Una comprobación automática corre en cada pull request: `tests/test_arquitectura.py` (objetivo) + suite rápida (los
   archivos de `tests/suite_rapida.txt`). La suite completa, con PostgreSQL, corre cada noche y antes de unir cambios en
   áreas sensibles (lista en `09_proceso_de_cambio.md`).
3. Render despliega solo si la comprobación pasa.
4. **Orden:** una comprobación se vuelve obligatoria después de existir y estar en verde, nunca antes.
5. Las pruebas frágiles se corrigen o se apartan por nombre de la comprobación que bloquea, en una lista que solo se
   encoge.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Desplegar cada commit sin pruebas | Un error llega a producción en minutos, y con dinero de por medio no hay red |
| Despliegue manual desde Render | Evita sorpresas pero no corre pruebas; depende de acordarse |
| Correr siempre la suite completa en cada pull request | Es lo que se hace hoy; frena el ritmo, y por eso se parte en rápida y completa |
| Entorno de pruebas (staging) aparte | Útil, pero cuesta otro servicio y otra base; primero las pruebas automáticas |

## Consecuencias
- Un cambio tarda unos minutos más en llegar a producción.
- Si `main` queda en rojo, no hay despliegues hasta corregirlo o revertir.
- Hay que mantener la lista de la suite rápida.

## Cómo se comprueba
Un pull request con una violación de arquitectura no se puede unir; en Render, cada despliegue corresponde a un commit
con la comprobación en verde.
