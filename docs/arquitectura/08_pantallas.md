# 08 · Pantallas

Regla: R8. Decisión: [ADR 0011](adr/0011-la-pwa-es-la-pantalla-oficial.md), propuesto: el dueño ya contestó que sí
(21-dic-2026) y falta su firma en el ADR.

## Las dos pantallas

| | PWA (`web/`) | Streamlit (`ui/app.py`) |
|---|---|---|
| Papel | La pantalla del producto. **Ser la única es (objetivo)** | **Congelada**: no recibe funciones nuevas |
| Dónde corre | Producción y local: la sirve la API en `/app/` | Solo local, con `docker compose` |
| Cómo habla con el backend | HTTP con token | HTTP con token; no abre conexiones a la base |

1. Toda función nueva se hace en la PWA.
2. Una función «existe» en producción solo si está en la PWA.
3. En Streamlit solo se corrigen errores. Se retira cuando sus funciones que valgan la pena estén en la PWA (objetivo).

## Dónde está cada función hoy

| Función | Pantalla |
|---|---|
| Entrar, estado y botones de actualizar | PWA |
| Diario y Ranking de fútbol | PWA |
| Córners, tarjetas y jugadores por partido | PWA |
| Aciertos y Dashboard | PWA |
| Parlays del usuario (Boletos de 7, Qué meter, Soñadoras) | PWA |
| NFL, tenis y NBA | PWA |
| Leer y analizar un boleto | PWA |
| Capturar cuotas pegando texto | PWA |
| Ticket V3 | PWA |
| Catálogo, alias, competiciones, usuarios y accesos | PWA |
| Valor y picks | solo Streamlit → PWA (objetivo) |
| CLV y resultados | solo Streamlit → PWA (objetivo) |
| Resolver conflictos entre fuentes | solo Streamlit → PWA (objetivo) |
| Alias pendientes | solo Streamlit → PWA (objetivo) |
| Capturar cuotas en tabla, una cuota o un SGP | solo Streamlit; se decide al llevarla o retirarla |
| Soñadoras de cuota alta y resumen para copiar | solo Streamlit; se decide al llevarlas o retirarlas |

Una ruta de la API que ninguna pantalla usa se conecta o se retira.

## R8 · Qué no hace una pantalla
1. **No importa el proyecto ni toca la base.** Lo único que `ui/app.py` importa del proyecto es la regla de acceso, que
   comparte con la API: `golmodel.acceso` y `golmodel.api.seguridad`. **Se cumple hoy: sí.**
2. **No calcula probabilidades, cuotas ni dinero.** Todo número llega calculado de la API; la pantalla da formato, ordena
   y filtra. Lo único que puede multiplicar es el monto que escribe la persona por el pago por unidad que mandó la API.
   **Se cumple hoy: en parte.** `web/app.js` todavía deriva cuotas justas, ganancias y promedios (objetivo: que lleguen
   hechos). La prueba no lee JavaScript; se revisa a mano.
3. **Dice de dónde sale cada número.** Un momio «justo» (1/p) se rotula como tal y no se presenta como el que paga la
   casa; un porcentaje dice si es del mercado o del modelo ([07_decision.md](07_decision.md)). (objetivo)
4. **No guarda estado de negocio en el cliente.** En el navegador solo viven la sesión y preferencias. El service worker
   guarda solo la parte estática (`web/sw.js`).
5. **Escapa todo texto que no escribió el código** antes de ponerlo en la página.
6. **Una vista nueva** sigue el patrón de las existentes en `web/app.js` y se anota en la tabla de arriba. Una pantalla
   nueva pide ADR.

## Acceso
Así debe ser. Estado: reservado.
- Toda ruta exige sesión, salvo salud, inicio de sesión y los archivos estáticos de la PWA, que no contienen datos.
- Si falta configuración de seguridad, la app se cierra; no se abre.
- Dos roles: administrador y lector. El lector no modifica nada.
- Una ruta que modifica datos usa un método distinto de `GET`; una ruta solo para el administrador va bajo `/admin`.
- Toda ruta valida lo que recibe y le pone límite. Un error responde un mensaje corto, sin detalles internos.
- Una credencial nunca viaja en una dirección (URL) ni se escribe en un registro.
