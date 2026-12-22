# ADR 0007 · Un contenedor, dos procesos, una instancia; los hilos nacen en `jobs/`

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  El punto 1 describe el código; los demás son objetivo.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R12, R14, R20, R22, R23

## Contexto
- Producción es un contenedor con dos procesos: el de cierre y uvicorn (`scripts/arranque_nube.sh`). Dentro de uvicorn
  viven el hilo automático (`jobs/automatico.py::arrancar`) y los hilos de los botones de actualizar.
- No hay planificador: son bucles con espera.
- En un despliegue sin disco, la plataforma puede levantar el contenedor nuevo antes de apagar el viejo: durante un rato
  hay dos copias, aunque el servicio declare una sola instancia.

## Decisión
1. Se mantiene **un contenedor** con **dos procesos**: API (con el hilo automático) y cierre. El cierre sigue aparte para
   que un ajuste largo del modelo no le quite tiempo a la cuota de cierre, que tiene hora fija.
2. **Una sola instancia** del servicio principal, declarada en `render.yaml`. Declararla no evita el solape de un
   despliegue: la protección es el punto 4.
3. Los hilos solo se crean en `jobs/`. La API pide a `jobs/` que lance una corrida; no crea hilos ni guarda su estado.
4. Todo trabajo de fondo corre bajo el candado consultivo de su tipo y deja fila en `ejecuciones`. Si el proceso muere,
   la fila se cierra como `error` **cuando el candado de su tipo está libre**; nunca por el solo arranque de otro
   contenedor.
5. Cada trabajo de fondo anota un latido en la base.
6. El proceso de cierre lo relanza un bucle en `scripts/arranque_nube.sh`, sin costo. Un servicio aparte en Render solo
   se considera si los latidos muestran caídas.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Meter el cierre como otro hilo de la API | Un ajuste pesado del modelo en el mismo proceso puede retrasar la cuota de cierre |
| Cola de trabajos (Celery, RQ) o `apscheduler` | Más piezas; el problema no es agendar, sino que todo trabajo deje rastro y tome candado |
| Cron de Render para la corrida diaria | Parte la lógica de «qué toca ahora» entre Render y el código; hoy vive en un solo lugar (`jobs/automatico.py::decidir`) |
| Varias instancias | No hay carga que lo pida, y exige cumplir antes el punto 4 |

## Consecuencias
- El estado de los trabajos se lee de `ejecuciones`, no de variables globales.
- Hay que ampliar los tipos permitidos de `ejecuciones` (migración) para otros deportes y parlays.
- Las llamadas a proveedores de esos trabajos pasan a tener su ejecución asociada.

## Cómo se comprueba
La lista de excepciones de R12 vacía y sin estado de trabajos en la deuda de R14; matar el contenedor a media corrida y
ver la fila cerrada cuando su candado queda libre; dos contenedores a la vez y una sola corrida de cada tipo.
