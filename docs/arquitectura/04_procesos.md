# 04 · Procesos, trabajos de fondo, estado en memoria y tiempo

Reglas: R12, R14, R20, R22, R23, R27, R31. Decisiones: [ADR 0003](adr/0003-postgresql-unico-estado-y-unica-coordinacion.md),
[ADR 0007](adr/0007-un-contenedor-dos-procesos-hilos-en-jobs.md).

## Qué corre hoy

**Producción (Render), servicio principal** (`scripts/arranque_nube.sh`):

| Orden | Proceso | Qué hace |
|---|---|---|
| 1 | `scripts/iniciar_nube.py` (termina) | Espera la base, crea lo que falte y aplica las migraciones. Si falla, no arranca nada más ([R19](03_datos.md)) |
| 2 | `golmodel.jobs.cierre` | Toma la cuota de cierre de los partidos programados. Si termina, el guion lo relanza |
| 3 | uvicorn con `golmodel.api.main:app` | API y PWA en un solo proceso. Aloja los hilos |

El guion se queda al frente del contenedor. Cuando Render lo apaga (SIGTERM) avisa a los dos procesos y espera a que terminen; si la
app termina sola, apaga el de cierre y sale con el código de la app. Si es el de cierre el que termina, escribe en el registro con qué
código y lanza otro a los 10 s. Si dura menos de un minuto una y otra vez, la espera se duplica hasta 160 s. Al apagarse, el de
cierre tiene 25 s: si para entonces no atendió el aviso, el guion lo termina a la fuerza. Así un proceso atorado no deja encendido un
contenedor cuya app ya murió.

**El de cierre no carga pandas, numpy ni scipy** al arrancar ni al tomar una cuota: serían unos 65 MB más en el mismo contenedor. Quien
agregue un import en su camino lo comprueba con `test_proceso.py` y `test_cierre_proceso.py`. Solo los carga si ningún otro proveedor da
la cuota y se consulta el CSV de football-data, el último de su cadena; desde ahí los conserva hasta que el proceso se reinicia.

Aparte corre el servicio de diagnóstico (`golmodel.diag:app`), sobre la misma base.

**Local (`docker-compose.yml`):** cinco contenedores: `db`, `migrar` (corre `scripts/iniciar_nube.py` y termina; `api` y
`worker` esperan a que acabe bien), `api`, `worker` (el mismo proceso de cierre) y `ui` (Streamlit). El hilo automático no
corre en local salvo con `GOLMODEL_AUTO=1` (`jobs/automatico.py::arrancar`).

**Trabajos de fondo:**

| Trabajo | Lo dispara | Dónde corre hoy | Candado |
|---|---|---|---|
| Hilo `golmodel-auto` (`jobs/automatico.py::un_paso`) | Arranque de la API | Hilo en uvicorn | el del trabajo que lanza |
| Pipeline de fútbol, 5 tipos (`ingesta/pipeline.py::ejecutar`) | El hilo automático o un botón | Hilo en uvicorn | 727100 |
| NFL, NBA y tenis (`jobs/deportes.py`) | El hilo automático o un botón | Hilo en uvicorn | uno por deporte |
| Registro de parlays (`jobs/automatico.py::_registrar_parlays`) | El hilo automático | Hilo en uvicorn | 727113 |
| Cuotas de cierre (`jobs/cierre.py::un_ciclo`) | Arranque del contenedor; una vuelta por minuto | Proceso aparte | 727120 |
| Programar cierres (`servicios/prediccion.py::recalcular`) | Última etapa del pipeline | Hilo del pipeline | 727100 |
| Migraciones (`migraciones.py::aplicar`) | Arranque | `scripts/iniciar_nube.py`, antes que los demás; la API lo comprueba al arrancar y, si falta alguna, la aplica | 727101 |

**`jobs/trabajos.py` lanza los trabajos.** `correr` lo hace en el hilo de quien llama y `lanzar`, en uno nuevo; los dos
siguen el mismo orden: candado, fila, trabajo, cierre de la fila y se suelta el candado. Si el candado está ocupado, no
corren ni dejan fila: el botón contesta 409. Un error del trabajo queda en su fila y no detiene a los que siguen. El fútbol
sigue el mismo orden con `correr_futbol` y `lanzar_futbol`; sus etapas las corre `Pipeline.ejecutar`, en la misma conexión
que tiene el candado: si se corta, la corrida se detiene.

**La agenda del automático** (`jobs/automatico.py::decidir`, sección `auto` de `config/config.yaml`). Una vuelta por minuto;
cada una lanza a lo más una corrida:
- **Primero cierra las corridas sin proceso** (R22). Morir con su proceso no es fallar: casi siempre es un despliegue. La
  completa, la previa y la consulta de cuotas se relanzan en esa vuelta; la completa sigue donde iba. Si vuelve a morir,
  cuenta como intento.
- **Reintentos de la completa:** 15 min después de terminar (`reintento_min`), hasta 3 veces al día (`reintentos_max`), y solo
  las etapas que fallaron. Si fallaron los resultados, también la liquidación.
- **Una etapa a medias no cuenta como hecha.** Si falla una liga, o un partido en bajas y alineaciones, lo de los demás queda
  guardado y la etapa termina en `error`, con un texto que empieza con «parcial:» y con `con_error` en su resumen (qué falló y
  por qué). Falla lo que la base rechaza, lo que no se entiende y lo que ningún proveedor contestó; que contesten «no hay» no
  es una falla. `hechas` dice lo que salió bien: el reintento automático de resultados, bajas y alineaciones no lo vuelve a
  pedir ni a pagar. Quien pulsa el botón lo pide todo.
- **Sin cuotas nuevas no hay recálculo** en `solo_cuotas` ni en `previa_partido`: la etapa queda «omitida» y siguen las
  predicciones guardadas. La completa y «Recalcular» siempre recalculan. Si la consulta salió bien y ya no quedaba ningún
  partido por empezar en la ventana (`sin_partidos` en el resumen), sí se recalcula, y sus cuotas no se dan por vencidas.
- **La frescura de `/estado`** (`servicios/frescura.py`) cuenta lo que una corrida guardó, aunque haya quedado a medias. La de
  las cuotas solo la renueva una consulta de todas las ligas; las que fallaron en la última se nombran en una alerta. Una
  copa que no contesta también (`mercado.sin_respuesta` en el resumen), sin dejar la etapa en `error`. Los límites están en
  `frescura.umbral_min`; el de las cuotas va con la agenda (`auto.cuotas_cada_min`).
- **Qué competiciones no se revisaron** va en `mercado.sin_revisar`, en el resumen de la etapa de cuotas. Con eso, la fatiga de una liga solo descarta
  una revisión a la que le faltó una copa suya (`servicios/prediccion.py::_copas_a_la_vista`, `ingesta/competiciones.py::es_copa_de`).
- **Predicción anterior** (`repo.con_prediccion_vieja`): la de un partido por jugar que está en los `omitidos` del último
  recálculo. Quien lea la última predicción para armar o recomendar algo pregunta por esa regla.
- **Las cuotas se piden hasta el fin del último día que muestra la app**, en la zona de la app (`Solicitud.fin`).
- **Lo que solo se avisa y deja la etapa «ok»:** el xG, las estadísticas y el histórico por API, que tienen sustituto o
  acompañan; y el calendario, las bajas o las alineaciones que el plan no cubre, porque repetirlos hoy no sirve. Las
  estadísticas y el histórico no gastan su intento del día si algo suyo falló, pero el automático no repite el histórico.
- **El intento diario** del histórico y de las estadísticas (`_INTENTOS`) se anota cuando la etapa ya confirmó.
- **Lo que gasta créditos no se repite antes de su turno.** La consulta general de cuotas que falló espera su cadencia, y
  la NFL y el tenis van una vez por completa, aunque esta se reintente o la lance también otro contenedor.
- **Una sola consulta general por la mañana:** la de la completa. Si le falta menos de `previa.adelantar_general_min`, nadie
  más la hace.
- **La calibración semanal va sola**, a partir de `semanal_hora`, porque tarda cerca de una hora con el candado del fútbol.
  Toca a los `modelo.calibracion_semanal_dias` días de calendario. Si hay un partido o la completa en las siguientes
  `horas_cerca`, espera a la otra noche, pero solo una. En `ejecuciones` es una `actualizar_todo` con una sola etapa.
- **Si la completa termina en `error`**, los otros deportes y el registro de parlays no corren detrás de ella.
- **El hilo arranca siempre.** Si la base no contesta al arrancar la API, vuelve a pedir el `Servicio` en cada vuelta.

**Las cuotas de cierre** (`servicios/cierre.py::procesar_pendientes`) van una por una, cada una guardada por separado:
- **Reclamo:** antes de consultar se suma el intento y se escribe en `ultimo_error` que quedó a la mitad; el resultado lo reemplaza. Si el
  proceso muere ahí, otra vuelta lo retoma pasado un minuto (`servicios/cierre.py::RECLAMO_S`). Si el que lo perdió contesta después,
  su cuota se guarda solo si todavía no hay otra: queda un solo sello. Una fila que en ese momento usa el recálculo se deja para la vuelta
  siguiente.
- **Intentos:** el que falla o no encuentra cuota se reintenta en la vuelta siguiente, sin afectar a los demás. Nunca se consulta más de
  `cierre.reintentos` veces (`config/config.yaml`); con el último queda `fallido`.
- **Hora:** la del sello es la de su propia respuesta. Si llegó más de un minuto después del inicio, la base la rechaza y se pierde solo esa.
- **Proveedor con errores:** tras dos partidos seguidos sin cuota por eso se corta la vuelta y los que faltan esperan a la siguiente, sin
  perder un intento. Si otro proveedor de la cadena sí dio la cuota, no cuenta como falla. Así una
  falla de menos de un minuto no lo pausa 15 minutos (invariante 9), que se llevarían todos los cierres de esa hora.
- **Apagado:** con SIGTERM termina el cierre que va a la mitad y no empieza otro. Si el proveedor no contesta en 20 s, sale sin él.
- Un fallo de la base o del proveedor no termina el proceso: queda en el registro y se intenta en la vuelta siguiente.

## Los candados
Son candados consultivos de PostgreSQL. **Hay uno por tipo de trabajo**, con número fijo. Uno nuevo se anota aquí.
`db.py::bloqueo` toma el que se le pida (sin clave, el del fútbol) y avisa `Ocupado` si ya lo tiene otra sesión, del mismo
contenedor o de otro. Dura lo que la sesión: si el proceso muere, la base lo suelta. Si se pierde la red sin despedirse, la base pregunta
si sigue ahí y lo suelta a los 3 minutos (`db.py::SIGUE_AHI`). Qué candado toca a cada tipo está en
`db.py::CANDADOS`. Para saber si alguien lo tiene se usa `db.py::candados_tomados`, que mira sin tomarlo: tomarlo un instante
le diría «ocupado» al trabajo que empieza en ese momento.

| Número | Trabajo | Tipos en `ejecuciones` | Estado |
|---|---|---|---|
| 727100 | Pipeline de fútbol (`db.py::bloqueo`) | `actualizar_todo`, `solo_cuotas`, `solo_alineaciones`, `recalcular`, `previa_partido` | en uso |
| 727101 | Migraciones (`migraciones.py::aplicar`) | — | en uso |
| 727110 | NFL | `nfl` | en uso |
| 727111 | NBA | `nba` | en uso |
| 727112 | Tenis, incluido su calendario | `tenis`, `tenis_calendario` | en uso |
| 727113 | Registro de parlays | `parlays_registro` | en uso |
| 727120 | Cuotas de cierre (`db.py::CLAVE_CIERRE`) | — | en uso |
| 727130 | Apartar el costo de una petición (`db.py::CLAVE_GASTO`); dura solo esa transacción y los demás esperan su turno | — | en uso |

La base acepta esos tipos desde `db/migraciones/026_ejecuciones_trabajos.sql`. El índice `ux_una_ejecucion_manual` admite un
solo botón en curso **por grupo**, y cada grupo es un candado: el de la NFL no bloquea el del fútbol. `snapshot_cierre` y
`backtest` se aceptan desde `db/schema.sql`, cuentan como fútbol en ese índice y hoy nadie los usa. Un tipo nuevo se agrega
con una migración al `CHECK` y, si comparte candado, también al índice; después, a `db.py::CANDADOS`.

Un trabajo que no es del fútbol tiene una sola etapa en `ejecucion_etapas`, con el resumen o el error con que terminó. Se
llama `cierre` (`repositorio.py::ETAPA_TRABAJO`) porque la tabla solo admite los nombres de `db/schema.sql` y ese no lo usa
ninguna corrida de fútbol. La pestaña de cada deporte la lee con `repositorio.py::ultima_ejecucion`. `/estado` solo muestra
las corridas del fútbol, y el hilo automático solo espera a esas.

La calibración semanal y los reintentos son una `actualizar_todo` con una parte de las etapas. Para no confundirlos con la completa,
`/estado` y `/diag/etapas` muestran cada etapa como quedó la última vez que le tocó
(`repositorio.py::etapas_de_la_completa`), con el estado del conjunto. Los avisos de todas las corridas
del fútbol de las últimas 24 horas van aparte, en `avisos_24h` (`servicios/vistas.py::avisos_recientes`).

## Las reglas

### Principio · La base es la única coordinación ([ADR 0003](adr/0003-postgresql-unico-estado-y-unica-coordinacion.md))
Dos procesos o dos hilos solo se coordinan a través de PostgreSQL: candados consultivos, índices únicos y filas de
estado. Nunca con banderas en memoria, archivos ni variables globales. **Se cumple hoy: en parte** (el fútbol sí).

### R12 · Los hilos solo nacen en `jobs/`
Ningún módulo fuera de `jobs/` crea hilos, procesos, temporizadores ni tareas en segundo plano. La API le pide a `jobs/`
que lance el trabajo. **Se cumple hoy: sí.**

### R22 · Todo trabajo de fondo deja fila en `ejecuciones` y corre bajo el candado de su tipo
Un trabajo de fondo es cualquier cosa que tarda más que una petición o que corre sin que nadie la pida. Cada uno:
1. toma el candado de su tipo antes de escribir y lo suelta al terminar;
2. tiene su fila en `ejecuciones` (tipo, quién lo disparó, inicio, fin, estado, error);
3. si su proceso muere, la fila se cierra como `error` **cuando el candado de su tipo está libre**. Nunca por el solo
   hecho de que arranque otro contenedor: el que tiene el candado sigue vivo. La cierra `repositorio.py::cerrar_huerfanas`,
   que mira el candado de cada tipo y deja 2 min de margen, o el siguiente trabajo que toma ese candado. La llaman cada
   vuelta del automático y la pestaña de cada deporte. `GET /estado` solo las cuenta (`huerfanas`): leer no escribe.

Las llamadas a proveedores se anotan en la corrida del hilo que las hace (`repositorio.py::EJECUCION_ACTUAL`, una variable de
contexto: cada hilo tiene la suya).

**Se cumple hoy: en parte.** Lo cumplen el fútbol, la NFL, la NBA, el tenis y el registro de parlays. Las cuotas de cierre corren bajo su
candado, pero no dejan fila (objetivo): lo que pasó con cada partido está en `cierres_programados`.

### R23 · Una instancia declarada, y trabajos seguros con dos copias
1. El servicio principal corre en una sola instancia, declarada en `render.yaml` (`numInstances: 1`). (objetivo)
2. Declararla no basta: **en cada despliegue pueden convivir un rato el contenedor viejo y el nuevo**. Por eso todo
   trabajo de fondo debe dar el mismo resultado aunque existan dos copias. Lo que protege es R22, no el número de
   instancias. **Se cumple hoy: sí.**

### R20 · Una app FastAPI por proceso servidor
`FastAPI(` solo aparece en `api/main.py` y `diag.py`. **Se cumple hoy: sí.**

### R14 · Estado en memoria: inventariado, y solo caché o freno
Lo que vive en la memoria de un proceso se pierde en cada despliegue. Por eso:
1. En memoria solo puede vivir **caché recalculable** (si se borra, se vuelve a calcular igual) o un **freno** (limita
   intentos o repeticiones).
2. No puede vivir en memoria el estado o el resultado de un trabajo, un modelo que no se pueda reconstruir igual ni la
   única cuenta de un gasto.
3. Todo nombre de módulo que el código modifica está en una de estas dos listas y en la prueba (`INVENTARIO_MEMORIA` o
   `CONOCIDAS`).

**Inventario permitido** (crece con una fila aquí, sin ADR):

| Estado | Dónde | Clase |
|---|---|---|
| `_servicio` | `api/main.py` | arranque: configuración, cadenas y pipeline del proceso |
| `_control` | `api/main.py`, `usuarios.py` | caché y freno |
| `seguridad.limitador` | `api/seguridad.py` | freno |
| `_INTENTOS` (tres) | `ingesta/estadisticas.py`, `ingesta/historico_api.py`, `servicios/alineaciones.py` | freno |
| `_ULTIMA` | `servicios/calendario_espn.py` | freno |
| `Interruptor` | `ingesta/proveedores/cadena.py` | freno |
| `_CACHE_CORNERS`, `_CACHE_TARJETAS` | `integracion/mercados_extendidos.py` | caché: un ajuste por liga; se rehace si cambia el día o algún partido jugado |
| `_CACHE` | `modelos/elo_clubes.py` | caché |
| `_CACHE_ESTADO`, `_CACHE_SIM` | `motor_nfl/servicio.py` | caché |
| `_CACHE` | `motor_tenis/servicio.py` | caché |
| `config()`, `semillas()` | `config.py`, `ingesta/normalizacion.py` | caché del YAML |
| Respuestas de proveedor | `ingesta/proveedores/thesportsdb.py`, `understat.py`, `clima.py` | caché |
| `Presupuesto` | `ingesta/proveedores/presupuesto.py` | caché: la cuenta que vale es la de la base (R17); se pone al día al empezar cada corrida y en cada petición con costo |
| `_REGISTRADORES` | `repositorio.py` | conexión y cola de espera de las llamadas sin anotar; ver abajo |

**La cola de llamadas sin anotar** (`repositorio.py::RegistradorApi`) es una excepción a esta regla: ni es caché ni es freno,
porque lo que se pierda no se puede recalcular. Se acepta solo mientras la base no está. Cada llamada a un proveedor se escribe en `llamadas_api`
en el momento. Si la base no está, espera en memoria, y solo por eso:
- **Quién la vacía:** la siguiente llamada, la vuelta de cada minuto del hilo automático o del proceso de cierre, y el
  proceso al terminar bien, también cuando Render apaga el contenedor. Tras un intento fallido se esperan 15 s; mientras tanto las llamadas solo se forman.
- **Nadie espera a otro:** la conexión es de un hilo a la vez y los demás dejan su fila y siguen. El que escribe tiene un
  plazo de 3 s en cada paso (conectar, escribir), también si la base acepta la conexión y no contesta.
- **Una sola vez:** el id se aparta antes de escribir y se repite con el mismo, así que un corte a la mitad no duplica la
  fila. Si ese id ya es de otra llamada, se aparta otro. La hora y la corrida son las de la llamada, no las de cuando volvió la
  base.
- **El gasto:** `consumo_actual` suma la cola a lo que dice la base; de ahí lo toman el presupuesto y `/estado`, que avisa
  cuántas esperan.
- **Lo que cuesta se aparta antes:** `RegistradorApi.apartar` escribe la fila con el costo previsto antes de hacer la petición, si cabe en el
  presupuesto. Al contestar el proveedor, esa misma fila queda con el costo real. Un proceso que muere a la mitad la deja con lo previsto (una petición
  de prueba, con 0: [05](05_proveedores_y_configuracion.md)). Sin base no se aparta y la petición no se hace. Si quien aparta pierde la red, la base
  termina su sesión a los 2 s (`SUELTA_S`) y entra el que sigue.
- **Un cierre no espera a la cuenta:** si la base contesta y la cuenta no (3 s), el cierre sale contra su reserva y se anota después; lo general se
  queda para otra corrida. Entre una mirada a la cuenta y la siguiente, los cierres gastan así a lo más su reserva y nunca más de lo que quedaba en la
  última mirada: cabe en el plan porque nadie más la toca y los cierres los toma un proceso a la vez. En un proceso recién arrancado, que no la ha
  visto, el tope es la reserva hasta que el proveedor diga cuánto queda en su primera respuesta.
- **Límite aceptado: lo que un cierre gastó sin ver la cuenta se pierde si el proceso muere antes de anotarlo.** No tiene fila apartada: solo está en
  la cola. La cuenta queda corta por ese gasto, a lo más una reserva por cada proceso que muera así, hasta que el proveedor diga cuánto queda. Se
  supone que el proveedor rechaza, sin cobrar, lo que ya no cabe en el plan. Si el proceso alcanzó a escribirlo, queda en el registro del servidor.
- **El tope** es de 500. Al llenarse, se juntan en una fila por proveedor y día UTC: se pierde el detalle, no el costo.
- **Si el proceso muere con filas en la cola, se pierden** de la base. Las que tenían costo quedan en el registro del
  servidor: al fallar un intento se anotan todas las que esperan, una vez cada una. El de cierre escribe ahí las que no
  alcanzó a guardar al apagarse.
- Una fila que la base rechaza (por ejemplo, un proveedor sin alta) no detiene a las demás: queda en el registro del
  servidor y `/estado` lo avisa.

**Deuda** (excepciones conocidas; solo se encoge, y agregar una línea exige ADR):

| Estado | Dónde | A dónde va |
|---|---|---|
| `_CACHE` | `servicios/pronostico_selecciones.py` | modelo guardado en la base; espera una decisión |

## Tiempo

### R27 · El día de negocio
- La base trabaja en UTC. El **día de negocio** (jornada, horario del automático, «hoy») se calcula en la zona
  `zona_horaria` de `config/config.yaml`.
- Nada de `.date()` sobre una hora UTC, `date.today()` ni `datetime.combine(…, timezone.utc)` para decidir un día de
  negocio. **(objetivo)** Una sola función en `config.py`, `dia_negocio`, hace la conversión.
- **Se cumple hoy: en parte.** La prueba detecta los patrones de arriba, también sobre la hora de inicio de un partido, y
  el día sacado con `strftime` o con `isoformat()[:10]`: 27 lugares en 12 archivos. Una conversión escrita de otra
  forma se revisa a mano. R27 no se declara cumplida solo porque la prueba pase.
- Los cuatro lugares de `servicios/prediccion.py` van en UTC a propósito: el calendario que usa el CRS se pide a los
  proveedores y se guarda por día UTC (`calendario_cobertura.dia`). La prueba los cuenta porque no distingue el motivo; no
  se corrigen.

### R31 · «Previo» se decide por hora
Con `inicio <= ahora`, un partido ya no tiene cuota vigente, predicción nueva ni pick, sin importar lo que diga su
columna `estado`. Un cierre nunca es posterior al inicio. Lo aplica el código y lo defiende la base.
- La regla es `repositorio.py::ya_empezo`. Cuenta la hora que hoy tiene el partido: uno que se retrasó vuelve a ser previa
  en cuanto se guarda su nueva hora, y uno que se adelantó deja de serlo.
- **Se cumple hoy: sí.** La etapa de cuotas consulta igual, pero no guarda los precios de un partido empezado (los
  cuenta en `en_vivo`); `cuotas_vigentes` ignora los que ya estaban guardados; el recálculo toma su hora al empezar, no la
  del arranque de la corrida; y el panel muestra «en juego» al partido empezado y no lo recomienda. La captura a mano de un
  partido empezado no se guarda y dice por qué, y su combinada no se calcula.
- **Lo que acompaña a la predicción sigue la misma regla.** Los córners y tarjetas de un partido empezado son los que se
  registraron antes de su inicio (`mercados_extra_registro`) y no se vuelven a calcular; sus bajas, las capturadas antes de
  empezar; y la forma de cada equipo no cuenta ese partido ni los siguientes.
- **La base rechaza**, solo en filas nuevas (`027_defensa_anticipacion.sql`): la predicción anterior a la captura que dice
  haber usado (`lote_cuotas`), o cuya captura no existe o es de otro partido; el pick que no coincide en partido, casa,
  selección o precio con su cuota y su predicción, o cuya cuota es posterior a esa predicción, de la hora del inicio o
  después; y el cierre capturado más de un minuto después del inicio, el margen con que trabaja `servicios/cierre.py`. Los
  cierres del archivo de football-data no se juzgan: no traen hora de captura y llevan la de inicio que dice el archivo.
- **Un rechazo solo pierde esa fila.** El partido queda en `omitidos`, el pick en los avisos de la corrida y el cierre se
  reintenta; lo demás se guarda.

## Salud y supervisión
**La sonda es superficial.** Render reinicia la app si `/_stcore/health` falla, así que esa ruta y `/salud` no consultan nada: ningún
aviso de esta sección puede reiniciar el servidor.

**Señal de vida.** Cada proceso reescribe su fila de `latidos` con `repositorio.py::latido`:

| Proceso | Cuándo da señal | Margen (`salud.umbral_min`) |
|---|---|---|
| `cierre` | En cada vuelta (una por minuto), también si la hace otro contenedor, y con cada cierre | 5 min |
| `auto` | En cada vuelta (una por minuto) y al empezar y terminar cada etapa y cada deporte | 10 min; 120 a la mitad de una etapa |

- **El margen largo es por la calibración semanal**, que pasa una hora en la misma etapa. Vale solo cuando la última señal dice que va a la
  mitad de una (`detalle`).
- **Un latido no detiene el trabajo.** Va en la conexión que ya usa quien late, espera a lo más 1 s por su fila y, si no se puede
  escribir, solo queda en el registro.
- **Los botones no laten:** corren en su propio hilo, y su corrida ya se ve en `ejecuciones`.
- **Al desplegar no hay alarma:** la migración deja la primera señal y el contenedor anterior no tiene que saber latir. Tras un apagón de
  más de 10 minutos, el aviso del automático puede durar hasta el minuto y medio que tarda en dar su primera vuelta.
- **Donde no corre el automático** (en local) no se espera su señal (`jobs/automatico.py::vigilados`).
- **Cuánto escribe:** unas 3,500 veces al día sobre las mismas dos filas. La tabla se queda en 32 kB.

**Qué se vigila** (`servicios/salud.py`, sección `salud` de `config/config.yaml`). Se ve como aviso en `/estado`, con sus campos
`trabajos_atrasados`, `cierres_atrasados`, `memoria` y `bd_mb`; y los procesos, también en `GET /salud/trabajos`, que pide sesión y contesta 200
aunque algo esté mal.
- **Cierres atrasados:** los que siguen pendientes 5 minutos después de su hora, en el último día. Es la otra cara de la señal de vida: un
  proceso puede latir y no estar tomando cierres.
- **Memoria:** la del contenedor entero contra su límite, según el propio contenedor, sin contar los archivos leídos que el sistema guarda y
  suelta solo. Avisa al 95%. Fuera de un contenedor es la del proceso, y sin un límite conocido no hay aviso.
- **Tamaño de la base:** se informa, sin aviso.
