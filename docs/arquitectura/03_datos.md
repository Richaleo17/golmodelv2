# 03 · Datos: dueños, inmutabilidad, transacciones y migraciones

Reglas: R0, R9, R10, R10b, R11, R16, R19. Decisiones: [ADR 0003](adr/0003-postgresql-unico-estado-y-unica-coordinacion.md),
[0004](adr/0004-inmutabilidad-por-triggers.md), [0005](adr/0005-un-dueno-por-tabla.md),
[0013](adr/0013-migraciones-solo-hacia-adelante.md).

## El almacén
- Un solo almacén: PostgreSQL, esquema `golmodel`. Las tablas nacen en `db/schema.sql` y en `db/migraciones/`; la tabla
  `migraciones` la crea el código (`migraciones.py::aplicar`).
- **R11 · `src/` no escribe archivos.** **Se cumple hoy: sí.** Solo algunos scripts manuales escriben reportes.

## R9 · Tablas inmutables
Veinte tablas llevan dos triggers: uno rechaza `UPDATE` y `DELETE` y el otro rechaza vaciarlas, también en cascada
(`bloquear_mutacion` y `bloquear_mutacion_hijo`, en `db/schema.sql`; los de vaciado de las primeras dieciocho, en
`db/migraciones/024_inmutables_truncate.sql`):

`cuotas`, `cuotas_sgp`, `versiones_modelo`, `parametros_liga`, `parametros_equipo`, `predicciones`,
`predicciones_seleccion`, `picks`, `pick_eventos`, `pick_liquidaciones`, `parlays_sugeridos`, `parlay_bloques`,
`parlay_eventos`, `parlay_liquidaciones` (de `db/schema.sql`), `auditoria_decisiones`, `evaluaciones_riesgo` (de
`db/migraciones/004_cerebro2.sql`), `versiones_calibrador_tickets` (de `db/migraciones/005_version_calibrador_tickets.sql`), `parlays_registro` (de
`db/migraciones/022_parlays_registro.sql`), `acciones_admin` (de `db/migraciones/025_acciones_admin.sql`) y
`mercados_extra_registro` (de `db/migraciones/029_contexto_con_fecha.sql`).

Reglas:
1. Ningún código hace `UPDATE`, `DELETE`, `TRUNCATE` ni `ON CONFLICT DO UPDATE` sobre ellas. **Se cumple hoy: sí.**
   La base lo rechaza, y `tests/test_inmutabilidad_bd.py` compara esta lista con el catálogo de la base.
   **Única excepción: la purga de backtest.** Los triggers dejan borrar, nunca modificar, las filas con
   `origen = 'backtest'` y sus hijas, y solo si la sesión pone `golmodel.purga_backtest` en `on`. Las filas de producción
   no se borran ni así. Hoy ningún código de `src/` ni de `scripts/` usa la purga.
2. Un dato que «cambia» se guarda como fila nueva. Lo mal guardado se corrige hacia adelante: filas nuevas, tablas hijas
   o asientos de ajuste.
3. Toda tabla nueva que registre algo mostrado, decidido, apostado o cotizado nace con sus dos triggers y entra a la
   lista de arriba; si no, la prueba falla. Puede ser mutable la que solo guarda el **último valor** de algo que ya está
   en una tabla inmutable, una preferencia o una señal de vida; lo dice el ADR que la crea.
4. Archivar o borrar `cuotas` no está permitido.
   Lo que entra también se comprueba. Los triggers de `db/migraciones/027_defensa_anticipacion.sql` rechazan la fila nueva
   que usa información posterior o que no coincide con lo que dice usar (la lista, en
   [04, R31](04_procesos.md#r31--previo-se-decide-por-hora)). No miran lo ya guardado: `predicciones.escrita_en` es la hora
   del servidor, y `NULL` marca las predicciones de antes de esa migración.
5. **Son mutables y conviene saberlo:** `partidos`, `dashboard_registro` (se recalcula), `calibracion_kpi`,
   `cierres_programados`, `ejecuciones`, `llamadas_api`, `latidos` (una fila por proceso, que se reescribe) y las tablas
   `nfl_*`, `nba_*` y `tenis_*`.

## R10 · Un dueño por tabla
El **dueño** es el archivo, o la **lista cerrada de archivos**, que puede escribir la tabla (`INSERT`, `UPDATE`,
`DELETE`). Los demás la leen o le piden al dueño que escriba llamando a una función suya. La lista exacta está en la
prueba (`DUENO`). Una tabla sin dueño no se acepta (R0).

| Grupo | Tabla | Dueño (escribe) | Otros escritores hoy (excepciones conocidas) |
|---|---|---|---|
| Partidos | `partidos` | `repositorio.py` | — |
| | `conflictos_datos` | `repositorio.py` | — |
| | `ligas` | `repositorio.py` | — |
| | `equipos`, `equipo_alias`, `equipo_temporada` | `repositorio.py` e `ingesta/normalizacion.py` | — |
| | `alias_pendientes` | `ingesta/normalizacion.py` | — |
| | `estadisticas_partido` | `ingesta/estadisticas.py` | — |
| | `calendario_equipos`, `calendario_cobertura`, `jugadores`, `jugador_produccion`, `contexto_lesiones` | `ingesta/pipeline.py` | — |
| | `alineaciones`, `bajas_partido`, `plantilla_jugadores`, `equipos_espn`, `participaciones_espn` | `servicios/alineaciones.py` | `ingesta/pipeline.py` (`alineaciones`) |
| | `selecciones` | nadie en Python: solo `db/schema.sql` | — |
| Cuotas | `cuotas`, `casas_apuestas` | `repositorio.py` | — |
| | `cuotas_sgp` | `repositorio.py` | — |
| | `cierres_programados` | `servicios/prediccion.py` (programa) y `servicios/cierre.py` (reclama y marca) | — |
| Modelo | `versiones_modelo`, `parametros_liga`, `parametros_equipo` | `servicios/modelo.py` | — |
| | `predicciones`, `predicciones_seleccion` | `servicios/prediccion.py` | — |
| | `mercados_extra_registro` | `integracion/mercados_extendidos.py` | — |
| | `calibracion_kpi` | `servicios/calibracion_kpi.py` | — |
| | `versiones_calibrador_tickets` | `integracion/almacen_calibradores.py` | un script manual, fuera de `src/` |
| Decisión | `auditoria_decisiones`, `evaluaciones_riesgo` | `cerebro2/persistencia.py` | — |
| Dinero | `picks`, `pick_eventos` | `servicios/prediccion.py` | — |
| | `pick_liquidaciones`, `parlay_liquidaciones` | `servicios/liquidacion.py` | — |
| | `parlays_registro` | `servicios/parlays_usuario.py` | — |
| | `dashboard_registro` | `servicios/aciertos.py` | — |
| | `parlays_sugeridos`, `parlay_bloques`, `parlay_eventos`, `backtest_runs` | **sin escritor** en el repo | — |
| Usuarios | `usuarios_app`, `accesos_app`, `acciones_admin` | `usuarios.py` | — |
| Operación | `ejecuciones`, `ejecucion_etapas` | `repositorio.py` | — |
| | `llamadas_api` | `repositorio.py` | — |
| | `latidos` | `repositorio.py` | — |
| | `migraciones` | `migraciones.py` | — |
| Otros deportes | `nfl_*`, `nba_*`, `tenis_*` | el `servicio.py` de su paquete `motor_<x>/` (R13) | — |

**Se cumple hoy: en parte**: una escritura ajena, en `alineaciones`. **(objetivo)** Todas pasan por funciones del dueño.

**(objetivo)** Las tablas nuevas de la remodelación y su dueño están en el
[ADR 0018](adr/0018-tablas-nuevas-de-la-remodelacion.md). Cada una entra a la tabla de arriba en el cambio que la crea.

### R10b · El resultado de un partido lo decide una sola función
R10 dice quién ejecuta el SQL; R10b dice quién **decide**. Del resultado dependen la liquidación y los aciertos.

- El marcador y su confirmación los decide `repositorio.py::aplicar_resultado`. La llaman `upsert_partido` (proveedores),
  `servicios/calendario_espn.py` (ESPN) y `resolver_conflicto` (una persona). Nunca pisa un marcador distinto: registra el
  conflicto; solo una persona lo cambia.
- El estado lo ponen `marcar_estado` y `cancelar_duplicado`, del mismo archivo. Un partido terminado conserva el suyo.
- Las tres deciden con la fila como está al escribir, no como se leyó antes: si dos procesos escriben el mismo partido a la
  vez, el segundo espera al primero y respeta lo que dejó.
- Los identificadores de proveedor los guarda `repositorio.py::fijar_id_externo`.
- La fase del partido (`partidos.fase`) la escribe solo el dueño: al crearlo, `repositorio.py::upsert_partido`; después,
  `repositorio.py::fijar_fase`, que también llama `servicios/calendario_espn.py`.
- **Se cumple hoy: en parte.** `POLITICA_CONFIRMACION` tiene un renglón por tipo de escritor. **(objetivo)** Una sola
  política: la de la invariante 8 ([07_decision.md](07_decision.md)).

Notas:
- **Bitácora del administrador.** Quien cambia algo a nombre del administrador (una ruta de `api/` o un guion de `scripts/`)
  llama a `usuarios.py::anotar_accion` con la misma conexión y antes de confirmar: la fila y el cambio quedan juntos o no
  queda ninguno. Lleva quién (rol, IP y dispositivo), qué y el valor anterior; nunca códigos, contraseñas, tokens ni sus
  huellas. Una ruta nueva que cambie algo la llama o dice por qué no en `tests/test_usuarios.py`.
- **Unión de nombres de equipo.** Un nombre se une solo por `config/alias_equipos.yaml` o por ser idéntico (sin acentos ni
  siglas de club). Si es parecido o está contenido en otro, va a `alias_pendientes` y decide una persona. En una competición
  femenil el sufijo se pone antes de buscar. Un equipo de una competición «solo mercado» es el mismo que el de una liga
  solo si coinciden la rama y el país (`ingesta/competiciones.py::puede_jugar`); una competición que no está en
  `PAISES_CLUBES` no se une con ninguna liga.
- **Un alias, dos alcances.** Con `fuente` y sin `liga_id`, así llama esa fuente al equipo en cualquier liga. Con `liga_id` y sin
  `fuente`, el nombre es de ese equipo solo en esa liga, y manda sobre el otro. El segundo se guarda cuando el nombre ya es de un
  club de otro país. Un nombre no se repite por fuente ni por liga.
- **Fusión de equipos.** `ingesta/normalizacion.py::fusionar_equipo` reasigna un equipo duplicado en todas las tablas que
  apuntan a `equipos` (`TABLAS_EQUIPO`) y borra el sobrante. Es la única excepción aceptada a «un dueño por tabla» y la prueba
  no la ve, porque el nombre de la tabla es una variable. Una tabla nueva con llave hacia `equipos` va en esa lista o, si es
  inmutable, en `NO_SE_MUEVEN`; `tests/test_normalizacion.py` falla si falta. No se pierde ninguna fila: lo que el otro equipo
  ya tiene, y los parámetros de una versión del modelo, se quedan en el duplicado, que entonces no se borra. Lo que ya estaba mal
  guardado se corrige con `scripts/corregir_catalogo.py`, que solo aplica una lista leída antes por una persona.
- **Bajas con historial.** `bajas_partido` conserva lo que se sabía a cada hora: una baja que cambia o desaparece no se borra,
  se retira (`retirada_en`). `partido_id` solo lo llevan las vigentes; el partido de cualquiera está en
  `captura_partido_id`. Se leen con `servicios/alineaciones.py::bajas_confirmadas`, que recibe la hora y nunca devuelve una
  capturada con el partido empezado.
- **Tablas sin lector** (se escriben y ningún código las consulta): `parlays_registro`, `evaluaciones_riesgo`. Antes de
  construir sobre una tabla, comprueba que alguien la lee y alguien la escribe.
- `dashboard_registro` alimenta el Dashboard; la pantalla de aciertos se calcula al leer (`servicios/aciertos.py`).

## R16 · Conexiones y transacciones

| Quién | Conexión | Quién confirma |
|---|---|---|
| Petición de la API | una por petición, con límites (`api/main.py::conexion`). `POST /boleto/leer` la abre después de que contesta Anthropic | la entrada, con la respuesta ya armada y antes de enviarla (regla 6) |
| Pipeline | una de trabajo y una dedicada al candado (`db.py::bloqueo`) | el orquestador, tras cada etapa; deshace la etapa que falla y sigue. En el recálculo, cada partido va en su propio punto de guardado; en resultados y cuotas, cada liga y cada competición; en bajas y alineaciones, cada partido (`ingesta/pipeline.py::por_separado`, `servicios/alineaciones.py::_aparte`); en el histórico por API, cada temporada: si una falla se deshace sola, y un corte de la base (`db.CORTES`) sí termina la etapa |
| Trabajo de otro deporte o registro de parlays (`jobs/trabajos.py`) | una de trabajo, una dedicada al candado y otra para cerrar su fila | la entrada, al terminar bien; si falla, no se confirma lo pendiente. NBA y el registro de parlays quedan completos o no quedan. En NFL y tenis, que bajan datos durante minutos, `jobs/deportes.py` confirma además cada etapa (regla 1) |
| Registro de accesos (`usuarios.py::Control`) | una por fila, que abre y cierra ahí mismo, con límite de 10 s | su propio `with conn.transaction():` |
| Proceso de cierre | por vuelta, una de trabajo y una dedicada al candado | la entrada, tras cada reclamo y cada resultado (regla 1). Nada queda abierto mientras contesta el proveedor; si un cierre falla, se deshace solo ese |
| Registrador de llamadas | una por proceso, en `autocommit`, con plazo de 3 s; se abre de nuevo si se corta ([04](04_procesos.md)) | cada inserción sola |
| Diagnóstico | una por petición | reservado (regla 4) |

Reglas:
1. **Confirma o deshace quien abre.** Solo las entradas (`api/`, `jobs/`, `diag.py`), el orquestador
   (`ingesta/pipeline.py`), `db.py` y `migraciones.py` llaman `commit()` o `rollback()`. Las funciones de `servicios`,
   `integracion`, `cerebro2`, `repositorio` y los deportes reciben `conn`, escriben y **no** cierran la transacción de
   quien las llamó; para aislar un paso usan `with conn.transaction():`. Un `except` que sigue adelante después de un
   error de la base envuelve así lo que intentó. Si un trabajo largo debe quedar guardado por etapas, el servicio recibe
   `al_terminar_etapa` y lo llama con la etapa ya escrita y antes de la siguiente descarga; la entrada le pasa su
   `conn.commit`. Solo una entrada lo pasa: eso la prueba no lo ve. **Se cumple hoy: sí.**
2. **En `src/`, toda conexión nace en `db.py::conectar`**, que fija el esquema y la zona UTC. La única otra es la de
   `diag.py::conexion`, que fija lo mismo y lleva sus propias opciones de sesión. Fuera de `src/`, solo
   `scripts/demo_simulado.py` abre la suya, porque crea la base de la demostración.
3. **Los candados son de la base**, nunca en memoria. La tabla de números está en [04_procesos.md](04_procesos.md).
4. **El servicio de diagnóstico es de solo consulta**, con consultas fijas. Estado: reservado.
5. **Una persona no espera a la base sin límite.** Conectar espera a lo más 10 s (`db.py::CONEXION_S`), sea quien sea. En una
   petición de la API, además, una sentencia dura a lo más 120 s y espera a lo más 10 s un dato que otro está cambiando
   (`db.limites` en `config/config.yaml`; `db.py::conectar` los recibe como `sentencia_s` y `candado_s`). Si la base ni
   siquiera contesta para cortarla, se deja de esperar 2 s después. Al pasarse, la persona recibe un 503 que dice qué pasó
   (`limites.py::error_de_espera`) y en el registro del servidor queda «la base tardó de más», con la ruta.
   - **El pipeline, los trabajos, las migraciones y los scripts no llevan límite por sentencia**, ni llevan
     `idle_in_transaction_session_timeout`: el reajuste calibra varios minutos dentro de una transacción. Lo lleva solo la
     transacción que aparta el costo de una petición (`repositorio.py::RegistradorApi.apartar`), que dura milisegundos.
   - Un trabajo que solo necesita no quedarse esperando una fila, o una consulta, usa `db.py::espera_corta`. Así fija la etapa de cuotas el
     id que el proveedor da a cada partido, al terminar de consultar: fijarlo aparta el partido hasta que la etapa confirma.
     Si está ocupado, o si las dos sesiones se esperan entre sí, queda para la siguiente corrida (`ids_pendientes` en el
     resumen).
6. **Primero se confirma y después se responde.** En toda ruta, una dependencia con `yield` termina con la respuesta ya
   armada y antes de enviarla (`limites.py::Ruta`). Si confirmar falla, la persona recibe un error; si lo que falla es armar
   la respuesta, no se guarda nada. Una ruta confirma por su cuenta solo cuando otro tiene que ver el cambio antes de que
   termine: un trabajo de fondo que lee su fila, o la caché de sesiones.
7. **El error de `db.py::conectar` no repite nada de la dirección.** Dice el tipo, el motivo si es uno de `db.py::MOTIVOS` y
   «revisa DATABASE_URL». Una dirección mal escrita es `ProgrammingError`; una base que no responde, `OperationalError`.

## R19 · Esquema y migraciones
- El esquema base es `db/schema.sql` + `db/seed.sql`. Lo crea Docker en local y `scripts/iniciar_nube.py` en Render si
  aún no existe. Si la base se quedó sin la semilla, ese script la completa sin tocar lo que ya esté.
- `db/schema.sql` no se edita. Todo cambio posterior es un archivo `db/migraciones/NNN_tema.sql`, con el siguiente
  número, que solo agrega: no borra tablas, columnas ni filas, y no toca filas de una tabla inmutable. Ampliar un `CHECK`,
  sumar un trigger, cambiar un índice o una llave, o corregir un dato de una tabla mutable sí cabe. Es
  compatible con el código anterior, porque durante un despliegue pueden convivir el contenedor viejo y el nuevo.
- Una migración no trae `BEGIN` ni `COMMIT` propios. `004_cerebro2.sql` y `005_version_calibrador_tickets.sql` son
  anteriores a esta regla y se quedan así.
- El número se aparta en [EN_OBRA.md](EN_OBRA.md) antes de escribir la migración.
- `migraciones.py::aplicar` las corre en orden y anota cada una. La llama `scripts/iniciar_nube.py` antes de arrancar
  cualquier otro proceso: en Render, desde `scripts/arranque_nube.sh`; en local, en el servicio `migrar` de
  `docker-compose.yml`, del que dependen `api` y `worker`. La API la vuelve a llamar al construir su `Servicio`:
  con la base al día solo lee; si alguien la arrancó sin pasar por el script, aplica lo que falte. El servicio de diagnóstico no migra.
- **Una que falla detiene el arranque.** El script sale con error y no arranca nada más; una API que se levantó sin pasar por
  él tampoco trabaja con el esquema a medias. De la que falló no queda nada, y el siguiente arranque sigue desde ahí.
- Cada espera, por el candado o por una tabla ocupada, dura a lo más 10 segundos (`migraciones.py::LOCK_TIMEOUT`).
  `scripts/iniciar_nube.py` reintenta hasta 5 minutos y después sale con error; si la base no contesta, espera 1 minuto
  seguido.
- Cada una guarda su huella (columna `migraciones.huella`, el sha256 del archivo). Si el archivo cambia después de
  aplicarse, el arranque lo avisa en el registro y no lo vuelve a aplicar.
- Una migración ya aplicada no se edita ni se renombra. Hay dos archivos con el número 004 (`004_cerebro2.sql` y
  `004_liga_mx_femenil.sql`); se quedan así, y no se repite otro número. Los comentarios de la 004 y la 005 que dicen que
  no están aplicadas son viejos: sí lo están.
- Una columna con valor por defecto en una tabla con datos se agrega en dos pasos si las filas viejas deben quedar sin
  valor: primero la columna y después su valor por defecto.
- Un proveedor nuevo que use `ClienteHTTP` necesita su nombre en el `CHECK` de `llamadas_api.proveedor`, como en
  `db/migraciones/019_proveedor_livescore.sql`.
