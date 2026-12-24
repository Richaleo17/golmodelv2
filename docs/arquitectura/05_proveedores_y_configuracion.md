# 05 · Proveedores externos y configuración

Reglas: R4, R5, R15, R17, R24, R28. Decisiones: [ADR 0006](adr/0006-una-puerta-de-red-cadenas-y-presupuesto.md),
[ADR 0012](adr/0012-configuracion-yaml-y-entorno.md). El catálogo operativo de cada proveedor (límites, ligas,
respaldos) va en `docs/proveedores.md`; aquí están solo las reglas.

## Cómo debe salir el sistema a internet

```mermaid
flowchart LR
  FUT["Cadenas del fútbol<br/>respaldo e interruptor"] --> PRES
  DEP["Otros deportes"] --> PRES
  CIE["Cuotas de cierre<br/>con reserva propia"] --> PRES
  BOL["Lectura de boletos"] --> PRES
  PRES["Presupuesto<br/>solo lo que tiene costo o cupo"] --> HTTP
  LIB["Fuentes sin costo"] --> HTTP["http.py · ClienteHTTP<br/>tiempo límite, reintentos, registro"]
  HTTP --> LL[("llamadas_api")]
  HTTP --> NET((internet))
```

- Los proveedores de fútbol que se sustituyen entre sí entran en cadenas de respaldo
  (`ingesta/proveedores/registro.py`); el orden sale de `cadenas` en `config/config.yaml`. La cadena aplica el
  interruptor y consulta el presupuesto (`ingesta/proveedores/cadena.py`). Una respuesta que el parser no entiende también
  pasa al respaldo. Si nadie entrega el dato, `ResultadoCadena.falla` dice por qué (no se entendió, o nadie contestó) y la
  etapa queda a medias; es `None` si contestaron que no hay ([04](04_procesos.md)).
- Toda llamada que la app hace con `ClienteHTTP` queda en `llamadas_api` con costo y estado: las entradas le pasan el
  registrador (`repositorio.py::registrador_api`).
- ESPN y FotMob usan `ClienteHTTP`, pero van fuera de cadena porque no tienen sustituto equivalente.

## Las reglas

### R4 · Una sola puerta a internet
En `src/golmodel/`, la única librería de red es `httpx` y solo la importa `ingesta/proveedores/http.py`. Todo lo demás
usa `ClienteHTTP`. Así toda llamada tiene tiempo límite, reintentos y fila en `llamadas_api`.
`timeout_s` es de cada lectura. `plazo_total_s` es de la llamada completa, con sus intentos, esperas y redirecciones: se
revisa en cada bloque del cuerpo, y al pasarse es un `ErrorTransitorio` (los encabezados solo tienen el límite de cada
lectura). Ante un 429 se espera lo que pida `Retry-After`, hasta 30 s. Una respuesta que llega ilegible no se vuelve a pedir: ya
se cobró. Sin pedirlo son cuatro veces `timeout_s`, donde caben los tres intentos. Una etapa no se interrumpe desde fuera: su duración es la suma de sus llamadas.
`post_json` manda un JSON por la misma puerta, con las mismas reglas que `get_json`.
**Se cumple hoy: en parte** (2 excepciones conocidas).

### R28 · La puerta no entrega secretos
1. Ninguna llave, contraseña ni token aparece en un registro, en un mensaje de error ni en `llamadas_api`.
2. Una redirección a otro dominio nunca lleva credenciales.
3. Lo comprueba una prueba unitaria de `ClienteHTTP` (`tests/test_http_secretos.py`).

Cómo se usa la puerta:
- Reconoce sola la llave que va en una cabecera o en un parámetro, por su nombre (`key`, `token`, `auth`, `secret`,
  `passw`). La que va en otra parte se declara al construir el cliente: `ClienteHTTP(…, secretos=(llave,))`.
- Con una llave en la petición solo se siguen redirecciones al mismo servidor (con o sin `www.`) y sin bajar de https a
  http. Las demás son un `ErrorPermanente` y la cadena pasa al respaldo. Sin llave se siguen todas.
- El texto de un error de librería o de la respuesta de un proveedor con llave no se copia. El mensaje se arma con lo
  nuestro: el proveedor, el estado HTTP, la ruta y el tipo de error, como `[odds_api] red: ConnectError (gaierror)`.
  API-Football dice sus errores por nombre, y solo los de `ERRORES` en `api_football.py`; los demás salen como «otro».
- `httpx` y `httpcore` solo registran avisos, con cualquier nivel de log. Lo que se pidió se consulta en `llamadas_api`.

Estado: reservado. Cómo se vigila: [reglas reservadas en la prueba](09_proceso_de_cambio.md#reglas-reservadas-en-la-prueba).

### R5 · Los objetos de red se construyen en un solo lugar
`ClienteHTTP`, los proveedores, las fuentes (`Fuente*`), el `Interruptor` y el `Presupuesto` se construyen solo en
`ingesta/proveedores/` y en `jobs/`, que lanza las fuentes de cada deporte. Cada `motor_<x>/datos.py` construye los
clientes de su propia `Fuente<X>`. Los demás los reciben ya hechos. **Se cumple hoy: en parte** (3 excepciones conocidas).

### R17 · Lo que cuesta: un solo cliente, con registro y con tope
| Proveedor | Tipo | Unidad |
|---|---|---|
| The Odds API (`odds_api`) | con costo | créditos del plan |
| Anthropic (`anthropic`) | con costo | uso por lectura de boleto |
| API-Football (`api_football`) | con cupo | peticiones al día |

1. El cliente de cada uno se crea solo en su archivo de `ingesta/proveedores/`. Quien lo usa lo recibe ya hecho.
2. Toda llamada pasa por `Presupuesto` antes de salir, venga de una cadena o no.
3. Toda llamada deja fila en `llamadas_api`, con el nombre de su proveedor en el `CHECK` de la tabla.
4. El gasto se lee de la base, no de un contador en memoria.
5. La reserva para los cierres (`fuentes.odds_api.reserva_cierres`) no la gasta nadie más. Es **como máximo el 30% del
   plan de cada llave** y se valida al arrancar contra ese plan (decisión del dueño, 21-dic-2026). El plan de cada llave y
   su día de reinicio son datos del despliegue: van en variables de entorno.
6. No se compran cuotas de «Ambos anotan» al cierre (decisión del dueño, 21-dic-2026).

**Cómo se hace:** `ingesta/proveedores/registro.py::armar` construye primero los presupuestos y se los da a las cadenas
y a los clientes. `ClienteHTTP` aparta el costo de cada intento, también de los reintentos, antes de que salga
(`ingesta/proveedores/presupuesto.py::Presupuesto`). Lo aparta en `llamadas_api` y de uno en uno entre todos los
procesos, así que dos no gastan el mismo crédito. Lo que el proveedor dijo que quedaba solo cuenta dentro de su periodo.
Una petición que salió y no contestó queda con `http_status` 0 y cuenta lo previsto hasta que el proveedor vuelva a
contestar o a decir cuánto queda; la que no salió no cuenta. Si lo general se detuvo solo por eso, cada corrida hace una
petición de prueba (`Presupuesto.puede_gastar`), que no le quita nada a la reserva: se anota con costo 0 si no trae
respuesta. Contestar es cualquier 2xx o 4xx salvo 401, 403 y 429 (`repositorio.py::contesto`). Si API-Football dice que se
acabaron las peticiones del día, vale como su contador en 0: no sale nada más hasta las 00:00 UTC, tampoco pruebas.
Qué pasa con un cierre si la cuenta no contesta: [04_procesos.md](04_procesos.md).
Leer un boleto cuenta 1 y tiene su tope por día (`boleto.max_lecturas_dia`). El día va en la zona de la app (periodo
`dia_local`). Anthropic no dice cuánto queda, así que toda lectura que salió cuenta hasta el día siguiente, también la que
no contestó o contestó con error; no hay peticiones de prueba ni reintentos. Si no se puede ver la cuenta, no sale.
El cliente sale de `ingesta/proveedores/registro.py::cliente_de_pago`, el mismo para el fútbol, la NFL, el tenis y los boletos. Una
etapa o un trabajo que no pudo pagar alguna consulta guarda lo que sí llegó y termina en `error`, no en `ok`.

Estado: reservado. Cómo se vigila: [reglas reservadas en la prueba](09_proceso_de_cambio.md#reglas-reservadas-en-la-prueba).

### Reglas para agregar o cambiar un proveedor
1. Un archivo por proveedor en `ingesta/proveedores/` (o en `motor_<x>/datos.py` si es de otro deporte), con su nombre
   propio para `llamadas_api` y su migración del `CHECK` ([03_datos.md](03_datos.md)).
2. Si sustituye o respalda a otro en una capacidad del fútbol, entra en `EQUIVALENCIA`
   (`ingesta/proveedores/registro.py`): la configuración solo puede reordenar o quitar proveedores aprobados ahí.
3. «No hay datos» y «falló» son respuestas distintas. Un fallo nunca se convierte en vacío en silencio: se registra y se
   avisa. Si solo faltó una parte, el proveedor devuelve `Incompletos` (`ingesta/proveedores/base.py`) con lo que sí obtuvo.
4. **(objetivo)** Un mismo nombre en `llamadas_api` no mezcla deportes ni usos.
5. Proveedor nuevo = ADR (ver [README](README.md)) y fila en `docs/proveedores.md`.

## Configuración

### Qué va en cada lugar ([ADR 0012](adr/0012-configuracion-yaml-y-entorno.md))

| Lugar | Qué va | Cómo se cambia |
|---|---|---|
| `config/config.yaml` | Reglas y umbrales del producto: ligas, cadenas, mercado, valor, banca, CRS, deportes. También los umbrales del auditor de piernas (`parlays_usuario.cerebro2`) | PR y despliegue (va dentro de la imagen) |
| `config/v3_umbrales.yaml` | Umbrales prerregistrados del Ticket V3 y del auditor de riesgo del ticket | PR y despliegue, y nota en `docs/v3_umbrales_prerregistro.md` |
| `config/casas.yaml` | Perfiles de impuestos y catálogo de casas, con las reglas que publica cada una | PR y despliegue |
| `config/alias_equipos.yaml`, `sedes.yaml`, `bajas.yaml`, `motivacion.yaml`, `selecciones_resultados_extra.csv` | **Datos manuales**, no reglas | PR y despliegue |
| Variables de entorno | Secretos, interruptores y datos propios de cada despliegue | Panel de Render o `.env` local |
| Base de datos | Lo que cambia sin desplegar: catálogo, alias, usuarios, versiones de modelo y de calibrador | La propia app |

Nunca va un secreto en un YAML ni un umbral en una variable de entorno. Un dato propio del despliegue (su casa, su perfil
de impuestos, el plan de sus llaves) no es un umbral: el umbral que se le aplica sí va en el YAML.

Tres variables eligen lo propio de cada despliegue sin tocar el repo:
- `GOLMODEL_IMPUESTOS` (perfil de impuestos). Sin ella vale el del repo, `mx_cdmx`; uno que no existe detiene el arranque de
  la API ([ADR 0016](adr/0016-perfil-de-impuestos-por-despliegue.md)). `/estado` dice cuál está activo.
- `GOLMODEL_CASA` (casa donde se apuesta) y `GOLMODEL_CASAS` (las habilitadas, separadas por comas; sin ella, solo la activa).
  Sin `GOLMODEL_CASA` no se adivina: `/estado` dice «casa sin identificar». Una que no existe, o la de referencia, detiene el
  arranque. Todavía no cambian ninguna cuenta ni dónde se guarda una captura ([ADR 0009](adr/0009-tres-probabilidades-y-casas.md)).

En el catálogo, `null` es «no se encontró en lo que publica la casa». Quien pide ese dato recibe un error
(`casas.py::reglas`), nunca un valor de reserva.

### R15 · Una sola puerta
- **YAML:** solo `config.py` importa `yaml`. **Se cumple hoy: en parte** (4 excepciones conocidas, casi todas de datos
  manuales).
- **Entorno:** `os.environ` solo se lee en las entradas (`api/`, `jobs/`, `diag.py`), `db.py` y `config.py`; hacia abajo
  viaja como parámetro. **Se cumple hoy: sí**.
- Toda variable de entorno que el código lee está en `.env.example` con una línea que la explica. **Se cumple hoy: sí**,
  salvo `RENDER` y `DATABASE_URL`, que las ponen la plataforma o `docker-compose.yml`, y las dos de un script manual
  (`UNDERSTAT_BASE` y `UNDERSTAT_PAUSA`).

### R24 · Lo que se lee existe, y lo que existe se lee
1. Toda clave que el código lee existe en el YAML. El valor por defecto en el código, si lo hay, es igual al del YAML.
2. Toda clave del YAML tiene al menos un lector; una clave que nadie lee se borra.
3. `config.py::cargar` valida al arrancar las secciones que se usan. Las claves, tipos, rangos y topes de
   los dos YAML de reglas están en `config.py` (`ESQUEMA` y `ESQUEMA_V3`): una clave nueva se agrega en el YAML y ahí.
4. Un mismo concepto tiene una sola clave. La unidad de la banca se escribe en `config.yaml` y `cargar_v3` la agrega a V3.

**Se cumple hoy: sí.** Lo cuida `tests/test_config_claves.py`, que sigue la configuración por el código (`src/`, `scripts/`, `ui/`) y compara. Su
lista de excepciones solo se encoge, y cada una cita su ADR. Hoy hay una: `crs.ajuste_favorito.criterio_activacion`, la nota del
[ADR 0015](adr/0015-activar-solo-con-prueba-prerregistrada.md) que solo comprueba una prueba.
