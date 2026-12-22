# ADR 0003 · PostgreSQL es el único estado duradero y la única coordinación entre procesos

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Describe algo que el código ya cumple **en parte**.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R11, R14, R22

## Contexto
- El contenedor de producción se reinicia con cada despliegue y no tiene disco persistente.
- En el mismo contenedor corren dos procesos con memoria separada (`scripts/arranque_nube.sh`) y varios hilos.
- El modelo de clubes y los calibradores ya se guardan en la base; `src/` no escribe archivos.
- El pipeline de fútbol ya se coordina con un candado consultivo (`db.py::bloqueo`).

## Decisión
1. Todo estado que deba sobrevivir a un reinicio vive en PostgreSQL. `src/` no escribe archivos.
2. Dos procesos o hilos se coordinan solo por la base: candados consultivos, índices únicos y filas de estado.
3. En memoria solo puede vivir caché recalculable o un freno, y está inventariado (`04_procesos.md`). (objetivo)

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Redis o una cola de trabajos | Otra pieza que pagar y operar; los candados y tablas de PostgreSQL alcanzan para un contenedor |
| Disco persistente con archivos de modelo | Rompe «todo está en la base» y la copia de producción dejaría de ser completa |
| Candados y banderas en memoria | No sobreviven a un reinicio ni se ven entre procesos |

## Consecuencias
- Una copia de la base es una copia completa del sistema.
- Lo que hoy no cumple es deuda con nombre: la tabla «Deuda» de R14 en `04_procesos.md`.

## Cómo se comprueba
R11 y R14 en la prueba de arquitectura; para R22, que toda corrida tenga fila en `ejecuciones`.
