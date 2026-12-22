# ADR 0002 · Monolito por capas; no se reescribe

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-21)
- **Fecha:** 2026-12-11
- **Reglas que toca:** R0, R1, R2, R3, R6, R7, R18, R21

## Contexto
Lo que está bien y hay que conservar:
- El cálculo (`modelos`, `motor`, `backtest`) no toca base ni red.
- No hay ciclos de import al cargar módulos.
- Los tres deportes están aislados y cumplen un contrato de cuatro funciones.
- 16 tablas son inmutables y ningún código las modifica.
- Las pantallas solo hablan con la API.
- Hay más de mil pruebas que pasan.

Lo que está mal está **concentrado**:
- El orquestador vive en `ingesta/pipeline.py` e importa 8 módulos de `servicios`; `servicios` importa `ingesta`.
- `integracion` usa 4 funciones sueltas de `servicios`; 2 módulos de cálculo miran hacia arriba.
- `api/main.py` (49 rutas) lleva 18 llamadas SQL y 4 lanzadores de hilos.
- 15 dependencias en 8 archivos rompen las capas; 18 escrituras ajenas en 11 tablas.

## Decisión
1. El sistema sigue siendo **un solo programa** (monolito) con capas: base ← cálculo ← datos ← decisión ← integración ←
   servicios ← entradas ← pantallas. La tabla exacta está en `02_capas_y_dependencias.md` y en la prueba.
2. **No se reescribe.** Las capas se alcanzan con cambios dirigidos: mover el orquestador a la capa de casos de uso,
   bajar cuatro funciones de capa, sacar el SQL y los hilos de la API.
3. La lógica de negocio vive en las capas 1 a 4; las entradas y las pantallas no la contienen.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Reescribir desde cero | No hay evidencia de que lo dirigido no alcance: las violaciones son pocas y están localizadas. Se perderían las pruebas y la comparación con los datos de producción |
| Partir en servicios separados (API, worker, modelo) | Un solo dueño, un solo contenedor y una base chica: más piezas es más costo y más formas de fallar sin resolver ninguno de los problemas medidos |
| Dejarlo como está | Cada funcionalidad nueva aumenta el ciclo de paquetes y el tamaño de `api/main.py` |
| Arquitectura hexagonal completa (todo el SQL en repositorios) | La mayor parte del SQL vive en `servicios`; moverlo todo es casi una reescritura. Basta con «un dueño por tabla» (ADR 0005) |

## Consecuencias
- Agregar código tiene un lugar definido; la prueba lo vigila (objetivo).
- El orquestador cambia de paquete: hay que actualizar sus importadores (`api`, `jobs`, `scripts`, pruebas).
- `servicios` sigue teniendo SQL; no es una capa de repositorio pura.

## Cómo se comprueba
Las listas de excepciones de R1 y R2 vacías y el tope de SQL de la API en cero.
