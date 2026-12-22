# ADR 0018 · Tablas nuevas de la remodelación

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  Todo es objetivo.
- **Fecha:** 2026-12-21
- **Reglas que toca:** R0, R9, R10, R19 (sin cambios: dice cómo las cumple cada tabla nueva)

## Contexto
- Una tabla nueva necesita un ADR aprobado (`README.md`, «Cómo se cambia la arquitectura»).
- El plan de la remodelación crea 18 tablas en 10 tareas. Son de tipos que el proyecto ya usa: registros que no se
  modifican, tablas hijas de un registro y datos de operación.
- Un ADR por tarea repetiría lo mismo diez veces y detendría cada una a la mitad.

## Decisión
1. Se autorizan estas tablas, y solo estas, con este dueño. «Inmutable» quiere decir solo inserción, con trigger (R9).

| Tarea | Tabla | Qué guarda | Quién la escribe | ¿Inmutable? |
|---|---|---|---|---|
| T14 | `acciones_admin` | Cada acción de administración: cuándo, quién, qué, valor anterior y nuevo | `usuarios.py` | sí |
| T38 | `casa_reglas` | Reglas de cada casa, por versión | `repositorio.py` | sí |
| T38 | `despliegue_casa` | Qué casa usa el despliegue y desde cuándo | `repositorio.py` | sí |
| T38 | `casa_manual_periodos` | A qué casa correspondió la fila `manual` en cada periodo | `repositorio.py` | sí |
| T41 | `pick_liquidaciones_ajustes` | Asientos de ajuste de una liquidación ya registrada | `servicios/liquidacion.py` | sí |
| T41 | `partidos_historial` | Cada cambio de marcador, estado e inicio de un partido | un trigger de la base sobre `partidos`; ningún archivo de Python | sí |
| T42 | `banca_declarada` | La banca que declara la persona, con fecha | `servicios/banca.py` | sí |
| T42 | `casa_movimientos` | Depósitos y retiros por casa | `servicios/banca.py` | sí |
| T42 | `casa_saldos_observados` | Saldo que la persona ve en la casa, con fecha | `servicios/banca.py` | sí |
| T42 | `casa_topes` ¹ | Topes personales por casa | `servicios/banca.py` | no: es una preferencia |
| T44 | `apuestas_registradas` | Boleto o apuesta que la persona dice haber jugado: casa, monto, momio, piernas y hora | `servicios/proteccion.py` | sí |
| T44 | `apuestas_registradas_resultado` ¹ | Resultado de cada apuesta registrada (tabla hija) | `servicios/proteccion.py` | sí |
| T52 | `latidos` | Última señal de cada proceso, una fila por proceso | `repositorio.py` | no: es una señal de vida |
| T67 | `configuraciones` | Contenido de la configuración que corresponde a cada huella | `servicios/prediccion.py` | sí |
| T67 | `reglas_decision` | Contenido de las reglas de decisión que corresponde a cada huella | `servicios/prediccion.py` | sí |
| T84 | `mercados_extra_registro` | Probabilidades de córners y tarjetas, con la hora en que se registraron | `integracion/mercados_extendidos.py` | sí |
| T89 | `cuotas_ultima` | Última vez que se vio cada cuota ya guardada en `cuotas` | `repositorio.py` | no: es solo el último valor; la cuota sigue en `cuotas` |
| T95 | `parlays_registro_resultado` | Resultado de cada parlay de `parlays_registro` (tabla hija) | `servicios/parlays_usuario.py` | sí |

   ¹ El plan pide la tabla sin darle nombre; este ADR propone uno.

2. **Quien no es dueño llama a una función del dueño** (R10). Las rutas y los jobs no escriben estas tablas.
3. **Lo mutable no reemplaza a un registro.** `cuotas_ultima` no permite borrar nada de `cuotas`.
4. **Los montos, saldos y topes son datos personales:** viven solo en la base. No van al repo, a `config/` ni a los
   registros del servidor.
5. Cada tabla nace en la migración de su tarea, con su número apartado en `EN_OBRA.md`, y ese mismo cambio la agrega a
   `03_datos.md` y a la prueba. Ninguna nace sin alguien que la escriba y alguien que la lea.
6. Las columnas se deciden en cada tarea. Otra tabla, otro dueño o quitar la inmutabilidad es un ADR nuevo.

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Un ADR por tarea | Diez documentos casi iguales; nadie vería el conjunto |
| Permitir tablas nuevas sin ADR | Así aparecieron tablas sin escritor y sin lector (`03_datos.md`) |
| Guardar esto en columnas `jsonb` de tablas que ya existen | Muchas son inmutables o tienen otro dueño, y no se podría poner una regla por dato |
| Corregir la fila original en lugar de tablas de ajuste y resultado | Rompe la inmutabilidad (ADR 0004) |

## Consecuencias
- Las diez tareas pueden crear sus tablas sin detenerse a pedir un ADR cada una.
- La base crece en 18 tablas; tres son mutables.
- Se amplían `03_datos.md` y la lista de dueños e inmutables de `tests/test_arquitectura.py`, tabla por tabla.

## Cómo se comprueba
R0, R9 y R10 en la prueba de arquitectura: cada tabla tiene dueño, las inmutables tienen trigger y nadie más las escribe.
`partidos_historial` se comprueba cambiando un marcador en una base de pruebas y viendo su fila nueva.
