# ADR 0006 · Una puerta de red, cadenas de respaldo y presupuesto

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Dice cómo debe ser. El estado de R17 y R28 es reservado.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R4, R5, R17, R28

## Contexto
- El fútbol nació con cadenas de respaldo: interruptor, presupuesto con reserva y registro de cada llamada en
  `llamadas_api` (`ingesta/proveedores/cadena.py`, `presupuesto.py`, `http.py`).
- Después se agregaron fuentes gratuitas que no tienen sustituto y van fuera de las cadenas, como ESPN, FotMob y el clima.
- Tres proveedores tienen costo o cupo: The Odds API (créditos del plan), Anthropic (uso) y API-Football (peticiones al
  día).

## Decisión
1. Toda salida a internet de `src/` pasa por `ClienteHTTP`: tiempo límite, reintentos y fila en `llamadas_api`.
2. Clientes, proveedores, interruptor y presupuesto se construyen en un solo lugar (`ingesta/proveedores/`; `jobs/` para
   las fuentes de cada deporte) y se pasan como parámetro.
3. Un proveedor con costo tiene un solo cliente; toda llamada con costo o cupo pasa por `Presupuesto`, y el gasto se lee
   de la base.
4. La reserva para cierres no la gasta nadie más y es como máximo el 30% del plan de cada llave. El plan y su día de
   reinicio son datos de cada despliegue y van en variables de entorno.
5. Los proveedores del fútbol que se sustituyen entre sí van en cadena y en `EQUIVALENCIA`
   (`ingesta/proveedores/registro.py`). Una fuente gratuita sin sustituto puede ir fuera de cadena, pero con
   `ClienteHTTP`, con nombre propio y sin tragarse los fallos.
6. La puerta no escribe secretos en registros ni los envía a otro dominio en una redirección.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Meter todo en cadenas (también ESPN, FotMob, deportes) | La cadena modela capacidades del fútbol con equivalencias; forzarla a fuentes sin sustituto no aporta |
| Un presupuesto por camino | Todos los caminos gastan de la misma cuenta; la reserva solo se protege con una cuenta única |
| Dejar `httpx` directo en lo «menor» | Cada salida directa repite tiempos límite, reintentos y registro, o se queda sin ellos |

## Consecuencias
- Se puede saber cuánto se gastó y en qué con una consulta a `llamadas_api`.
- Cada proveedor necesita su nombre en el `CHECK` de `llamadas_api.proveedor`.

## Cómo se comprueba
R4 y R5 en la prueba de arquitectura con sus listas vacías; pruebas propias para los puntos 3, 4 y 6.
