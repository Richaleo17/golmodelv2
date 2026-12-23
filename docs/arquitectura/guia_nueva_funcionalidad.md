# Guía para agregar una funcionalidad

Para personas y para IA. Síguela en orden. Si en cualquier paso la respuesta es «necesito romper una regla»,
**detente y pide aprobación al dueño con un ADR**.

**¿Cuándo hace falta un ADR?** La única lista está en [README](README.md), «Cómo se cambia la arquitectura». En la tabla
de abajo, «ADR» señala los casos que caen en ella.

## Antes de escribir código

1. **Lee** [README.md](README.md) (las reglas en una página) y el documento del tema que vas a tocar.
2. **Revisa [EN_OBRA.md](EN_OBRA.md)**: quizá alguien ya está cambiando ese archivo.
3. **Ubica tu cambio** en la tabla «¿Dónde va?». Si no cabe en ninguna fila, es un cambio de arquitectura: ADR.
4. **Comprueba el punto de partida:** las pruebas del área pasan antes de empezar.
5. **Revisa si ya existe.** Busca con `grep` la función, la tabla o la clave antes de crear otra.
6. **Comprueba que lo que vas a usar está vivo.** Hay tablas sin escritor o sin lector ([03_datos.md](03_datos.md)),
   módulos sin uso ([02](02_capas_y_dependencias.md)) y claves de configuración que nadie lee
   ([05](05_proveedores_y_configuracion.md)).

## ¿Dónde va?

| Quiero agregar… | Va en | Reglas | Pruebas mínimas |
|---|---|---|---|
| Un cálculo (probabilidad, mercado, métrica) | `modelos/` o `motor/`: función pura que recibe datos y `ahora` | R6, R21 | Unitaria sin base ni red, con valores hechos a mano |
| Una cifra de dinero (EV, cuota mínima, stake, ganancia) | `motor/valor.py` o `motor/bankroll.py`, con cuota neta | R29 | Unitaria con un boleto calculado a mano |
| Un mercado nuevo de fútbol | `modelos/mercados.py` (sale de la matriz; un SGP suma celdas, nunca multiplica probabilidades) | R6 | Las probabilidades suman 1; devoluciones (push) correctas |
| Algo que la app «hace» con datos (caso de uso) | Una función en `servicios/` que recibe `conn`, `cfg`, `ahora`; no confirma ni deshace la transacción | R1, R10, R16, R21 | Prueba con base efímera (ver `tests/test_integracion.py`) |
| Una ruta de la API | `api/rutas/<tema>.py`, con `agregar(ruta, servicio, conexion)`; el tema se agrega a `TEMAS` en `api/rutas/__init__.py` | R7, R18 | Prueba con `TestClient`; el lector no modifica; si cambia algo, deja su fila en la bitácora ([03_datos.md](03_datos.md)) |
| Una **vista** o un dato en una pantalla que ya existe | `web/` (PWA). No en Streamlit | R8 | `scripts/pwa_e2e.js`; la pantalla no calcula |
| Una **pantalla** nueva | ADR | R8 | — |
| Una columna en una tabla que ya existe | Migración `db/migraciones/NNN_tema.sql`, con el número apartado en [EN_OBRA.md](EN_OBRA.md) | R9, R10, R19 | Migración sobre una base con esquema, semilla y migraciones |
| Una tabla nueva | ADR. Migración y dueño declarado en [03_datos.md](03_datos.md). Si registra algo mostrado o decidido, nace con trigger de inmutabilidad | R0, R9, R10, R19 | La de la migración y la del trigger |
| Escribir en una tabla que ya existe | Una función en el archivo dueño; tu código la llama. Agregar un escritor es ADR | R10 | La del caso de uso |
| Un trabajo automático o algo que tarda | ADR (proceso o hilo nuevo). `jobs/`: candado propio, fila en `ejecuciones`, sin estado en memoria | R12, R14, R22, R23 | Dos corridas a la vez y muerte a media corrida |
| Un proveedor externo | ADR. Un archivo en `ingesta/proveedores/` con `ClienteHTTP`; alta en `registro.py`; migración del `CHECK` de `llamadas_api`; fila en `docs/proveedores.md` | R4, R5, R17, R28 | Parser con respuestas guardadas en `tests/fixtures/`; fallo ≠ vacío |
| Una clave de configuración | `config/config.yaml` (o `config/v3_umbrales.yaml` si es del Ticket V3 o de su auditor de riesgo), con comentario | R15, R24 | La de quien la usa; con la clave ausente falla claro |
| Una variable de entorno | Se lee en la entrada y se pasa hacia abajo; se declara en `.env.example` y, si aplica, en `render.yaml` | R15 | — |
| Estado que sobrevive entre peticiones | La base. En memoria solo caché o freno, con su fila en el inventario de [04](04_procesos.md) | R11, R14 | El resultado es el mismo con la caché vacía |
| Un parámetro que cambia una probabilidad o un stake | Prerregistro y modo sombra | R32 | La prueba prerregistrada, fuera de muestra |
| Un paso de decisión (filtro, veto, auditor) | ADR si cambia de dónde sale la decisión. Matemática en `motor/` o `cerebro2/`; orquestación en `integracion/` | R1, R10 y [07](07_decision.md) | Unitaria y caso de abstención |
| Un deporte nuevo | ADR. Ver «Un deporte nuevo» abajo | R13 | `tests/test_<x>.py` |
| Un paquete o una dependencia | ADR | R0 | — |

## Mientras escribes

- **Imports:** solo hacia abajo ([02](02_capas_y_dependencias.md)). No escondas un ciclo con un import dentro de una función.
- **Tiempo:** recibe `ahora` como parámetro. Nada usa datos posteriores al instante de decisión. El día de negocio va en la
  zona de la app (R27).
- **Base:** recibe `conn`; no abras conexiones, no confirmes ni deshagas dentro de la lógica. Para aislar un paso,
  `with conn.transaction():`.
- **Red:** solo con `ClienteHTTP`. Un fallo se registra y se avisa; no se convierte en lista vacía.
- **Errores:** no uses `except Exception: pass`. Si atrapas, deja aviso con el motivo, sin credenciales.
- **Inmutables:** un dato que cambia es una fila nueva.
- **Liga MX Femenil:** todo equipo lleva el sufijo «Femenil» y nunca se une al club varonil.
- **Competiciones «solo mercado»:** sin picks, sin CRS, sin «rompe parlays».
- **Nombres:** en español, como el resto del código.

## Antes de subir

1. Pasan las pruebas del área y `tests/test_arquitectura.py`, **sin agregar excepciones**. Si arreglaste una excepción
   conocida, bórrala de `CONOCIDAS` y de `tests/arquitectura_linea_base.json`.
2. Actualizaste el documento que corresponde (tabla de [09_proceso_de_cambio.md](09_proceso_de_cambio.md)).
3. Repasaste la lista «Reglas que se revisan a mano» de ese mismo documento.
4. Una decisión de producto o de modelo deja una entrada con fecha en `docs/decisiones.md`.
5. El mensaje del commit dice qué hace el cambio, qué pruebas corriste y, si aplica, el número del ADR.

Un ADR lo acepta **el dueño del proyecto**, por escrito, en el propio ADR. Una IA lo redacta, se detiene y espera.

## Un deporte nuevo (lista completa)

| # | Archivo | Qué |
|---|---|---|
| 1 | `src/golmodel/motor_<x>/{datos,modelo,servicio}.py` | `Fuente<X>` y las cuatro funciones del contrato ([06](06_deportes.md)) |
| 2 | `db/migraciones/NNN_<x>.sql` | Tablas `<x>_*`; si hay proveedor nuevo, ampliar el `CHECK` de `llamadas_api.proveedor` |
| 3 | `config/config.yaml` | Bloque `<x>:` con `activo`; `parlays_usuario.incluir_<x>` |
| 4 | `tests/test_arquitectura.py` | Capa, deporte y prefijo de tablas |
| 5 | `api/rutas/` | Tres rutas: semana, dashboard y actualizar |
| 6 | `jobs/deportes.py` | Su trabajo, que corre con `jobs/trabajos.py`. Su candado va en `db.py::CANDADOS` y en [04](04_procesos.md); su tipo, en una migración al `CHECK` de `ejecuciones` |
| 7 | `servicios/parlays_usuario.py` | Prefijo, fuente y nota |
| 8 | `web/index.html`, `web/app.js` | Botón del deporte, vistas y dashboard |
| 9 | `tests/test_<x>.py` | Como `tests/test_nfl.py` |
| 10 | [06_deportes.md](06_deportes.md), [08_pantallas.md](08_pantallas.md), `docs/proveedores.md` | Documentación |

Un deporte nuevo nace con las piezas de «Lo que un deporte debe tener» de [06_deportes.md](06_deportes.md).
