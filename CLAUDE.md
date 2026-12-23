# golmodelv2 · instrucciones para Claude (y cualquier IA que cambie este repo)

## Antes de tocar código: OBLIGATORIO

1. Lee `docs/arquitectura/README.md` (las reglas en una página) y el documento del tema que vas a tocar.
   Para agregar algo, sigue `docs/arquitectura/guia_nueva_funcionalidad.md`.
2. **`docs/arquitectura/` es la norma del proyecto.** Todo cambio se apega a ella. Lo marcado «(objetivo)» todavía no es
   cierto en el código.
3. Revisa `docs/arquitectura/EN_OBRA.md`: qué está abierto, qué archivos toca y qué número de migración está libre.
4. Si tu cambio necesita **romper una regla** o cae en la lista «Necesita un ADR» de `docs/arquitectura/README.md`:
   **DETENTE. No escribas el código.** Redacta un ADR (`docs/arquitectura/adr/0000-plantilla.md`), explícale al dueño
   qué cambia y por qué, y espera su aprobación por escrito. Tú nunca apruebas un ADR ni das una excepción por aprobada.
   Un ADR «propuesto» no autoriza nada.
5. Si el documento y el código se contradicen, dilo al dueño antes de seguir; no elijas tú cuál vale.

## Las reglas que más se rompen (resumen; la lista completa está en la norma)

- **Capas:** base ← cálculo (`modelos`, `motor`, `backtest`) ← datos (`ingesta`, `repositorio`) ← decisión (`cerebro2`,
  `integracion`) ← `servicios` ← entradas (`api`, `jobs`, `diag`). Solo se importa hacia abajo. No escondas un ciclo con
  un import dentro de una función.
- **El cálculo es puro:** `modelos`, `motor` y `backtest` no tocan la base, la red ni el reloj. El tiempo entra como
  parámetro `ahora`. Nada usa datos posteriores al instante de decisión.
- **Las entradas son delgadas:** una ruta valida, llama a un servicio y responde; un job decide cuándo y llama a un
  servicio. Sin SQL ni cálculos. Las rutas nuevas van en `api/rutas/<tema>.py`, no en `api/main.py`.
- **Un dueño por tabla:** para escribir en una tabla, llama a una función del archivo dueño
  (`docs/arquitectura/03_datos.md`). Las tablas inmutables no se actualizan ni se borran: un cambio es una fila nueva.
- **La base es el único estado:** nada de archivos ni de estado de trabajos en variables globales. En memoria, solo caché
  recalculable o un freno.
- **Red:** solo con `ClienteHTTP` (`ingesta/proveedores/http.py`). Lo que tiene costo o cupo pasa por `Presupuesto`.
- **Hilos y trabajos de fondo:** solo en `jobs/`, con fila en `ejecuciones` y el candado de su tipo. Deben ser correctos
  con dos contenedores a la vez: en cada despliegue conviven el viejo y el nuevo.
- **Dinero:** EV, cuota mínima, stake y ganancia salen de `motor/valor.py` y `motor/bankroll.py`. No escribas la fórmula
  en otro lado.
- **Parámetros del modelo:** nada que cambie una probabilidad mostrada o un stake se activa por ser el mejor de una
  rejilla. Entra en modo sombra.
- **Configuración:** umbrales en `config/*.yaml` (leídos por `config.py`), secretos en variables de entorno. Toda clave
  que leas debe existir en el YAML; no pongas un valor por defecto distinto en el código.
- **Pantallas:** lo nuevo va en la PWA (`web/`), que será la única pantalla (objetivo). Streamlit (`ui/`) está congelado.
  Las pantallas no calculan probabilidades ni dinero.
- **Deportes:** cada deporte es un paquete `motor_<x>/` aislado con el contrato de `docs/arquitectura/06_deportes.md`.

## Antes de terminar: OBLIGATORIO

1. `python -m pytest -q tests/test_arquitectura.py` pasa **sin agregar excepciones** (tarda segundos y no usa base). Si
   arreglaste una excepción conocida, bórrala de `CONOCIDAS` y de `tests/arquitectura_linea_base.json`. Lo que la prueba
   no ve se repasa a mano: la lista está en `docs/arquitectura/09_proceso_de_cambio.md`.
2. Corre las pruebas del área que tocaste: `python -m pytest -q tests/<archivo>`. La suite rápida
   (`tests/suite_rapida.txt`) no necesita base. La suite completa tarda varios minutos y también corre en cada PR;
   córrela entera si el cambio toca modelo, dinero, liquidación, base, jobs o pipeline.
3. Actualiza en el mismo commit el documento de `docs/arquitectura/` que corresponda (tabla en
   `docs/arquitectura/09_proceso_de_cambio.md`).
4. Di en tu respuesta y en el mensaje del commit qué pruebas corriste y con qué resultado. Si algo falló o no lo
   corriste, dilo.

## Datos del proyecto que conviene saber

- **Producción es `main`:** Render despliega cada cambio a `main` cuando pasan las comprobaciones. Trabaja en una rama y
  abre el PR contra `main`; nunca hagas commit directo a `main`. Durante la remodelación, las tareas se juntan en
  `remodelacion` y esa rama llega a `main` por PR.
- **El repositorio es público.** No escribas secretos, direcciones internas, datos personales ni la explicación de una
  falla de seguridad abierta: ni en código, ni en commits, ni en PR. Si encuentras una, dísela al dueño en privado.
- No abras archivos `.env` ni respaldos de la base. No escribas en producción.
- Idioma del código, de los nombres y de los documentos: español.
- Arranque local: `docker compose up -d --build` (`docs/operacion.md`). Base de pruebas: `db/schema.sql` + `db/seed.sql`
  + `golmodel.migraciones.aplicar(conn)`.
- `db/schema.sql` no se edita: un cambio de esquema es una migración nueva.
- No inventes: antes de usar una tabla, una clave de configuración o un módulo, comprueba con `grep` que existe y que
  alguien lo usa. En este repo hay tablas sin escritor, claves que nadie lee y módulos sin uso
  (`docs/arquitectura/03_datos.md`, `05_proveedores_y_configuracion.md`, `02_capas_y_dependencias.md`).
- La app se usa para decidir apuestas con dinero real. Un error en probabilidades, EV, stake o liquidación cuesta dinero.
  Ante la duda, pregunta.
