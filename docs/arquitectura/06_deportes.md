# 06 · Contrato de deporte

Regla: R13. Decisión: [ADR 0008](adr/0008-un-paquete-por-deporte.md).

## Cómo es hoy
- El **fútbol** es el núcleo: usa el pipeline (`ingesta/pipeline.py`), `servicios/`, las tablas `partidos`,
  `predicciones`, `cuotas`, `picks` y la tabla `ejecuciones`.
- **NFL, NBA y tenis** son tres paquetes paralelos y aislados: `motor_nfl/`, `motor_nba/`, `motor_tenis/`. No hay clase
  base ni `Protocol`: el contrato es una convención de cuatro funciones en `servicio.py`.
- Del núcleo solo importan hoy `ingesta.proveedores.http`, `momios`, `casas`, `motor.valor`, `modelos.devig` y `modelos.lineas`. Solo escriben sus
  propias tablas y, a través del registrador que reciben, `llamadas_api`.
- El único punto donde los cuatro deportes se mezclan es `servicios/parlays_usuario.py::armar`.

## R13 · El contrato
Un deporte `<x>` es un paquete `src/golmodel/motor_<x>/` con:

| Pieza | Qué hace |
|---|---|
| `datos.py`, clase `Fuente<X>` | Construye sus `ClienteHTTP` y expone los métodos de descarga. El cliente de The Odds API lo recibe hecho de `jobs/deportes.py`, con su presupuesto (R17) |
| `servicio.actualizar(conn, fuente, cfg, ahora)` | Baja datos y los guarda en sus tablas, sin confirmar (tenis agrega `momios`; NFL y tenis, `al_terminar_etapa`: [03](03_datos.md), R16) |
| `servicio.semana(conn, cfg, ahora, …)` | Lo que muestra la pantalla del deporte |
| `servicio.dashboard(conn, cfg, ahora)` | Aciertos y calibración del deporte |
| `servicio.piernas_parlay(conn, cfg, ahora, hasta, p_min)` | Piernas candidatas para los parlays del usuario |

Reglas del contrato:
1. Las cuatro funciones existen y reciben `conn` como primer parámetro.
2. El paquete solo importa del proyecto: `ingesta.proveedores.http`, `modelos.devig`, `modelos.lineas`, `motor.valor`,
   `motor.bankroll`, `momios`, `config` y `casas`. Es la fila `motor_<x>` de R1
   ([02](02_capas_y_dependencias.md)).
3. Solo escribe tablas con su prefijo (`<x>_`), creadas por su propia migración, y nadie más las escribe.
4. Fuera del paquete, un deporte solo se importa desde las entradas (`api`, `jobs`) y desde
   `servicios/parlays_usuario.py`.

**Se cumple hoy: sí.**

Convenciones que también obligan y se revisan a mano:

5. Una pierna de parlay es un diccionario con `partido_id` de texto `"<x>:<id>"` y `tipo` con prefijo `<x>_`.
6. Cada deporte tiene su bloque en `config/config.yaml` (`nfl:`, `nba:`, `tenis:`) con `activo`, y su interruptor
   `parlays_usuario.incluir_<x>`.
7. El tiempo entra como `ahora`. Sellar la hora de captura al bajar cuotas es aceptable en `datos.py`, no en `modelo.py`
   ni en `servicio.py`.

## Lo que un deporte debe tener **(objetivo)**
Estas piezas del núcleo todavía no cubren igual a los otros deportes, salvo el registro de la corrida y el candado, que NFL,
NBA y tenis ya tienen. Un deporte nuevo nace con todas:

| Mecanismo | Cómo debe ser |
|---|---|
| Registro de la corrida | Fila en `ejecuciones` (R22), con `jobs/trabajos.py` |
| Candado | Uno propio de la base ([04](04_procesos.md)) |
| Transacciones | Confirma quien llama (R16) |
| Inmutabilidad | Lo mostrado o decidido nace con trigger ([03](03_datos.md)) |
| Momio, EV y dinero | El paquete del deporte llama a `momios.py`, `motor/valor.py` y `motor/bankroll.py` (R29); no escribe la fórmula |
| Líneas alternativas | Con `modelos/lineas.py` y las constantes medidas de ese deporte |
| Auditoría de la pierna | Se decide por deporte y se dice en pantalla |

**Sobre el quitado de margen.** No es igual en todos:

| Deporte | Método | Dónde |
|---|---|---|
| Fútbol | Shin para `p_mercado`; potencia en los dos auditores | `mercado.metodo_devig` en `config/config.yaml`; `cerebro2.consenso_mercado` en `config/v3_umbrales.yaml` |
| NFL | Potencia | `motor_nfl/servicio.py`, con `modelos/devig.py::quitar_margen` |
| NBA | Proporcional | `motor_nba/modelo.py::sin_margen` |
| Tenis | Proporcional | `motor_tenis/servicio.py` |

La diferencia se nota: con momios 1.20 y 5.00, potencia da 0.822 al favorito y proporcional 0.806. Unificarlo es una
decisión aparte y no está planeado.

## Qué se toca para agregar un deporte
Hoy son unos 10 archivos: la lista está en [guia_nueva_funcionalidad.md](guia_nueva_funcionalidad.md), «Un deporte
nuevo». Requiere ADR.

Las tres rutas de cada deporte (actualizar, semana y dashboard) salen del registro `DEPORTES` de `api/rutas/deportes.py`: un
deporte nuevo agrega ahí su línea. `tests/test_deportes_contrato.py` lo comprueba con un deporte inventado.

**(objetivo)** Que del registro salgan también el paso del job y la entrada de parlays, para que agregar un deporte sea escribir su paquete, su migración, su configuración y su vista en la PWA.
