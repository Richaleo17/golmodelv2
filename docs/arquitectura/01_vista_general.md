# 01 · Vista general

## Qué es
golmodelv2 es una aplicación de análisis de apuestas deportivas. El fútbol es lo principal; NFL, NBA y tenis son
paquetes aparte. Un solo programa en Python (FastAPI + PostgreSQL) baja datos de proveedores, ajusta un modelo, compara
con el mercado y muestra el resultado en una app de celular. Decisión de forma: [ADR 0002](adr/0002-monolito-por-capas-sin-reescribir.md).

## Las piezas

| Pieza | Dónde está | Qué hace |
|---|---|---|
| Código | `src/golmodel/` (12 paquetes y 10 módulos de raíz) | Todo el backend |
| Base | PostgreSQL, esquema `golmodel` (`db/schema.sql` + `db/seed.sql` + `db/migraciones/`) | Único estado duradero |
| App del celular (PWA) | `web/`, servida por la API en `/app/` | La pantalla del producto. Ser la única es (objetivo) |
| Streamlit | `ui/app.py` | Pantalla local, congelada: no recibe funciones nuevas |
| Configuración | `config/config.yaml`, `config/v3_umbrales.yaml`, `config/casas.yaml` y archivos de datos manuales | Reglas, umbrales y perfiles de impuestos |
| Scripts manuales | `scripts/` | Cargas, backtests y arranque |
| Pruebas | `tests/` y `db/tests/` | `tests/test_arquitectura.py` vigila esta norma |

## Dónde corre

```mermaid
flowchart TB
  subgraph Render["Render (producción) · despliega main cuando pasan las pruebas"]
    subgraph C1["Servicio principal · un contenedor"]
      INI["1. scripts/iniciar_nube.py<br/>deja la base al día y termina; si falla, nada arranca"]
      W["2. proceso: golmodel.jobs.cierre<br/>cuotas de cierre; si termina, el guion lo relanza"]
      subgraph U["3. proceso: uvicorn golmodel.api.main:app"]
        API["API + PWA en /app/"]
        AUTO["hilo golmodel-auto<br/>decide qué actualizar"]
        BTN["hilos de los botones<br/>fútbol, NFL, NBA, tenis"]
      end
    end
    DIAG["Servicio de diagnóstico · golmodel.diag:app"]
    DB[("PostgreSQL · esquema golmodel")]
  end
  CEL["Celular · PWA"] -->|HTTPS + token| API
  API --> DB
  AUTO --> DB
  BTN --> DB
  W --> DB
  DIAG --> DB
  AUTO --> EXT["Proveedores externos"]
  BTN --> EXT
  W --> EXT
  subgraph Local["Local (docker compose): db · migrar · api · worker · ui"]
    LUI["Streamlit"] -->|HTTP| LAPI["api"]
  end
```

El orden de arranque está en `scripts/arranque_nube.sh` y el despliegue en `render.yaml`
(`autoDeployTrigger: checksPass` en los dos servicios). Detalle en [04_procesos.md](04_procesos.md).

## Los paquetes y su capa

```mermaid
flowchart BT
  subgraph L0["Base (sin imports internos)"]
    base["config · db · momios · acceso · limites · casas"]
  end
  subgraph L1["Cálculo puro (sin base ni red)"]
    calc["modelos · motor · backtest"]
  end
  subgraph L2["Datos del fútbol"]
    datos["ingesta (red) · repositorio (base)"]
  end
  subgraph L2b["Deportes aislados"]
    dep["motor_nfl · motor_nba · motor_tenis"]
  end
  subgraph L3["Decisión"]
    c2["cerebro2"]
    integ["integracion"]
  end
  subgraph L4["Casos de uso"]
    serv["servicios"]
  end
  subgraph L5["Entradas (procesos)"]
    ent["api · jobs · diag"]
  end
  subgraph L6["Pantallas"]
    pant["web/ (PWA) · ui/ (Streamlit)"]
  end
  calc --> base
  datos --> calc
  dep --> base
  dep -->|solo lo que lista R1| calc
  c2 --> calc
  integ --> c2
  integ --> datos
  serv --> integ
  serv --> datos
  serv --> dep
  ent --> serv
  pant -.->|solo HTTP| ent
```

La flecha significa «puede importar a». Reglas exactas y excepciones de hoy: [02_capas_y_dependencias.md](02_capas_y_dependencias.md).

## El viaje de un partido de fútbol

```mermaid
flowchart LR
  P["Proveedores<br/>(cadenas con respaldo)"] --> I["ingesta<br/>normaliza equipos y resultados"]
  I --> R[("partidos · cuotas")]
  R --> M["servicios/modelo<br/>ajuste Dixon-Coles, α, Elo"]
  M --> V[("versiones_modelo")]
  V --> PR["servicios/prediccion<br/>matriz, mercado sin margen, p_adj"]
  R --> PR
  PR --> PRED[("predicciones<br/>INMUTABLES")]
  PR --> PK[("picks")]
  PR --> T["integracion + motor + cerebro2<br/>Ticket V3"]
  T --> AUD[("auditoria_decisiones")]
  PRED --> PAN["servicios/sugerencias::panel<br/>calcula al leer"]
  PAN --> PWA["PWA"]
  PR --> CP[("cierres_programados")]
  CP --> W["servicios/cierre<br/>cuota de cierre antes del inicio"]
  W --> R
  R --> LQ["servicios/liquidacion<br/>resultado confirmado → CLV"]
```

- El orquestador es `Pipeline` (`ingesta/pipeline.py::ejecutar`), con etapas fijas por tipo de corrida:
  `actualizar_todo`, `solo_cuotas`, `solo_alineaciones`, `recalcular` y `previa_partido`.
- La última etapa llama a `servicios/prediccion.py::recalcular`, que escribe predicciones, picks, cierres programados y
  la decisión del Ticket V3. Cada partido se recalcula por separado: si uno falla, los demás se guardan y la app avisa
  cuál quedó sin predicción nueva (`servicios/vistas.py::estado`).
- Las pantallas **calculan al leer**: `servicios/sugerencias.py::panel` arma confianza, cuota mínima y mosaicos en cada
  petición; eso no se guarda.
- Fuera del pipeline escriben el proceso de cierre (`servicios/cierre.py::procesar_pendientes`), el registro de parlays del
  hilo automático (`jobs/automatico.py::_registrar_parlays`), la captura manual (`servicios/captura.py`) y algunas rutas
  de la API ([03_datos.md](03_datos.md)).

## Qué NO es (para no construir sobre supuestos falsos)

- No hay cola de trabajos, cron ni planificador externo: los trabajos son bucles con espera
  (`jobs/cierre.py::main`, `jobs/automatico.py::arrancar`). `apscheduler` está en `pyproject.toml` y nadie lo importa.
- No hay grupo de conexiones: cada uso abre una con `db.py::conectar`.
- No hay archivos de modelo: el modelo de clubes y los calibradores viven en la base. La excepción es el modelo de
  selecciones nacionales, que se entrena en memoria (`servicios/pronostico_selecciones.py`).
- No está pensado para varias instancias a la vez ([ADR 0007](adr/0007-un-contenedor-dos-procesos-hilos-en-jobs.md)).
