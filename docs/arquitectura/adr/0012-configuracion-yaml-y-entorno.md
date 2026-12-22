# ADR 0012 · Reglas en YAML dentro de la imagen; secretos e interruptores en variables de entorno

- **Estado:** aceptado (aprobado por el dueño del repositorio, Richaleo17, el 2026-12-22).
  La separación ya existe; la limpieza de claves es objetivo.
- **Fecha:** 2026-12-11
- **Reglas que toca:** R15, R24

## Contexto
- Hay dos YAML de reglas: `config/config.yaml` y `config/v3_umbrales.yaml`, copiados a la imagen. Cambiar un umbral exige
  desplegar.
- `config/config.yaml` dice «ningún umbral vive en el código», pero todavía hay valores por defecto en el código, claves
  que nadie lee y lecturas de claves que no existen.
- En `config/` conviven con las reglas cinco archivos de **datos manuales** (alias, sedes, bajas, motivación y un CSV).

## Decisión
1. **Reglas y umbrales del producto:** en `config/config.yaml`, **incluidos los del auditor de piernas**
   (`parlays_usuario.cerebro2`, ADR 0010). **Umbrales prerregistrados del Ticket V3 y de su auditor de riesgo:** en
   `config/v3_umbrales.yaml`. Se leen solo a través de `config.py`.
2. **Secretos, interruptores y datos propios de cada despliegue** (su casa, su perfil de impuestos, el plan de sus llaves):
   en variables de entorno. Un umbral nunca va ahí. Se leen en las entradas (`api/`, `jobs/`,
   `diag.py`), `db.py` y `config.py`, y viajan hacia abajo como parámetro. Todas están en `.env.example`.
3. **Lo que debe cambiar sin desplegar** (catálogos, alias, usuarios, versiones) vive en la base.
4. Una clave que se lee existe; una clave que existe se lee; si hay valor por defecto en el código, es el del YAML.
   (objetivo)
5. Un mismo concepto tiene una sola clave (hoy `bankroll` está en los dos YAML). (objetivo)

## Alternativas consideradas
| Alternativa | Por qué no |
|---|---|
| Toda la configuración en la base, editable desde la app | Los umbrales se auditan y se versionan con el código; editarlos en caliente rompe la trazabilidad |
| Toda en variables de entorno | No caben y no quedarían versionados |
| Un solo YAML | `v3_umbrales.yaml` es un prerregistro con su propio documento; mezclarlo borra esa frontera |

## Consecuencias
- Cambiar una regla = un PR visible y un despliegue.
- Los datos manuales también exigen despliegue. Pasarlos a la base sería otro ADR.
- Hay que borrar o conectar las claves sin lector y crear las que se leen y no existen.

## Cómo se comprueba
R15 en la prueba de arquitectura; para R24, una prueba que compare las claves leídas con las del YAML.
