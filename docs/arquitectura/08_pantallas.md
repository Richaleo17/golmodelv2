# 08 · Pantallas

Regla: R8. Decisión: [ADR 0011](adr/0011-la-pwa-es-la-pantalla-oficial.md).

## Las dos pantallas

| | PWA (`web/`) | Streamlit (`ui/app.py`) |
|---|---|---|
| Papel | La pantalla del producto. **Ser la única es (objetivo)** | **Congelada**: no recibe funciones nuevas |
| Dónde corre | Producción y local: la sirve la API en `/app/` | Solo local, con `docker compose` |
| Cómo habla con el backend | HTTP con token | HTTP con token; no abre conexiones a la base |

1. Toda función nueva se hace en la PWA.
2. Una función «existe» en producción solo si está en la PWA.
3. En Streamlit solo se corrigen errores. Se retira cuando sus funciones que valgan la pena estén en la PWA (objetivo).
4. Las dos cuentan los mismos partidos del día: `/dia` y `/resumen` (solo Streamlit) dejan fuera del conteo los cancelados,
   abandonados y pospuestos, igual que `/panel` (Diario y Ranking).
   - Un partido fuera del conteo sigue en `/dia` y `/resumen` solo si tiene picks, con el motivo en `fuera_del_conteo` y sin
     mercados.
   - «Exposición» es la cuenta del motor (`exposicion_dia_u`, de `servicios/prediccion.py::stake_comprometido`); la pantalla no
     la suma. Incluye los picks del día que ocupan el tope diario (`en_tope`), liquidados o no, salvo los anulados o
     descartados, y el Ticket V3 si lleva stake. El pick de un partido pospuesto sigue contando.
   - Cada día abre como una sesión nueva: los filtros, el texto escrito y el resumen generado no pasan de un día a otro. En
     «Capturar cuotas», la tabla y el formulario de una cuota todavía no lo cumplen (objetivo).
   - `/dia` ordena los partidos como `/panel`: por hora, liga y local. Dos partidos de la misma hora no cambian de lugar.
   - La tarjeta de un partido dice en las dos los titulares que faltan, las bajas probables y los factores, con los mismos textos.
   - Si un filtro, una búsqueda o un día dejan una lista vacía, se omite su gráfica o tabla y el resto de la vista sigue.
   - Lo comparan `tests/test_ui_paridad.py` y `tests/test_ui_listas_vacias.py`.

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

## Qué tan viejo es lo que se ve (PWA)
Vale para **todas** las pantallas, por un solo camino en `web/app.js`: `guardado` pide y guarda cada ruta, `pon` pinta y `alDia` pone al día.
- **La edad de arriba es la de lo pintado.** `#edad-datos`, en el encabezado fijo, dice de cuándo es el dato más viejo de esa pantalla,
  contado desde que se pidió. La edad de las cuotas va aparte: es la que mandó el servidor más los minutos que ya pasaron.
  Un panel que no se repintó sigue contando con la edad que tiene. No cuentan los resultados de algo que pidió la persona: el análisis de un
  boleto y la revisión de competiciones llevan su propia hora; la búsqueda del catálogo y la captura de cuotas no la llevan.
- **Lo guardado se enseña enseguida** y se cambia al llegar lo nuevo. «Cargando…» solo sale cuando no hay nada que enseñar.
- **Caduca a los 5 minutos** (`CADUCA_MIN`). Es menos de lo que tarda en haber algo nuevo (alineaciones cada 10 min; cuotas cada 2 h y antes
  de cada partido) y muy poco junto a los 375 min de «Cuotas vencidas» (`umbral_min.cuotas`, en `config/config.yaml`).
- Con la app a la vista lo caducado se vuelve a pedir solo, y también al volver de segundo plano y al recuperar la red. En segundo plano
  no se pide nada.
- **Si falla o se cuelga**, sigue lo guardado con el motivo, su edad y su hora. A los 10 segundos sin respuesta ya lo dice. Se repite cada minuto
  las tres primeras veces y luego cada 5 minutos. Lo guardado se pierde al cerrar la app.
- **Lo abierto o a medio escribir no se toca:** detalles, filtros, búsqueda y posición se conservan. Los formularios llevan `data-fijo` y no
  se vuelven a pintar; en Accesos se cambia lo de alrededor del nombre. Con un momio escrito, el monto a medias o una confirmación pendiente, la pantalla no cambia.
- **Un código recién creado** se queda a la vista hasta cambiar de pantalla o hacer otro cambio en Accesos.
- **Lo que contesta el servidor después de cerrar la sesión** se ignora: no llega a la pantalla ni cierra la sesión siguiente.
- Lo comprueban `tests/test_pwa_frescura.py` (todas las pantallas, sobre la página real), `tests/test_pwa_sin_navegador.py` y, donde hay
  Playwright, `tests/test_pwa_navegador.py`.

## R8 · Qué no hace una pantalla
1. **No importa el proyecto ni toca la base.** Lo único que `ui/app.py` importa del proyecto es la regla de acceso, que
   comparte con la API: `golmodel.acceso` y `golmodel.api.seguridad`. **Se cumple hoy: sí.**
2. **No calcula probabilidades, cuotas ni dinero.** Todo número llega calculado de la API; la pantalla da formato, ordena
   y filtra. Lo único que puede multiplicar es el monto que escribe la persona por el pago por unidad que mandó la API;
   y puede contar los minutos que lleva un dato en la pantalla.
   **Se cumple hoy: en parte.** El dinero ya cumple en toda la PWA: cuotas justas, mínimas y momios llegan hechos. Lo
   comprueban `tests/test_pwa_no_calcula.py` (`web/app.js` no tiene cuentas de más), `tests/test_pwa_sin_navegador.py` (lo que
   se pinta) y `tests/test_api_contrato_bd.py` (los campos llegan). `web/app.js` todavía saca tres promedios y conteos del
   Dashboard y el complemento de algunas probabilidades (1 − p) (objetivo: que lleguen hechos).
   - Si una jugada vale la pena lo dice el servicio (`valor`), y si su cuota mínima es estimada, también
     (`cuota_min_estimada`). La pantalla no compara la cuota de la casa con la mínima para decidirlo.
3. **Dice de dónde sale cada número.** Un momio «justo» (1/p) se rotula como tal y no se presenta como el que paga la
   casa; un porcentaje dice si es del mercado, derivado de él o del modelo propio ([07_decision.md](07_decision.md)).
   **Se cumple hoy: en parte.** Cumplen Diario, Ranking, Qué meter, Boletos de 7, Soñadoras, «Analizar mi boleto», NFL, NBA y
   tenis: el servidor manda `origen` y `origen_texto`, y la pantalla los pinta (`tests/test_textos.py`). Un pie de página no
   describe una mezcla que no vale para todos los renglones. El Ticket V3 lo dice en la PWA; falta pintarlo
   en el de Streamlit (objetivo).
   - La probabilidad del mercado no se presenta como ventaja, ni la confianza (respaldo de los datos) como seguridad de acertar.
4. **No guarda estado de negocio en el cliente.** En el navegador solo viven la sesión y preferencias. El service worker
   guarda solo la parte estática (`web/sw.js`).
5. **Escapa todo texto que no escribió el código** antes de ponerlo en la página. Lo comprueban `tests/test_pwa_escapes.py` y
   `tests/test_ui_escapes.py`. Un origen externo nuevo en `web/` (imágenes, letras, estilos) se agrega también a
   `CABECERAS_WEB` (`api/main.py`); si no, el navegador lo bloquea.
6. **Una vista nueva** sigue el patrón de las existentes en `web/app.js` y se anota en la tabla de arriba. Una pantalla
   nueva pide ADR.

## Acceso
Así debe ser. Estado: reservado.
- Toda ruta exige sesión, salvo la sonda de salud, inicio de sesión y los archivos estáticos de la PWA, que no contienen datos.
- Si falta configuración de seguridad, la app se cierra; no se abre.
- Dos roles: administrador y lector. El lector no modifica nada.
- Una ruta que modifica datos usa un método distinto de `GET`; una ruta solo para el administrador va bajo `/admin`.
- Toda ruta valida lo que recibe y le pone límite. Un error responde un mensaje corto, sin detalles internos.
- Una credencial nunca viaja en una dirección (URL) ni se escribe en un registro.
- La pantalla completa (Streamlit) no recuerda la sesión: pide la contraseña cada vez que se abre o se recarga. La PWA sí la
  recuerda, 30 días, salvo que antes se bloquee a la persona, se le dé un código nuevo o venza el suyo: entonces la cierra y
  dice qué pasó y qué hacer.
