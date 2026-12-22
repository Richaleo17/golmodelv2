# 09 · Proceso de cambio

Reglas: R25, R26. Decisiones: [ADR 0001](adr/0001-la-documentacion-de-arquitectura-es-la-norma.md),
[ADR 0014](adr/0014-pruebas-antes-de-desplegar.md).

## Cómo es hoy
- `main` es la rama de producción: es la que despliega Render. Las ramas salen de `main` y los PR van contra `main`.
  Durante la remodelación, las tareas se juntan en `remodelacion`, que llega a `main` por PR ([EN_OBRA.md](EN_OBRA.md)).
- En cada PR y en cada cambio a `main` corren dos comprobaciones (`.github/workflows/pruebas.yml`): **`pruebas`**, con el
  esquema SQL y la suite completa sobre PostgreSQL, y **`rapida`**, un aviso temprano sin base.
- `pruebas` no corre las pruebas ella misma. La suite completa se reparte en seis partes que corren a la vez (`parte 1` a
  `parte 6`), cada una con su PostgreSQL, y `pruebas` queda en verde solo si todas corrieron y pasaron y entre todas suman
  el conjunto completo (`.github/suma_partes.py`). El reparto sale del nombre de cada archivo (`tests/partes.py`): no hay
  lista, y un archivo nuevo entra solo.
- Si falla una prueba, la falla está en su parte. Si lo que falla es la suma de las partes, el motivo sale en el propio job
  `pruebas`. GitHub crea ese check cuando terminan las partes.
- Cada noche corre **`nocturna`** (`.github/workflows/nocturna.yml`), sobre `main`: la suite completa, como aviso.
- Render espera a que las comprobaciones pasen (`autoDeployTrigger: checksPass` en `render.yaml`).
- Cada PR llena la plantilla (`.github/pull_request_template.md`). `.github/CODEOWNERS` pide la revisión del dueño para
  `.github/`, `db/`, los archivos de despliegue, esta carpeta y lo que decide qué pruebas bloquean.
- Un despliegue reinicia el contenedor y borra el estado en memoria ([04_procesos.md](04_procesos.md)). Por eso no se une
  un cambio con una actualización en curso ni entre 07:00 y 07:40, hora de la Ciudad de México.

## R25 · Nada llega a producción sin pruebas
1. Todo cambio entra por una rama y un pull request hacia `main`. No se hace commit directo a `main`.
2. En cada PR corren comprobaciones automáticas y Render despliega solo si pasan.
3. Cada comprobación tiene nombre y contenido fijos:

| Comprobación | Qué corre | Cuándo | ¿Bloquea? |
|---|---|---|---|
| `pruebas` | el esquema SQL y toda la suite con PostgreSQL, menos las pruebas de `tests/exclusiones_ci.txt`, repartido en `parte 1` a `parte 6`; sin base, falla: no se salta | en cada PR y en cada cambio a `main` | sí: es la obligatoria para unir, y Render la espera, igual que a cada parte |
| `rapida` | los archivos de `tests/suite_rapida.txt`, que no usan base | igual | sí: Render la espera |
| `nocturna` | toda la suite, también las pruebas excluidas | cada noche, sobre `main` | no: deja un aviso |
| `arquitectura` (objetivo) | `tests/test_arquitectura.py` | en cada PR | sí |

   La corrida de cada noche no sustituye a la del PR: avisa de lo que se rompió sin que nadie lo notara.
4. **El orden importa:** primero existe la comprobación y está en verde; después se vuelve obligatoria.
5. La suite completa es obligatoria para unir cambios en `modelos/`, `motor/`, `servicios/prediccion.py`,
   `servicios/liquidacion.py`, `db/`, `ingesta/pipeline.py`, `jobs/`, resultados de partidos o transacciones. Hoy se cumple
   en todos los cambios, porque `pruebas` la corre en cada PR.
6. Una prueba que depende de la velocidad de la máquina o de la igualdad exacta de decimales no puede bloquear el
   despliegue: se corrige, o va por nombre y con su motivo en `tests/exclusiones_ci.txt`, que solo se encoge. Nunca se
   borra ni se ablanda.
7. La comprobación de citas de esta carpeta no bloquea un despliegue. (objetivo)

**Se cumple hoy: en parte.** Falta `arquitectura`.

## R26 · La documentación cambia con el código
Un cambio que toca una regla, una tabla, un proceso, un proveedor, un deporte o una pantalla actualiza el documento de
esta carpeta **en el mismo commit**:

| Si el cambio… | Actualiza |
|---|---|
| agrega o mueve un paquete o módulo | [02_capas_y_dependencias.md](02_capas_y_dependencias.md) |
| agrega una tabla, un escritor o una migración | [03_datos.md](03_datos.md) |
| agrega un trabajo de fondo, un candado o estado en memoria | [04_procesos.md](04_procesos.md) |
| agrega un proveedor, una variable de entorno o una sección de configuración | [05_proveedores_y_configuracion.md](05_proveedores_y_configuracion.md), `docs/proveedores.md`, `.env.example` |
| agrega un deporte | [06_deportes.md](06_deportes.md) |
| cambia de dónde sale una probabilidad, una cifra de dinero, un pick o un ticket | [07_decision.md](07_decision.md) |
| agrega una vista o una ruta | [08_pantallas.md](08_pantallas.md) |
| arregla una excepción conocida | bórrala de la lista de la prueba y actualiza el «Hoy» de la regla |
| cumple algo marcado «(objetivo)» | quita la marca |
| cambia cómo se usa la app | `docs/operacion.md` |
| abre o cierra un trabajo, o aparta un número de migración | [EN_OBRA.md](EN_OBRA.md) |

`docs/decisiones.md` sigue siendo la bitácora de decisiones de producto y de modelo. Las de arquitectura van en
`docs/arquitectura/adr/`.

## Reglas que se revisan a mano en cada cambio
Hasta que exista la prueba, se revisan todas. Después, estas siguen siendo de revisión manual:

| # | Pregunta |
|---|---|
| R7 | ¿La ruta o el job solo valida, llama a un servicio y responde? |
| R8 | ¿La pantalla muestra números calculados por la API, sin calcular ella? |
| R17 | ¿Toda llamada con costo o cupo pasa por `Presupuesto` y deja registro? |
| R22 | ¿El trabajo de fondo nuevo deja fila en `ejecuciones` y toma el candado de su tipo? |
| R23 | ¿El cambio sigue siendo correcto si dos contenedores conviven durante un despliegue? |
| R24 | ¿Cada clave de configuración nueva existe en el YAML, tiene lector y, si hay valor por defecto, es igual al del YAML? |
| R26 | ¿Se actualizó el documento de esta carpeta que corresponde? |
| R27 | ¿El día de negocio se calcula en la zona de la app? |
| R28 | ¿Ningún registro, error o redirección puede llevar una credencial? |
| R29 | ¿La cifra de dinero sale de `motor/valor.py` o `motor/bankroll.py`, y en neto? |
| R32 | ¿El parámetro nuevo entra en modo sombra y con su prueba prerregistrada? |
| Datos | ¿Lo que se muestra o decide queda guardado con lo necesario para reconstruirlo? |
| Tiempo | ¿Ningún cálculo ni consulta usa datos posteriores al instante de decisión? |

## Reglas reservadas en la prueba
La prueba de arquitectura también vigila reglas de estado **reservado**: R17, R28 y las demás de acceso, secretos, gasto y
diagnóstico. En ellas no hay lista de excepciones con nombre. Se cumplan o no, se hace siempre así:
1. **Lo que se puede contar lleva un tope numérico.** La línea base guarda la regla y un número, nada más. El número cuenta
   **todos** los lugares del código que tocan el tema, los que cumplen y los que no: en R17, por ejemplo, todos los que
   crean o llaman a un cliente con costo o con cupo. Así el número no dice si hay algo pendiente.
2. **El tope no sube sin el dueño.** La prueba falla si el conteo sube, y también si baja y nadie actualizó el número.
   Subirlo pide la aprobación del dueño en el PR, sin decir ahí si es una excepción; si lo es, su ADR se lleva fuera del
   repositorio.
3. **El mensaje de la falla trae la regla, el conteo y el tope.** Ni archivos, ni funciones, ni motivo: la salida de GitHub
   es pública.
4. **Lo que se comprueba por comportamiento** se publica solo en verde. Una regla reservada nunca lleva `xfail`, `skip` ni
   un comentario, nombre de prueba o commit que hable de su estado.
5. **El detalle se lleva fuera del repositorio**, con el dueño: lugares, motivos y tareas. Que aquí no esté una prueba o un
   dato de una regla reservada no dice nada sobre si se cumple.

## El repositorio es público
Código, commits, PR, nombres de prueba y esta carpeta los puede leer cualquiera. No escribas llaves, direcciones
internas, datos personales ni la explicación de una falla de seguridad que siga abierta. Di qué hace el cambio, no cómo
se aprovechaba el problema.

## Definición de «terminado»
Un cambio está terminado cuando: (1) cumple las reglas o trae su ADR aceptado; (2) pasa las pruebas sin agregar
excepciones; (3) trae pruebas de lo que hace; (4) actualizó la documentación de la tabla de arriba; (5) el mensaje del
commit dice qué pruebas se corrieron.
