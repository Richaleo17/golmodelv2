# 02 · Capas y dependencias

Reglas: R0, R1, R2, R3, R6, R7, R18, R21. Las comprobará `tests/test_arquitectura.py` (objetivo).
Decisión: [ADR 0002](adr/0002-monolito-por-capas-sin-reescribir.md).

## Las capas

Una «unidad» es el primer nombre bajo `src/golmodel/`: un paquete (`servicios`) o un módulo de raíz (`repositorio`).

| Capa | Unidades | Para qué es | Qué NO puede hacer |
|---|---|---|---|
| 0 · Base | `config`, `db`, `momios`, `acceso`, `limites` (y `migraciones`, `usuarios`, que solo usan `db`, y `casas`, que solo puede usar `config`) | Cargar configuración, abrir conexiones, convertir momios, firmar tokens, validar y acotar lo que llega en una petición | Importar cualquier otra unidad del proyecto |
| 1 · Cálculo puro | `modelos`, `motor`, `backtest` | Matemática: Dixon-Coles, mercados, quitar margen, valor, Kelly, tickets, walk-forward | Tocar la base, la red, el reloj o cualquier capa de arriba |
| 2 · Datos del fútbol | `ingesta` (red: proveedores, cadenas, normalización), `repositorio` (base: partidos, cuotas, ejecuciones) | Traer datos de fuera y guardarlos | Importar `servicios`, `integracion`, `cerebro2`, deportes o entradas |
| 2b · Deportes | `motor_nfl`, `motor_nba`, `motor_tenis` | Un deporte completo cada uno (ver [06](06_deportes.md)) | Importar a otro deporte, o del núcleo algo que no esté en su fila de R1 |
| 3 · Decisión | `cerebro2` (auditores), `integracion` (Ticket V3, candidatas, mercados extendidos) | Decidir y auditar sobre lo ya calculado | Importar `servicios` o las entradas |
| 4 · Casos de uso | `servicios` | Lo que la app «hace»: predecir, sugerir, liquidar, capturar, armar parlays | Importar las entradas |
| 5 · Entradas | `api`, `jobs`, `diag` (y `scripts/`) | Arrancar procesos, recibir peticiones, agendar | Contener lógica de negocio o SQL (R7) |
| 6 · Pantallas | `web/`, `ui/` | Mostrar | Importar el proyecto, tocar la base, calcular (R8, ver [08](08_pantallas.md)) |

Dentro de la capa 3, `integracion` va encima de `cerebro2`: lo puede importar, y no al revés. La cadena completa es
base ← cálculo ← datos ← decisión ← integración ← servicios ← entradas ← pantallas.

**Dónde vive la lógica de negocio:** en las capas 1 a 4. Si es matemática sin efectos, en la capa 1. Si lee o escribe la
base para un caso de uso, en `servicios`. Si decide o audita un ticket, en la capa 3. Nunca en una ruta de la API, en un
job ni en una pantalla.

**`casas.py`**, en la capa base, valida y elige el perfil de impuestos; `motor/valor.py` y `motor/bankroll.py` lo importan.
Recibe la configuración y el entorno como parámetros. El catálogo de casas y la casa activa también irán ahí (objetivo).

**(objetivo)** Un módulo nuevo: `servicios/actualizacion.py`, donde vivirá el orquestador.

## R1 · Quién puede importar a quién

La tabla exacta vivirá en la prueba (`PUEDE_IMPORTAR`). En resumen:

| Unidad | Puede importar |
|---|---|
| `config`, `db`, `momios`, `acceso`, `limites` | nada del proyecto |
| `migraciones`, `usuarios` | `db` |
| `casas` | `config` (hoy no importa nada del proyecto) |
| `modelos`, `motor`, `backtest` | entre ellas; `config`, `momios`, `casas` |
| `ingesta`, `repositorio` | entre ellas; `modelos`; base |
| `motor_<x>` | a sí mismo; `ingesta.proveedores.http`, `modelos.devig`, `motor.valor`, `motor.bankroll`, `momios`, `config`, `casas`. Cuando exista (objetivo): `modelos.lineas` |
| `cerebro2` | cálculo; base |
| `integracion` | `cerebro2`, `repositorio`, cálculo; base |
| `servicios` | `integracion`, `cerebro2`, datos, cálculo, deportes; base |
| `jobs` | `servicios` y todo lo que `servicios` puede |
| `api` | `jobs`, `usuarios`, `migraciones` y todo lo que `jobs` puede |
| `diag` | `servicios`, `integracion`, `cerebro2`, datos, cálculo; base |

**Se cumple hoy: en parte.** Excepciones conocidas: 15 dependencias en 8 archivos.

| Archivo | Importa hoy | Objetivo |
|---|---|---|
| `ingesta/pipeline.py` | 8 módulos de `servicios` | El orquestador pasa a `servicios/actualizacion.py` |
| `integracion/benchmark.py`, `integracion/candidatas.py` | `servicios.prediccion` (`vigente`, `cuotas_ejecucion`) | Las funciones bajan de capa |
| `integracion/cestas_historicas.py` | `servicios.modelo` (`_rho_prior`) | Igual |
| `integracion/mercados_extendidos.py`, `integracion/sonadoras.py` | `servicios.sugerencias` (`texto_jugada`) | Igual |
| `modelos/contexto.py` | `ingesta.normalizacion` | Recibe los nombres ya normalizados |
| `backtest/selecciones_wf.py` | `servicios.pronostico_selecciones` | La parte de cálculo baja a `modelos` |

**Al mover código.** Lo que **baja** de capa puede dejar una reexportación en su ruta vieja: importa hacia abajo y cumple
R1. Lo que **sube** (el orquestador) no puede: la ruta vieja importaría hacia arriba. Ahí se actualizan sus importadores.

## R2 · Nadie importa a las entradas
`api`, `jobs` y `diag` son puntos de arranque. Solo `api` puede importar `jobs`, para arrancar el hilo automático.
**Se cumple hoy: en parte.** Una excepción: `ingesta/pipeline.py::_previa_hace_general` importa `jobs.automatico`.

## R3 · Cero ciclos al cargar
Contando solo los imports de nivel de módulo, no hay ningún ciclo. **Se cumple hoy: sí.** Quedan tres ciclos diferidos
(imports dentro de funciones) que desaparecen al cumplir R1 y R2.

Un import dentro de una función solo se permite para cargar algo pesado u opcional, nunca para esconder un ciclo.

## R6 · El cálculo no toca la base ni la red
`modelos`, `motor`, `backtest`, `config`, `momios` y `acceso` no importan `psycopg`, `db` ni `repositorio`, y no llaman
`.execute(`. **Se cumple hoy: sí.** Es lo que permite probar el modelo sin base.

## R21 · La lógica no lee el reloj
`modelos`, `motor`, `backtest`, `cerebro2`, `integracion` y `servicios` no llaman `datetime.now()`, `date.today()` ni
`time.time()`: reciben `ahora` (o un `reloj`) como parámetro. El reloj real entra por las entradas y por el orquestador
(`ingesta/pipeline.py::ahora_utc`).

R21 **ayuda** a no mirar el futuro, pero no lo demuestra: la prueba solo ve las llamadas de Python. Que ninguna consulta
traiga datos posteriores al instante de decisión (invariante 1) se comprueba con pruebas de cada caso y a mano.

**Se cumple hoy: en parte.** Tres valores por defecto que toman la hora actual si no se la dan: en
`modelos/selecciones_modelo.py`, `servicios/pronostico_selecciones.py` e `integracion/backtest_oos.py`.

## R7 y R18 · Las entradas son delgadas
Una ruta hace tres cosas: validar la entrada, llamar **una** función de `servicios` (o de un deporte) y devolver el
resultado. No lleva SQL, no arma configuración, no calcula y no lanza hilos (R12). Un job decide cuándo toca, toma el
candado y llama a un servicio: tampoco lleva SQL.

**Se cumple hoy: no.** La mayoría de las rutas ya delega. Excepciones conocidas, con tope por archivo que solo baja:

| Archivo | `.execute(` hoy | Objetivo |
|---|---|---|
| `api/main.py` | 16 | 0: cada sentencia pasa a una función del dueño de la tabla |
| `jobs/automatico.py` | 8 | 0: la agenda pasa a `servicios/agenda.py` y las escrituras a `repositorio.py` |
| `jobs/cierre.py` | 3 | 0: la lógica pasa a `servicios/cierre.py` |

`api/main.py` tiene 49 rutas y ese es su tope; baja a 34. **Las rutas nuevas van en `api/rutas/<tema>.py`**: el archivo
define `agregar(ruta, servicio, conexion)`, y `api/rutas/__init__.py::registrar_todas` registra los temas de su lista
`TEMAS`. `ruta` es el router de la propia app, así que lo declarado queda en `app.routes` como cualquier otra ruta y lo
recorren las mismas pruebas. **(objetivo)** `api/main.py` queda con el arranque, el middleware y el registro de rutas.

**Lo común de las dos apps vive en `limites.py`**, en la capa base, para que `api` y `diag` lo usen sin importarse: el tope
de tamaño del cuerpo, las respuestas de error y `Ruta`, la clase de todas las rutas, que valida los textos y enteros
recibidos. `registrar_todas` pone esa clase en el router de la app; `tests/test_api_limites.py` falla si una ruta no la usa.
`api/lector.py` arma, con funciones puras, la vista del estado para el rol lector.

## R0 · Nada sin capa
Un paquete o módulo nuevo en `src/golmodel/` sin capa declarada no se acepta. Crear un paquete requiere ADR (ver
[README](README.md), «Cómo se cambia la arquitectura»).

## Lo que la prueba no ve
La prueba lee el código con `ast`. Estos casos los revisa una persona o una IA en cada cambio:
- un nombre de tabla que llega en una variable, en una f-string o con `sql.Identifier`;
- un atributo de clase usado como estado;
- cualquier cosa escrita en JavaScript (`web/`);
- un módulo cargado con `importlib.import_module` (objetivo: que la prueba lo cuente como import);
- una ruta registrada con `app.add_api_route` (objetivo: que la prueba la cuente como ruta);
- `now()` dentro del texto de una consulta SQL.

## Módulos sin uso (no construir sobre ellos)
- `ingesta/conciliacion.py`: solo lo importan las pruebas. No se borra sin autorización expresa del dueño.
- `backtest/crs_eval.py` y `backtest/validar_prior.py`: solo los importan las pruebas.
