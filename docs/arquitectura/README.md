# Arquitectura de golmodelv2 · la norma del proyecto

> **Esta carpeta es la norma.** Toda funcionalidad nueva se apega a ella. Toda persona o IA que cambie código la lee
> antes de empezar. Si un cambio necesita romper una regla, se detiene y se pide aprobación al dueño con un ADR
> (ver «Cómo se cambia la arquitectura»). Decisión: [ADR 0001](adr/0001-la-documentacion-de-arquitectura-es-la-norma.md).

Describe la rama `main`, que es la que despliega Render. Estado medido en el commit `99e049e` (21-dic-2026)
y puesto al día con cada cambio que se une después.

## Cómo leer estos documentos

- **Lo que no lleva marca** es cierto hoy.
- **(objetivo)** todavía no es cierto en el código: es a donde hay que llegar.
- **Las 15 invariantes** de [07_decision.md](07_decision.md) son promesas del producto, no estado: ahí mismo se marca lo
  que falta para cumplirlas.
- **Hoy**, en las tablas de reglas: **sí**, **en parte** (hay excepciones conocidas y solo pueden encogerse), **no** o
  **reservado**.
- **Reservado** se aplica a todas las reglas de acceso, secretos, gasto y diagnóstico, se cumplan o no. El repositorio
  es público: aquí se dice cómo debe ser y su seguimiento se lleva fuera del repo. Cómo las vigila la prueba sin publicar
  su estado está en [09_proceso_de_cambio.md](09_proceso_de_cambio.md#reglas-reservadas-en-la-prueba). Si crees haber
  encontrado una falla de este tipo, dísela al dueño en privado: no la escribas en un commit, un PR, un issue ni en esta
  carpeta.
- **Las citas nombran archivo y función** (`repositorio.py::upsert_partido`), no líneas, para que mover código no las
  rompa. Una ruta que no empieza con una carpeta de la raíz (`docs/`, `db/`, `config/`, `scripts/`, `tests/`, `web/`,
  `ui/`, `.github/`) es relativa a `src/golmodel/`.
- **La prueba** es `tests/test_arquitectura.py`: lee el código, sin base ni red, y corre en cada PR. Comprueba R0–R21, y
  de R27, R29, R30 y R32 la parte que se ve leyendo el código. Sus excepciones conocidas están en `CONOCIDAS`, en ese
  mismo archivo, y en su línea base, `tests/arquitectura_linea_base.json`; R4 y el entorno de R15 llevan solo el conteo. Lo
  demás se revisa a mano ([09](09_proceso_de_cambio.md)). Que las citas de esta carpeta existan lo avisa
  `tests/test_citas_norma.py`.

## Índice

| Documento | Qué responde |
|---|---|
| [01_vista_general.md](01_vista_general.md) | Qué es el sistema, qué piezas tiene y cómo viaja un partido de la fuente a la pantalla |
| [02_capas_y_dependencias.md](02_capas_y_dependencias.md) | Qué paquete puede importar a cuál; dónde vive la lógica; qué no hacen la API, los jobs ni las pantallas |
| [03_datos.md](03_datos.md) | Quién escribe cada tabla, qué es inmutable, cómo se hacen las transacciones y las migraciones |
| [04_procesos.md](04_procesos.md) | Qué corre en qué proceso, los candados, el estado en memoria y el día de negocio |
| [05_proveedores_y_configuracion.md](05_proveedores_y_configuracion.md) | La puerta única a internet, el presupuesto; qué va en YAML y qué en variables de entorno |
| [06_deportes.md](06_deportes.md) | Qué implementa un deporte nuevo y qué comparte con el fútbol |
| [07_decision.md](07_decision.md) | De dónde sale cada probabilidad, cada cifra de dinero y cada sugerencia; las 15 invariantes |
| [08_pantallas.md](08_pantallas.md) | Cuál es la pantalla de cada función y qué no hace una pantalla |
| [09_proceso_de_cambio.md](09_proceso_de_cambio.md) | Ramas, pruebas, despliegue y cuándo se actualiza esta carpeta |
| [guia_nueva_funcionalidad.md](guia_nueva_funcionalidad.md) | Lista de pasos para agregar algo |
| [EN_OBRA.md](EN_OBRA.md) | Qué cambio está abierto, qué archivos toca y qué números de migración están apartados |
| [adr/](adr/) | Una decisión por archivo: contexto, decisión, alternativas y consecuencias |

## Las reglas en una página

### Capas ([02](02_capas_y_dependencias.md))
| # | Regla | Hoy |
|---|---|---|
| R0 | Todo paquete tiene capa asignada y toda tabla tiene dueño declarado | sí |
| R1 | Solo se importa hacia abajo: base ← cálculo ← datos ← decisión ← integración ← servicios ← entradas | en parte (15 dependencias en 8 archivos) |
| R2 | Nadie importa a las entradas (`api`, `jobs`, `diag`); solo `api` puede importar `jobs` | en parte (1) |
| R3 | Cero ciclos de import al cargar módulos | sí |
| R6 | El cálculo (`modelos`, `motor`, `backtest`) no toca la base ni la red | sí |
| R7 | Las entradas (`api/` y `jobs/`) no llevan SQL ni lógica de negocio: validan, llaman a un servicio y responden | en parte (`.execute(`: 5 en `jobs/automatico.py`) |
| R18 | `api/main.py` no crece: tope de 31 rutas; las nuevas van en `api/rutas/<tema>.py` | sí |
| R21 | La lógica no lee el reloj del sistema: recibe `ahora` como parámetro | en parte (3) |

### Datos ([03](03_datos.md))
| # | Regla | Hoy |
|---|---|---|
| R9 | Nadie hace `UPDATE`, `DELETE` ni `TRUNCATE` sobre las 20 tablas inmutables. Única excepción: la purga de filas de backtest | sí |
| R10 | Cada tabla tiene un dueño: el archivo, o la lista cerrada de archivos, que puede escribirla | en parte (una escritura ajena: `alineaciones`) |
| R10b | Una sola función del dueño de `partidos` decide el resultado confirmado y el cancelado, con una sola política | en parte (una función; la política depende de quién escribe) |
| R11 | `src/` no escribe archivos: todo estado duradero vive en PostgreSQL | sí |
| R16 | Solo las entradas y el orquestador confirman o deshacen transacciones (`commit` y `rollback`) | sí |
| R19 | Migraciones numeradas, sin repetir número, solo hacia adelante; una que falla detiene el arranque | en parte (dos `004` ya aplicadas) |

### Procesos y tiempo ([04](04_procesos.md))
| # | Regla | Hoy |
|---|---|---|
| R12 | Los hilos y procesos solo nacen en `jobs/` | sí |
| R14 | El estado en memoria está inventariado y solo puede ser caché recalculable o freno | en parte (1 entrada de deuda) |
| R20 | Una app FastAPI por proceso servidor (`api/main.py`, `diag.py`) | sí |
| R22 | Todo trabajo de fondo deja fila en `ejecuciones` y corre bajo el candado de su tipo | en parte (el proceso de cuotas de cierre tiene su candado, pero no deja fila) |
| R23 | Una instancia declarada, y todo trabajo es seguro si dos contenedores conviven durante un despliegue | en parte (falta declarar la instancia) |
| R27 | La fecha de negocio se calcula en la zona horaria de la app, nunca en UTC | en parte |
| R31 | «Previo» se decide por hora: con `inicio <= ahora` no hay cuota vigente, predicción ni pick, y un cierre nunca es posterior al inicio | sí |

### Proveedores y configuración ([05](05_proveedores_y_configuracion.md))
| # | Regla | Hoy |
|---|---|---|
| R4 | La red sale por una sola puerta: `ingesta/proveedores/http.py` (`ClienteHTTP`) | en parte (3) |
| R5 | Clientes, proveedores, interruptor y presupuesto se construyen en un solo lugar | en parte (3) |
| R15 | El YAML se lee solo en `config.py`; las variables de entorno, solo en las entradas, `db.py` y `config.py` | en parte (4 + 1) |
| R17 | Un proveedor con costo tiene un solo cliente, deja registro y siempre pasa por `Presupuesto` | reservado |
| R24 | Toda clave que el código lee existe en el YAML y toda clave del YAML tiene lector | sí |
| R28 | La puerta de red no escribe secretos en registros ni los envía a otro dominio | reservado |

### Deportes, decisión y pantallas ([06](06_deportes.md), [07](07_decision.md), [08](08_pantallas.md))
| # | Regla | Hoy |
|---|---|---|
| R8 | Las pantallas solo hablan con la API por HTTP; no calculan probabilidades ni dinero | en parte (imports y dinero: sí; `web/app.js` todavía saca promedios y complementos) |
| R13 | Cada deporte es un paquete aislado `motor_<x>/` con el contrato de cuatro funciones y tablas `<x>_*` | sí |
| R29 | EV, cuota mínima, stake y ganancia salen solo de `motor/valor.py` y `motor/bankroll.py`, con cuota neta de impuestos ([ADR 0016](adr/0016-perfil-de-impuestos-por-despliegue.md)) | en parte (11 archivos en la lista de [07](07_decision.md)) |
| R30 | Toda cuota manual, pick, boleto registrado y liquidación lleva el `casa_id` de una casa real; la casa de referencia nunca es la de ejecución | (objetivo); [ADR 0009](adr/0009-tres-probabilidades-y-casas.md) |
| R32 | Nada que cambie una probabilidad mostrada o un stake se activa por ser el mínimo de una rejilla: exige prueba prerregistrada, histéresis y modo sombra | (objetivo); [ADR 0015](adr/0015-activar-solo-con-prueba-prerregistrada.md) |

### Proceso de cambio ([09](09_proceso_de_cambio.md))
| # | Regla | Hoy |
|---|---|---|
| R25 | Nada llega a producción sin pasar las pruebas | sí (`pruebas`, `rapida` y `arquitectura` corren en cada PR y Render espera a las tres) |
| R26 | Un cambio que toca una regla actualiza esta carpeta en el mismo commit | empieza con esta norma |

**Propuesta sin firmar, todavía no es regla:** R33 · ningún `except Exception` sin registro o aviso en `servicios/`,
`cerebro2/` y `api/`.

## Cómo se cambia la arquitectura

Esta es la **única** lista de cuándo hace falta un ADR. La guía, `CLAUDE.md` y `AGENTS.md` remiten a ella.

**Necesita un ADR aprobado por el dueño antes de escribir código:**
1. romper o relajar una regla, o agregar una línea a una lista de **excepciones conocidas** (deuda);
2. un paquete nuevo en `src/golmodel/`, un proceso o un hilo nuevo, un proveedor externo nuevo o un deporte nuevo;
3. una tabla nueva, o agregar un archivo a la lista de dueños de una tabla que ya existe. Las tablas de la remodelación
   van juntas en el [ADR 0018](adr/0018-tablas-nuevas-de-la-remodelacion.md);
4. una **pantalla** nueva (otra aplicación o un menú principal) o mover una función de una pantalla a otra;
5. una dependencia nueva en `pyproject.toml`;
6. cambiar de dónde sale una probabilidad, una cifra de dinero o una decisión.

**No necesita ADR:**
- código que cumple las reglas, incluida una columna nueva en una tabla que ya tiene dueño;
- una **vista** o un dato nuevo dentro de una pantalla que ya existe;
- una fila nueva en el **inventario** de memoria de [04_procesos.md](04_procesos.md), si es caché o freno;
- arreglar una excepción conocida y borrarla de su lista;
- renombrar o partir un archivo dueño, si la tabla conserva un solo dueño;
- corregir una cita.

**Cómo se hace:**
1. Copia [adr/0000-plantilla.md](adr/0000-plantilla.md) a `adr/NNNN-tema.md` con el siguiente número y llénalo.
2. Pide la aprobación del dueño. Sin su aceptación escrita en el ADR, el cambio no se hace. Una IA nunca acepta un ADR.
3. Con el ADR aceptado van en el mismo commit el código, la regla en la prueba, el documento de esta carpeta y la fila
   del índice de abajo.
4. Las listas de excepciones solo se encogen: la prueba falla con una violación nueva y también cuando una excepción
   deja de existir y nadie la borró. La línea base se midió en `bb0110a` y solo pierde líneas. Una excepción aprobada
   después va en `CONOCIDAS` y en `EXCEPCIONES_CON_ADR`, con el número de un ADR aceptado que nombre la regla y el archivo.

## Índice de ADR

**Aceptado** = lo firmó el dueño. **Propuesto** = no está firmado: no autoriza cambios por sí solo, aunque describa algo
que el código ya hace.

| # | Decisión | Estado | En el código |
|---|---|---|---|
| [0001](adr/0001-la-documentacion-de-arquitectura-es-la-norma.md) | La documentación de arquitectura es la norma y se vigila con pruebas | **aceptado** 21-dic-2026 | sí |
| [0002](adr/0002-monolito-por-capas-sin-reescribir.md) | Monolito por capas; no se reescribe | **aceptado** 21-dic-2026 | en parte |
| [0003](adr/0003-postgresql-unico-estado-y-unica-coordinacion.md) | PostgreSQL es el único estado duradero y la única coordinación entre procesos | **aceptado** 22-dic-2026 | en parte |
| [0004](adr/0004-inmutabilidad-por-triggers.md) | Lo registrado no se modifica: inmutabilidad por triggers | **aceptado** 22-dic-2026 | sí |
| [0005](adr/0005-un-dueno-por-tabla.md) | Un dueño por tabla | **aceptado** 21-dic-2026 | en parte |
| [0006](adr/0006-una-puerta-de-red-cadenas-y-presupuesto.md) | Una puerta de red, cadenas de respaldo y presupuesto | **aceptado** 22-dic-2026 | en parte |
| [0007](adr/0007-un-contenedor-dos-procesos-hilos-en-jobs.md) | Un contenedor, dos procesos, una instancia; los hilos nacen en `jobs/` | **aceptado** 22-dic-2026 | en parte |
| [0008](adr/0008-un-paquete-por-deporte.md) | Un paquete aislado por deporte con contrato de cuatro funciones | **aceptado** 22-dic-2026 | en parte |
| [0009](adr/0009-tres-probabilidades-y-casas.md) | Tres probabilidades por partido; la casa de referencia no es la de ejecución | **aceptado** 22-dic-2026 | en parte |
| [0010](adr/0010-dos-auditores-cerebro-2.md) | Dos auditores distintos llamados «Cerebro 2» | **aceptado** 22-dic-2026 | sí |
| [0011](adr/0011-la-pwa-es-la-pantalla-oficial.md) | La PWA es la única pantalla; Streamlit se congela | **aceptado** 22-dic-2026 | en parte |
| [0012](adr/0012-configuracion-yaml-y-entorno.md) | Reglas en YAML dentro de la imagen; secretos e interruptores en variables de entorno | **aceptado** 22-dic-2026 | en parte |
| [0013](adr/0013-migraciones-solo-hacia-adelante.md) | Esquema base más migraciones numeradas, solo hacia adelante | **aceptado** 22-dic-2026 | sí |
| [0014](adr/0014-pruebas-antes-de-desplegar.md) | Pruebas antes de desplegar a producción | **aceptado** 21-dic-2026 | sí |
| [0015](adr/0015-activar-solo-con-prueba-prerregistrada.md) | Nada que cambie una probabilidad mostrada o un stake se activa sin prueba prerregistrada | **aceptado** 22-dic-2026 | no |
| [0016](adr/0016-perfil-de-impuestos-por-despliegue.md) | Perfil de impuestos por despliegue, sobre el pago bruto hasta verificar la base | **aceptado** 22-dic-2026 | en parte |
| [0017](adr/0017-regla-de-dinero-real.md) | La regla de dinero real usa CLV neto, por casa, en hitos fijos y con estado «No» | **aceptado** 22-dic-2026 | no |
| [0018](adr/0018-tablas-nuevas-de-la-remodelacion.md) | Tablas nuevas de la remodelación: qué guarda cada una, quién la escribe y si es inmutable | **aceptado** 22-dic-2026 | en parte (`acciones_admin`, `mercados_extra_registro`, `latidos`) |
