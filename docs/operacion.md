# Operación de golmodelv2 (costo $0)

## 1. Conseguir las llaves gratuitas
| Variable | Dónde | Plan gratis |
|---|---|---|
| `API_FOOTBALL_KEY` | dashboard.api-football.com | 100 requests/día |
| `ODDS_API_KEY` | the-odds-api.com | 500 créditos/mes |
| `FOOTBALL_DATA_ORG_KEY` | football-data.org/client/register | 10 requests/min (respaldo) |

Copia `.env.example` a `.env` y llénalo. Si falta una llave, ese proveedor se omite de su cadena de respaldo.

## 2. Levantar todo
```bash
docker compose up -d --build
```
- PostgreSQL crea el esquema y el seed la primera vez.
- Antes que la app corre `migrar`: pone la base al día y termina. Si no puede, `api` y `worker` no arrancan; el motivo se ve con `docker compose logs migrar`.
- La UI queda en http://localhost:8501 y la API en http://localhost:8000/docs.
- El `worker` es el único proceso automático: toma el snapshot de cierre 5 minutos antes de cada partido con picks. **Necesita la PC encendida.** Si está apagada, el cierre se completa con el CSV de football-data, o el pick queda "sin CLV".

## 3. Carga inicial del histórico (una vez)
```bash
docker compose run --rm api python scripts/cargar_historico.py --temporadas 5
```
Si Understat escribe un equipo distinto que football-data, el nombre queda en **Datos → Nombres sin resolver**. Resuélvelo ahí y vuelve a correr el script; es idempotente.

## 4. Uso diario
1. **Actualizar datos**: una vez al día. Corre resultados, liquidación y CLV, reajuste del modelo (calibración semanal si pasaron 7 días), lesiones, alineaciones, cuotas y recálculo. En la nube corre sola a las 07:10 y la calibración semanal va aparte, de madrugada; lo que falle se repite a los 15 minutos. Cuesta unos 12–20 requests de API-Football y ~2 créditos de cuotas por liga.
2. **Actualizar solo cuotas**: cerca de los partidos. Cuesta ~2 créditos por liga.
3. **Captura manual**: BTTS, "equipo anota", doble oportunidad y SGP no vienen en las APIs gratis. Captura la cuota de tu casa y luego pulsa **Datos → Recalcular con mis cuotas**, que no gasta consultas. "Actualizar solo cuotas" también sirve, pero si no llegan cuotas nuevas no recalcula.

## 5. Antes de verificar las llaves (primer día)
Revisa los puntos marcados `# VERIFICAR EN DOCUMENTACIÓN` contra la respuesta real:
- API-Football `/status` y `/leagues?id=262`: acceso del plan gratis a la temporada actual; año de temporada de Liga MX.
- The Odds API `/v4/sports` (no gasta créditos): claves de Liga MX, MLS y Brasil; que `pinnacle` aparezca en la región `eu`.
- football-data `notes.txt`: columnas de cierre por liga.

## 6. Regla de dinero real
La pestaña **CLV** cuenta partidos independientes. Solo cuando haya **≥ 300** y la **cota inferior al 95% del CLV medio sea > 0** aparece "¿Dinero real? Sí". Hasta entonces, todo es paper trading.

## 7. Demostración sin llaves
```bash
python scripts/demo_simulado.py --admin-dsn "postgresql://postgres@/postgres?host=...&port=..."
```
```bash
API_URL=http://localhost:8000 GOLMODEL_FECHA=<fecha impresa> streamlit run ui/app.py
```
La liga y las cuotas de la demo son **simuladas**.

## 8. Pruebas
```bash
pytest
```
Las de integración necesitan PostgreSQL vía `GOLMODEL_TEST_ADMIN_DSN`; sin él se omiten. Con `GOLMODEL_REQUIRE_DB=1` fallan en vez de omitirse: así corren en GitHub.

- **Solo las que no usan base:** `pytest $(grep -v '^#' tests/suite_rapida.txt)`, o `pytest -m "not base"`.
- **En cada pull request y en cada cambio a `main`** corren los jobs `pruebas` (todo, con base), `rapida` (sin base) y `arquitectura` (las reglas de `docs/arquitectura/`, sin base). Render despliega cuando pasan **todos**, no solo `pruebas`. `tests/exclusiones_ci.txt` lista las pruebas que ahí no bloquean, con su motivo.
- **`pruebas` suma seis partes.** La suite corre repartida en `parte 1` a `parte 6`, al mismo tiempo; si `pruebas` sale en rojo, la falla está en la parte en rojo; si ninguna parte está en rojo, falló la suma y el motivo sale en el propio job `pruebas`. GitHub crea ese check cuando terminan las partes. Para repetir una en tu computadora: `pytest --parte=2/6` (con la misma base de pruebas). Un archivo de prueba nuevo entra solo. Si las partes se acercan a su tope de 30 minutos, se agrega una en `.github/workflows/pruebas.yml`: el número en `matrix` y su línea en `outputs`.
- **Cada noche** corre `nocturna`: todo, también las excluidas. Es informativa: si algo falla lo deja como aviso en la pestaña Actions y no detiene despliegues.

```bash
psql -v ON_ERROR_STOP=1 -f db/tests/test_schema.sql
```
Corre las pruebas del esquema.

## 9. Celular, amigos y contraseñas
La app corre en tu computadora (encendida, con Docker abierto); el celular o la computadora de tu amigo solo son pantallas.

**Contraseñas (una vez).** Sin contraseña la app NO muestra nada cuando está abierta a la red. Dentro de la carpeta del proyecto:
```bash
printf '\nAPP_PASSWORD=TuClaveAdmin\nAPP_VIEWER_PASSWORD=ClaveParaTuAmigo\n' >> .env
```
```bash
printf '\nAPP_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
```
```bash
docker compose up -d --force-recreate
```
Cambia `TuClaveAdmin` y `ClaveParaTuAmigo` por claves largas, **solo letras y números**.
- **Llave de las sesiones** (`APP_SECRET`, la crea el segundo comando): la pantalla completa (8501) y la API la comparten para reconocerse; si falta, la pantalla te dice cómo crearla. No la escribes al entrar ni se la das a nadie.
- **Administrador** (`APP_PASSWORD`): todo, incluido actualizar, capturar cuotas y resolver nombres.
- **Consulta** (`APP_VIEWER_PASSWORD`): ve todo, no puede cambiar nada. Es la que le das a tu amigo.
- La pantalla completa (8501) no recuerda la sesión: pide la contraseña cada vez que la abres o la recargas. La app del celular (`:8000/app/`) sí te recuerda 30 días en ese dispositivo. Un enlace guardado de antes, con `?s=`, sigue abriendo la pantalla completa hasta que venza (30 días desde que se creó): es una llave, así que no lo compartas y bórralo de tus favoritos. Si lo compartiste, cambia `APP_SECRET`.
- 5 intentos fallidos en 10 minutos bloquean el acceso 5 minutos; entrar bien no borra los fallos anteriores. Cambiar cualquier contraseña o `APP_SECRET` cierra **todas** las sesiones y los enlaces guardados, también los de quien no cambió de clave: cada quien vuelve a entrar.

**En tu WiFi (casa):**
```bash
ipconfig getifaddr en0
```
Imprime la IP de tu Mac. En el celular, en la misma WiFi, abre `http://ESA_IP:8501`.

**Desde cualquier lugar, sin instalar nada a tu amigo (Cloudflare, gratis):**
```bash
brew install cloudflared
```
```bash
cloudflared tunnel --url http://localhost:8501
```
Imprime un enlace `https://algo.trycloudflare.com`: ábrelo en el celular o mándaselo a tu amigo junto con su contraseña de consulta. El enlace cambia cada vez que lo abres, y deja esa terminal abierta mientras lo uses. *(No pude probar este paso desde mi entorno: si falla, avísame.)*

**Más privado (Tailscale, gratis):** instálalo en tu Mac y en los celulares, con tu cuenta o compartiendo la Mac con tu amigo; abre `http://IP_DE_TAILSCALE:8501`. Nadie fuera de tu red privada puede siquiera ver la pantalla de acceso.

**Para dejarla solo en tu computadora y sin contraseña:** pon `UI_BIND=127.0.0.1` en el `.env` y reinicia.

**Qué no se expone:** la base de datos y la API interna siguen cerradas a tu computadora; solo la pantalla (puerto 8501) está abierta, y con contraseña.

### Códigos personales
Para saber quién entra y poder sacar a una sola persona, dale su propio código en lugar de la contraseña de consulta. Se manejan en la app del celular, como administrador: **Datos → Accesos**.
- **Crear:** escribe el nombre y toca «Crear código». El código se muestra una sola vez; entrégaselo en privado. Sirve para entrar las veces que haga falta, solo de consulta.
- **Caducan.** Cada código vale 90 días (`usuarios.codigo_dias` en `config/config.yaml`; cambiarlo no mueve los que ya diste). La lista dice cuándo vence cada uno y marca con ⚠ los que vencen en 14 días o menos. Al vencer, la persona sale y la pantalla le dice que te pida uno nuevo. Las contraseñas de administrador y de consulta no caducan.
- **Código nuevo:** antes de que venza, o si alguien más pudo verlo. El anterior deja de servir y se cierran las sesiones de esa persona; entra con el nuevo.
- **Bloquear:** la deja fuera al instante. «Reactivar» le devuelve el acceso con el mismo código y las sesiones que tenía: si el problema fue que alguien más conoce su código, dale primero un código nuevo y luego reactívala.
- **Acciones de administración** (abajo, en la misma pantalla): qué cambió el administrador, cuándo, desde qué dispositivo e IP, y qué valor había antes. No se puede borrar ni editar, y nunca guarda códigos ni contraseñas. Lo que haces en la pantalla completa (puerto 8501) sale con dispositivo «otro» y la IP de tu servidor. Las corridas de NFL, tenis y NBA todavía no salen ahí.

Los códigos que ya habías dado antes de que existiera la caducidad vencen 90 días después de instalar esa versión.

### Si alguien tomó el admin
Úsalo si ves en **Datos → Accesos** una entrada, una persona o un cambio que no reconoces, o si alguien más supo tu contraseña. Sigue el orden: mientras no termines el paso 1, quien entró puede deshacer lo que hagas en los demás.

1. **Cambia las tres llaves de una vez.** En Render: tu servicio → **Environment** → cambia `APP_PASSWORD`, `APP_VIEWER_PASSWORD` y `APP_SECRET`, y guarda **una sola vez**, al final. Las dos contraseñas, nuevas, largas y que no uses en otro lado; `APP_SECRET`, un valor al azar de 32 caracteres o más (el de `openssl rand -hex 32`). Esto cierra todas las sesiones, también la tuya. En tu computadora son las mismas tres líneas en `.env` y después `docker compose up -d --force-recreate`.
2. **Entra con la contraseña nueva.** Espera a que Render marque el despliegue como «Live» y abre la app. Si todavía entras con la contraseña anterior, el paso 1 no quedó: revísalo antes de seguir.
3. **Bloquea a quien no reconozcas.** En **Datos → Accesos**, toca «Bloquear» en cada persona que no hayas creado tú. Es necesario aunque ya cambiaste las llaves: los códigos personales no dependen de ellas.
4. **Dale «Código nuevo» a todas las demás**, sin saltarte a nadie, y entrégalos en privado. Así deja de servir cualquier código que alguien más haya visto o cambiado.
5. **Revisa «Acciones de administración»** desde el primer día raro y anota lo que no hiciste tú. Cada fila trae el valor anterior:
   - Un nombre de equipo mal resuelto o un conflicto de resultado: ya no se corrigen desde la pantalla. Guarda la fila (o una captura) y pide la corrección antes de usar los picks de ese partido.
   - Una cuota manual: captura otra vez la correcta; vale la más reciente. Después, **Datos → Recalcular con mis cuotas**.
   - Un pick marcado: no se borra; anótalo para no contarlo.
6. **Comprueba.** En un dispositivo donde tenías la sesión abierta, la app debe pedirte la contraseña. Al día siguiente, en «Últimos accesos» y en «Acciones de administración» solo debe haber cosas tuyas y de tu gente.

Si crees que alguien entró a tu cuenta de **Render** o de **GitHub**, y no solo a la app, empieza por ahí: cambia esa contraseña, activa la verificación en dos pasos y cierra las otras sesiones. Después cambia también las llaves de los proveedores y la contraseña de la base, y sigue los seis pasos.

## 9a. App del celular (PWA): `http://IP:8000/app/`
Además de la pantalla completa (Streamlit, puerto 8501), la API sirve una **app pensada para el celular** con el aspecto del v1: tema oscuro, menú inferior y 5 pantallas — **Diario · Qué meter** (ticket V3 y, si lo enciendes, el banner rojo BETA) **· Soñadoras · Cuotas · Datos**. Usa las mismas contraseñas (administrador y consulta).

**Abrirla en tu WiFi:**
```bash
ipconfig getifaddr en0
```
En el celular, en la misma WiFi, abre `http://ESA_IP:8000/app/` y entra con tu `APP_PASSWORD` (o la de consulta). Para tenerla como ícono: en iPhone, Safari → Compartir → «Agregar a pantalla de inicio»; en Android, Chrome → menú → «Agregar a pantalla de inicio».
- El administrador ve todo, incluidos los botones de **actualizar** y la **captura de cuotas**; el de consulta solo ve (la API rechaza con 403 cualquier escritura, aunque alguien manipule la pantalla).
- **La API ahora tiene candado:** sin `APP_PASSWORD` en `.env` y abierta a la red **no responde nada** (503). Para dejarla solo en tu computadora, pon `UI_BIND=127.0.0.1` en `.env`.
- Límites honestos: por ser `http` (no `https`) el navegador no instala la PWA completa ni guarda la app sin conexión; funciona como página y como ícono. Para eso haría falta `https` (Tailscale con certificado o Render). Resolver nombres de equipo y conflictos de datos sigue siendo solo de la pantalla completa (8501, en tu computadora).
- **Diario (varios días):** muestra hoy y los próximos 3 o 7 días. Cada partido trae una tarjeta por mercado — quién gana, primer gol (aproximado), más de 1.5, más de 2.5, ambos anotan, menos de 3.5 — con su porcentaje, nivel ALTA/MEDIA/BAJA y **cuota mínima** (la que da valor). Córners y tarjetas no están modelados. «Qué meter» y «Soñadoras» no cambian.
- **Cuotas → Analizar mi boleto (solo administrador):** subes la captura, el modelo (Anthropic, vía `ANTHROPIC_API_KEY` del servidor; cada lectura consume tu crédito) la lee, **tú confirmas o corriges** selecciones y cuotas, y se calcula la probabilidad conjunta (motor V3), el EV con tu cuota total y qué pasa al quitar cada partido. Cada partido entra con la misma probabilidad que decide en el Diario: la del mercado, mezclada con el modelo solo si hay un α medido. Solo entran partidos programados con modelo y con cuotas de las casas; el resto se avisa. Es análisis estadístico, no una garantía.
  - **Qué mercados entran:** solo los de los 90 minutos que la app calcula, de una lista cerrada en `servicios/boleto.py`: ganador (1X2), doble oportunidad, ambos anotan, más/menos goles 0.5 a 4.5 y «un equipo anota».
    Se entienden en español, inglés y portugués, abreviados, pegados o en dos líneas; «90'», «tiempo reglamentario» y «tiempo regular» no cambian nada. Si la fila dice algo que la app no conoce (otro periodo, tiempo extra, clasificación,
    hándicap, goles de un equipo, combinados, córners, tarjetas, otra línea…), sale como «Mercado no modelado» con el texto leído y no se puede elegir a mano, aunque falte saber cuál es el partido. Si el mercado se conoce y solo falta un dato (la línea, el equipo, el sí/no),
    lo eliges tú. La liga («Ganador - Liga MX») o el partido («Cruz Azul vs América - Ganador») junto al nombre no estorban. Una promoción no entra: «Pago anticipado» cambia cuándo se paga y «Cuota mejorada», sola, no dice qué mercado es. Para aceptar un nombre nuevo se agrega a la lista y a la tabla de `tests/test_boleto_normalizar.py`.
  - **Tamaño de la captura:** hasta 8 MB por petición, que cubre de sobra las capturas que prepara la app. Si sale «La petición es demasiado grande», recórtala o súbela en dos partes. El tope está en `config.yaml` (`api.max_cuerpo_kb`).
  - **Tope de lecturas por día:** `boleto.max_lecturas_dia` en `config/config.yaml` (30; 0 apaga la lectura). Cada foto que sale hacia Anthropic cuenta una, aunque falle o la repitas; la que no llegó a salir no cuenta. El conteo está en `llamadas_api` (proveedor `anthropic`) y empieza de nuevo a medianoche, hora de CDMX. Al llegar al tope la pantalla dice que ya se usaron las lecturas de hoy; analizar un boleto ya leído sigue funcionando.
  - **Abreviaturas de la casa («CHE», «MCI», «RMA»):** se entienden por el partido completo, no una por una. El par solo se acepta si entre los partidos programados hay UNO donde ambos equipos encajan; si hay varios (p. ej. «MAN - CHE» con Man City y Man United), la pantalla te deja elegir y no adivina. Las abreviaturas se derivan del nombre (no hay lista de la casa); si la tuya no se deriva (p. ej. «BHA» para Brighton), agrégala en **Datos → Catálogo de equipos** como alias. Anthropic también puede devolver el nombre completo, pero solo vale si ese partido está programado. Siempre te muestra «entendí X como Y: confírmalo».
  - **Boletos largos (Draftea, ~24 selecciones):** la captura se parte en tramos de 1400 px de alto (con solapamiento) y se manda completa; antes se achicaba a 1600 px y la respuesta se cortaba a los 1800 tokens («la lectura llegó incompleta»). El servidor junta los tramos y quita lo repetido. Máximo 10 tramos; si hace falta, sube dos capturas. Entiende el formato de Draftea: «GOLES TOTALES 90'», flechas ↑ (más) y ↓ (menos), cuotas «1.16x», «Entrada», «Momio» y «Ganancia potencial».
  - **Selecciones nacionales:** sus abreviaturas no se derivan del nombre en inglés de The Odds API («Spain» ≠ «ESP», «Germany» ≠ «ALE»), así que hay una tabla de equivalencias (`servicios/selecciones.py`): códigos FIFA más las variantes en español confirmadas con una captura real (ING, ALE, HOL, PRT, RKS). Otras variantes en español (SUE, DIN, ESC, GAL…) son candidatas no verificadas con la casa; si falta alguna, agrégala como alias en Datos → Catálogo. Una selección solo acepta sus códigos (no derivados: «NOR» es Noruega, no Irlanda del Norte) y un texto de 2-4 letras nunca se empareja por parecido difuso («AND» no es «Bosnia and Herzegovina»).
  - **Comprobación de la lectura:** en un parlay el momio es el producto de las cuotas. Si se leyeron todas las cuotas y el momio, la pantalla dice si el producto coincide (tolerancia 2 %); si no coincide, casi seguro hay una cuota mal leída o falta/sobra una fila. Solo valida los números, no los equipos.
  - **Fecha de cada fila:** se lee la fecha (DD/MM) y se usa para afinar, nunca para relajar: desempata abreviaturas ambiguas, rechaza un partido que encaja por nombre pero es de otra fecha (te deja elegirlo) y explica por qué no hay partido («todavía no está cargado», «ya pasó»).
  - **Límite real — ventana de carga:** la app solo carga partidos de hoy + 3 días (`recalculo.dias`). Un boleto que abarca más días (p. ej. del 12 al 15) no se puede analizar entero de una vez: las filas de los días aún no cargados salen como «todavía no lo tiene cargado». Ampliar la ventana para competiciones solo mercado es posible, pero puede gastar más créditos de The Odds API por actualización (decisión del responsable).
  - **Dinero:** el EV, la cuota mínima y el stake ya descuentan los impuestos, una vez sobre el pago del boleto. La cuota justa de cada selección va antes de impuestos.
  - **Stake de referencia:** sale solo si el boleto entró completo, todos sus partidos tienen matriz de mercado y el EV pesimista, después de impuestos, pasa `umbral_ev_cons_ticket` (5 %). Si no, dice por qué; lo normal es «sin ventaja medible: la probabilidad es la del mercado». No cuenta lo que ya apostaste ese día. La probabilidad conservadora es un escenario pesimista, no validado.
  - **EV con la cuota correcta:** el EV de cada bloque usa la cuota de lo que SÍ entró a ese cálculo: la cuota total solo si entró todo el boleto; si no, el producto de sus cuotas. No hay EV si falta alguna cuota, o si queda una parte del boleto con varias selecciones del mismo partido (la casa paga por ellas menos que el producto). Usar la cuota total con la probabilidad de una parte inflaría el EV.
    Cada fila leída lleva su número («[fila 2 de 5]»); por él se sabe si alguna quedó fuera (mercado no modelado, partido no encontrado o quitada por ti), y se avisa. Si están todas y el total es más alto que el producto de las cuotas, el EV usa el total y sale un aviso: solo es correcto si la casa dio un bono. Si subes el boleto en dos capturas, borra la cuota total: es la de las dos partes juntas. Máximo 40 selecciones por boleto.
  - **Partidos solo mercado y líneas 0.5 / 4.5:** el motor V3 no cubre las competiciones solo mercado (selecciones, copas…) ni las líneas 0.5 y 4.5. Esos partidos se evalúan **aparte**, con la misma probabilidad que el Diario, y se multiplican **suponiendo independencia**; se muestran como «Boleto completo (aproximado)» con su propio aviso. Es menos confiable que la conjunta calibrada del motor V3 y nunca se presenta como tal. La probabilidad es la de las casas, sin margen, salvo en selecciones nacionales con modelo propio: ahí va mezclada con ese modelo y la nota del partido lo dice con el mismo rótulo que el Diario («modelo propio 35% + mercado 65%»). Si un partido solo mercado aún no tiene cuotas suficientes, se dice y se pide «Actualizar solo cuotas».
  - **Qué sube la probabilidad:** con los números del propio motor (no texto libre de Anthropic): cambiar una selección por su alternativa más segura (más de 2.5 → más de 1.5, ganador → doble oportunidad) o quitar un partido, ordenado por cuánto sube la probabilidad conservadora. Lo más probable **paga menos** y puede bajar el valor: se da la cuota justa nueva, antes de impuestos. Después de cambiar, vuelve a analizar el boleto: el total debe pagar al menos su cuota mínima con impuestos, que van una vez por boleto. No modela motivación ni rotaciones (equipos ya clasificados o sin nada en juego); el análisis lo avisa.
- **Datos → Catálogo de equipos:** busca un equipo y ve su nombre canónico, cómo lo llama cada API (football-data, API-Football, The Odds API, manual), sus ligas y sus abreviaturas derivadas. El administrador puede agregar alias (un alias no puede apuntar a dos equipos: tampoco si otro ya se llama así o lo tiene en otra fuente, con o sin mayúsculas y acentos). Si un nombre vale en una sola liga («Santos» es Santos Laguna en la Liga MX y el de Brasil en el Brasileirão), sale con el código de la liga en vez del de la API. Es el mismo catálogo `equipos` + `equipo_alias` de siempre: no hay tabla nueva.
- **Partidos `MK:…` (solo mercado):** competiciones sin modelo propio (p. ej. la Champions femenil). Su porcentaje es el del mercado (casas, sin margen), no una opinión del modelo; por eso no entran a los tickets V3 ni al análisis conjunto de un boleto.
- **Liga MX Femenil y Champions femenil:** entran por esa misma vía, solo si **The Odds API** las ofrece (y las marca activas) con partidos en la ventana; no hay histórico ni modelo propio. **Datos → Competiciones solo mercado → «Revisar qué ofrece The Odds API»** (solo administrador, no gasta créditos) dice con certeza si la API la ofrece y con qué clave, en vez de adivinarla. Si dice que no, no hay partidos ni cuotas de esa liga en este sistema; otra fuente (p. ej. API-Football) sería una integración nueva y distinta. Sus equipos se guardan como «Arsenal Femenil», aunque la API los llame «Arsenal». Con el tope de créditos por actualización, las femeniles pedidas tienen la misma prioridad que la Champions (antes quedaban al final).
- Para que llegue a tu Mac un cambio: `git pull origin v3` y `docker compose up -d --build` (api, pantalla completa y worker comparten una sola imagen; reconstruir una sola cosa deja la otra con código viejo y la pantalla completa mostraría «401: No autenticado»).

## 9b. Capturar cuotas de tu casa (Draftea)
Pestaña **Capturar cuotas**:
- **Pegar lista (rápido):** una línea por partido, local primero: `Napoli - Lazio 2.26 3.64 2.92`. Con 5 cuotas agrega más/menos 2.5; con 7, ambos anotan. Primero «Revisar sin guardar»: ves qué partido reconoció, y nada se guarda si hay duda. Luego «Guardar y recalcular».
- **Tabla del día:** una fila por partido con columnas Local, Empate, Visita, Más 2.5, Menos 2.5.
- **1 cuota o SGP:** para mercados fuera de la lista rápida.
- Truco: mándale a Claude la captura de tu casa y pídele la lista en este formato.
- Guardar recalcula los picks sin gastar consultas de API («Recalcular con mis cuotas»).

## 10. Si falta una liga
Abre **Partidos → Cobertura por liga**: dice, por liga, cuántos partidos de histórico hay, cuántos próximos y por qué falta alguno.
- **Sin histórico:** carga con `scripts/cargar_historico.py --ligas ...` (el panel te da el comando).
- **Nombres por revisar:** pestaña Datos.
- **Sin base suficiente:** la liga casi no tiene partidos en los últimos 12 meses (`modelo.densidad_min`, partidos por equipo) y el modelo no la predice.
  No se vuelve a pedir su histórico cada día: las fuentes de hoy no lo tienen. Regresa sola, en el siguiente ajuste, cuando junte partidos.
- **Faltan N resultados de partidos ya jugados** (Bundesliga y Eredivisie, `modelo.ligas_aparte`): mientras falten más de `modelo.hueco.partidos` de hace más
  de `modelo.hueco.dias` días, el modelo no usa la liga y no hay predicciones nuevas de ella. La actualización completa baja la temporada de
  football-data.co.uk y llena el hueco. Si no puede, el mismo renglón dice por qué, y lo que lo impidió deja en error la etapa «Resultados y xG»:
  - *Trae equipos que no se reconocen:* di cuáles son en «Nombres por revisar» (pestaña Datos) y vuelve a actualizar. No uses `cargar_historico.py` antes:
    los daría de alta como equipos nuevos.
  - *El archivo llega hasta tal día y después se jugaron más:* hay que esperar a que football-data lo publique. Se vuelve a pedir en cada actualización completa.
  - *No se pudo comprobar con ESPN:* se vuelve a intentar solo. Si pasan los días y sigue igual, corrige a mano los partidos que nombra.
  - Un aviso de la etapa que diga que unos partidos *quedan como aplazados* no detiene a la liga. Revisa si alguno sí se jugó.
- **Sin partidos próximos:** puede ser receso de la liga. El calendario viene de API-Football, football-data.org, The Odds API y TheSportsDB, en ese orden de respaldo.

## 11. Ligas y créditos
Ligas activas (en `config/config.yaml → ligas_activas`): Premier, La Liga, Serie A, Bundesliga, Ligue 1, Liga MX, Liga MX Femenil, MLS, Brasileirão, Eredivisie y Portugal. Bélgica está en `ligas_excluidas`. Las nuevas se agregan solas a tu base al reiniciar con `docker compose up -d --build` (migración 002).

Carga el histórico de las que falten (una vez; es idempotente):
```bash
docker compose run --rm api python scripts/cargar_historico.py --temporadas 5 --sin-xg --ligas LL BUN L1 ERE BEL POR MX1 MLS BR1
```
**Créditos de The Odds API (500 al mes en el plan gratis):** cada liga con partidos ese día cuesta ~2 créditos por actualización; las ligas sin partidos no se consultan. En días con muchas ligas pueden ser 15–20 créditos por actualización. Si te quedas corto, quita ligas de `ligas_activas` o actualiza menos veces. El contador de la barra lateral muestra lo gastado.

**Calendario:** The Odds API también entrega el calendario de todas las ligas (así salen Liga MX y MLS aunque API-Football esté en pausa). *Pendiente de verificar con tu llave: que esa consulta de calendario no gaste créditos; el contador lo mostrará.*

### Liga MX Femenil (MXF)
- **Alta:** migración `004_liga_mx_femenil.sql` (se aplica sola al arrancar).
- **Histórico:** football-data.co.uk no la publica. La primera vez que corre **Actualizar datos**, si la liga tiene menos de 100 partidos jugados, se carga por temporada desde **API-Football** (1 request por temporada: Apertura N + Clausura N+1; respaldo TheSportsDB). Se intenta como máximo una vez al día. A mano: `python scripts/cargar_historico.py --temporadas 5 --ligas MXF`. El resumen queda en la etapa «Resultados y xG» (`historico_api`) y en `/diag/etapas`.
- **Nombres:** todo equipo de esta liga se guarda con el sufijo «Femenil» («Monterrey Femenil»), venga como venga de cada fuente («Monterrey W», «CF Monterrey Women» o «Monterrey» a secas). Así nunca se une al club varonil. Tabla explícita en `config/alias_equipos.yaml → MXF`.
- **Cuotas:** la clave de The Odds API se busca sola en `GET /v4/sports` (gratis). Si la liga no aparece ahí, se usa API-Football; si tampoco hay cuotas, se capturan a mano (Draftea).
- **Sin xG** (solo goles). El CRS no mide la motivación: desde el Apertura 2026 la fase regular se juega en dos grupos, sin tabla general.
- *Pendiente de verificar con tu llave:* que el id 673 de API-Football sea la Femenil y que el plan gratuito dé acceso a sus temporadas.

## 12. Diario y Qué meter
- **📅 Diario:** una tarjeta por partido: quién gana (con empate), primer gol (aproximado), «el otro anota», forma reciente (G/E/P), goles esperados y confianza. Las probabilidades mezclan el modelo con el mercado.
- **🎯 Qué meter:** las jugadas del día con su probabilidad, cuota justa y **cuota mínima** (la más baja que debe publicar tu casa para que valga la pena, con los impuestos ya descontados). Si capturaste las cuotas de tu casa, dice ✅ vale o ❌ no vale. También: partidos que **rompen parlays** (con una alternativa más segura) y tres parlays por perfil (seguro, equilibrado, ambicioso).
- **Honestidad del panel:** ninguna jugada es segura (82% falla 1 de cada 5). Un parlay que paga 20x acierta ~4 de cada 100; ganar uno así es varianza, no un sistema. «Confianza» mide el respaldo de los datos, no la probabilidad de acertar.
- **Límite actual:** solo conoce las ligas locales. Champions, Europa League y copas todavía no están: un equipo no rinde igual en liga que en Champions, y eso exige parámetros propios por competición (siguiente paso).

## 13. Tickets de pago alto (estilo 5 equipos ≈ 15-25x)
En **🎯 Qué meter → 🎫 Tickets**: las 3 combinaciones MÁS probables de 5 partidos distintos que pagan ≈14-30x (`sugerencias.ticket` en la config). Cada pierna muestra, sin adornos:
- Modelo vs mercado sin margen vs decisión (p_adj), y si el α está calibrado.
- Si el modelo y el mercado discrepan, lo dice («el modelo ve 12% menos que el mercado»).
- **CRS** del partido y la forma del favorito.
- Arriba: «acierta X% → 1 de cada N». Un ticket de 22x acierta ~4-5 de cada 100. Es varianza, no un sistema.

**CRS en el modelo:** sigue vetando las selecciones del favorito con CRS ≥ 70 y baja la confianza, y con ella el lugar de sus jugadas en la lista. La probabilidad mostrada NO se altera (modo sombra); el criterio para proponer ese cambio, y otro que espera la aprobación del dueño, están en `docs/v3_umbrales_prerregistro.md` §2.15. La **fatiga** se mide con los partidos guardados del equipo en su liga y en sus copas. Si la app no sigue todas las copas de esa liga (hoy solo LaLiga y, buena parte del año, Liga MX están completas), un partido conocido puede sumar fatiga, pero no se da por descansado al favorito: la señal queda sin medir. La lista de copas (`crs.copas` en la config) se revisa cada temporada.

## 14. Desplegar en la nube (Render) para consultarlo fuera de casa
Render sirve **la PWA y la API** (`https://<tu-servicio>.onrender.com/app/`, y `/` redirige ahí) con contraseña; el worker de cierre corre en el mismo contenedor. Si el worker termina, se relanza solo: en **Logs**, busca `cierre: el proceso terminó` para ver cuándo y con qué código. Streamlit ya no se expone en Render (sigue en tu computadora con `docker compose`).
Si ya tienes el servicio `golmodelv2` y la base `golmodel-db` creados (no se crea nada nuevo ni se paga de más):
1. **Rama:** el servicio sigue `main`. Un cambio llega ahí por pull request, y Render lo despliega solo cuando pasan **todas** las comprobaciones de GitHub de ese commit (`pruebas`, `rapida` y `arquitectura`). Si una queda en rojo, sigue corriendo la versión anterior.
2. **Variables** (Environment del servicio, **nunca en el chat ni en el repo**): `APP_PASSWORD` (admin), `APP_VIEWER_PASSWORD` (solo consulta), `APP_SECRET` (**obligatoria**: la llave que firma las sesiones, un valor al azar de **16 caracteres o más**, como el que da `openssl rand -hex 32`; si alguna vez pegaste un enlace con `?s=admin…` en un chat, **rota `APP_SECRET`**: invalida esos enlaces), `API_FOOTBALL_KEY`, `ODDS_API_KEY`, `FOOTBALL_DATA_ORG_KEY` y `ANTHROPIC_API_KEY` (lectura de capturas en Cuotas; opcional `ANTHROPIC_MODEL`). Sin `APP_PASSWORD`, sin `APP_SECRET` o con una de menos de 16 caracteres la API responde 503 a propósito: la pantalla de acceso y el log del servicio («ACCESO CERRADO») dicen cuál revisar. Para ver el largo de la tuya sin mostrarla, en la pestaña Shell: `printenv APP_SECRET | tr -d '\n' | wc -c`. En Render, `UI_BIND` nunca abre la app sin contraseña.
3. Las migraciones se aplican solas al desplegar, antes de que la app arranque. Si una falla, el despliegue no arranca y el log del servicio dice cuál y por qué («ARRANQUE DETENIDO»). De la que falló no queda nada; se corrige el archivo y se vuelve a desplegar. Abre `https://<tu-servicio>.onrender.com/app/`, entra y revisa **Datos → Llaves del servidor**.
4. **Calibrador validado:** el backtest real corrió en tu Mac, así que la versión `oos_real` vive en tu base local. Sin ella, Render queda en calibración provisional (Beta no se activa). Para llevarla, desde la carpeta del proyecto en tu Mac (Docker corriendo y la app de Render ya desplegada una vez, para que existan las tablas): `bash scripts/copiar_calibracion_a_render.sh`. Te pide la External Database URL de Render (Render → `golmodel-db` → Connect → External) con entrada oculta, inserta solo esa versión (no duplica si lo repites) y verifica que coincide con la local. Después, en la app, **Datos → Actualizar datos → Recalcular con mis cuotas** para que los tickets salgan ya con la calibración validada. Límite honesto: la calibración se ajustó con los datos de tu base local; si el histórico de Render difiere mucho del tuyo, los números cambian algo.
5. **Datos:** en la app, **Datos → Actualizar datos** y luego **Diario / Qué meter**. Si la base está vacía: `python scripts/cargar_historico.py --temporadas 5 --sin-xg` desde la pestaña Shell.
6. **Freno de acceso por conexión (una sola vez).** Para llevar la cuenta de intentos de cada conexión, la app necesita saber cuántas direcciones agrega Render a cada petición. Se mide así, sin copiar ni compartir ninguna dirección:
   - Sin VPN, entra como administrador desde un navegador en tu WiFi. En Render → servicio → **Logs**, busca `direcciones reenviadas`: esa línea trae solo un número.
   - Repite con el celular en datos móviles (WiFi apagado). Debe salir el mismo número; si no, usa el menor. Si sale 0, no cambies nada y repórtalo.
   - Pon ese número en `config/config.yaml`, `acceso.proxies_confiables`, y despliega (o pide el cambio diciendo solo el número).
   - Comprueba en **Datos → Accesos** que tus dos entradas más recientes muestran la IP de la red de cada una (la que da cualquier página de «cuál es mi IP»). Después, con datos móviles escribe 6 veces una clave incorrecta y entra desde tu WiFi: debe dejarte entrar.
   - Si algo no coincide, regresa el valor a `null`: el freno vuelve a contar en conjunto, como antes de medir.
7. **Si la app dice que una consulta tardó demasiado o que otro proceso está cambiando los datos** (503), vuelve a intentarlo. Si se repite, busca en **Logs** `la base tardó de más`: dice la ruta y el tipo. `QueryCanceled` es una consulta de más de 120 s; `LockNotAvailable`, un dato ocupado más de 10 s; `SinRespuesta`, la base no contesta (revisa `golmodel-db`). Los límites están en `config/config.yaml`, `db.limites`.
8. **Avisos sobre la propia app** (en el encabezado y en **Datos**). Ninguno reinicia nada:
   - `El proceso de cuotas de cierre no da señal de vida`: en **Logs** busca `cierre:`. Si se repite `el proceso terminó con código…`, las líneas de arriba dicen por qué. Si no hay nada nuevo desde hace minutos, reinicia el servicio.
   - `El hilo de actualizaciones automáticas no da señal de vida`: busca `auto:`. Si acaba de haber un despliegue o un apagón, espera dos minutos. Si sigue, reinicia el servicio: la corrida que iba a la mitad se retoma sola.
   - `N cuotas de cierre sin tomar a su hora`: si no hay aviso del proceso, revisa que The Odds API no esté en pausa o sin créditos. Esas cuotas ya no se recuperan de ahí; las llena después el archivo de football-data.
   - `El servidor tiene la memoria al N %`: si se queda ahí, Render puede reiniciar el servicio en la siguiente actualización. El dato está en `memoria`, en `/estado`; compáralo con **Metrics**.
Notas: el plan `starter` y el de la base son de pago pero ya los tienes; el gratuito duerme el servicio y apaga el worker. Datos reales = tus llaves corriendo allá.

## 15. Navegación, diagnóstico y validaciones
**Pantalla.** Arriba eliges el día (HOY, MAÑANA, LUN 12…; «Otra fecha» en la barra lateral). Abajo, la barra numerada: 01 DIARIO · 02 QUÉ METER · 03 ANÁLISIS · 04 CUOTAS (parlay con tus cuotas / capturar) · 05 MÁS (CLV, guía, datos). En el Diario hay buscador de equipo.

**Diagnóstico (solo lectura).** El servicio `golmodelv2-diag` expone consultas fijas protegidas con `DIAG_TOKEN`: `/diag/resumen`, `/diag/partido?q=`, `/diag/calibracion`, `/diag/alpha`, `/diag/panel`, `/diag/etapas`, `/diag/aciertos`, `/diag/dashboard`, `/diag/alias`. Toda la sesión es de solo lectura y cada consulta tiene un tope de 15 s. No acepta SQL ni muestra llaves. Sin `DIAG_TOKEN` responde 503.

**Prior de ascendidos (validado con datos reales).** 1,000 partidos con un ascendido, cortes 1-oct y 1-dic de 2023 a 2026, sin look-ahead. Log-loss 1X2 del modelo solo: sin prior 0.9808; con prior (l2=8) 0.9759, diferencia −0.0049, IC95% [−0.011, +0.002]. **No concluyente**, por eso sigue apagado (`modelo.prior_ascendidos: ninguno`). Mientras el α de 1X2 sea 0 (la decisión es el mercado), no cambia ninguna sugerencia.

**El modelo no le gana al mercado en 1X2** (503 partidos): log-loss 0.9728 vs 0.9607 del mercado sin margen; α óptimo = 0. Hoy la probabilidad de decisión de 1X2 es la del mercado; el valor sale de comparar cuotas entre casas.

**Pausa de selecciones.** Si de repente casi no hay partidos próximos en varias ligas, probablemente es fecha FIFA: revisa `/diag/etapas` (devuelve 200 con 0 programados).

## 16. Nombres de equipo, competiciones «solo mercado» y pantalla sin barra lateral
**Por qué faltaban partidos próximos.** Las fuentes de calendario escriben «FC Bayern München», «Borussia Mönchengladbach», «Olympique Lyonnais»…; el histórico usa «Bayern Munich», «M'gladbach», «Lyon». Un nombre parecido nunca se une solo, así que esos partidos se descartaban. Ahora `config/alias_equipos.yaml` trae una tabla explícita (equipos de las 11 ligas) y los alias quedan registrados y auditables. Lo que siga sin unirse aparece en **05 MÁS → Datos → Nombres por revisar** y en `/diag/alias`.

**Qué se une solo y qué no.** Solo el nombre idéntico o el de la tabla. «Norwich City» y «Norwich» son el mismo club, pero «Botafogo-SP» y «Botafogo» no, y el programa no sabe distinguirlos: los dos casos esperan a que elijas el equipo. Mientras un nombre espera, los partidos y cuotas de esa liga que lo traen no entran, así que revísalo pronto, sobre todo al empezar la temporada (ascendidos). «visto 3×» cuenta corridas, no partidos. Un club femenil no se puede unir con el varonil, ni a mano.

**Competiciones solo mercado** (`competiciones_mercado` en la config). Champions, Europa League, Conference, selecciones (Nations League, amistosos, eliminatorias), copas (Copa del Rey, Libertadores, Sudamericana, Concacaf) y, desde el 23-dic-2026, cuatro ligas nacionales: Arabia Saudí, Championship, Turquía y Argentina. Segunda, Serie B, Bundesliga 2, Ligue 2, Escocia y Japón siguen fuera (`ligas_excluidas_patrones`). Se descubren con `GET /v4/sports` (gratis); solo se piden cuotas (2 créditos) de las que tienen partidos en la ventana y hasta un tope (`max_creditos_por_actualizacion`, 60). No hay histórico ni modelo propio: la probabilidad es la del **mercado sin margen** (Pinnacle o consenso de ≥3 casas) y los mercados derivados (BTTS, Más/Menos, hándicap) salen de la matriz implícita del mercado. Es coherente con lo medido: en 1X2 el modelo no mejora al mercado (α=0). No generan picks, ni CRS, ni aviso de «rompe parlays»; llevan la etiqueta **SOLO MERCADO** y su confianza es menor. Se activan con **Actualizar datos** o **Actualizar solo cuotas**.

Sus resultados y alineaciones salen de ESPN, sin llave ni créditos; no usan API-Football. No se guarda su cuota de cierre: la última es la de la previa, unos 50 minutos antes.

**Sumar otra liga solo mercado.** Siempre las mismas piezas, con la clave exacta que publica The Odds API:
1. `config/config.yaml`: quitar su texto de `ligas_excluidas_patrones`, si está, y agregar la clave completa sin `soccer_` al final de `competiciones_mercado.patrones`. Solo el país dejaría entrar otras divisiones y copas.
2. `ingesta/proveedores/espn.py` (`CLAVES_MERCADO_ESPN`): su nombre en ESPN, comprobado con una jornada ya jugada. `ingesta/proveedores/fotmob.py` (`CLAVES_MERCADO_FOTMOB`): su número, el de la dirección de su página, para las bajas. Sin comprobar no se ponen.
3. `ingesta/competiciones.py` (`PAISES_CLUBES`): el país de sus clubes, escrito como en `ligas.pais`.
4. `config/alias_equipos.yaml`: solo si alguno de sus clubes ya está en la base con otro nombre, en una sección con el código de la liga (`"MK:soccer_…"`).
5. `tests/test_ligas_solo_mercado.py`: una línea en `LIGAS_NUEVAS` y sus clubes en `CLUBES`.

Una liga cuesta entre 550 y 800 créditos en un mes con jornadas completas: más si juega a horas en que no hay otra, porque cada previa consulta todas las competiciones solo mercado con partidos en los próximos días.

**Pantalla.** Se quitó la barra lateral: arriba eliges el día; «🔄 ACTUALIZAR · CONSUMO · ESTADO» abre los botones de actualizar, el consumo de APIs y el estado técnico.

- **Partidos «solo mercado» jugados sin resultado:** `python scripts/cerrar_pendientes_solo_mercado.py` busca en ESPN los que quedaron viejos y dice
  qué cambiaría; con `--aplicar` lo guarda y lo anota en la bitácora. La primera línea dice a qué base apunta: revísala antes de aplicar (sin
  `DATABASE_URL` es la local). Solo cambia los partidos que lista. No gasta créditos y se puede repetir. Los que ESPN no cubre quedan en la alerta
  «partidos jugados sin resultado».
- **Equipos repetidos o partidos con el club equivocado, ya guardados:** `python scripts/corregir_catalogo.py`, una vez por base.

  **Dos condiciones**, desde que se despliega la versión que guarda aparte a los clubes femeniles hasta que se aplica la lista:
  - No debe haber partidos de la Champions femenil próximos ni de los últimos 3 días: la actualización los guardaría otra vez, con el club femenil. Lo
    mismo vale para volver a una versión anterior a esa cuando la lista ya se aplicó. Esta consulta debe dar 0; si no, espera a que pasen:

    ```sql
    SELECT count(*) FROM golmodel.partidos p JOIN golmodel.ligas l ON l.id = p.liga_id
    WHERE l.codigo = 'MK:soccer_uefa_champs_league_women' AND p.inicio > now() - interval '3 days';
    ```
  - Nadie debe usar «Equipo nuevo» (crear nuevo) en «Nombres por revisar» con un club de esa copa: quedaría repetido, y este guion no une a esos
    dos. Si ya pasó, lo dice en «CLUBES FEMENILES QUE PARECEN REPETIDOS»: avisa a quien lleva el código antes de aplicar.

  Pasos:
  1. Haz un respaldo (`scripts/respaldar.py`): una fusión no se deshace.
  2. Córrelo sin nada. La primera línea dice a qué base apunta. Si a esa base le faltan migraciones, lo dice y no sigue. Muestra cada cambio (qué
     equipo se queda, cuál se va, qué partidos y por qué) y al final la **huella** de la lista. No guarda nada.
  3. Lee la lista completa. «SIN TOCAR» es lo que no cuadró; si es un partido que está en un boleto y se queda sin marcador, lo dice. «FALTA QUE DIGAS»
     son partidos que la base no sabe de quién son: cuando lo averigües, repite el paso 2 con la línea `--es-de` que te da y el nombre del club.
  4. `python scripts/corregir_catalogo.py --aplicar HUELLA` (con los mismos `--es-de`). Guarda todo o nada. Si entre tanto entró aunque sea una cuota de
     esos partidos, la lista ya es otra: no guarda nada y hay que volver al paso 2. Con una actualización en curso tampoco corre.
  5. Después, el barrido del punto anterior, para que los partidos de la Champions femenil reciban su marcador. Un nombre de ESPN que no se reconozca queda
     en «Nombres por revisar».

  Lo que hizo queda en la bitácora. Repetirlo no cambia nada. Una respuesta dada con `--es-de` se puede cambiar, también después de guardarla: corre el
  guion sin nada, busca el partido en «YA LO CONTESTASTE» y repite los pasos 2 a 4 con las líneas que da. Si la pareja iba al revés son dos, y van juntas.

## 17. Córners, jugadores, SGP correlacionados, Soñadoras analíticas y NFL (2026-11-11)
Todo esto son **módulos paralelos**: Dixon-Coles (1X2 y goles), los tickets V3 y Cerebro 2 no cambian.

**Córners** (`modelos/corners.py`). Binomial Negativa por equipo: córners que **genera** cada equipo (su estilo; la fuente gratuita no publica «ataques por banda», este parámetro es su mejor sustituto), córners que **concede** el rival, ventaja de local y **árbitro** (solo Premier: es la única liga con árbitro en el CSV; se encoge fuerte hacia 0). Datos: columnas HC/AC del CSV de football-data (Premier, LaLiga, Serie A, Bundesliga, Ligue 1, Eredivisie, Bélgica, Portugal). **Se cargan solos** con «Actualizar datos» (una vez al día; el primer día baja las temporadas completas, gratis). Liga MX, MLS, Brasil y la Femenil no tienen córners en fuentes gratuitas. El encogimiento de los equipos hacia el promedio (`corners.l2`) es 15 desde el 2026-12-23: con 2 exageraba. Córners y tarjetas van rotulados «provisional» en la app, porque ninguna casa que se lea da su precio.

**Jugadores** (`modelos/props.py`). Anota: xG/90 del jugador × minutos esperados (titularidad aproximada = minutos / 90·partidos) × xGA del rival / promedio. Se reparte **dentro** de los goles de su equipo, así «anota Yamal» nunca supera «anota el Barça». Tiros al arco: tiros/90 × 1/3 (Understat da tiros totales, no al arco; provisional). Solo en la Premier y la Serie A (`contexto.ligas_con_ajuste`) y cuando **Understat** responde (hoy está en mantenimiento).

*Club actual de un jugador.* Understat da el total de la temporada por liga, así que quien cambió de liga sigue en la lista de la que dejó. La app recuerda todo lo que leyó de cada liga (club como viene escrito, minutos y en qué corrida los vio) aparte del club que muestra. Con minutos en dos ligas, su club es el de la liga donde los sumó después. Si no hay lecturas que lo digan (alguna se leyó por primera vez, o sumó en las dos), no sale en ninguno hasta que vuelva a jugar. Si una de sus ligas no se pudo leer, conserva el club que ya se le conocía aunque aparezca en la otra: cambia cuando se leen las dos. Una lista vacía cuenta como liga sin leer. Corregir el nombre de un club no cuenta como traspaso. Se supone que entre dos corridas seguidas nadie cambia de liga dos veces. Lo recordado va en el resumen de la etapa de lesiones (`xg_leidas`): unos 14 KB en la base por corrida con las dos ligas completas. Si se pierde, es como la primera carga: quien tiene minutos en dos ligas no sale hasta que juegue. Su producción se guarda en cada club el día que se lee, así que el ajuste por bajas no espera a que se decida su club. **Límites:** quien pasa, dentro de su liga, a un club cuyo nombre no se reconoce sigue saliendo en el anterior hasta que se corrija el nombre. Quien se va a una liga que no se lee (LaLiga, por ejemplo) sigue saliendo con su equipo anterior. Eso no se corrige al cambiar la temporada, porque la consulta de las jugadas de jugador no filtra por temporada: usa la última que tenga guardada. Solo se corrige si vuelve a aparecer en la Premier o la Serie A con otro club.

**SGP correlacionado** (`motor/dependencia_mercados.py`). Simula el partido completo: marcador de Dixon-Coles, córners ligados a los goles por una cópula con la correlación **medida** en el histórico, goles del jugador por reparto de los de su equipo y tiros al arco que incluyen sus goles («anota» implica al menos uno). Sin incertidumbre en los parámetros, la probabilidad conservadora es la misma conjunta y los mercados de goles se suman exactos. El resultado y los córners **de un equipo** no se combinan en el mismo partido: cuánto se afectan no está medido; con los córners totales sí. API: `POST /sgp/probabilidad` con `{partido_id, selecciones: ["1X2:1","OU:2.5:over","JUG:123:tiros_arco:2"]}` → conjunta, la ingenua por independencia y el lift.

**Soñadoras analíticas** (pestaña Soñadoras, abajo). Eliges un rango (p. ej. 20x–50x) y se arma el ticket **más probable** dentro de él con goles, córners y jugadores, y su probabilidad real. Etiqueta **De Valor (+EV)** solo si todas las piernas tienen cuota real de casa y el EV con la probabilidad conservadora, antes de impuestos y sin contar la ventaja de las piernas ligadas, es positivo; si no, **Ticket de Entretenimiento**. La cuota combinada es teórica: en un SGP la casa paga menos (descuenta la correlación).

**NFL** (`motor_nfl/`, pestaña 🏈). Margen ~ Normal con μ = mezcla de Elo (estilo FiveThirtyEight) y EPA por jugada (nflverse); total ~ Normal; σ estimadas con los residuos. Moneyline, spread y totales con push en líneas enteras; cuota de **una** casa (Pinnacle si está). DVOA es de pago y no se usa. «Actualizar NFL» (solo administrador) baja calendario y EPA de nflverse (gratis) y cuotas de The Odds API (≈ 3 créditos, del mismo presupuesto que el fútbol). Límite: los números clave 3 y 7 no se modelan aparte.

**Liga MX Femenil**: está en `config/config.yaml → ligas_activas` (MXF), con modelo propio; solo la Champions femenil sigue como solo mercado (`competiciones_mercado.femeniles`).

## 18. Respaldo y restauración de la base
La base guarda cosas que no se pueden volver a bajar: cuotas capturadas, cierres, predicciones y registros. `scripts/respaldar.py` saca una copia y `scripts/restaurar.py` la levanta y comprueba que salió igual (filas de cada tabla y triggers). Un respaldo que nunca se ha restaurado no cuenta como respaldo.

**Cuándo**
| Qué | Cuándo |
|---|---|
| Copia completa de Render | Cada semana (cron, abajo) y **antes de unir cualquier cambio con una migración sobre datos** |
| Copia completa de la base local | Antes de `docker compose down -v` o de cambiar de máquina: ahí vive la calibración `oos_real` |
| Simulacro de restauración | Con la primera copia y luego cada 3 meses; anótalo en la tabla del final |

**Qué necesita la máquina** (el LXC o tu Mac): el repo, `python3` 3.9 o más nuevo y Docker encendido. No hay que instalar la app. Si no hay `pg_dump` de la versión del servidor, el script usa la imagen `postgres:<versión>`, y Docker la baja la primera vez.

**Dónde queda.** En `~/respaldos_golmodel`, con permisos solo para tu usuario (si la carpeta ya existía más abierta, el script la cierra). Cada copia son dos archivos con el mismo nombre: el `.dump` y un `.json` con lo que debe salir; guárdalos juntos. Se conservan las últimas 8 de cada base (`--conservar`); si en la URL cambia el servidor, el puerto o el nombre, cuenta como otra base y las copias de la anterior no se borran. Si dos respaldos empiezan en el mismo segundo, el segundo lleva en el nombre el segundo siguiente. La copia completa trae nombres, IP y dispositivos de quien entra: guárdala en un disco privado y no la mandes por chat. El script se niega a escribir dentro del repo. Si un respaldo se corta de golpe (apagón, `kill -9`) queda un archivo `.parcial`: no sirve, y el siguiente respaldo en esa carpeta lo borra y lo avisa.

**Si la clave lleva signos.** El script lee la URL igual que la app: si la app se conecta con esa clave, aquí sirve tal cual, también con `#` o `?`. Solo cuatro signos hay que escribirlos codificados en la URL, y si falta alguno el script lo dice sin mostrar la clave: `@` es `%40`, `/` es `%2F`, `%` es `%25` y el espacio es `%20`. Con `--pedir-url` se pega sin comillas. Donde la URL va entre comillas simples (en una orden o en el archivo del cron), una comilla simple de la clave se escribe `%27`.

**Un solo servidor.** Usa la conexión directa a la base, no la de un pooler (PgBouncer) ni la de un balanceador. `restaurar.py` rechaza una URL con varios servidores. Si aun así la conexión cambia de servidor a media corrida, se detiene sin tocar la otra base.

### Hacer la copia
1. En Render: `golmodel-db` → Connect → **External Database URL**. Cópiala. Si la base limita quién se conecta (Access Control), agrega la IP de tu casa.
2. En la carpeta del proyecto; te pide la URL y no la muestra:
```bash
python3 scripts/respaldar.py --pedir-url
```
3. Debe terminar con `✓`, el nombre del archivo, su tamaño y cuántas filas lleva. Antes de decirlo, el script comprueba que en el disco quedó, byte por byte, lo que entregó `pg_dump`; después relee el archivo completo y compara las filas de cada tabla con las que contó en la base. Si dice que lo del disco no es lo que entregó `pg_dump`, revisa el espacio y el estado del disco antes de repetir. Si sale `✗`, no quedó copia nueva y las anteriores siguen ahí, salvo que el mensaje diga que la nueva sí quedó.

**Base local**, en su propia carpeta para no mezclarla con las de Render. Cambia `TU_CLAVE` por la `POSTGRES_PASSWORD` de tu `.env` (si no la pusiste, es `golmodel_local`); si lleva `@`, `/`, `%`, espacio o comilla simple, codifícala como dice arriba:
```bash
DATABASE_URL='postgresql://golmodel:TU_CLAVE@localhost:5432/golmodel' python3 scripts/respaldar.py --destino ~/respaldos_golmodel/local
```

**Automática cada semana, en el LXC.** Crea `~/.golmodel_respaldo.env` con un editor (así la URL no queda en el historial de la terminal), con una sola línea: `DATABASE_URL='la External Database URL'`. Ciérralo a los demás usuarios:
```bash
chmod 600 ~/.golmodel_respaldo.env
```
Después, `crontab -e` y agrega esta línea (domingos a las 4:00, hora del LXC; cambia `~/golmodelv2` si el repo está en otra carpeta):
```
0 4 * * 0 umask 077; mkdir -p ~/respaldos_golmodel && cd ~/golmodelv2 && set -a && . ~/.golmodel_respaldo.env && set +a && python3 scripts/respaldar.py >> ~/respaldos_golmodel/respaldo.log 2>&1
```
`umask 077` hace que la carpeta y `respaldo.log` nazcan solo para tu usuario. Si ya habías puesto la línea sin eso, cámbiala y cierra el registro que quedó: `chmod 600 ~/respaldos_golmodel/respaldo.log`. El cron no avisa si falla: revisa de vez en cuando que haya un archivo de esta semana.

### Simulacro (probar que la copia sirve)
Usa un PostgreSQL desechable en el puerto 55432; no toca Render ni la base local.
```bash
docker run -d --rm --name golmodel-simulacro -e POSTGRES_PASSWORD=simulacro -p 127.0.0.1:55432:5432 postgres:18
```
```bash
until docker exec golmodel-simulacro pg_isready -h localhost; do sleep 1; done
```
```bash
RESTAURAR_URL='postgresql://postgres:simulacro@localhost:55432/postgres' python3 scripts/restaurar.py "$(ls ~/respaldos_golmodel/golmodel_completo_*.dump | tail -1)" --simulacro
```
Debe decir `✓ Coincide con el respaldo…`. Anota el resultado abajo y apaga el desechable:
```bash
docker stop golmodel-simulacro
```
El PostgreSQL de destino debe ser igual o más nuevo que el del respaldo. Por eso no sirve la base de `docker compose` (16) para una copia de Render (18): el script lo detecta y se detiene antes de crear nada.

### Restaurar de verdad
`restaurar.py` nunca escribe sobre una base con datos, y guarda todo o nada. Antes de conectarse compara el archivo con la huella de su `.json`: si está cortado, alterado o le sobra algo, lo rechaza y hay que usar otra copia. Después, si algo falla o lo interrumpes, la base vacía sigue vacía y la que creó con `--base` se borra. Si no pudo borrarla, dice cuál quedó y cómo reconocerla. Solo un corte de golpe (apagón, `kill -9`) puede dejar sin aviso una base creada y vacía: con `--base` tiene el nombre que diste y con `--simulacro` se llama `golmodel_simulacro_…`. Se restaura en una base **nueva** y después se cambia la app a esa; la dañada se conserva hasta comprobar que todo está bien.
1. Si la base todavía responde, saca una copia de cómo está ahora. No borres nada.
2. En Render, crea una base PostgreSQL nueva, de la misma versión o más nueva, y copia su External Database URL. Tiene costo mientras existan las dos.
3. Restaura; te pide la URL de la base **nueva**:
```bash
python3 scripts/restaurar.py ~/respaldos_golmodel/ARCHIVO.dump --en-base-vacia --pedir-url
```
4. Solo si terminó con `✓ Coincide`: apunta `DATABASE_URL` de `golmodelv2` **y** de `golmodelv2-diag` a la base nueva. `render.yaml` la toma de `golmodel-db`: si solo la cambias en el panel, la siguiente sincronización del Blueprint puede regresarla. Cambia también el nombre de la base en `render.yaml`.
5. Abre la app y revisa Diario y Datos. Lo que entró después de la copia no está: pulsa **Actualizar datos**.

En un servidor propio (PostgreSQL 15 o más nuevo), `--base NOMBRE` crea la base y la deja lista, en vez de `--en-base-vacia`. Falta apuntar la app a ese nombre.

### Restaurar la base local (`docker compose`)
Sirve después de `docker compose down -v`, en una máquina nueva o si la base local se dañó. La app local siempre usa la base `golmodel`, y compose la vuelve a crear con el esquema y los datos iniciales: por eso `--en-base-vacia` la rechaza. Se restaura en otra base y después se le pone ese nombre. Solo sirve una copia de la base **local**: una de Render es de PostgreSQL 18 y el de compose es 16.
1. Deja encendida solo la base:
```bash
docker compose stop api ui worker; docker compose up -d --wait db
```
2. Restaura la última copia local (cambia la clave igual que al hacerla). Si dice que no se pudo conectar, la base todavía está arrancando: espera unos segundos y repite:
```bash
RESTAURAR_URL='postgresql://golmodel:TU_CLAVE@localhost:5432/postgres' python3 scripts/restaurar.py "$(ls ~/respaldos_golmodel/local/golmodel_completo_*.dump | tail -1)" --base golmodel_restaurada
```
3. Solo si terminó con `✓ Coincide`: ponle el nombre que usa la app. La que estaba queda como `golmodel_anterior`:
```bash
docker compose exec db psql -U golmodel -d postgres -v ON_ERROR_STOP=1 --single-transaction -c 'ALTER DATABASE golmodel RENAME TO golmodel_anterior' -c 'ALTER DATABASE golmodel_restaurada RENAME TO golmodel'
```
4. Enciende todo y revisa Diario y Datos:
```bash
docker compose up -d
```
5. Cuando compruebes que está bien, puedes borrar la anterior (no se puede deshacer): `docker compose exec db dropdb -U golmodel golmodel_anterior`. Hazlo antes de repetir estos pasos otro día: si ya existe una con ese nombre, el paso 3 se detiene sin cambiar nada.

### Copia para compartir
Para prestarle los datos a alguien o depurar en otra máquina:
```bash
python3 scripts/respaldar.py --compartible --pedir-url
```
Lleva la estructura completa, pero `usuarios_app` y `accesos_app` van vacías, igual que cualquier tabla que tenga columnas como IP, dispositivo, código o secreto (lista en `COLUMNAS_PRIVADAS`) y las que apuntan a una de esas. El script dice cuáles dejó vacías. No sirve para recuperar producción: habría que volver a dar de alta a las personas.

### Simulacros hechos
| Fecha | Respaldo | Tamaño | Tardó | Resultado |
|---|---|---|---|---|
| | | | | |

## 19. Ancho de los tickets en sombra: comparar y activar
La app calcula cada ticket dos veces: con el método de siempre, que es el que ves, y con el nuevo (`motor/dependencia_v2.py`), que solo se guarda. Lo decide `dependencia.modo_ancho` en `config/v3_umbrales.yaml`: `sombra` o `activo`.

**1. Calcular el ancho nuevo** (en tu Mac, con cierres históricos en la base): `docker compose run --rm api python scripts/backtest_oos.py --desde 2022-08-01 --hasta 2025-06-30 --casa pinnacle --datos-reales`. El reporte trae la prueba C (cobertura contra el cierre). Si las tres pruebas pasan, la versión queda guardada en sombra. Para llevarla a Render: `bash scripts/copiar_calibracion_a_render.sh --sombra`. Mientras no haya una, la comparación usa la calibración vigente y solo mide el cambio de método. Una corrida con cierres ya no renueva la calibración vigente: esa solo sale de un período sin cierres en la base.

**2. Comparar una semana.** Un renglón por día, con la última decisión: piernas que pasan los filtros, tamaño, cota, stake y dictamen de cada método.
```sql
SELECT DISTINCT ON (payload->>'dia') payload->>'dia' AS dia,
       payload->'auditoria'->>'n_piernas_elegibles' AS piernas_hoy, s->>'n_piernas_elegibles' AS piernas_nuevo,
       payload->'ticket'->>'n' AS n_hoy, s->'ticket'->>'n' AS n_nuevo,
       round((payload->'ticket'->>'p_conservadora')::numeric, 4) AS cota_hoy, round((s->'ticket'->>'p_conservadora')::numeric, 4) AS cota_nuevo,
       payload->'ticket'->>'stake_u' AS stake_hoy, s->'ticket'->>'stake_u' AS stake_nuevo,
       s->>'estado' AS dictamen_nuevo, s->>'c_global' AS c_nuevo, s->>'error' AS error
FROM golmodel.auditoria_decisiones, LATERAL (SELECT payload->'sombra_ancho' AS s) x
WHERE componente = 'tickets' AND payload ? 'sombra_ancho'
ORDER BY payload->>'dia', id DESC;
```
Y por probabilidad de la pierna, cuánto cambia la cota:
```sql
SELECT round((p->>'p')::numeric, 1) AS p, count(*) AS piernas, round(avg((p->>'p_conservadora')::numeric - (p->>'p_conservadora_hoy')::numeric), 4) AS cambio
FROM golmodel.auditoria_decisiones, LATERAL jsonb_array_elements(payload->'sombra_ancho'->'piernas') p
WHERE componente = 'tickets' AND p->>'p_conservadora' IS NOT NULL AND p->>'p_conservadora_hoy' IS NOT NULL
GROUP BY 1 ORDER BY 1;
```
Los boletos y las soñadoras no se guardan: busca `sombra_ancho` en el log del servicio.

**3. Activar.** Solo si la versión en sombra pasó sus tres pruebas, hubo una semana de renglones sin `error` y estás de acuerdo con los días en que el ticket cambia. Se cambia `modo_ancho: activo` por pull request. Desde ese despliegue: manda la versión en sombra más reciente, un partido con menos historial que `peso_min` se omite, y la conjunta de un boleto sin factores compartidos es igual a «si fueran independientes». Para regresar, `modo_ancho: sombra`: vuelve el calibrador anterior y no hay que borrar nada.
