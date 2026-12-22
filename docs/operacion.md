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
- La UI queda en http://localhost:8501 y la API en http://localhost:8000/docs.
- El `worker` es el único proceso automático: toma el snapshot de cierre 5 minutos antes de cada partido con picks. **Necesita la PC encendida.** Si está apagada, el cierre se completa con el CSV de football-data, o el pick queda "sin CLV".

## 3. Carga inicial del histórico (una vez)
```bash
docker compose run --rm api python scripts/cargar_historico.py --temporadas 5
```
Si Understat escribe un equipo distinto que football-data, el nombre queda en **Datos → Nombres sin resolver**. Resuélvelo ahí y vuelve a correr el script; es idempotente.

## 4. Uso diario
1. **Actualizar datos**: una vez al día. Corre resultados, liquidación y CLV, reajuste del modelo (calibración semanal si pasaron 7 días), lesiones, alineaciones, cuotas y recálculo. Cuesta unos 12–20 requests de API-Football y ~2 créditos de cuotas por liga.
2. **Actualizar solo cuotas**: cerca de los partidos. Cuesta ~2 créditos por liga.
3. **Captura manual**: BTTS, "equipo anota", doble oportunidad y SGP no vienen en las APIs gratis. Captura la cuota de tu casa y luego pulsa "Actualizar solo cuotas".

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
- **En cada pull request y en cada cambio a `main`** corren los jobs `pruebas` (todo, con base) y `rapida` (sin base). `tests/exclusiones_ci.txt` lista las pruebas que ahí no bloquean, con su motivo.
- **Cada noche** corre `nocturna`: todo, también las excluidas. Es informativa: si algo falla lo deja como aviso en la pestaña Actions y no detiene despliegues.

```bash
psql -f db/tests/test_schema.sql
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
- En el login puedes marcar **"Recordarme en este dispositivo (30 días)"**: el enlace de esa pestaña queda como llave; agrégala a la pantalla de inicio de tu celular. No compartas ese enlace.
- 5 intentos fallidos en 10 minutos bloquean el acceso 5 minutos; entrar bien no borra los fallos anteriores. Cambiar cualquier contraseña o `APP_SECRET` cierra **todas** las sesiones y los enlaces "recordados", también los de quien no cambió de clave: cada quien vuelve a entrar.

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
- **Cuotas → Analizar mi boleto (solo administrador):** subes la captura, el modelo (Anthropic, vía `ANTHROPIC_API_KEY` del servidor; cada lectura consume tu crédito) la lee, **tú confirmas o corriges** selecciones y cuotas, y se calcula la probabilidad conjunta con la dependencia entre partidos (motor V3), EV con tu cuota total y qué pasa al quitar cada partido. Solo entran partidos programados con modelo; el resto se avisa. Es análisis estadístico, no una garantía.
  - **Tamaño de la captura:** hasta 8 MB por petición, que cubre de sobra las capturas que prepara la app. Si sale «La petición es demasiado grande», recórtala o súbela en dos partes. El tope está en `config.yaml` (`api.max_cuerpo_kb`).
  - **Abreviaturas de la casa («CHE», «MCI», «RMA»):** se entienden por el partido completo, no una por una. El par solo se acepta si entre los partidos programados hay UNO donde ambos equipos encajan; si hay varios (p. ej. «MAN - CHE» con Man City y Man United), la pantalla te deja elegir y no adivina. Las abreviaturas se derivan del nombre (no hay lista de la casa); si la tuya no se deriva (p. ej. «BHA» para Brighton), agrégala en **Datos → Catálogo de equipos** como alias. Anthropic también puede devolver el nombre completo, pero solo vale si ese partido está programado. Siempre te muestra «entendí X como Y: confírmalo».
  - **Boletos largos (Draftea, ~24 selecciones):** la captura se parte en tramos de 1400 px de alto (con solapamiento) y se manda completa; antes se achicaba a 1600 px y la respuesta se cortaba a los 1800 tokens («la lectura llegó incompleta»). El servidor junta los tramos y quita lo repetido. Máximo 10 tramos; si hace falta, sube dos capturas. Entiende el formato de Draftea: «GOLES TOTALES 90'», flechas ↑ (más) y ↓ (menos), cuotas «1.16x», «Entrada», «Momio» y «Ganancia potencial».
  - **Selecciones nacionales:** sus abreviaturas no se derivan del nombre en inglés de The Odds API («Spain» ≠ «ESP», «Germany» ≠ «ALE»), así que hay una tabla de equivalencias (`servicios/selecciones.py`): códigos FIFA más las variantes en español confirmadas con una captura real (ING, ALE, HOL, PRT, RKS). Otras variantes en español (SUE, DIN, ESC, GAL…) son candidatas no verificadas con la casa; si falta alguna, agrégala como alias en Datos → Catálogo. Una selección solo acepta sus códigos (no derivados: «NOR» es Noruega, no Irlanda del Norte) y un texto de 2-4 letras nunca se empareja por parecido difuso («AND» no es «Bosnia and Herzegovina»).
  - **Comprobación de la lectura:** en un parlay el momio es el producto de las cuotas. Si se leyeron todas las cuotas y el momio, la pantalla dice si el producto coincide (tolerancia 2 %); si no coincide, casi seguro hay una cuota mal leída o falta/sobra una fila. Solo valida los números, no los equipos.
  - **Fecha de cada fila:** se lee la fecha (DD/MM) y se usa para afinar, nunca para relajar: desempata abreviaturas ambiguas, rechaza un partido que encaja por nombre pero es de otra fecha (te deja elegirlo) y explica por qué no hay partido («todavía no está cargado», «ya pasó»).
  - **Límite real — ventana de carga:** la app solo carga partidos de hoy + 3 días (`recalculo.dias`). Un boleto que abarca más días (p. ej. del 12 al 15) no se puede analizar entero de una vez: las filas de los días aún no cargados salen como «todavía no lo tiene cargado». Ampliar la ventana para competiciones solo mercado es posible, pero puede gastar más créditos de The Odds API por actualización (decisión del responsable).
  - **EV con la cuota correcta:** el EV de cada bloque usa la cuota de los partidos que SÍ entraron a ese cálculo (la cuota total solo si entró todo el boleto; si no, el producto de sus cuotas; si falta alguna cuota, no se da EV). Usar la cuota total con la probabilidad de una parte inflaría el EV. Máximo 40 selecciones por boleto.
  - **Partidos solo mercado y líneas 0.5 / 4.5:** el motor V3 no tiene modelo propio para competiciones solo mercado (selecciones, copas…) ni cubre las líneas 0.5 y 4.5. Esos partidos se evalúan **aparte** con la matriz del propio partido (la del mercado sin margen, o la del modelo) y se multiplican **suponiendo independencia**; se muestran como «Boleto completo (aproximado)» con su propio aviso. Es menos confiable que la conjunta calibrada del motor V3 y nunca se presenta como tal. Si un partido solo mercado aún no tiene cuotas suficientes, se dice y se pide «Actualizar solo cuotas».
  - **Qué cambiaría el modelo:** con los números del propio motor (no texto libre de Anthropic): cambiar una selección por su alternativa más segura (más de 2.5 → más de 1.5, ganador → doble oportunidad) o quitar un partido, ordenado por cuánto sube la probabilidad conservadora. Lo más seguro **paga menos**: se da la cuota justa nueva. No modela motivación ni rotaciones (equipos ya clasificados o sin nada en juego); el análisis lo avisa.
- **Datos → Catálogo de equipos:** busca un equipo y ve su nombre canónico, cómo lo llama cada API (football-data, API-Football, The Odds API, manual), sus ligas y sus abreviaturas derivadas. El administrador puede agregar alias (un alias no puede apuntar a dos equipos). Es el mismo catálogo `equipos` + `equipo_alias` de siempre: no hay tabla nueva.
- **Partidos `MK:…` (solo mercado):** competiciones sin modelo propio (p. ej. la Champions femenil). Su porcentaje es el del mercado (casas, sin margen), no una opinión del modelo; por eso no entran a los tickets V3 ni al análisis conjunto de un boleto.
- **Liga MX Femenil y Champions femenil:** entran por esa misma vía, solo si **The Odds API** las ofrece (y las marca activas) con partidos en la ventana; no hay histórico ni modelo propio. **Datos → Competiciones solo mercado → «Revisar qué ofrece The Odds API»** (solo administrador, no gasta créditos) dice con certeza si la API la ofrece y con qué clave, en vez de adivinarla. Si dice que no, no hay partidos ni cuotas de esa liga en este sistema; otra fuente (p. ej. API-Football) sería una integración nueva y distinta. Con el tope de créditos por actualización, las femeniles pedidas tienen la misma prioridad que la Champions (antes quedaban al final).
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
- **Sin partidos próximos:** puede ser receso de la liga. El calendario viene de API-Football, football-data.org, The Odds API y TheSportsDB, en ese orden de respaldo.

## 11. Ligas y créditos
Ligas activas (en `config/config.yaml → ligas_activas`): Premier, La Liga, Serie A, Bundesliga, Ligue 1, Liga MX, Liga MX Femenil, MLS, Brasileirão, Eredivisie, Bélgica y Portugal. Las nuevas se agregan solas a tu base al reiniciar con `docker compose up -d --build` (migración 002).

Carga el histórico de las que falten (una vez; es idempotente):
```bash
docker compose run --rm api python scripts/cargar_historico.py --temporadas 5 --sin-xg --ligas LL BUN L1 ERE BEL POR MX1 MLS BR1
```
**Créditos de The Odds API (500 al mes en el plan gratis):** cada liga con partidos ese día cuesta ~2 créditos por actualización; las ligas sin partidos no se consultan. En días con muchas ligas pueden ser 15–20 créditos por actualización. Si te quedas corto, quita ligas de `ligas_activas` o actualiza menos veces. El contador de la barra lateral muestra lo gastado.

**Calendario:** The Odds API también entrega el calendario de todas las ligas (así salen Liga MX y MLS aunque API-Football esté en pausa). *Pendiente de verificar con tu llave: que esa consulta de calendario no gaste créditos; el contador lo mostrará.*

### Liga MX Femenil (MXF)
- **Alta:** migración `004_liga_mx_femenil.sql` (se aplica sola al reiniciar la API).
- **Histórico:** football-data.co.uk no la publica. La primera vez que corre **Actualizar datos**, si la liga tiene menos de 100 partidos jugados, se carga por temporada desde **API-Football** (1 request por temporada: Apertura N + Clausura N+1; respaldo TheSportsDB). Se intenta como máximo una vez al día. A mano: `python scripts/cargar_historico.py --temporadas 5 --ligas MXF`. El resumen queda en la etapa «Resultados y xG» (`historico_api`) y en `/diag/etapas`.
- **Nombres:** todo equipo de esta liga se guarda con el sufijo «Femenil» («Monterrey Femenil»), venga como venga de cada fuente («Monterrey W», «CF Monterrey Women» o «Monterrey» a secas). Así nunca se une al club varonil. Tabla explícita en `config/alias_equipos.yaml → MXF`.
- **Cuotas:** la clave de The Odds API se busca sola en `GET /v4/sports` (gratis). Si la liga no aparece ahí, se usa API-Football; si tampoco hay cuotas, se capturan a mano (Draftea).
- **Sin xG** (solo goles). Objetivo del CRS: liguilla de 8.
- *Pendiente de verificar con tu llave:* que el id 673 de API-Football sea la Femenil y que el plan gratuito dé acceso a sus temporadas.

## 12. Diario y Qué meter
- **📅 Diario:** una tarjeta por partido: quién gana (con empate), primer gol (aproximado), «el otro anota», forma reciente (G/E/P), goles esperados y confianza. Las probabilidades mezclan el modelo con el mercado.
- **🎯 Qué meter:** las jugadas del día con su probabilidad, cuota justa y **cuota mínima** (la más baja a la que vale la pena). Si capturaste las cuotas de tu casa, dice ✅ vale o ❌ no vale. También: partidos que **rompen parlays** (con una alternativa más segura) y tres parlays por perfil (seguro, equilibrado, ambicioso).
- **Honestidad del panel:** ninguna jugada es segura (82% falla 1 de cada 5). Un parlay que paga 20x acierta ~4 de cada 100; ganar uno así es varianza, no un sistema. «Confianza» mide el respaldo de los datos, no la probabilidad de acertar.
- **Límite actual:** solo conoce las ligas locales. Champions, Europa League y copas todavía no están: un equipo no rinde igual en liga que en Champions, y eso exige parámetros propios por competición (siguiente paso).

## 13. Tickets de pago alto (estilo 5 equipos ≈ 15-25x)
En **🎯 Qué meter → 🎫 Tickets**: las 3 combinaciones MÁS probables de 5 partidos distintos que pagan ≈14-30x (`sugerencias.ticket` en la config). Cada pierna muestra, sin adornos:
- Modelo vs mercado sin margen vs decisión (p_adj), y si el α está calibrado.
- Si el modelo y el mercado discrepan, lo dice («el modelo ve 12% menos que el mercado»).
- **CRS** del partido y la forma del favorito.
- Arriba: «acierta X% → 1 de cada N». Un ticket de 22x acierta ~4-5 de cada 100. Es varianza, no un sistema.

**CRS en el modelo:** sigue vetando las selecciones del favorito con CRS ≥ 70 y baja la confianza. Además, en los tickets y parlays las piernas del favorito con CRS medio/alto pesan menos al **ordenar** combinaciones (`crs.factor_credibilidad`: ×0.96 / ×0.88). La probabilidad mostrada NO se altera hasta que `backtest/crs_eval.py` demuestre mejora (modo sombra).

## 14. Desplegar en la nube (Render) para consultarlo fuera de casa
Render sirve **la PWA y la API** (`https://<tu-servicio>.onrender.com/app/`, y `/` redirige ahí) con contraseña; el worker de cierre corre en el mismo contenedor. Streamlit ya no se expone en Render (sigue en tu computadora con `docker compose`).
Si ya tienes el servicio `golmodelv2` y la base `golmodel-db` creados (no se crea nada nuevo ni se paga de más):
1. **Rama:** el servicio sigue `main` con el código viejo. Cambia la rama del servicio a `v3` (Settings → Branch) o fusiona `v3` en `main`. Render redespliega solo.
2. **Variables** (Environment del servicio, **nunca en el chat ni en el repo**): `APP_PASSWORD` (admin), `APP_VIEWER_PASSWORD` (solo consulta), `APP_SECRET` (**obligatoria**: la llave que firma las sesiones, un valor al azar de **16 caracteres o más**, como el que da `openssl rand -hex 32`; si alguna vez pegaste un enlace con `?s=admin…` en un chat, **rota `APP_SECRET`**: invalida esos enlaces), `API_FOOTBALL_KEY`, `ODDS_API_KEY`, `FOOTBALL_DATA_ORG_KEY` y `ANTHROPIC_API_KEY` (lectura de capturas en Cuotas; opcional `ANTHROPIC_MODEL`). Sin `APP_PASSWORD`, sin `APP_SECRET` o con una de menos de 16 caracteres la API responde 503 a propósito: la pantalla de acceso y el log del servicio («ACCESO CERRADO») dicen cuál revisar. Para ver el largo de la tuya sin mostrarla, en la pestaña Shell: `printenv APP_SECRET | tr -d '\n' | wc -c`. En Render, `UI_BIND` nunca abre la app sin contraseña.
3. Las migraciones se aplican solas en la primera petición. Abre `https://<tu-servicio>.onrender.com/app/`, entra y revisa **Datos → Llaves del servidor**.
4. **Calibrador validado:** el backtest real corrió en tu Mac, así que la versión `oos_real` vive en tu base local. Sin ella, Render queda en calibración provisional (Beta no se activa). Para llevarla, desde la carpeta del proyecto en tu Mac (Docker corriendo y la app de Render ya abierta una vez, para que existan las tablas): `bash scripts/copiar_calibracion_a_render.sh`. Te pide la External Database URL de Render (Render → `golmodel-db` → Connect → External) con entrada oculta, inserta solo esa versión (no duplica si lo repites) y verifica que coincide con la local. Después, en la app, **Datos → Actualizar datos → Recalcular con mis cuotas** para que los tickets salgan ya con la calibración validada. Límite honesto: la calibración se ajustó con los datos de tu base local; si el histórico de Render difiere mucho del tuyo, los números cambian algo.
5. **Datos:** en la app, **Datos → Actualizar datos** y luego **Diario / Qué meter**. Si la base está vacía: `python scripts/cargar_historico.py --temporadas 5 --sin-xg` desde la pestaña Shell.
6. **Freno de acceso por conexión (una sola vez).** Para llevar la cuenta de intentos de cada conexión, la app necesita saber cuántas direcciones agrega Render a cada petición. Se mide así, sin copiar ni compartir ninguna dirección:
   - Sin VPN, entra como administrador desde un navegador en tu WiFi. En Render → servicio → **Logs**, busca `direcciones reenviadas`: esa línea trae solo un número.
   - Repite con el celular en datos móviles (WiFi apagado). Debe salir el mismo número; si no, usa el menor. Si sale 0, no cambies nada y repórtalo.
   - Pon ese número en `config/config.yaml`, `acceso.proxies_confiables`, y despliega (o pide el cambio diciendo solo el número).
   - Comprueba en **Datos → Accesos** que tus dos entradas más recientes muestran la IP de la red de cada una (la que da cualquier página de «cuál es mi IP»). Después, con datos móviles escribe 6 veces una clave incorrecta y entra desde tu WiFi: debe dejarte entrar.
   - Si algo no coincide, regresa el valor a `null`: el freno vuelve a contar en conjunto, como antes de medir.
Notas: el plan `starter` y el de la base son de pago pero ya los tienes; el gratuito duerme el servicio y apaga el worker. Datos reales = tus llaves corriendo allá.

## 15. Navegación, diagnóstico y validaciones
**Pantalla.** Arriba eliges el día (HOY, MAÑANA, LUN 12…; «Otra fecha» en la barra lateral). Abajo, la barra numerada: 01 DIARIO · 02 QUÉ METER · 03 ANÁLISIS · 04 CUOTAS (parlay con tus cuotas / capturar) · 05 MÁS (CLV, guía, datos). En el Diario hay buscador de equipo.

**Diagnóstico (solo lectura).** El servicio `golmodelv2-diag` expone consultas fijas protegidas con `DIAG_TOKEN`: `/diag/resumen`, `/diag/partido?q=`, `/diag/calibracion`, `/diag/alpha`, `/diag/panel`, `/diag/etapas`, `/diag/aciertos`, `/diag/dashboard`, `/diag/alias`. Toda la sesión es de solo lectura y cada consulta tiene un tope de 15 s. No acepta SQL ni muestra llaves. Sin `DIAG_TOKEN` responde 503.

**Prior de ascendidos (validado con datos reales).** 1,000 partidos con un ascendido, cortes 1-oct y 1-dic de 2023 a 2026, sin look-ahead. Log-loss 1X2 del modelo solo: sin prior 0.9808; con prior (l2=8) 0.9759, diferencia −0.0049, IC95% [−0.011, +0.002]. **No concluyente**, por eso sigue apagado (`modelo.prior_ascendidos: ninguno`). Mientras el α de 1X2 sea 0 (la decisión es el mercado), no cambia ninguna sugerencia.

**El modelo no le gana al mercado en 1X2** (503 partidos): log-loss 0.9728 vs 0.9607 del mercado sin margen; α óptimo = 0. Hoy la probabilidad de decisión de 1X2 es la del mercado; el valor sale de comparar cuotas entre casas.

**Pausa de selecciones.** Si de repente casi no hay partidos próximos en varias ligas, probablemente es fecha FIFA: revisa `/diag/etapas` (devuelve 200 con 0 programados).

## 16. Nombres de equipo, competiciones «solo mercado» y pantalla sin barra lateral
**Por qué faltaban partidos próximos.** Las fuentes de calendario escriben «FC Bayern München», «Borussia Mönchengladbach», «Olympique Lyonnais»…; el histórico usa «Bayern Munich», «M'gladbach», «Lyon». La coincidencia por parecido nunca adivina, así que esos partidos se descartaban. Ahora `config/alias_equipos.yaml` trae una tabla explícita (equipos de las 11 ligas) y los alias quedan registrados y auditables. Lo que siga sin unirse aparece en **05 MÁS → Datos → Nombres por revisar** y en `/diag/alias`.

**Competiciones solo mercado** (`competiciones_mercado` en la config). Champions, Europa League, Conference, selecciones (Nations League, amistosos, eliminatorias), Championship, Segunda, Serie B, Bundesliga 2, Ligue 2, Escocia, Turquía, Argentina, Arabia Saudí, Japón, Libertadores… Se descubren con `GET /v4/sports` (gratis); solo se piden cuotas (2 créditos) de las que tienen partidos en la ventana y hasta un tope (`max_creditos_por_actualizacion`, 16 por defecto). No hay histórico ni modelo propio: la probabilidad es la del **mercado sin margen** (Pinnacle o consenso de ≥3 casas) y los mercados derivados (BTTS, Más/Menos, hándicap) salen de la matriz implícita del mercado. Es coherente con lo medido: en 1X2 el modelo no mejora al mercado (α=0). No generan picks, ni CRS, ni aviso de «rompe parlays»; llevan la etiqueta **SOLO MERCADO** y su confianza es menor. Se activan con **Actualizar datos** o **Actualizar solo cuotas**.

**Pantalla.** Se quitó la barra lateral: arriba eliges el día; «🔄 ACTUALIZAR · CONSUMO · ESTADO» abre los botones de actualizar, el consumo de APIs y el estado técnico.

## 17. Córners, jugadores, SGP correlacionados, Soñadoras analíticas y NFL (2026-11-11)
Todo esto son **módulos paralelos**: Dixon-Coles (1X2 y goles), los tickets V3 y Cerebro 2 no cambian.

**Córners** (`modelos/corners.py`). Binomial Negativa por equipo: córners que **genera** cada equipo (su estilo; la fuente gratuita no publica «ataques por banda», este parámetro es su mejor sustituto), córners que **concede** el rival, ventaja de local y **árbitro** (solo Premier: es la única liga con árbitro en el CSV; se encoge fuerte hacia 0). Datos: columnas HC/AC del CSV de football-data (Premier, LaLiga, Serie A, Bundesliga, Ligue 1, Eredivisie, Bélgica, Portugal). **Se cargan solos** con «Actualizar datos» (una vez al día; el primer día baja las temporadas completas, gratis). Liga MX, MLS, Brasil y la Femenil no tienen córners en fuentes gratuitas.

**Jugadores** (`modelos/props.py`). Anota: xG/90 del jugador × minutos esperados (titularidad aproximada = minutos / 90·partidos) × xGA del rival / promedio. Se reparte **dentro** de los goles de su equipo, así «anota Yamal» nunca supera «anota el Barça». Tiros al arco: tiros/90 × 1/3 (Understat da tiros totales, no al arco; provisional). Solo en las 5 ligas con xG por jugador y cuando **Understat** responde (hoy está en mantenimiento).

**SGP correlacionado** (`motor/dependencia_mercados.py`). Simula el partido completo: marcador de Dixon-Coles, córners ligados a los goles por una cópula con la correlación **medida** en el histórico, goles del jugador por reparto de los de su equipo y tiros al arco ligados a los goles de su equipo. API: `POST /sgp/probabilidad` con `{partido_id, selecciones: ["1X2:1","OU:2.5:over","JUG:123:tiros_arco:2"]}` → conjunta, la ingenua por independencia y el lift.

**Soñadoras analíticas** (pestaña Soñadoras, abajo). Eliges un rango (p. ej. 20x–50x) y se arma el ticket **más probable** dentro de él con goles, córners y jugadores, y su probabilidad real. Etiqueta **De Valor (+EV)** solo si todas las piernas tienen cuota real de casa y el EV con la probabilidad conservadora es positivo; si no, **Ticket de Entretenimiento**. La cuota combinada es teórica: en un SGP la casa paga menos (descuenta la correlación).

**NFL** (`motor_nfl/`, pestaña 🏈). Margen ~ Normal con μ = mezcla de Elo (estilo FiveThirtyEight) y EPA por jugada (nflverse); total ~ Normal; σ estimadas con los residuos. Moneyline, spread y totales con push en líneas enteras; cuota de **una** casa (Pinnacle si está). DVOA es de pago y no se usa. «Actualizar NFL» (solo administrador) baja calendario y EPA de nflverse (gratis) y cuotas de The Odds API (≈ 3 créditos, del mismo presupuesto que el fútbol). Límite: los números clave 3 y 7 no se modelan aparte.

**Liga MX Femenil**: `config/v3_umbrales.yaml → ligas_femeniles.con_modelo_propio` ya la registra con modelo propio; solo la Champions femenil sigue como solo mercado.
