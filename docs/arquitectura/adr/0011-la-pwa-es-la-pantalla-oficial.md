# ADR 0011 · La PWA es la única pantalla; Streamlit se congela

- **Estado:** propuesto. El dueño contestó que sí a la pregunta de fondo el 2026-12-21; falta su firma en el ADR.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R8

## Contexto
- En producción solo se sirve la PWA (`web/`, en `/app/`). Streamlit corre solo en local.
- Las dos pantallas ya no ofrecen lo mismo: unas funciones solo están en la PWA y otras solo en Streamlit (tabla en
  `08_pantallas.md`).

## Decisión
1. La **PWA es la única pantalla del producto**. Lo nuevo se construye ahí. (objetivo: aún faltan funciones por llevar)
2. Streamlit queda **congelado**: no recibe funciones nuevas; solo se corrigen errores.
3. Ninguna pantalla importa el proyecto, toca la base ni calcula probabilidades o dinero: todo sale de la API.
4. Se llevan a la PWA: resolver conflictos, alias pendientes, valor y picks, y CLV y resultados. Lo demás que solo está
   en Streamlit se lleva o se retira, función por función.
5. Streamlit se retira cuando el punto 4 esté terminado, con otra confirmación del dueño.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Mantener las dos pantallas a la par | Duplica cada función y ya se demostró que divergen |
| Volver a exponer Streamlit en producción | Otro proceso, otra superficie y otro inicio de sesión |
| Retirar Streamlit ya | Se perderían de golpe funciones que hoy no tienen otra pantalla |

## Consecuencias
- Hay una sola lista de lo que se puede hacer en producción: la tabla de `08_pantallas.md`.
- Las rutas que no usa ninguna pantalla se conectan o se retiran.
- Los cálculos que hoy hace `web/app.js` pasan a venir de la API.

## Cómo se comprueba
R8 en la prueba de arquitectura para Streamlit; revisión a mano de `web/app.js`; la tabla de `08_pantallas.md` sin filas
«solo Streamlit».
