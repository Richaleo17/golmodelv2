# golmodelv2 · Decisiones de la versión 1 (costo $0)

## Stack gratuito

| Necesidad | Herramienta | Límite gratis | Riesgo |
|---|---|---|---|
| Resultados y cuotas históricas (incluido el cierre) | football-data.co.uk (CSV) | Sin límite | Ligas extra (MX, USA, BRA): solo 1X2. Verificar que siga la columna de Pinnacle de cierre (PSCH) |
| xG histórico y en vivo | Understat (JSON público) | Sin API oficial | Solo cubre EPL y Serie A. No tiene términos de uso formales; el módulo es reemplazable |
| Fixtures, lesiones, alineaciones | API-Football Free | 100 requests/día | Verificar si el plan gratis da acceso a la temporada actual |
| Cuotas actuales y de cierre | The Odds API Free | 500 créditos/mes, costo = mercados × regiones | Pinnacle podría estar limitada. Respaldo: mediana sin margen de las casas disponibles |
| BTTS, equipo anota, SGP | Captura manual en la UI | — | — |
| BD, backend, UI | PostgreSQL 16, FastAPI y Streamlit en docker-compose local | — | El job de cierre necesita la PC encendida; si no, respaldo con el CSV |
| Modelo | SciPy: máxima verosimilitud con penalización L2 (pooling parcial) | — | PyMC queda fuera de la v1 |

## Ligas
- **Con xG:** EPL y Serie A, usando goles + xG de Understat (la misma fuente en backtest y producción). Ajuste por bajas con xG + xA por jugador.
- **Solo goles:** Liga MX, MLS y Brasileirão. Sin ajuste de λ por bajas; las bajas se muestran solo como aviso. En el backtest solo se puede evaluar 1X2.

## Decisiones estadísticas (de la Fase 0)
A1–A10, tal como se propusieron, con sus valores por defecto. Detalle en la conversación de la Fase 0.

## Pendientes `# VERIFICAR` (se resuelven con la primera llamada real)
- API-Football: `/status` y `/leagues?id=…` para confirmar el acceso a la temporada actual y los ids de las ligas.
- The Odds API: `/sports` para confirmar las claves de cada liga; `pinnacle` en la región `eu`.
- football-data: `notes.txt` para confirmar las columnas de cierre por liga.

## 2026-11-13 · Selecciones con modelo propio, amistosos y factores de partido

**Problema.** Las selecciones eran «solo mercado» (α = 0): sin historial, sin modelo y sin resultados (los partidos se quedaban en
«programado»). El sistema no podía ver un 7-0 de Países Bajos o un 0-5 de Islandia, y no había amistosos.

**Decisión.**
* `modelos/selecciones_modelo.py`: Poisson con ataque/defensa por selección, ventaja de local apagada en sede neutral,
  decaimiento (vida media ≈ 2 años), peso por torneo (amistoso 0.6) y goles topados a 5. Histórico público martj42/international_results
  (incluye amistosos) + `config/selecciones_resultados_extra.csv` + resultados de The Odds API `/scores` (tope propio de créditos).
* `modelos/factores_partido.py` + `config/sedes.yaml`: altitud (McSharry 2007), clima del día vs lo que acostumbra cada equipo
  (Open-Meteo), motivación (`config/motivacion.yaml`: necesita ganar / le sirve el empate / nada en juego; amistosos automáticos),
  ambiente del estadio (solo lo que se aparta del promedio) y sede neutral. Tope ±30% por λ.
* Mezcla: p = 0.35 · p(modelo × factores) + 0.65 · p(mercado × factores^0.5). Sin cuotas (amistosos fuera de The Odds API):
  solo modelo. Todo PROVISIONAL hasta el walk-forward; las selecciones siguen fuera de los tickets V3.

**Glosario fijo.** **PA(1)** = «ese equipo anota el PRIMER gol del partido». La tarjeta del Diario lo muestra como «PA(1) · PRIMER GOL».

### 2026-11-13 (b) · Calibración walk-forward, factores en clubes y marcador de aciertos
* **Calibración** (`backtest/selecciones_wf.py`, `scripts/calibrar_selecciones.py`): ajuste 2022-01→2024-07, prueba 2024-07→2026-10
  (2,405 partidos, sin look-ahead). Modelo: ξ 0.0006, l2 0.1, amistoso 1.0, tope 6, 16 años. Factores: altitud 0.20/1000 m (propio),
  0 (rival); ambiente 0.06 local / 0.15 visitante; amistoso +4%.
  Prueba: log-loss 0.8783 → 0.8498 (−3.2%); Ganador 60.0% → 60.5%; Ambos anotan 57.0% → 57.5%; +2.5 58.1% → 59.2%; El otro anota 60.0% → 61.7%.
  Ojo: es modelo vs modelo (no hay cuotas históricas de selecciones). Contra el MERCADO, en los 16 partidos del 12-13/11 el mercado
  ganó (Ganador 12/16 vs 11/16). α = 0.35 sigue SIN calibrar: se medirá con el marcador de aciertos.
* **Clubes**: los factores también aplican a clubes de `config/sedes.yaml` (Liga MX: altitud), a la mitad (`escala_clubes`), porque su
  Dixon-Coles ya absorbe parte del efecto de su estadio. Las bajas siguen en `ajuste_*` (la base exige <= 0); los factores solo entran a la matriz.
* **Marcador de aciertos** (`servicios/aciertos.py`, `/aciertos`, `/diag/aciertos`, Diario): por KPI (Ganador 5/6, Ambos anotan 3/5…),
  con la predicción previa al partido, decisión de la app vs mercado solo. PA(1) solo se cuenta cuando se puede saber sin el minuto del gol.

### 2026-11-13 (c) · «Qué meter» y «Soñadoras» = parlays del responsable
Decisión del responsable: se quitan de esas pantallas el ticket V3, «Apuesta por esto hoy», «Con valor ahora», «Rompen parlays»,
la soñadora 10-15 (>100x) y las soñadoras analíticas. En su lugar (`servicios/parlays_usuario.py`, `/parlays_usuario/{fecha}`):
* Qué meter: 3 parlays de 3, 4 y 5 partidos. Soñadoras: 3 parlays de 6, 8 y 10.
* Pierna = «Gana» o «PA(1)» (la más probable del partido), p ≥ 0.55, confianza ≥ 3.5, sin partidos que «rompen parlays» ni ya empezados.
* Hasta 3 días y cualquier liga; cada pierna muestra día y hora. Las opciones de una sección no comparten partidos mientras alcancen.
* Probabilidad = producto de las piernas (partidos distintos). Un equipo duplicado a la misma hora (dato malo de la fuente) se omite y se avisa.
El backend del ticket V3 y las soñadoras sigue existiendo (API y Streamlit); solo dejó de mostrarse en la PWA.

### 2026-11-13 (d) · Dashboard de aprendizaje
Nueva pestaña «Dashboard» en la PWA (`/dashboard`, `/diag/dashboard`, `aciertos.construir_dashboard`): por KPI (Gana, PA(1), Ambos anotan,
+1.5, +2.5, −3.5) el % de acierto acumulado con la predicción previa al partido, el cambio vs ayer y vs el primer día, últimos 7 días,
la curva diaria (app vs mercado vs línea base histórica) y la «seguridad promedio». Línea base = walk-forward de selecciones (`dashboard.linea_base`).
Con pocos partidos los cambios diarios son ruido: un «+1 pt» sobre 40 partidos no es significativo todavía.

### 2026-11-14 · Dashboard: cierre diario guardado y aciertos por rango de probabilidad
* `dashboard_registro` (migración 008): por partido, KPI y fuente (app/mercado) se GUARDA el pick que mostró la app antes del partido,
  su probabilidad y si se cumplió. Se llena al final de cada recálculo (`pipeline._cierre_dashboard`) y con `POST /dashboard/cierre`,
  desde `dashboard.desde` (2026-11-06, arranque de la app). Idempotente.
* Cada KPI del Dashboard muestra aciertos por rango de probabilidad (30-50, 51-60, 61-70, 71-80, 81-90, 91-100%) contra lo esperado:
  si en el rango 71-80% acierta ~75%, ese rango es confiable (calibración).
* Corrección: la probabilidad de PA(1) en el marcador ahora incluye P(hay al menos un gol): λ_e/(λ_l+λ_v)·(1−e^−(λ_l+λ_v)).

### 2026-11-14 (b) · Bajas confirmadas en el modelo
`config/bajas.yaml` (por partido: jugador, rol y peso) → factor «bajas» en `factores_partido.calcular`, aplicado a selecciones
(`pronostico_selecciones`) y a clubes (`prediccion._factores_club`). Reglas en `factores_partido.bajas`: un delantero/extremo menos
baja los goles propios; un defensa/lateral/portero menos sube los del rival; peso estrella 1.6 / titular 1.0 / rotación 0.4; tope 15%.
PROVISIONAL (sin calibrar). Cargadas las bajas de la jornada del 14-11-2026 y la motivación de Portugal (le basta el empate).

### 2026-11-14 (c) · Histórico completo y laboratorio por KPI («subramas»)
* Resultados: `/scores` ahora se pide para TODAS las competiciones solo-mercado con partidos pendientes de cerrar (Serie B, Segunda,
  Copa del Rey…), no solo selecciones (`max_creditos_resultados: 16`). Antes esos partidos nunca se cerraban y el Dashboard evaluaba
  solo una parte del Diario.
* Laboratorio por KPI (`servicios/calibracion_kpi.py`, migración 009): por KPI, p' = σ(a + b·logit p) ajustado con los días viejos y
  probado con los recientes (30%), penalizado hacia la identidad; se activa solo con ≥ 80 partidos y si mejora el Brier ≥ 0.002.
  Cada corrida guarda una versión (auditable/revertible). Las subramas activas se aplican a las tarjetas del Diario (🧪 vN).
* Dashboard sin filtro de fecha (es histórico acumulado).

### 2026-11-16 · NFL v2: lo que se tomó de nfl_probability_engine (sebastianBP26) y lo que no
Revisión del repo público `sebastianBP26/nfl_probability_engine` (Elo calibrado 1999-2025, regresión logística y Gradient Boosting como
comparación, Monte Carlo de temporada y seguimiento semanal en reels). Walk-forward con `scripts/calibrar_nfl.py` sobre nflverse
`games.csv` (ajuste 2002-19, prueba 2020-25, reserva 2026 a la fecha; Brier del moneyline, solo temporada regular):

| Configuración | Ajuste | Prueba 2020-25 | 2026 |
|---|---|---|---|
| Sus parámetros (K 40, regresión .40, local 42.2, sin margen de victoria) | 0.2225 | 0.2243 | 0.2211 |
| Nuestro v1 (K 20, regresión 1/3, local 48, con margen de victoria) | 0.2190 | 0.2226 | 0.2166 |
| **v2: K 24 + ventaja local aprendida (memoria 400 juegos)** | **0.2186** | **0.2218** | **0.2152** |
| Las Vegas (moneyline sin margen) | 0.2112 | 0.2096 | 0.2094 |

* **Se adopta:** seguimiento de la temporada con la predicción previa a cada juego (récord, Brier, log loss, calibración por rango,
  vs «siempre el local» y vs Las Vegas, batacazo), ranking Elo con cambio semanal y de temporada («la memoria»), destacados
  (el más seguro / la moneda al aire / la sorpresa contra Las Vegas) y Monte Carlo del resto de la temporada y playoffs
  (`motor_nfl/evaluacion.py`, `motor_nfl/temporada.py`). K de playoffs configurable (`k_playoffs_mult`, queda en 1.0: 1.2 no mejoró).
* **Se mejora sobre su modelo:** conservamos el multiplicador por margen de victoria (su ausencia explica casi toda la diferencia) y la
  ventaja de local deja de ser fija: la NFL pasó de ~57% de victorias locales (2010-19) a ~53% (2020-25) y la ventaja se aprende
  con promedio exponencial (`hfa_adaptativa`). Franquicias mudadas unificadas (OAK→LV, SD→LAC, STL→LA). Histórico de 20 temporadas
  (solo marcadores; la EPA sigue con 4).
* **No se adopta:** descanso, partido divisional y semana (sus propios coeficientes son 12-44 veces menores que el Elo y no mejoran el
  Brier); regresión logística / Gradient Boosting (pierden contra el Elo puro en su prueba).
* **Mezcla con el mercado:** Las Vegas sigue siendo claramente más precisa. En prueba, la mejor mezcla es casi todo mercado
  (α = 0 → 0.2096; α = 0.1 → 0.2101). `nfl.peso_modelo: 0.15` define `p_final` y el «valor» se mide con ella: antes cualquier
  diferencia de 4 pts del Elo contra Las Vegas se marcaba como valor, y el walk-forward dice que esas diferencias son mayormente ruido.
* Pendiente: calibrar `peso_epa` (requiere descargar el play-by-play histórico) y un ajuste por cambio de quarterback.

### 2026-11-16 (b) · NFL en el Dashboard y en los parlays; nombres completos
* Dashboard: apartado «🏈 NFL · efectividad del modelo» (`/nfl/dashboard`): récord de la temporada con la predicción previa a
  cada juego, curva acumulada semana a semana, cambio vs la semana anterior, contra el favorito de Las Vegas y contra la temporada
  pasada, calibración por rango y batacazo.
* Qué meter / Soñadoras: suman piernas NFL «Gana <equipo>» (moneyline, `p_final` = 15% modelo + 85% Las Vegas) con la misma regla
  `p ≥ p_min` y la misma ventana de días (`parlays_usuario.incluir_nfl`). Si la NFL falla, siguen los parlays de fútbol con aviso.
* Pestaña NFL: nombre completo de cada equipo junto a la abreviatura. El estado del modelo NFL se cachea hasta que cambian los datos.

### 2026-11-18 · Tenis (ATP/WTA), plan de pago de The Odds API y rediseño multideporte
**Tenis** (`motor_tenis/`, migración 011, `/tenis/semana`, `/tenis/dashboard`, `POST /tenis/actualizar`):
* Elo por jugador con memoria general y por superficie, K = 150/(n+15)^0.3, escala 0.85 y conversión a 5 sets en Slams ATP.
  Walk-forward con el histórico ATP/WTA (copia pública de los datos de Jeff Sackmann, 2000-mayo 2026): ajuste 2005-2019, prueba 2020-2026.
  Prueba: ATP acierto 64.1%, Brier 0.2172, log loss 0.6223 (sin escala 0.6264); WTA 65.1%, 0.2150, 0.6178 (sin escala 0.6205).
  Peso de superficie elegido en ajuste: ATP 0.5, WTA 0.3. La escala corrige el exceso de confianza (decía 84% y acertaba 81%).
* Producción: resultados y momios de cierre de tennis-data.co.uk (Excel por circuito/temporada; Render sí llega, este entorno no);
  momios en vivo de The Odds API (torneos activos de `/v4/sports`, 1 crédito por torneo). Nombres entre fuentes con clave «apellido inicial».
* p_final = 0.3·Elo + 0.7·mercado (PROVISIONAL): sin momios históricos aquí no se pudo medir α; el Dashboard de tenis lo mide contra el
  cierre de Pinnacle. Jugadores con < 15 partidos: solo mercado. Piernas «Gana <jugador>» entran a Qué meter / Soñadoras.
**The Odds API de pago (20K créditos/mes):** `creditos_mensuales` 500 → 20000 (la app se frenaba sola en 500), reserva de cierres 1500,
topes por actualización 60 y de resultados 40.
**Understat:** responde «mantenimiento» a Render desde el 15-11 (bloqueo a servidores): el xG no llega y el modelo calibra con w_xg = 0.
Pendiente buscar otra fuente de xG accesible desde la nube.
**Rediseño:** menú de 5 (Hoy · Dashboard · Parlays · Cuotas · Datos) + selector de deporte (⚽ 🏈 🎾) en Hoy y Dashboard; Parlays junta
Qué meter y Soñadoras en pestañas, con piernas de todos los deportes. Los nombres viejos de vista siguen funcionando (alias).

### 2026-11-18 (b) · Fútbol con el plan de pago: cuotas automáticas y cierre de todos los partidos
* Diagnóstico: en producción α global = 0 (log loss 1X2: mercado 0.961 vs modelo 0.972): las decisiones de fútbol ya son las del
  mercado. Por eso lo que más mejora la precisión hoy es la FRESCURA del mercado, no otro ajuste del modelo: las cuotas solo se
  renovaban al pulsar el botón («Cuotas: hace 276 min»).
* `jobs/automatico.py` (hilo dentro de la API, solo en Render): actualización completa diaria a las 07:10 CDMX (+ NFL y tenis) y
  «solo_cuotas» cada 4 h, o cada hora si algún partido empieza en < 3 h. Nunca encima de otra actualización; el presupuesto de
  créditos de la app sigue mandando.
* `cierre.solo_partidos_con_picks: false`: cuota de cierre de TODOS los partidos. Alimenta el CLV y acelera el α por liga
  (exige 300 partidos con cuota previa por liga; hoy solo alcanza el agrupado).
* Pendiente (siguiente paso): segundo modelo (Elo de clubes) en ensamble con Dixon-Coles, que solo se active si en walk-forward le
  gana al mercado en su liga; y otra fuente de xG (Understat bloquea a Render).

### 2026-11-18 (c) · Segundo modelo: Elo de clubes en ensamble · Boletos de 7
* `modelos/elo_clubes.py`: Elo con nuestro histórico (K 20, diferencia de goles, ventaja local aprendida por liga, regresión 20%
  entre temporadas) → 1X2 con logit ordenado. Ensamble p = w·DC + (1−w)·Elo, decidido en la calibración semanal (w en el primer
  60% de la ventana walk-forward, validación en el último 40%; se activa solo si mejora ≥ 0.002 de log loss y solo en las ligas
  donde mejora). α contra el mercado se calibra DESPUÉS sobre el ensamble.
  Experimento (football-data 2016-2026, 8 ligas europeas, validación 2025, 1,338 partidos): DC 0.9773 → ensamble (w = 0.6) 0.9731;
  mejora en EPL, LaLiga, Bundesliga, Ligue 1, Eredivisie y Bélgica; no en Serie A ni Portugal. Pinnacle (cierre): 0.9507, y
  mezclarlo con DC o ensamble no lo mejora (α = 0 óptimo): el mercado sigue mandando en el 1X2 donde hay cuota.
* Boletos de 7 (Parlays → 🏆): una pierna por partido de cualquier mercado (Gana, PA(1), goles, ambos anotan, el otro anota,
  NFL, tenis) en tres bandas de probabilidad por pierna (seguro 75-92%, balanceado 66-85%, paga más 58-75%), sin repetir partidos.

### 2026-11-18 (d) · xG por tiros, tarjetas y córners en el Diario
* xG: Understat bloquea a Render; FBref y Sofascore tienen protección anti-bots (frágil e insostenible). Se usa un «xG por tiros»
  con las estadísticas de football-data que ya se descargan: xG ≈ 0.33 · tiros a puerta (los tiros fuera no aportan: b ≈ −0.01 → 0;
  ajustado con 35,806 partidos de 8 ligas 2016-2023). Walk-forward 2024/25 (2,669 partidos): w_xg 0 → 0.3 baja el log loss 1X2
  0.9817 → 0.9800 y O/U 2.5 0.6761 → 0.6747. `repo.historial` usa el de Understat si existe y si no el de tiros; la calibración
  semanal elige w_xg (0 si no ayuda). Solo ligas con estadísticas (europeas); Liga MX, MLS y Brasil siguen sin xG.
* Tarjetas: HY/AY/HR/AR de football-data → `estadisticas_partido` (migración 012; se recarga el histórico de la liga la primera vez).
  Modelo = el mismo NB de córners (equipo + árbitro; el árbitro se encoge menos: l2 5 vs 20). Líneas 2.5-5.5 amarillas.
* Córners y tarjetas salen del desplegable: mosaico en el Diario (la línea más cercana a 72% de probabilidad), en el Ranking
  (🚩 / 🟨) y como piernas posibles de los Boletos de 7.
* Corrección: `llamadas_api` no aceptaba el proveedor `tennis_data` (CheckViolation): toda descarga de tenis habría fallado.

### 2026-11-20 · Ligas fuera, equipos duplicados, acceso por persona, alineaciones, NBA
* **Ligas excluidas** (decisión del responsable: precisión sobre cobertura): EPL, Serie A, Bundesliga, Eredivisie, Pro League (Bélgica) y
  la J League (Bundesliga y Eredivisie regresaron el 2026-12-24). `config.ligas_excluidas` → `ligas.activa = false` (`repositorio.sincronizar_ligas`, al arrancar la API). Fuera del panel,
  sugerencias, parlays, Dashboard, calibración (`historial`, `calibracion_kpi`), córners/tarjetas/props, cierres y créditos. NO se
  borraron filas: cuotas, predicciones y picks son inmutables por diseño (triggers = auditoría); borrarlas exigiría desactivarlos.
  Quitar un código de la lista reactiva la liga. `japan` sale de las competiciones solo-mercado.
* **Equipos duplicados (causa de los «juegos que no aparecen»)**: las competiciones solo-mercado (Champions, Copa, Segunda…) creaban
  «Real Madrid», «Barcelona», «Lyon»… con `pais` vacío y un alias de The Odds API; el resolvedor de la liga devolvía ese duplicado y
  las cuotas de LaLiga/Ligue 1 no encontraban su partido (en silencio: solo un contador `sin_partido`; hoy 6 de 10 partidos de LaLiga y
  3 de 9 de Ligue 1 sin una cuota). ~33 duplicados medidos en producción, más los de nombre distinto (Celta Vigo/Celta, Real Betis/Betis).
  Arreglo: (1) el resolvedor da prioridad a la tabla explícita `alias_equipos.yaml`, ignora los alias hacia duplicados de pais vacío y
  los funde (`fusionar_equipo`); (2) `equipo_mercado` ya no crea un equipo si existe en una liga con modelo; (3) `reparar_duplicados_mercado`
  corre al arrancar; (4) el resumen de la etapa de cuotas lista `sin_partido_detalle`. El historial del modelo de clubes excluye las
  competiciones solo-mercado (siguen fuera de la calibración, como dice su sección de config).
  También se corrige el alias automático equivocado «Paris Saint-Germain FC → Paris FC» (y «RCD Espanyol de Barcelona → Barcelona»): lo
  corrige la tabla explícita. Los partidos YA guardados con el PSG como «Paris FC» (p. ej. el del 7-nov contra Troyes) NO se tocaron:
  hace falta el calendario autoritativo para reasignarlos; quedan señalados en el resumen.
* **Acceso por persona** (`usuarios.py`, migración 013): cada persona entra con su código (solo se guarda su huella), el token lleva su
  id, bloquear es inmediato (caché de 15 s) y se registra quién entra (login, fallidos, bloqueos y un latido cada 10 min con ruta, IP
  real detrás del proxy y dispositivo). `/admin/*` solo para el administrador; panel en Datos → Accesos. La contraseña compartida de
  lector sigue funcionando (no se puede identificar ni bloquear por separado): quitar `APP_VIEWER_PASSWORD` fuerza el uso de códigos.
  Desde el 2026-12-22 (migración 025) cada código caduca a los `usuarios.codigo_dias` (90) y el administrador puede cambiarlo: el anterior deja
  de servir y se cierran sus sesiones (`usuarios_app.tokens_desde` contra la hora del token). Los que ya existían vencen a los 90 días de la
  migración. Las contraseñas compartidas no caducan. Lo que cambia el administrador queda en `acciones_admin`, en la misma transacción y con el
  valor anterior; las corridas de NFL, tenis y NBA quedan en `ejecuciones` (R22).
* **Alineaciones**: la etapa existía pero nunca guardó nada (0 filas): el plan gratis de API-Football no cubre la temporada actual,
  así que ningún partido vigente tiene `api_football_id` (lesiones tampoco: 0). `jobs/automatico` programa ahora `solo_alineaciones`
  cada 15 min en la ventana de 90 min previa a cada partido con id y sin alineación; no cuesta nada mientras no haya ids. Siguen sin
  modificar λ (fase posterior). Requiere un plan de API-Football con temporada actual (o una fuente que se pueda probar).
* **NBA — backtest walk-forward** (`scripts/backtest_nba.py`; box scores de hoopR/ESPN y líneas de CIERRE de 9 casas, 2020-2026;
  temporadas de prueba 2023-24, 2024-25 y 2025-26, ~1,315 juegos con línea cada una; pesos del blend ajustados solo con temporadas
  anteriores). Modelo: ORtg/DRtg/Pace con media vida de 14 juegos, regresión 30% entre temporadas, localía 2.6 y descanso.
  Resultado: el modelo NO le gana a la línea de cierre. MAE margen: mercado 10.63 / 10.63 / 10.95, modelo 11.17 / 11.19 / 11.49; el
  peso del modelo en la regresión sobre el mercado es −0.06 / −0.07 / −0.02 (el mercado ya lo contiene todo). Contra el spread, el modelo
  cubre 49.1-49.9% (ROI −5 a −8% a −110; el punto de equilibrio es 52.4%). Total: igual (MAE 14.1 mercado vs 14.8 modelo).
  Ganador: mercado 68.9-69.1%, modelo 64.8-69.2%. Lo que SÍ sirve es el mercado bien calibrado: favorito por spread 0-3: 52.7%, 3-5: 59.6%,
  5-7: 65.8%, 7-9: 76.9%, 9-12: 78.5%, 12+: 89.3%; las líneas alternativas siguen una normal centrada en la línea (σ margen 13.3, σ total
  17.8) con error < 2 puntos en todo el rango. Conclusión: si se agrega la NBA, va «mercado primero» (como el fútbol con α = 0): probabilidades
  de la línea de cierre + normal para líneas alternativas y totales; el modelo propio solo como contexto (descanso, ritmo).
  Falta el dato crítico de lesiones: no está en esta fuente y es donde un modelo podría adelantarse a la línea.

### 2026-11-20 (b) · Ligas menores fuera, alineaciones con ESPN, correcciones del PSG/Espanyol, NBA «mercado primero»
> Cambiada en parte el 2026-12-23 (e): Championship, Turquía, Argentina y Arabia Saudí regresaron.
* **Ligas menores fuera**: `ligas_excluidas_patrones` (config) desactiva las competiciones solo-mercado cuya clave de The Odds API contenga
  efl_champ, bundesliga2, ligue_two, serie_b, segunda, spl, turkey, argentina, saudi o japan, y salen de `competiciones_mercado.patrones`
  (ya no se descubren ni gastan créditos). Quedan Champions, Europa, Conference, selecciones, copas, Libertadores, Sudamericana y Concacaf.
* **Alineaciones: la fuente es ESPN** (API pública, sin llave; `ingesta/proveedores/espn.py`). Medido: ESPN NO publica lesiones de fútbol
  (0 de 1,169 jugadores de LaLiga y Ligue 1; `/injuries` de cada liga vacío; todos «Active»). Sí publica la alineación oficial desde ~1 h
  antes (11 titulares, banca, formación) y por equipo las estadísticas de cada jugador (apariciones, suplencias, goles, asistencias).
  Por eso «principal» = ≥ 60% de titularidades del equipo (mín. 4 partidos) y «ausente» = no está en la convocatoria o está en la banca;
  el motivo (lesión, sanción, descanso) no se conoce y no se inventa. Nivel: fuera pesa el doble que banca; alto = arquero habitual no
  titular, falta quien más aporta (≥ 25% de goles+asistencias) o suma ≥ 2. **No mueve probabilidades** (en el 1X2 manda el mercado, α = 0, y
  el mercado ya incorpora la alineación publicada; un ajuste propio sin calibrar solo añade ruido): avisa en el panel y baja la confianza
  (−0.5 / −1.0), con lo que el partido deja de entrar solo a los boletos (exigen confianza mínima). Verificado contra ESPN en vivo
  (Athletic–Espanyol del 20-nov: Espanyol sin Edu Expósito, 3 principales del Athletic en la banca).
  `solo_alineaciones` corre cada 10 min en la ventana de 100 min previa a cada partido sin alineación (ligas mapeadas: LL, L1, POR, MX1,
  MLS, BR1 y Champions/Europa/Conference/Copa del Rey) y ya NO recalcula predicciones (llenaría `predicciones` de filas idénticas).
  Migración 014 (alias `espn`, tabla `plantilla_jugadores`, columnas en `alineaciones`, `partidos.espn_id`).
* **Correcciones de partidos** (migración 015, guardada por id): el alias «Paris Saint-Germain FC → Paris FC» y «RCD Espanyol de Barcelona →
  Barcelona» dejaron 4 partidos con el equipo equivocado (PSG–Troyes del 7-nov, Nice–PSG del 21-nov, Espanyol–Deportivo del 7-nov y
  Athletic–Espanyol del 20-nov), verificados contra el calendario de ESPN. Se detectaron buscando equipos con dos partidos en < 40 h.
* **NBA «mercado primero»** (`motor_nba/`, migración 016, `/nba/semana`, `/nba/dashboard`, `/nba/actualizar`, vista 🏀, piernas en Boletos):
  fuente única ESPN y gratis (calendario con spread, total y moneyline de DraftKings; lesiones Out/Day-To-Day; promedios por jugador). Sin
  The Odds API a propósito: cero créditos; si se quiere consenso de varias casas se puede sumar después. Probabilidades = línea con
  σ margen 13.3 y σ total 17.8 (backtest); moneyline, spreads y totales alternativos; lesiones y descanso avisan, no mueven el número
  (el backtest no tiene lesiones: no se puede validar un ajuste). Un jugador es clave si promedia ≥ 25 min o ≥ 15 pts; el nivel de bajas es
  alto si sale una estrella (≥ 20 pts o ≥ 32 min) o 2 clave. Los juegos con baja importante no entran a los boletos. La línea se
  actualiza solo mientras el juego está programado: la última es la de cierre y con ella el Dashboard mide al mercado con sus propios juegos.
* Pruebas: la suite corrió 1,082 pruebas con 3 fallos, todos de este cambio de ligas/mensajes y ya corregidos (la prueba de tarjetas pedía
  mosaicos de EPL; la de catálogo usaba Argentina; el e2e esperaba «incorrecta» en el login).

### 2026-11-21 · Lesiones reales (FotMob), bajas probables (ESPN), mercados derivados de NBA y por set en tenis
* **Lesiones de fútbol: FotMob** (`proveedores/fotmob.py`). ESPN no las publica; FotMob trae por partido los jugadores no disponibles con
  motivo (lesión, sanción, con su selección, enfermedad) y regreso estimado. Ligas: LaLiga 87, Ligue 1 53, Portugal 61, Liga MX 230,
  MLS 130, Brasil 268, Champions 42, Europa 73, Conference 10216, Copa del Rey 138. Se pide cada 3 h (30 min cerca del partido).
  Se cruza con los titulares habituales (ESPN): solo los habituales pesan en el nivel; el resto se lista como «otras bajas».
  Cuando sale la alineación, un habitual fuera de la convocatoria muestra el motivo real («lesión (regreso: …)»).
  Sofascore y Transfermarkt no se integraron (no se pudieron probar); FotMob es una API web no documentada: si cambia, la etapa lo
  cuenta como error y siguen funcionando las bajas inferidas.
* **Bajas probables sin fuente de lesiones** (ESPN, quién jugó cada partido): medido en 211 partidos de LaLiga y Ligue 1 2026-27, un
  titular habitual que no jugó los 2 partidos anteriores NO fue titular en el siguiente el 80.6% de las veces (72 casos); uno expulsado en el
  último, el 100% (20 casos); sin señal, 25.3%. Avisa antes de la alineación y baja la confianza igual que una ausencia confirmada.
  Migración 017 (equipos_espn, participaciones_espn, bajas_partido, partidos.fotmob_id).
* **NBA: mercados derivados medidos** (temporada 2025-26, 1,231 juegos con marcador por cuarto de ESPN y línea de cierre de 9 casas):
  1.ª mitad: total = 0.504·T (σ 12.1), margen = 0.604·μ (σ 11.1), empate 2.4%; 1.er cuarto: total = 0.255·T (σ 8.2), margen = 0.337·μ (σ 8.2),
  empate 4.5%; puntos por equipo = (T ± μ)/2 (σ 11.5). La normal acierta con error ~1 pt en totales alternativos de cada tramo y por equipo.
  Nuevas sugerencias: puntos del favorito ≈ 85% y spread de 1.ª mitad ≈ 85%; en la tarjeta, ganador, 1x2 con empate, spreads y totales de
  1.ª mitad y 1.er cuarto. Las piernas de un mismo juego comparten partido_id: Qué meter/Soñadoras usan la más probable; los Boletos eligen.
* **Tenis: mercados por set** (ganador del 1.er set, 2-0, hándicap ±1.5 sets, 3 sets). Los sets NO son independientes: la fórmula ingenua
  subestima el 2-0 ~9 pts (favoritos 70-80%: 44.9% calculado vs 53.6% real). Se usan curvas logísticas sobre logit(p del favorito) ajustadas
  con 2024 y probadas en 2025 (12,337 partidos a 3 sets): error ≤ 4 pts por tramo. Solo partidos a 3 sets (a 5 sets no hay datos para medir).
* NFL «puntos por equipo / total de TDs / par-impar»: no se agregaron; no hay histórico local con líneas y marcador para medirlos.

### 2026-11-22 · NFL: puntos por equipo, 1.ª mitad y par/impar (medidos)
* Histórico de nflverse (`nfldata/games.csv`, 2015-2025, 3,179 partidos con marcador, spread y total de cierre) y marcador por cuarto de
  ESPN (2023-2025, 816 partidos). `motor_nfl/derivados.py`, desde la LÍNEA del mercado (el modelo propio pesa 15% en el moneyline):
  puntos por equipo = (T ± μ)/2 con σ 9.16 (error ≤ 1 pt de −10 a +10 del esperado); 1.ª mitad: total 0.5156·T (σ 8.62), margen 0.6634·μ
  (σ 9.89), empate 6.0% (favorito 60-70%: 65.4% prometido, 66.2% real); total impar 53.0% (49.5-55.4% por temporada).
  Sugerencias nuevas: puntos del favorito ≈ 85% y spread de 1.ª mitad ≈ 85% (mismo partido_id que el moneyline).
  Total de touchdowns: no se agrega (la fuente no trae TDs por partido para medirlo).

### 2026-11-22 (b) · Filtros nuevos, escudos y «¿el modelo mejora?» por versión
* **Filtros del Diario rehechos**: antes las ligas se apagaban una por una con botones (para ver una liga había que apagar todas) y la
  vista de ranking usaba otro selector, así que lo elegido no pasaba de una vista a otra. Ahora es UNA barra para tarjetas y ranking:
  liga (lista con el número de partidos), buscar equipo, «Todos / Por jugar», probabilidad mínima del favorito (≥60/70/80%), orden
  (hora, probabilidad, confianza), contador y «Limpiar filtros».
* **Escudos** (ESPN): fútbol con el id de ESPN de cada equipo (`equipos_espn`, se llena al emparejar partidos); NBA y NFL con la abreviatura.
  La URL la arma la app con un patrón fijo y solo un número/abreviatura validados; se pinta como fondo de un `<span>` (ningún `<img>`
  con datos del servidor). Las selecciones nacionales llevan bandera (ver 2026-11-22 c).
* **¿Mejora el modelo al recalibrar?** `aciertos.por_version`: por cada versión del modelo, los partidos que pronosticó (lo guardado al
  cierre diario en `dashboard_registro`), su log loss 1X2 y el del mercado en ESOS mismos partidos. Se juzga la brecha app − mercado
  (los días no son igual de difíciles): baja ≥ 0.005 = mejoró, sube ≥ 0.005 = empeoró; con < 30 partidos no se juzga. Tabla en el Dashboard.

## 2026-11-22 (c) — Banderas de selecciones, tenis desde GitHub y casa Caliente

* **Banderas.** Las selecciones nacionales llevan su bandera (flagcdn.com) en vez de escudo. `selecciones.bandera(nombre)` → código ISO
  (`es`, `gb-eng`, `xk`…) desde la misma tabla de nombres que ya homologa las selecciones; los clubes no traen bandera. La app solo acepta
  `[a-z]{2}(-[a-z]{3})?` y arma la URL con un patrón fijo; se pinta como fondo de un `<span>`, igual que los escudos.
* **Tenis no aparecía.** En producción `tenis_partidos` tenía 0 filas: tennis-data.co.uk responde 403 a Render, así que el Elo nunca se
  entrenó. El histórico ahora sale de los CSV públicos de Jeff Sackmann en GitHub (`parse_sackmann`, misma clave de nombre que los eventos
  de The Odds API); `tenis.fuente_historico: tennis_data` regresa a la fuente anterior. Sin momios de cierre en el histórico: la
  comparación «vs mercado» del tenis se llena con los eventos que sí trae The Odds API. Migración 018: proveedor `sackmann`.
* **Champions.** Verificada en producción: 9 partidos próximos cargados; los del día siguiente entran con la ventana de 2 días de cuotas.
* **Casa de apuestas.** `casa_manual_nombre: Caliente` (antes Draftea). El lector de boletos acepta el formato de ambas.

## 2026-11-22 (d) — Serie A de regreso y más tenis (ESPN)

* **Serie A** sale de `ligas_excluidas` (pedido del responsable) y vuelve a `ligas_activas`, córners, tarjetas y props. Su historial no
  se había borrado (2,010 partidos en producción). Alineaciones/bajas: ESPN `ita.1`, FotMob 55.
* **Tenis: por qué había tan pocos partidos.**
  1. El repositorio original de Jeff Sackmann ya no responde (404). El histórico sale del espejo público con el que se calibró el Elo
     (`Aneeshers/tennis-sackmann-archive`), que está **congelado al 25-may-2026**: sin nada más, el Elo ignoraría medio año.
  2. The Odds API solo publica torneos grandes con momio (hoy, únicamente las ATP Finals). A finales de noviembre la temporada
     termina: es normal que haya pocos partidos hasta enero.
* **ESPN como complemento** (`parse_espn_tenis`, `servicio._espn`), con dos funciones:
  * Resultados desde el corte del histórico hasta hoy (id `e:<partido>`). Se guarda un torneo solo si empezó DESPUÉS del corte, porque
    los anteriores ya están en Sackmann. Se excluyen la qualy (Sackmann tampoco la trae), los walkovers y los dobles.
  * Partidos de los próximos días aunque no tengan momio. Salen como «solo modelo» y no entran a parlays, que piden momio. Si un
    partido ya viene de The Odds API (mismos jugadores, ±36 h), no se duplica.
* **Cómo se piden los datos.** Hacia atrás se pide un miércoles por semana: el scoreboard de ESPN trae el cuadro completo de cada
  torneo en juego. La superficie sale de las reglas de config (se agregaron los torneos de pasto) o del torneo más parecido del
  histórico, con la ciudad como pista.
* **Prueba real** (espejo + ESPN en vivo):
  * Se agregan 3,832 partidos (jun-nov 2026) y 6 próximos sin momio.
  * Acierto del Elo en esos partidos de ESPN: 61.3%, contra 63.4% en el mismo periodo de 2025 con Sackmann. Los nombres empatan con
    el histórico: 14% de las apariciones son de jugadores con menos de 15 partidos, sobre todo en WTA 125.

## 2026-11-22 (e) — Challenger de tenis (LiveScore) y momios americanos (Caliente)

* **Challenger.** Caliente ofrece Challenger (Ankara, Hersonissos, Yokohama, Playford…) que ni ESPN ni The Odds API traen.
  * **Historial:** `atp_matches_qual_chall_{año}` del espejo de Sackmann (ids «c:…», `tenis.challenger.temporadas: 3`).
  * **Medición** walk-forward 2025-26: con los Challenger dentro del Elo, el circuito principal mejora de 64.0% → 65.2% de acierto
    (log loss 0.626 → 0.618), porque los jugadores suben y bajan entre niveles. En los propios Challenger acierta 62.7%, bien
    calibrado (dice 64%, pasa 67%; dice 74%, pasa 77%).
  * **Calendario y resultados recientes:** LiveScore (JSON público de su app), un día por llamada. Solo «ATP Challenger»; los WTA 125
    ya vienen de ESPN. Se agregan resultados desde una semana después del corte de Sackmann, porque Sackmann fecha cada partido con el
    inicio de su torneo. Migración 019: proveedor `livescore`.
  * **ITF (M15/M25)**, como el «M25 Monastir» de Caliente: ninguna fuente gratuita los trae. No se cubren.
* **Prueba real** (espejo + ESPN + LiveScore en vivo):
  * 54 partidos próximos, 48 de ellos de Challenger.
  * 33 de esos 48 tienen pronóstico; los demás tienen un jugador con menos de 15 partidos.
* **Error corregido.** La regla de superficie buscaba subcadenas: «halle» (pasto) aparecía dentro de «c-halle-nger» y todo Challenger
  salía como pasto. Ahora compara palabras completas.
* **Calendario más seguido.** El tenis sin momios (ESPN + LiveScore, gratis) corre con cada actualización de cuotas
  (`actualizar(momios=False)`). Los momios de tenis, que gastan créditos de The Odds API, siguen solo en la diaria.
* **Momios americanos.**
  * La captura por texto acepta «−600 +350», y el lector de boletos devuelve `cuota_americana`, que se convierte en código (no se le
    pide la aritmética al lector).
  * La app muestra la cuota mínima y la justa también en americano, p. ej. «1.17 (−600)».

## 2026-11-22 (f) — Memoria del tenis (Render: 512 MB)

* La «Actualizar datos» de las 05:03 UTC falló con «la API se reinició durante la actualización». **Causa:** se lanzó 2 segundos
  antes de que Render cambiara al servidor del PR #27; el servidor viejo se apagó a media corrida. No es un error del código: basta
  repetirla.
* **Riesgo de memoria al revisarlo.** El servidor usa 220-330 MB de 512. Con los Challenger, el estado del Elo (~80 mil partidos)
  agregaba ~100 MB, porque guardaba todos los renglones de la consulta y la predicción de cada partido desde 2020.
* **Cambio en `_estado`:**
  * Un solo recorrido con cursor de tuplas, sin guardar los renglones.
  * Nombres internados.
  * El registro partido a partido solo desde el 1-ene del año anterior, que es lo único que usan la efectividad y el Dashboard.
  * Se suelta el estado viejo antes de construir el nuevo.
* **Resultado:** +25 MB en lugar de +100 MB (pico medido 270 MB contra 345 MB, mismo acierto).

## 2026-11-22 (g) — NFL: momio suspendido y filtro de semanas

* **«Actualizar NFL» fallaba** con CheckViolation `nfl_cuotas_cuota_check`. Fanatics publicó un h2h con momio 1.000 (mercado
  suspendido) y un solo renglón tumbaba toda la actualización. `momios.cuota_valida` (1 < cuota < 1000) descarta esos momios en
  NFL y en tenis; el fútbol ya los descartaba en `repositorio`.
* **Filtro de semanas.** Antes se mostraban los próximos 8 días y se mezclaban dos semanas: aparecían el jueves de la siguiente y
  equipos repetidos.
  * `/nfl/semana?semana=N` devuelve solo esa semana, por omisión la más próxima con juegos pendientes, y `semanas` con las que
    quedan.
  * La app las muestra como botones («Sem 12 · 26 nov · 16 juegos»; Comodines, Divisional, Conferencia y Super Bowl en
    playoffs).

## 2026-11-23 — Ligas de tenis, logos en rankings, hockey y voleibol medidos

* **Hockey (NHL): no se agrega**, porque el pedido era «si son muy certeros» y no lo son.
  * Medido con 3 temporadas reales de ESPN (4,568 juegos): el mejor Elo (K 8, ventaja de local 35, margen de goles) acierta **56.1%**
    en 2025-26, contra 53.9% de ir siempre con el local. Log loss 0.677, casi una moneda.
  * Las casas en la NHL rondan 58-60%. ESPN trae los momios de DraftKings para los juegos próximos, así que un módulo «solo mercado»
    como el de la NBA es posible si se pide aun así.
* **Voleibol: sin fuente.** LiveScore no lo tiene (410). ESPN solo trae voleibol universitario de EE. UU., sin momios. Ninguna fuente
  gratuita encontrada trae ligas profesionales.
* **Tenis, ligas de la casa (Playdoit):**
  * **Categoría por partido:** Grand Slam, ATP, WTA, Copa Davis, Billie Jean King Cup, Challenger, WTA 125.
  * **App:** filtro por categoría, selector de torneo y tarjetas agrupadas por torneo en ese orden fijo.
  * **LiveScore agrega** «WTA Challenger», «Davis Cup» y «Billie Jean King Cup». Si el partido ya viene de ESPN se queda el de ESPN, y si
    LiveScore dice que es WTA 125 el de ESPN se etiqueta así (ESPN no distingue los 125).
  * **ITF y UTR no tienen fuente:** M15/M25 y W15-W75 no están en ESPN, LiveScore ni The Odds API, y UTR Pro Match Series tampoco. Los
    Grand Slam de la casa ahora son «PA» (futuros), no partidos.
* **Logos en los rankings:** las barras «de mayor a menor» llevan escudo (fútbol por ESPN o bandera de selección), logo NFL y logo NBA.
  En fútbol se elige por LADO (local/visitante) y no por nombre, porque el nombre del favorito puede diferir del de la tarjeta.
* **Dashboard de tenis:** tabla por circuito (ATP/WTA) y por nivel (principal/Challenger), con acierto real contra el esperado por el
  propio modelo.

## 2026-11-23 (b) — Caché de la app, filtro de fecha en tenis, Europa League, voleibol y balonmano

* **«No sale el filtro de liga».** El despliegue terminó a las 20:04 y la captura es de las 20:07: el iPhone seguía con el `app.js`
  viejo por caché heurística de Safari, porque el servidor no mandaba `Cache-Control`. Ahora todo `/app/...` va con
  `Cache-Control: no-cache` (siempre revalida con ETag), y el service worker pasa a v2 y pide la red con `cache: "no-cache"`.
* **Tenis:** filtro de fecha (Hoy, Mañana, …, hora de CDMX), además de categoría y torneo.
* **Europa League:** sí está conectada (`soccer_uefa_europa_league`, 88 consultas desde el 8-nov). Desde que arrancó la app no ha habido
  jornada (la anterior fue el 6-nov, la siguiente es el 26-nov). Entra sola cuando el jueves quede dentro de la ventana de 3 días.
  La Conference League igual. La Nations League no tiene partidos hasta su próxima ventana.
* **Voleibol y balonmano (las ligas de Caliente): sin datos suficientes para medir.**
  * TheSportsDB (llave pública «123»): 5 ligas por deporte en la búsqueda, 15 partidos por temporada y 1 próximo por liga. No alcanza
    para un Elo ni para medir el acierto.
  * LiveScore no tiene esos deportes (410), ESPN no tiene balonmano, y del voleibol solo trae el universitario de EE. UU.
  * Con TheSportsDB Premium (de pago) sí habría temporadas completas para medir liga por liga y quedarse solo con las más certeras.

## 2026-11-23 (c) — Premier League de regreso

* La Premier League sale de `ligas_excluidas` (pedido del responsable) y vuelve a `ligas_activas`, córners, tarjetas y props.
* Su historial no se había borrado: 2,000 partidos en producción. Alineaciones y bajas: ESPN `eng.1` y FotMob 47.
* Memoria: con la Serie A el servidor quedó en ~400 MB de 512. La Premier League agrega un modelo de liga más, así que hay que vigilar el
  uso tras el despliegue.

### 2026-11-24 · NFL: ajuste por QB suplente (idea de nfl_probability_engine) y limpieza

* **Origen.** Revisión del repo público `sebastianBP26/nfl_probability_engine` (sin licencia: se toma la IDEA, no el código). Casi todo lo que
  trae (Elo con ventaja de local, regresión entre temporadas, Monte Carlo de temporada, comparación contra Las Vegas) ya estaba en `motor_nfl`,
  que además usa EPA. Lo único nuevo y medido es su «Modelo 2 · ELO + ausencias»: el QB titular ausente vale ≈ 80 puntos Elo.
* **Regla** (`modelo.qb_suplente`): QB habitual = el que inició ≥ 3 de los últimos 4 juegos del equipo (solo información previa). Si el
  titular anunciado del juego es otro, ese equipo pierde `delta_elo` en la predicción. Es un overlay: no cambia cómo se actualiza el Elo.
  Datos: `home_qb_id`/`away_qb_id` de nflverse `games.csv` (traen el titular anunciado de la semana siguiente); migración 020.
* **Walk-forward** (Elo sin EPA, temporada regular): δ elegido en ajuste 2002-19 = 70 (rejilla 0-200). Prueba 2020-25 (1,615 juegos):
  Brier 0.2219 → 0.2196, log loss 0.6367 → 0.6318, acierto 64.2% → 65.1%; bootstrap pareado: la mejora del Brier tiene IC95 que excluye 0
  (mejora en 99.7% de remuestreos). Reserva 2026 (163 juegos): 0.2152 → 0.2140. Las Vegas sigue mejor (0.210).
  La primera definición probada («habitual» = el más frecuente de 4 con ≥ 2 juegos) marcaba 35% de los juegos como suplente, no era
  significativa y empeoraba 2026; se descartó y se probó UNA sola definición más estricta, fijada antes de ver su resultado.
* **Efecto en la app:** la probabilidad final sigue siendo 0.15·modelo + 0.85·mercado, así que el cambio en las piernas NFL es pequeño
  (el mercado ya descuenta la noticia del QB); donde más pesa es cuando no hay cuota y en el Monte Carlo de temporada.
* **Aciertos del favorito NFL por rango (p de la app, 2020-26, temporada regular):** 70-75% → 77.3% (229 juegos, esperado 72.5%);
  75-80% → 76.2% (189); 80-85% → 83.1% (89); ≥ 85% → 91.7% (72). La franja del 70% está bien calibrada: las derrotas de CIN (71%) y
  JAX (69%) en la semana 11 son varianza, no un sesgo a castigar (ver `docs/bitacora_resultados.yaml`).
* **Limpieza:** se borran `backtest/clv.py`, `motor/modulo1.py` y `tiempo.py` (solo tenían la línea de docstring «[Fase 3]» desde el primer
  commit; el CLV vive en `servicios/liquidacion.py`, el desglose diario en `servicios/vistas.py`/`sugerencias.py` y «el día» en `dia_mx()` del
  esquema + `ZoneInfo(cfg["zona_horaria"])`) y `motor/modulo2.py` con sus pruebas: el armador de
  parlays por producto de probabilidades que el ticket V3 (`motor/dependencia.py`) reemplazó y que ya no llama ningún código de producción.

### 2026-11-24 (b) · Actualización previa a cada horario y piernas más seguras en los parlays

* **Problema (medido en producción, 23-nov):** la completa corre a las 07:10 y después solo hubo cuotas a las 09:11 y 11:11. Las
  alineaciones se buscaron cada 10 min desde las 12:05, pero `solo_alineaciones` NO recalcula ni trae cuotas (las alineaciones no mueven
  ninguna probabilidad). Resultado: a las 12-13 h el panel tenía cuotas de 1-2 h, de antes de las alineaciones, y hubo que actualizar a mano
  (13:04-13:10). Para la Champions (solo mercado: su probabilidad ES el momio sin margen) la última cuota era de la tarde anterior.
* **Cambio:** nuevo tipo `previa_partido` en `jobs/automatico.py` (config `auto.previa`): al cruzar inicio − 50 min de cada horario
  corre alineaciones → cuotas de los partidos que empiezan en las próximas 2 h (y las competiciones solo-mercado si hay alguna) →
  recálculo. Una previa cubre los partidos de los 10 min siguientes; corre también antes de las 07:00 (partidos europeos tempranos);
  no se lanza si faltan < 15 min; un fallo no se reintenta en bucle. Migración 021 (tipo nuevo en `ejecuciones`).
  Por qué 50 min: la alineación oficial sale ~60 min antes y el mercado la descuenta en minutos; α ≈ 0 (el mercado le gana al modelo),
  así que la forma de que la alineación mejore la recomendación es usar el momio posterior a ella.
* **Costo:** ~2 créditos por liga con partidos en las próximas 2 h (+ hasta `max_creditos_por_actualizacion` si hay Champions u otra
  solo-mercado). Gasto medido 20-23 nov: 200-450 créditos/día de 20,000/mes; quedan ~17,800 al 24-nov.
* **Parlays (`parlays_usuario.p_min` 0.55 → 0.65):** con 0.55, tres piernas salían ~1 de cada 6. Registro del Dashboard (6-23 nov,
  pick de la app): Ganador 75-85% → 95.0% (20); PA(1) 65-75% → 90.9% (11); Más de 1.5 75-85% → 81.0% (63); Menos de 3.5 75-85% →
  79.5% (39); El otro anota 65-75% → 62.7% (51, esperado 69.4%: algo sobreconfiado). Muestras chicas: se revisa con el Dashboard.

### 2026-11-24 (c) · Efectividad de la sección de parlays (semana 15-21 nov) y registro diario

* **Reconstrucción** (la sección no se guardaba): con `dashboard_registro` (pierna de la app por partido, p previa y acierto) y las mismas
  reglas de `parlays_usuario` (ventana día + 2, una pierna por partido, orden por p, opciones sin repetir partidos). Solo fútbol con modelo:
  sin NFL/NBA/tenis, sin los filtros de confianza ni «rompe parlays». Ventanas de 3 días solapadas: los días no son independientes.
  PA(1) no tiene resultado en ~40% de sus piernas (sin minuto del gol), por eso se mide también la variante «solo Gana».

  | Parlay | Ganados (solo Gana, p_min 0.55) | Esperado | Con PA(1) (evaluables) |
  |---|---|---|---|
  | Qué meter A · 3 | **7/7** | 57% | 5/5 |
  | Qué meter B · 4 | 3/7 | 27% | 1/4 |
  | Qué meter C · 5 | 2/6 | 13% | 0/3 |
  | Soñadora 1 · 6 | 4/7 | 22% | 2/4 |
  | Soñadora 2 · 8 | 1/6 | 4% | 0/4 |
  | Soñadora 3 · 10 | 0/2 | 1% | 0/3 |
  | Boleto seguro · 7 (75-92%) | 3/7 (4 días cayó por UNA pierna) | 42% | 2/6 |
  | Boleto balanceado · 7 (66-85%) | 1/7 | 26% | 1/7 |
  | Boleto que paga más · 7 (58-75%) | 0/7 (2.3 piernas falladas de media) | 12% | 0/7 |

  Lectura: las opciones que usan las piernas MÁS probables (Qué meter A, Soñadora 1, Boleto seguro) rinden igual o mejor que lo esperado;
  las que se arman con las piernas sobrantes (B, C, Soñadoras 2-3, Boletos balanceado y «paga más») se caen. Muestra de una semana: es
  señal, no prueba.
* **Registro (`parlays_registro`, migración 022):** el job guarda lo que muestra la sección tras la completa y cada previa (sin duplicar
  las mismas piernas en el día). Con eso la revisión diaria mide exactamente lo que se vio, incluidas NFL/NBA/tenis.
* **Previa + consulta general (`auto.previa.adelantar_general_min: 60`):** si a la consulta general de cuotas le falta < 60 min, la previa
  la hace (todas las ligas) y cuenta como general. El 24-nov corrió una general 3 min después de la previa de las 13:10 (28 créditos de más).

### 2026-11-27 · Tenis Challenger: se probaron dos cambios y NO se adoptan

* **Motivo:** el 26-nov el usuario perdió 5 de 8 favoritos Challenger de 70%+ (Caliente los tenía igual: −188 a −1400). Hipótesis: datos
  viejos (desde el 25-may-2026 los Challenger llegan solo por LiveScore, ~40% menos partidos porque no trae qualys; nunca hubo ITF) y
  sin momio (The Odds API no cubre Challenger: probabilidad = Elo puro).
* **Medición** (`scripts/validar_tenis_challenger.py`, mismo Elo de la app, ATP Sackmann 2019-may 2026): simulando el mismo hueco (corte
  2025-06-01, después solo cuadro principal Challenger y sin ITF), evaluado en Challenger 2025-07 → 2026-05 con ambos jugadores ≥ 15
  partidos:
  - Favoritos 70%+: **76.9% de acierto** (823 partidos, esperado 75.7%). Por meses tras el corte: 1-3 → 77.0%, 4-6 → 72.7% (198),
    7-12 → 79.0%. Sin degradación sistemática.
  - **Agregar ITF hasta el corte:** Brier de todos los partidos 0.2249 → 0.2259-0.2274 (peor). Solo ayuda si llega ITF DESPUÉS del
    corte (con datos completos, Brier 0.2262 → 0.2250), y no hay fuente gratuita de ITF (LiveScore solo lista Challenger/Davis/BJK).
  - **Marcar «datos incompletos» si alguno tiene < 3/5/8 partidos en 90 días:** no separa a los que fallan (con < 5: 77.8% de acierto
    contra 76.0% con ≥ 5).
* **Decisión:** no se cambia el modelo ni la pantalla de tenis. El 26-nov fue varianza (~1-2% de probabilidad con 6 esperados). Si
  aparece una fuente de ITF posterior a mayo, repetir la medición con datos completos (ahí sí mejoraba).

### 2026-11-27 (b) · Parlays: menú abierto, Cerebro 2 por pierna y partidos sin confirmar fuera

* **Motivo:** el usuario metió un parlay de la sección y lo perdió («revisa con precisión… déjalo abierto a todo… usa los dos cerebros»).
  Se liquidaron los 75 parlays registrados del 25 y 26-nov (resultados de la base, ESPN para el orden de goles y las mitades de NBA/NFL).
  El miércoles 25 salieron los tres «Qué meter» de la mañana y la Soñadora 1; las piernas de NBA y NFL acertaron todas. El jueves 26 cayó
  casi todo por cinco favoritos de Europa/Conference League (Lyon 0-0 Lillestrom 82%, Escaldes 2-0 Copenhague 76%, Sunderland 1-1 78%,
  St. Gilloise 2-2 72%, Ferencváros 0-0 71%) y por PA(1): 2 de 8 (Getafe, Benfica, Monaco, Atalanta, Juventus y Copenhague fallaron).
* **¿Está mal calibrado PA(1)?** No. Producción 8-26 nov, 236 partidos (los 123 en que anotaron los dos se resolvieron con el orden de
  goles de ESPN): esperado 60.7%, real 60.6%; franja 65%+ 73.1% esperado contra 68.4% real (IC 95% 57-78%). Gana y Más de 1.5 también
  calibrados (70-80%: 74.3% → 72.7%; 85%+: 89.1% → 90.9%). Lo que tumba los parlays es multiplicar piernas, no las probabilidades.
* **Cambio 1 · menú abierto** (`parlays_usuario.jugadas`): Qué meter y Soñadoras toman de cada partido la jugada más segura de Gana, doble
  oportunidad, PA(1), Más de 1.5/2.5, Menos de 3.5, ambos anotan y el otro anota, entre `p_min` 0.65 y `p_max` 0.93 (momio ≥ 1.08).
  Con las predicciones de producción de noviembre (mismas fechas, sin reajustar nada):

  | Regla por partido | Piernas | Acierto por pierna | 3 piernas/día: esperado · real | 5 piernas/día: esperado · real |
  |---|---|---|---|---|
  | Antes: solo Gana o PA(1) | 83 | 75.9% | 50% · 9/12 días | 29% · 5/8 días |
  | Menú abierto (≤ 0.93) | 237 | 83.5% (esperado 83.2%) | 71% · 13/16 días | 53% · 11/16 días |

  Paga menos por pierna (lo dominan doble oportunidad y Más de 1.5); a cambio el parlay sale bastante más. Córners y tarjetas NO entran a
  Qué meter/Soñadoras (sin mercado ni calibración medida); siguen en los Boletos de 7.
* **Cambio 2 · Cerebro 2 por pierna** (`cerebro2/parlays.py`): recalcula cada pierna de fútbol con la mediana de ≥ 3 casas reales y devig
  Power (las λ de ese consenso dan PA(1), ambos anotan y el otro anota). Si la app queda más de `veto_pp` (8 pts) por encima, la pierna
  no entra; entre 4 y 8 pts, o con cuotas de más de 12 h, entra «con reservas». Se ordena por min(p_app, p_C2); el parlay se calcula
  con p_app (la calibrada). NBA/NFL/tenis quedan «sin auditar» (una sola fuente de líneas). Umbrales provisionales: son de seguridad, no
  de valor.
* **Cambio 3 · calendario dudoso:** un partido de fútbol sin cuotas y sin id de ESPN ni FotMob ya no entra. Caso real: «PA(1) Cruz Azul»
  salió en parlays para un Cruz Azul-León el viernes 27 a las 18:00 que no existe (ESPN: León 0-4 Cruz Azul fue el jueves 26 a las 21:10;
  la vuelta es el domingo 29 a las 21:00).
* **Cada pierna trae alternativas** (otras 2 jugadas del mismo partido) para cambiarla si la casa no la ofrece.
* **Liguilla:** partidos duplicados, fechas tentativas y sin resultados → resuelto en 2026-11-27 (c).

### 2026-11-27 (c) · Calendario y resultados con ESPN (Liguilla de Liga MX)

* **Motivo:** el usuario vio mal los partidos de mañana. La Liguilla tenía:
  - duplicados con fechas tentativas de The Odds API: publica el cruce con una fecha provisional y luego con la real; a más de 36 h se
    creaba otro partido. León-Cruz Azul y Pachuca-Chivas el 24-nov y el 26-nov; Cruz Azul-León el 27 y el 29;
  - Chivas-Pachuca el viernes 27 a las 18:00 cuando es el domingo 29 a las 19:07;
  - ningún resultado: football-data no trae la Liguilla. Toluca 2-0 Atlas y Monterrey 0-0 América del 25-nov seguían «programados».
* **Causa extra:** ningún partido de Liga MX tenía id de ESPN. Las alineaciones pedían el scoreboard de ESPN por día UTC, y ESPN agrupa
  por día de Nueva York. Un partido de las 19:00 CDMX ya es «mañana» en UTC y no se encontraba. Pasaba igual con MLS y Brasileirão.
* **Cambio:** `servicios/calendario_espn.py`.
  - Por liga cubierta por ESPN, revisa 5 días atrás y 7 adelante (día de Nueva York).
  - Empareja uno a uno cada evento con nuestro partido del mismo local y visitante a ≤ 10 días: primero el que ya tiene ese espn_id; si
    no, el más cercano en hora.
  - Al emparejado le pone el espn_id, la hora, el estado y el marcador. Nunca pisa un resultado distinto: lo registra como conflicto.
  - Un partido no emparejado del mismo cruce, sin evento de ESPN a ±6 h en un día que ESPN sí respondió, queda 'cancelado'.
  - Un aplazado que ESPN conserva con su fecha vieja no regresa un partido ya reprogramado.
  - Corre en la actualización completa y, como máximo cada 3 h, en el job de alineaciones de cada 10 min (`calendario_espn` en config).
  - Las alineaciones de ESPN ahora piden el día de Nueva York.
* **Simulación sobre producción (22-nov → 4-dic, 99 partidos sin terminar de 8 ligas):**
  - Liga MX: los 4 resultados de la ida (Toluca 2-0 Atlas, Monterrey 0-0 América, Pachuca 2-1 Chivas, León 0-4 Cruz Azul).
  - Liga MX: Chivas-Pachuca al domingo 29 a las 19:07; 3 duplicados cancelados.
  - Dos resultados que también faltaban: San Jose 2-1 Houston (MLS, 25-nov) y São Paulo 3-1 Remo (26-nov).
  - Premier, LaLiga, Serie A, Ligue 1 y Portugal: ningún cambio; ningún partido real se cancela.
* **No hace:** no crea partidos que falten ni cambia probabilidades; deja el calendario real para cuotas, predicciones y parlays.

### 2026-12-21 · Cierre: cada partido aislado y `cierre.reintentos`

* **Motivo:** el job de cierre lee `cierre.reintentos`, pero la clave había quedado bajo `auto:`, donde nadie la leía. El primer cierre
  sin cuota lanzaba `KeyError` y deshacía también los cierres ya capturados en la misma vuelta.
* **Cambio 1 · configuración:** la clave pasa de `auto:` a `cierre:` y en `auto:` deja de existir.
* **Cambio 2 · aislamiento** (`jobs/cierre.py`): cada cierre va en su propio punto de guardado. Si uno falla (proveedor, base o cualquier
  otro error) se deshace solo ese, suma un intento y sigue el siguiente.
* **Valor: 3.** Es el número de fallos con los que la fila pasa a `fallido` (antes la comparación era «más de 2», que también son tres
  intentos: el comportamiento diseñado no cambia).
  - El job corre cada minuto y el cierre se programa 5 minutos antes del inicio: los tres intentos caben antes de que empiece el partido.
  - Tras tres errores seguidos, la cadena pausa al proveedor 15 minutos: un cuarto intento ya no lo consultaría.
  - Después queda el respaldo de siempre: el CSV de football-data al liquidar, donde la liga lo tenga.
* **Datos ya guardados:** no se tocan. Los `cierres_programados` que siguen `pendiente` con el partido ya iniciado (46 al 28-nov) no se
  pueden recuperar: esos partidos quedan sin cuota de cierre propia y, si el CSV tampoco la trae, sin CLV de forma definitiva. La
  limpieza de esas filas es una tarea aparte.

### 2026-12-21 (b) · Calibración por KPI en modo sombra

* **Motivo:** el Diario debe mostrar una sola probabilidad por selección, la de decisión, con su cuota mínima. Una recalibración solo
  puede cambiarla si demuestra que mejora fuera de muestra. Sustituye la regla de activación del 2026-11-14 (c).
* **Cambio 1 · `calibracion_kpi.modo`:** `sombra` por defecto. Las subramas se ajustan y se guardan igual que antes, pero no se aplican. Solo el
  texto exacto `activo` las aplica.
* **Cambio 2 · prueba:** además de `min_n` y `mejora_min`, la mejora del Brier por partido debe pasar una prueba unilateral con `z` ≥ 2.33 en
  los días recientes.
* **Cambio 3 · «solo mercado»:** esas competiciones no se recalibran ni entran al ajuste. Los parlays usan siempre la p de decisión.
* **Qué se guarda:** la columna `estado` no admite `sombra`; el Dashboard lo deriva de la configuración. En sombra nunca se guarda `activa`:
  si una subrama pasa la prueba, lo dice su `lectura`. Las filas `activa` anteriores quedan como historial.
* **Antes de usar `activo`:** la recalibración cambia el mosaico, no el pie de la tarjeta («Empate», «Ventaja»), ni las jugadas, ni la
  tarjeta de Streamlit. Hay que unificarlos primero.

### 2026-12-21 (c) · Umbral por selección y una sola p mínima

* **Motivo:** panel, detalle y picks deben dar el mismo umbral, la misma cuota mínima y la misma marca «con valor» a cada selección.
* **Recargo sin Pinnacle:** los +0.02 de referencia sustituta dependen de la fuente de cada selección, no de la del 1X2 del partido. Una
  selección sin p de mercado propia sale de las λ de mercado: lleva el recargo si el 1X2 o el Más/Menos 2.5 de ese partido son de consenso.
* **α con consenso:** el α de una liga se calibra contra Pinnacle. Con consenso se usa el mismo valor, pero no cuenta como calibrado (otros
  +0.02). El umbral de un 1X2 o un Más/Menos 2.5 con consenso es siempre 0.08.
* **p mínima:** `sugerencias.valor_p_min` (0.30) rige también los picks y el detalle por partido. Con menos probabilidad no hay valor, aunque
  el EV sea alto, y tampoco entra a «Mejor oportunidad».
* **Selecciones sin mercado propio:** el panel las muestra con `derivada` y `cuota_min_estimada`, y nunca «con valor»: el motor tampoco las
  apuesta. La doble oportunidad sí puede tener valor, porque su p es la suma del 1X2 de mercado.
* **Dónde vive:** `motor/valor.py` (`umbral_efectivo`, `p_suficiente`, `clasificar`, `cuota_minima`). El fútbol no calcula la cuota mínima
  en ningún otro lado.
* **Datos ya guardados:** no se tocan. Las predicciones anteriores conservan su `alpha_calibrado` hasta el siguiente recálculo.

### 2026-12-21 (d) · Motivación del CRS: jornadas de cada liga y solo fase regular

* **Motivo:** un equipo queda «sin objetivos» solo si, con los puntos que faltan por jugar, ya no puede cruzar ninguna frontera de su tabla.
* **Jornadas restantes:** `crs.jornadas` − partidos jugados por cada equipo. Un aplazado sigue contando como pendiente. La cuenta usa el mayor
  número de restantes de la tabla: ante la duda, nada está decidido. Apertura y Clausura son dos torneos y dos tablas.
* **Cuándo no se mide** (componente «no disponible»: sale de la suma y también del máximo con que se normaliza el CRS): la liga no tiene número en `crs.jornadas`; el partido es de
  eliminatoria; alguno de los dos ya completó sus jornadas; o algún equipo aparece con más partidos que jornadas. Lo dice su `detalle`.
* **De dónde sale cada número:** partidos por equipo de la temporada cerrada en las tablas públicas de ESPN, consultadas el 21-12-2026.

| Liga | Equipos | Jornadas | Nota |
|---|---|---|---|
| EPL, LL, SA | 20 | 38 | temporada 2025-26 |
| BR1 | 20 | 38 | temporada 2026, por año calendario |
| L1, POR, BUN | 18 | 34 | temporada 2025-26 (en L1 un partido no se jugó); la promoción de descenso no cuenta |
| ERE | 18 | 34 | temporada 2025-26; la eliminatoria por la Conference League no cuenta |
| MX1 | 18 | 17 | Clausura y Apertura 2026, y el calendario del Clausura 2027 publicado en la prensa; la Liguilla no cuenta |
| MXF | 18 | sin dato | [desde el Apertura 2026](https://www.tudn.com/futbol-femenino/liga-mx-femenil/liga-mx-femenil-revela-su-nuevo-formato-de-competencia-para-el-apertura-2026) son 14 partidos en dos grupos de 9, sin tabla general: la 8.ª posición ya no es una frontera |
| MLS | 30 | sin dato | 34 en 2026, pero 2027 trae un torneo corto; se clasifica por conferencia |
| BEL | 18 | sin dato | fuera del sistema; formato en cambio |

* **Fase de cada partido (`partidos.fase`):** la pone la ingesta mientras el partido no tiene resultado. Manda lo que diga la fuente (ESPN y
  API-Football). Si no la dice, en Liga MX es Liguilla el partido entre dos equipos que ya jugaron sus 17. La tabla cuenta solo `regular`; el
  modelo de goles sigue usando todos los partidos.
* **Datos ya guardados:** no se tocan. Los partidos terminados conservan su fase y las predicciones su CRS. La tabla es por torneo, así que los
  torneos cerrados no entran a ninguna predicción nueva. Si en el torneo en curso quedó una eliminatoria guardada como `regular`, sus equipos
  pasan de las jornadas de la liga y la motivación no se mide. Las predicciones nuevas llevan `crs_version = crs_v2`.

### 2026-12-21 (e) · Lector de boletos: lista cerrada de mercados de 90 minutos

* **Motivo:** la probabilidad de un boleto es la del partido completo (90 minutos). Cada fila debe ser, con certeza, de un mercado que la app calcula.
* **Regla** (`servicios/boleto.py::clasificar`): una fila es `ok` solo si el mercado está en la lista y se entendió todo lo que dice. Lo demás es `no_soportado`, con el texto leído y sin opción de elegirlo a mano.
  `no_reconocido` queda para un mercado de la lista al que le falta un dato.
* **Encabezado y partido ambiguo:** si el nombre del partido trae algo de otro mercado, sus filas no entran. Si hay varios partidos posibles, se sugiere una selección solo cuando se lee igual en todos.
  Si el mercado no entra en ninguno, la fila es `no_soportado` y no se pide elegir partido.
* **Cuota de lo analizado:** `resolver` numera las filas («[fila 2 de 5]») al final de `texto` y la pantalla lo devuelve; con eso `analizar` sabe si la cuota total cubre filas que no recibió. Entonces usa el producto de las
  cuotas incluidas, o no da EV si falta alguna o si quedan varias selecciones de un mismo partido, y lo avisa. Con todas las filas, la cuota total se respeta; si pasa del producto, se avisa.
* **Nombre junto al mercado:** la liga o el partido, separados por un guion, dos puntos o paréntesis, no cambian el mercado. Las copas no están en la lista: en una final, «Ganador - Copa» puede ser el título.
* **Promociones:** «Pago anticipado» cambia cuándo se paga y «Cuota mejorada», sola, no dice el mercado: no entran.
* **Línea 0, 90 o «null»** en un mercado que no lleva línea: se ignora. Un hándicap se reconoce por el nombre del mercado o por cualquier otra línea.
* **Hándicap de línea entera (±1.0):** `analizar` lo rechaza con aviso, igual que los tickets: la casa puede devolver la apuesta.
* **Consecuencia:** más filas fuera del análisis. Un nombre legítimo que falte se agrega a la lista y a la tabla de `tests/test_boleto_normalizar.py`.

### 2026-12-21 (f) · CRS v3: fatiga con el calendario propio y puestos europeos

* **De dónde sale la fatiga:** de los partidos guardados de cada equipo (su liga y las copas que juegan los clubes de esa liga), más lo que haya
  en `calendario_equipos`. La regla no cambia: 20 puntos si el favorito jugó hace menos de 72 h una copa o de visita.
* **Solo cuentan los partidos del propio club.** The Odds API llama igual al club femenil y a los homónimos de otro país. `crs.copas` dice qué
  competiciones juegan los clubes de cada liga: una de la otra rama, o que solo juegan clubes de otras ligas, no cuenta. Una que no está en
  ninguna lista sí cuenta.
* **Solo cuenta lo jugado antes de la predicción.** Los aplazados, los cancelados y la fecha tentativa repetida del mismo partido no cuentan. Si
  el partido está en `partidos` y en `calendario_equipos`, manda el estado de `partidos`. Uno anotado antes de jugarse queda por confirmar hasta
  que una descarga posterior lo vuelva a traer.
* **Descansado no es desconocido:**
  * Hay un partido conocido en las últimas 72 h: la fatiga se mide con él, en cualquier liga. En ese plazo no cabe otro después.
  * No lo hay y se conoce todo lo que jugó en ese plazo: se mide y vale 0.
  * No lo hay y pudo jugar algo que el sistema no trae: **no se mide**. Un 0 supuesto podría quitar un veto.
  * Tiene un partido dentro del plazo que aún no se juega o no está confirmado, o ninguno en los últimos 60 días (`dias_calendario`): no se mide.
* **Cuándo se conoce todo lo que jugó un equipo** (basta una):
  * Se descargó el calendario completo de esos días (`calendario_cobertura`), de una fuente que trae a ese equipo.
  * El sistema sigue todas las copas que esa liga juega en esas fechas, ninguna está apagada, y ningún día del plazo quedó fuera de las revisiones
    de The Odds API. Cuenta como revisión la que terminó sin avisos.
* **Qué ligas tienen el calendario completo** (temporada 2026-27; The Odds API ofrece las competiciones de
  [su lista](https://the-odds-api.com/sports-odds-data/sports-apis.html), consultada el 21-12-2026):

| Liga | ¿Completo? | Por qué |
|---|---|---|
| LL | Sí, salvo febrero, julio y agosto | Se siguen la Copa del Rey y las tres copas de la UEFA. No la [Supercopa de España](https://en.wikipedia.org/wiki/2027_Supercopa_de_Espa%C3%B1a) (2 al 6-feb-2027) ni las previas y supercopas de verano |
| MX1 | Solo octubre, noviembre, enero y agosto | Se sigue la Leagues Cup. The Odds API no ofrece la [Concacaf Champions Cup](https://en.wikipedia.org/wiki/2027_CONCACAF_Champions_Cup) (2-feb al 5-jun-2027), el Campeón de Campeones (julio), la [Campeones Cup](https://en.wikipedia.org/wiki/2026_Campeones_Cup) (septiembre) ni la [Intercontinental](https://en.wikipedia.org/wiki/2026_FIFA_Intercontinental_Cup) (diciembre) |
| EPL | No | FA Cup y Copa de la Liga: The Odds API las ofrece, pero `competiciones_mercado` no las consulta |
| SA | No | Coppa Italia: igual. Supercoppa: no se ofrece |
| L1 | No | Coupe de France: igual. Trophée des Champions: no se ofrece |
| POR | No | Taça de Portugal y Taça da Liga: no se ofrecen |
| BR1 | No | Copa do Brasil y campeonatos estatales: no se ofrecen. Libertadores y Sudamericana sí se siguen |
| MLS | No | U.S. Open Cup, Canadian Championship y Concacaf Champions Cup: no se ofrecen |
| MXF | No | Concacaf W Champions Cup: no se ofrece |
| BUN | No | DFB-Pokal: The Odds API la ofrece, pero `competiciones_mercado` no la consulta |
| ERE | No | KNVB Beker: no se ofrece |

* **La lista se revisa cada temporada:** pasado el 30-jun-2027 (`vigente_hasta`) ninguna liga cuenta como completa hasta ponerla al día. Si una
  copa entra a `competiciones_mercado.patrones`, su liga la cuenta como seguida sin otro cambio.
* **Límites:** un partido de copa que ninguna casa cotiza no entra a `partidos`. Los partidos de la selección no cuentan para el club.
* **Efecto en el total:** cuando la fatiga se mide entra al máximo con que se normaliza. Un favorito que descansó y tiene 60 puntos queda en 60
  de 100 (alerta media); si no se conoce su calendario, en 60 de 80 (75, veto), como antes.
* **Ligas sin xG:** MX1 llega a los 3 componentes que pide el CRS cuando su calendario está completo o hay un partido conocido en las últimas
  72 h; BR1, solo en este último caso. MLS y MXF siguen sin CRS: tampoco se mide su motivación y como mucho tienen 2.
* **Partidos sin CRS** (simulado, 12 temporadas; 12 a 14% de los partidos no tiene favorito y nunca lleva CRS). En las siete ligas con
  tabla, 22% de octubre a noviembre. De febrero a mayo, con MX1 incompleta, alrededor de 35%: por encima de la meta de 30%, que solo se
  alcanza trayendo más copas. BR1 queda en 82% y MLS y MXF en 100%.
* **Un componente que no se mide** sigue saliendo de la suma y del máximo, también para el veto.
* **`factor_credibilidad` se retira:** ningún orden lo usaba. El CRS pesa en el orden por la confianza (ALTA −2, MEDIA −1, BAJA +0.5). La p mostrada
  no cambia.
* **Objetivos de la tabla:** se agregan los puestos de Europa League y Conference League que da la liga por sí sola. Los que dependen de quién
  gane una copa, o de la plaza extra por coeficiente, no se ponen. Tablas de la temporada en curso, consultadas el 21-12-2026:

| Liga | Cortes | Fuente y nota |
|---|---|---|
| EPL | 4, 5 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Premier_League). El 6.º depende de las copas |
| LL | 4, 5, 6 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_La_Liga). El 7.º depende de la Copa del Rey |
| SA | 4, 5, 6 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Serie_A) |
| L1 | 3, 4, 5, 6 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Ligue_1). El 4.º va a la previa de Champions |
| POR | 2, 3, 4, 5 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Primeira_Liga) |
| BUN | 4, 5, 6 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Bundesliga) |
| ERE | 2, 3, 7 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Eredivisie). Del 4.º al 7.º juegan la eliminatoria europea |
| MX1 | 8 | [2026-27](https://en.wikipedia.org/wiki/2026%E2%80%9327_Liga_MX_season). Los 8 primeros van directo a la Liguilla; ya no hay play-in |
| BR1 | 6, sin cambio | [2027](https://en.wikipedia.org/wiki/2027_Campeonato_Brasileiro_S%C3%A9rie_A): la fuente dice 5 plazas en el texto y 6 en la tabla. Por confirmar |

* **Datos ya guardados:** no se tocan. Las predicciones nuevas llevan `crs_version = crs_v3`.

### 2026-12-21 (d) · Una sola cuota mínima en pantalla y cuentas netas listas

* **Motivo:** la tarjeta del Diario, la jugada, la pierna de parlay y el detalle deben pedir la misma cuota a la misma selección, y el número
  mostrado nunca debe pagar menos que el que hace falta.
* **Umbral de tarjetas y piernas de fútbol:** el de la selección que las respalda (`servicios/prediccion.py::p_decision`), no el 4 % base. Lo
  que sale solo de un modelo (primer gol, córners, tarjetas y todo partido sin cuotas) lleva los dos recargos: 8 %. Ninguna mínima baja con
  este cambio. NFL, NBA y tenis conservan el 4 % base.
* **Devolución:** la mínima es `1 + (umbral + p_pierde) / p_gana`. Sin devolución posible es `(1 + umbral) / p`, como antes.
* **Redondeo:** hacia arriba, en decimal y en americano (`momios.py::momio_minimo`): 1.5032 se muestra 1.51 y −198. Lo hace el servidor
  (`cuota_min_mostrar` y `momio_min`); las pantallas solo lo pintan.
* **Detalle (`/dia`):** la cuota justa de una selección sin precio propio sale de la misma probabilidad que el panel; `p_origen` dice cuál es.
* **Impuestos (ADR 0016):** `config/casas.yaml` guarda el perfil `mx_cdmx` y `motor/valor.py` y `motor/bankroll.py` ya tienen las
  cuentas netas; las aplica el cambio del 2026-12-22, el día en que el dueño firmó el ADR.
* **Datos ya guardados:** no se tocan.

### 2026-12-22 · El valor, el stake y la cuota mínima ya descuentan los impuestos

* **Motivo:** se decide con lo que de verdad se cobra (ADR 0016). Con `mx_cdmx` la casa retiene 7 % de todo lo que paga: una cuota de 1.50
  deja 1.395.
* **Qué es neto:** EV, umbral, «con valor», Kelly, stake y cuota mínima en picks, «Qué meter», Diario, detalle, mosaicos y piernas de parlay.
  También el EV de la tabla de la NFL y la cuota mínima de las piernas de NFL, NBA y tenis. Los umbrales no cambian.
* **Qué se ve:** las cuotas siguen siendo las que publica la casa. La cuota mínima es la que hay que buscar ahí: sube 7.5 % (1 / 0.93).
* **Una sola vez:** la cuota mínima de una pierna vale para apostarla sola. En un parlay el impuesto va sobre el pago del boleto completo.
* **Una devolución** regresa lo apostado sin retención. Una cuota que después de impuestos queda en 1 o menos no tiene valor ni stake.
* **Picks abiertos al cambiar:** la tabla no dice con qué cuenta nació un pick, pero su EV guardado solo sale de una. Los registrados en bruto
  se siguen revaluando en bruto, contra el umbral con el que nacieron, hasta su partido. Pasarlos a neto los cerraría casi todos sin que
  hubiera cambiado ni el precio ni la probabilidad. Su stake no cambia.
* **Medir por separado:** la huella que guarda cada pick (`config_hash`) incluye la base y la tasa del perfil; la del modelo no.
* **Siguen antes de impuestos:** el EV y el stake del Ticket V3. Lo dicen la pantalla y el resumen del día; las respuestas de `/parlays`,
  `/tickets` y `/panel` traen esos números sin avisarlo. Sus umbrales están prerregistrados y no se pueden mover sin su propio cambio. También siguen en bruto las soñadoras, los boletos leídos, la ganancia de los parlays, la liquidación y el
  backtest.
* **`config/casas.yaml` estricto:** una clave repetida o un perfil con nombre que no es texto detienen la carga y dicen cuál es.
* **EV sospechoso:** mide cuánto se aleja la cuota de la probabilidad, para dudar del dato. Se compara sin impuestos, como antes.
* **Datos ya guardados:** no se tocan.

### 2026-12-22 (b) · La configuración se valida al cargar, con topes de dinero escritos

* **Qué hace:** `config.py` compara `config/config.yaml` y `config/v3_umbrales.yaml` con un esquema (`ESQUEMA`, `ESQUEMA_V3`): claves, tipos y
  rangos. Si algo no cuadra no carga, y el mensaje trae todas las fallas juntas: archivo, clave y qué hacer.
* **Detiene la carga:** una clave desconocida o repetida, una que se usa y falta, un tipo o un rango imposible, un decimal con coma.
* **No la detiene:** que falte una clave que ningún código lee. Esas claves se siguen aceptando hasta que se borren.
* **Política de topes** (invariantes 4, 5 y 10). El archivo puede ser más prudente, nunca pasarse:

| Qué | Tope |
|---|---|
| Fracción de Kelly en simples / en parlays (también en modo Beta) | 0.25 / 0.10 |
| Stake máximo por simple / por parlay (también las soñadoras) | 2u / 0.5u |
| Exposición diaria | 5u |
| 1u, como parte de la banca | 5 % |
| Casas para el consenso, en los dos archivos | 3 o más |
| Recargo del umbral sin la casa de referencia | 0.02 o más |
| Reserva de cada proveedor | hasta 30 % de su plan |

* **Cómo se cambia un tope:** primero aquí, con su motivo, y después en `config.py` y `tests/test_config.py`.
* **Casas:** la de ejecución y las listas de casas se pasan a minúsculas al cargar.
* **Ningún valor cambió:** lo cargado y su huella son los mismos que antes.
* **Datos ya guardados:** no se tocan.

### 2026-12-22 (c) · Los parlays muestran lo que de verdad se cobra

* **Motivo:** la pantalla llamaba «Ganancia» al monto por el momio justo (1 / p). Eso es más de lo que paga la casa, e incluía la entrada.
* **Qué se ve ahora en cada boleto:** el momio justo, rotulado «no es lo que paga tu casa»; el mínimo que debe pagar el boleto completo; y un
  campo para escribir el momio que da la casa, en decimal o americano. Con ese momio sale la ganancia neta: lo que se cobra menos la entrada.
  100 a 4.00 son 272, no 300. Sin ese momio no hay ganancia. Cambia lo que dice la primera entrada del 2026-12-22: la de los parlays ya no va en bruto.
* **El mínimo del boleto** es el equilibrio: con esa cuota se recupera lo apostado después de impuestos (EV neto 0). No lleva margen de ventaja.
  Cada pierna conserva su «mete si paga ≥», que vale para apostarla sola.
* **Una sola retención**, sobre el pago del boleto (`motor/valor.py`). Sin impuestos, lo justo, lo cobrado y el mínimo son el mismo número.
* **La pantalla no calcula:** los números por unidad llegan de `/parlays_usuario/{fecha}` y de `/pago_boleto`; solo multiplica por el monto.
* **Un «300» sin signo no se acepta:** puede ser +300 (paga 4.00) o 300.00. Se pide escribirlo completo.
* **Títulos:** «Boleto seguro» pasa a «Boleto más probable». Están en `servicios/parlays_usuario.py`; `config.yaml` no los trae.
* **Aviso arriba:** sale cuando ningún boleto recupera lo apostado ni a su momio justo. Con 7 % sobre el pago, siempre.
* **Datos ya guardados:** no se tocan. `parlays_registro` no guarda momio, monto ni ganancia, y ninguna pantalla lo lee: siempre se ve lo recién
  armado. Las filas viejas conservan el título con el que se guardaron.

### 2026-12-22 (d) · Los partidos de «solo mercado» no se quedan sin resultado

* **Problema:** cuando una competición cierra una fase, The Odds API deja de listarla y ya no se pedían sus marcadores: su última jornada se quedaba
  «programado» y no entraba al Dashboard.
* **The Odds API (`/scores`):** se consulta toda competición con partidos jugados sin marcador de los últimos 3 días, esté listada o no. Lo más
  viejo no se consulta ahí: `/scores` no lo trae.
* **ESPN (gratis):** en «solo mercado» mira hasta `calendario_espn.dias_atras_solo_mercado` (14) días atrás, y solo hasta el pendiente más viejo.
* **Créditos:** 2 más por actualización de cuotas y por competición no listada, a lo más 3 días y solo mientras tenga pendientes. El tope sigue en
  `max_creditos_resultados` por actualización, y ahora cuenta también las consultas que fallan.
* **Lo que no tiene fuente se ve:** la etapa de cuotas trae `mercado.resultados` (guardados, pendientes, sin consultar, errores) y un aviso; `/estado`
  avisa de los partidos con más de un día de jugados y sin resultado, de todas las ligas activas.
* **Datos ya guardados:** `scripts/cerrar_pendientes_solo_mercado.py`, una vez (docs/operacion.md, sección 16).

### 2026-12-22 (e) · «Analizar mi boleto» usa la p de decisión, después de impuestos

* **Motivo:** el análisis daba EV y stake con las probabilidades del modelo solo, y la misma pantalla mostraba otra para cada selección.
  Ahora las dos son la del Diario (`prediccion.p_decision`).
* **Cómo:** cada partido entra al motor de dependencia con las λ del mercado. Si las cuotas no ajustan a una matriz, la conjunta se lleva al
  nivel de `p_adj`. Dos selecciones del mismo partido suman celdas de la matriz del mercado. Si las casas no dan para saber la probabilidad,
  el partido no entra y se avisa: la del modelo no la sustituye.
* **Selecciones nacionales:** con modelo propio, la p es la mezcla que ya usa el Diario, y la nota del partido lleva su mismo rótulo. Dos
  selecciones, o una línea 0.5 / 4.5, mezclan con ese mismo α las celdas de las dos matrices. Con α = 0 la nota dice que es la de las casas.
* **Dinero:** EV, cuota mínima y stake descuentan los impuestos una vez, sobre el pago del boleto. La cuota justa de cada selección no.
* **Stake de referencia:** solo con el boleto completo, matriz de mercado en todos sus partidos y EV pesimista mayor que
  `umbral_ev_cons_ticket`. Si no, es 0 y se dice por qué (`stake_motivo`). Con α = 0 casi siempre dirá «sin ventaja medible».
* **Pantalla:** «Efecto dependencia» se muestra solo si algún σ compartido es mayor que 0. La conservadora se rotula «escenario pesimista, no
  validado».
* **Claves retiradas:** `valor.umbral_edge_sgp` y `valor.umbral_edge_sgp_sin_mercado`. No las leía ninguna ruta de la app. Un `config.yaml`
  que aún las traiga no carga y el mensaje dice cuáles son. Eran también el techo de `valor.umbral_edge`; ahora lo pone el esquema: 0.12.
* **Huella:** al quitar esas claves cambia el `config_hash` de los picks y versiones nuevos, aunque ninguna regla de los picks cambió.
* **Datos ya guardados:** no se tocan; el análisis no se guarda.

### 2026-12-22 (f) · Un nombre de equipo se une solo si es idéntico o está en la tabla

* **Motivo:** se aceptaban como el mismo club un nombre que contiene a otro («Villanueva Atletico» y «Villanueva») o que se le parece mucho.
  Así se juntan clubes distintos, y fundir dos equipos no se puede deshacer. Un pendiente de más se resuelve con un toque.
* **Se une solo:** la tabla `config/alias_equipos.yaml` y el nombre idéntico (sin acentos ni siglas como «FC»). Lo demás va a «Nombres por
  revisar», con una sugerencia cuando las palabras y el parecido señalan al mismo equipo.
* **Rama:** en toda competición femenil el sufijo «Femenil» se pone antes de buscar. Un nombre femenil no se une con un club varonil ni a mano.
* **País:** un equipo de una competición «solo mercado» es el de una liga solo si es de un país que la juega. La lista está en
  `ingesta/competiciones.py` (`PAISES_CLUBES`); una competición que falta en ella crea equipos propios. Al agregar una liga o una copa hay que
  revisarla.
* **Pendientes:** `veces` sube una por corrida, no por partido. Un nombre que ya tiene equipo en una copa, pero no en la liga, se queda en la lista.
* **`normalizacion` en `config.yaml` ya no tiene efecto.** Se queda porque quitarla cambia la huella de reglas que guarda cada pick, y las reglas de
  decisión no cambiaron. Se quita junto con el próximo cambio de reglas.
* **Alias a mano:** se rechaza si otro equipo ya se llama así o ya lo tiene en cualquier fuente.
* **Datos ya guardados:** no se tocan ni los equipos ya fundidos ni los alias existentes hacia un club de liga. Los nombres que antes se unían por
  parecido y todavía no tienen alias (por ejemplo, los de un ascendido) pasan a la lista la primera vez que se ven.

### 2026-12-22 (g) · Un partido que ya empezó no es previa

* **Problema:** las fuentes tardan en cambiar el estado de un partido. Mientras seguía `programado`, sus precios en vivo se guardaban como cuota
  vigente y el Diario lo recomendaba.
* **Regla única (`repositorio.py::ya_empezo`):** decide la hora que hoy tiene el partido. Uno que se retrasó vuelve a ser previa en cuanto se guarda su
  nueva hora.
* **Qué cambia:** el Diario lo muestra «EN JUEGO» y lo saca de «Mejores», «Con valor», «Rompen parlays» y los parlays; el detalle no le da cuota vigente.
* **La hora del recálculo** es la de cuando empieza, no la del arranque de la corrida. Por eso el Ticket V3 ya usa las cuotas bajadas en esa misma corrida.
* **Créditos:** los mismos. Las consultas no cambian; los precios que no se guardan se cuentan en `en_vivo`.
* **Datos ya guardados:** no se tocan. La lectura ignora las cuotas capturadas después del inicio.

### 2026-12-22 (h) · Toda clave de configuración se usa, y toda clave que se usa está en el archivo

* **Motivo:** había claves que se podían cambiar sin que pasara nada, y valores que solo estaban escritos en el código.
* **Se borraron** las claves que nadie leía. De `config.yaml`: `parlays`, `bankroll.kelly_fraccion_parlay`, `bankroll.stake_max_parlay_u`,
  `bankroll.banca_inicial`, `operacion.criterio_go`, `nfl.dias`, `crs.copas.europeas` y, en `fuentes`, los `plan`, `football_data`,
  `football_data_org` y `thesportsdb`. También `normalizacion`, que la entrada (f) dejó sin efecto.
  De `v3_umbrales.yaml`: las de `docs/v3_umbrales_prerregistro.md` §2.16, `devig_c1`,
  `bankroll.kelly_fraccion_simple`, `calibracion_tickets.calibrado_con` y dos notas de `cerebro2.consenso_mercado`.
* **Se crearon**, con el valor que el código ya usaba: `parlays_usuario.boletos` y `boleto_piernas`, `calibracion_tickets.sigma_g` y
  `sigma_liga`, y la sección `incertidumbre`.
* **La banca, en un solo lugar cada regla:** la unidad, en `config.yaml` (V3 la toma de ahí); el Kelly y el tope de los parlays, en
  `v3_umbrales.yaml`. La copia en el otro archivo no carga.
* **Dos candados más al cargar:** `dependencia.ic` lleva dos números, el menor primero, y `dependencia.percentil_conservador` no pasa de 0.5.
* **Ningún valor efectivo cambia.** Se comparó, lectura por lectura, lo que recibe el código antes y después.
* **Huella:** al cambiar las claves cambia el `config_hash` de los picks y versiones nuevos, aunque las reglas son las mismas.
* **Un archivo viejo no carga** y el mensaje dice qué claves sobran.
* **Datos ya guardados:** no se tocan.

### 2026-12-22 (i) · Cada parlay guarda con qué umbral se auditó

* **Motivo:** `parlays_registro` decía si Cerebro 2 confirmó una pierna, pero no con qué umbral. Al mover uno no se podía saber qué parlays se
  armaron con el anterior.
* **Qué se agrega a cada pierna** (columna `piernas`, sin migración): `casas_c2`, las casas del consenso contra el que se comparó (`p_c2` ya
  estaba), y `auditor`: su versión, `aviso_pp`, `veto_pp`, `frescura_aviso_h` y `config`, la huella de `parlays_usuario.cerebro2` más
  `cerebro2.consenso_mercado`. Una pierna sin auditar (NBA, NFL, tenis, o Cerebro 2 apagado) lleva `auditor` vacío.
* **No cambia** qué piernas entran, sus probabilidades ni la firma. El mismo parlay visto otra vez en el día no se repite: queda el rastro de la
  primera vez.
* **Las piernas vetadas siguen sin guardarse:** se registra lo que se mostró.
* **Umbrales con prueba:** `tests/test_umbrales.py` compara U1–U11 con `docs/v3_umbrales_prerregistro.md` y prueba cada corte por los dos lados.
  Cambiar un umbral pide cambiar el documento, el YAML y la prueba en el mismo commit.
* **Datos ya guardados:** no se tocan. A las filas anteriores les faltan esas dos claves.

### 2026-12-22 (j) · La base también comprueba la hora de lo que se guarda

* **Motivo:** hasta ahora solo el código cuidaba que nada se decidiera con información posterior. Un error futuro se guardaría sin que nadie lo note.
* **Qué comprueba:** cada predicción guarda qué captura de cuotas usó (`lote_cuotas`) y no puede ser anterior a ella. Un pick coincide con su cuota y su
  predicción, y su cuota es de antes del partido. Un cierre se captura a más tardar un minuto después del inicio.
* **`escrita_en`** es la hora del servidor al escribir la predicción, diga lo que diga la app. En las que ya estaban queda vacía: así se distinguen.
* **Si la base rechaza algo,** se pierde solo esa fila y se avisa; la corrida termina y guarda lo demás.
* **El recálculo usa las cuotas que había al empezar.** Una que llega mientras corre entra en el siguiente.
* **Captura a mano:** la cuota de un partido que ya empezó no se guarda, y la pantalla dice por qué. Las jugadas de córners y jugadores tampoco
  proponen partidos empezados, y la combinada de un partido empezado no se calcula.
* **Datos ya guardados:** no se tocan ni se revisan.
* **Para quitarla:** otra migración que borre los tres triggers (`trg_cuotas_cierre`, `trg_predicciones_defensa` y `trg_picks_coherencia`).

### 2026-12-22 (k) · Un alias de equipo puede valer solo en una liga

* **Problema:** cada fuente tenía un solo equipo por nombre. «Santos» es Santos Laguna en la Liga MX y otro club en Brasil, y cada liga
  le cambiaba el alias a la otra en su turno.
* **Regla:** si la fuente ya llama así a un club de otro país, se guarda otro alias que vale solo en esta liga, para todas las fuentes. El de la otra
  liga no cambia. Si aquí nadie se llama así, va a «Nombres por revisar», y lo que decide la persona también vale solo en esta liga.
* **Migración 028:** agrega `equipo_alias.liga_id`. Los alias que ya hay quedan igual. La llave (fuente, nombre) se conserva porque la versión
  anterior de la app la nombra al guardar; así se puede volver a ella con la migración puesta. Si encuentra alias repetidos, no cambia nada y dice
  cuáles son.
* **Fundir dos equipos no pierde filas.** Las tablas de ESPN (`equipos_espn` y `plantilla_jugadores`) se borraban con el duplicado; ahora pasan al otro
  equipo. Lo que el otro ya tiene se queda en el duplicado, que entonces no se borra.
* **Resolver un nombre a mano** también funde el duplicado que había creado una copa, si consta que es el mismo club: así la copa conserva su
  partido y la corrida siguiente no crea otro. Mientras haya una actualización en curso responde que se intente más tarde.
* **Tabla:** en la Liga MX, «Santos» es Santos Laguna. El Mundial de Clubes entra a `PAISES_CLUBES`.
* **Datos ya guardados:** un partido que ya está repetido en una copa se queda así, porque sus cuotas y predicciones no se mueven. Un alias que hoy
  apunta al club de otro país se queda para esa otra liga; la liga afectada recibe el suyo en la corrida siguiente, o lo pide en «Nombres por
  revisar».

### 2026-12-22 (l) · La incertidumbre de los tickets ensancha, no mueve la probabilidad (en sombra)

* **Problema:** la probabilidad media de una pierna cambiaba solo por agregarle incertidumbre a sus λ: subía si era poco probable y bajaba si era
  muy probable. En la conjunta esa diferencia se multiplicaba y salía rotulada como dependencia, aunque no hubiera ningún factor compartido.
* **Nada de lo que se ve cambia al desplegar.** Tickets, stakes, orden, boletos y soñadoras salen del cálculo de siempre (`motor/dependencia.py`). La
  versión nueva (`motor/dependencia_v2.py`) se calcula al lado y se guarda en `payload.sombra_ancho` de cada decisión de tickets; boletos y soñadoras,
  que no se guardan, dejan una línea en el log. Cómo se compara y se activa: `operacion.md` §19.
* **Construcción:** la p queda en la mediana de los sorteos y el ancho crece con cada τ. Así, con menos historial la cota conservadora baja o queda
  igual, y nunca pasa de la p. Centrar los sorteos en su media no lo cumple: con p alta y mucho ancho, el cuantil 0.25 sube. La media sale aparte: sin
  factores compartidos (σ = 0, como hoy) es el producto exacto de las piernas. Con τ = 0 todo da lo de hoy.
* **Qué cambiará al activarla:** la conjunta deja de moverse por la incertidumbre, `lift` se separa en incertidumbre y dependencia (en pantalla, solo la
  segunda), una candidata con menos historial que `dependencia.peso_min` se omite, y el ajuste por log-loss deja de fijar `c`.
* **Efecto en el dinero:** con la configuración del repo y un calibrador `oos_real`, el modo Beta deja el ticket `SIN_TOPE`, promovible y con stake; solo
  un aviso del auditor lo baja a «con reservas». Por eso la cota no se cambia sin comparar antes. Los picks y las simples no usan este cálculo.
* **El ancho (`c`)** nuevo se elige por cobertura contra el cierre sin margen, no con el log-loss de la media, que no lo puede ver, y esa cobertura
  decide si la versión sirve. Se guarda como fila nueva con `calibrado_con = no_calibrado` y su resultado en `resultado_json.en_sombra`: el código
  anterior no la carga si se regresa a él, y la copia a Render solo la lleva con `--sombra`.
* **Datos ya guardados:** no se tocan. Cada decisión conserva la versión con la que se calculó.

### 2026-12-22 (m) · Las cuotas de cierre como servicio

* **Motivo:** el proceso de cierre terminaba con un fallo de conexión y nadie lo volvía a lanzar. Además guardaba toda la vuelta junta al final, con la
  hora en que empezó, y durante un despliegue los dos contenedores consultaban los mismos partidos.
* **Uno a la vez:** cada vuelta corre bajo su candado (727120). Con dos contenedores la hace el que lo tenga; si su sesión muere, lo toma el otro.
* **Cada cierre por separado:** se reclama, se consulta y se guarda, sin transacción abierta mientras contesta el proveedor. El intento se cuenta al
  reclamar. Si el proceso muere ahí, otra vuelta retoma el cierre pasado un minuto, y nunca se consulta más de `cierre.reintentos` veces. La marca del
  reclamo usa columnas que ya existían (`intentos`, `ultimo_error` y `actualizado_en`): no lleva migración.
* **La hora del sello es la de su propia respuesta.** Una que llega más de un minuto después del inicio no se guarda; las demás sí.
* **Proveedor con errores:** tras dos seguidos se corta la vuelta y los que faltan esperan a la siguiente, sin perder un intento. Así una falla de menos
  de un minuto ya no lo pausa 15 minutos. Si dura más, la pausa sigue igual (invariante 9) y esos cierres se pierden.
* **`cierre.reintentos` sigue en 3.** Corrige lo que decía la entrada del 2026-12-21: con respuestas vacías, un cuarto intento sí consultaría.
* **Quién lo relanza:** `scripts/arranque_nube.sh`, a los 10 s, y dice con qué código terminó. Si dura menos de un minuto una y otra vez, la espera se
  duplica hasta 160 s.
* **Al apagarse el contenedor**, el guion avisa a los dos procesos y los espera. El de cierre termina el partido que va a la mitad. Los dos vacían su
  cola de llamadas sin anotar; lo que el de cierre no pueda guardar queda en el registro del servidor.
* **Datos ya guardados:** no se tocan.

### 2026-12-22 (n) · Límites de espera, y responder después de confirmar

* **Motivo:** una consulta atorada o un dato ocupado dejaban a la persona esperando sin fin, y una llamada a un proveedor podía durar lo que él
  quisiera.
* **En la app:** una consulta dura a lo más 120 s y espera a lo más 10 s un dato que otro está cambiando (`db.limites` en `config/config.yaml`).
  Al pasarse responde 503 con el motivo y qué hacer. Son márgenes amplios a propósito: se ajustan con lo que se vea en producción.
* **Los trabajos no llevan ese límite.** El reajuste calibra varios minutos dentro de una transacción; cortarlo lo rompería.
* **La respuesta sale con el cambio ya guardado.** Si guardar falla, la persona ve el error.
* **Cuotas:** el id que el proveedor da a cada partido se fija al terminar de consultar. Si el partido está ocupado, se fija en la siguiente corrida;
  sus cuotas se guardan igual.
* **Proveedores:** cada llamada tiene un plazo total, con sus intentos y esperas. Sin pedir otro son cuatro veces el límite de cada lectura
  (80 s con el de 20 s): caben todos los intentos de antes.

### 2026-12-22 (o) · Lo que acompaña a una predicción también lleva fecha

* **Problema:** los córners y tarjetas del Diario se calculaban al abrirlo. Al ver un día pasado, el modelo ya conocía ese partido y hasta su árbitro. La
  forma contaba el propio resultado, de las bajas solo quedaba la última lista y lo cargado a mano valía para cualquier partido con esos dos equipos.
* **Córners y tarjetas:** cada recálculo registra en `mercados_extra_registro` lo que el Diario va a mostrar (línea, lado y probabilidad). Solo agrega
  fila si algo cambió, y no cambia después. El Diario lee lo registrado; un partido empezado nunca se vuelve a calcular. El árbitro ya no entra en el
  partido que se predice, porque la fuente lo publica con el resultado; sigue sirviendo para ajustar el modelo con los partidos jugados.
* **Volumen y tiempo**, medidos con cinco ligas de 20 equipos y cuatro corridas al día: unas 21 filas por día en promedio, 40 el día que más, y menos
  de un segundo por recálculo.
* **No evaluables:** los córners y tarjetas mostrados antes de aplicar la migración 029 no quedaron registrados. No se rehacen ni se cuentan como
  aciertos: esos días el Diario ya no los trae.
* **Bajas:** una baja que cambia o desaparece se retira, no se borra, y se puede leer la lista de cualquier hora. Lo que llega con el partido empezado no
  se guarda. De antes de la migración solo queda la última lista de cada partido.
* **Lo cargado a mano** (`config/bajas.yaml`, `config/motivacion.yaml`) exige `fecha`, el día del partido en México. Con la de otro día, no se
  aplica. Una entrada vale completa o no vale: si le falta la fecha, está repetida o trae algo que la app no reconoce, se descarta solo ella; si el
  archivo entero no se puede leer, no existe o está vacío, se descarta el archivo. En los dos casos la app dice en Datos cuál archivo, cuál entrada y
  por qué, y la corrida sigue. Un archivo con `partidos:` y nada debajo está bien.
* **Topes de esos dos archivos:** hasta 32 KB (unos 60 partidos) y 20 niveles; el que se pasa no se lee y se avisa. Cada dato se escribe completo: una
  entrada que repite otro con `*` se descarta. El aviso nombra las primeras 5 entradas y dice cuántas más hay. Los espacios duros y los caracteres
  invisibles que se pegan desde una página se limpian solos.
* **Para quitarla:** la versión anterior de la app funciona con la base ya migrada. Ve solo las bajas vigentes y no toca el registro.

### 2026-12-22 (p) · Corrección única de los equipos ya guardados

* **Problema:** las reglas de nombres de (f) y (k) valen para lo que llega. Lo que ya estaba guardado seguía mal: clubes de la Liga MX Femenil
  repartidos en varios equipos, la Champions femenil con los clubes varoniles, y clubes repetidos entre su liga y una competición «solo mercado».
* **Solución:** `scripts/corregir_catalogo.py`, que se corre una vez en cada base. Sin `--aplicar` solo muestra la lista. Para guardarla hay que darle
  la huella de esa lista: si cambió algo desde que se leyó, no guarda nada.
* **Es un guion y no una migración** porque una fusión no se deshace: la lista la aprueba una persona. Va por nombre y liga, no por id, y así sirve en
  cualquier copia de la base; de paso hace lo que la migración 015 solo hizo en una.
* **La lista de clubes es explícita** y está en el guion. No va en `config/alias_equipos.yaml`, porque la app funde sola al arrancar lo que dice esa
  tabla, y eso sería antes de aprobar la lista.
* **Lo que no cambia:** cuotas, predicciones, picks, boletos y parámetros de los modelos. Cada partido conserva su id, su localía y su marcador. Un
  equipo fundido con parámetros se queda vacío. Los ids no se listan aquí: quedan en la bitácora (`acciones_admin`, acción `corregir_catalogo`), con los
  equipos que tenía cada partido, y cambian de una base a otra.
* **Lo que no cuadra no se toca:** un partido que ya está repetido, o dos equipos que jugaron a la vez. Si un club tiene dos partidos casi juntos en
  la Champions femenil, uno es de otro club y la base no dice cuál: el guion lo pregunta y se le contesta con `--es-de`.
* **Una respuesta equivocada se corrige con el mismo guion.** Los `--es-de` de una orden se miran juntos: cada club se revisa con los partidos que
  tendría al final, y así dos pueden intercambiarse. Lo contestado queda en la bitácora y se vuelve a mostrar en cada corrida.
* **América Mineiro es America MG.** Lo que no se une es con Atlético-MG, a quien se parece más por el nombre.
* **ESPN ya da los resultados de la Champions femenil** (`uefa.wchampions`). Se puede activar antes o después del guion: ESPN no crea partidos, y sus
  nombres llevan «Femenil» antes de buscarse, así que no encuentran a un club varonil.
* **Tabla de nombres de la Femenil:** dos canónicos no eran el nombre de ningún equipo (Guadalajara y Pumas). Ahora sí, y una prueba lo cuida.

### 2026-12-22 (q) · La agenda del automático no se atasca ni repite lo que cuesta

* **Motivo:** si el contenedor moría a media corrida, la fila seguía «en curso» y no empezaba otra en tres horas. Una completa en error se repetía cada
  minuto, y una a medias no se repetía en todo el día. Por la mañana se consultaban las cuotas dos veces seguidas, y la calibración semanal dejaba
  esperando una hora a las cuotas y las previas.
* **Corridas sin proceso:** cada vuelta cierra las que llevan más de 2 minutos sin nadie que tenga su candado, y relanza la completa donde iba. Lo mismo
  si se cae la base: cuando vuelve, la corrida deja de estorbar en 2 o 3 minutos. `GET /estado` ya no escribe: solo las cuenta.
* **Reintentos:** 15 minutos después de terminar, hasta 3 al día, y solo lo que falló (`auto.reintento_min`, `auto.reintentos_max`).
* **Créditos:** no se repite antes de su turno nada que ya los pudo gastar: ni la consulta general de cuotas, ni la NFL, ni el tenis. La excepción es la
  consulta que murió con su proceso, que no guardó nada: se repite una vez.
* **Calibración semanal:** a las 02:00 (`auto.semanal_hora`), sola, cada 7 días de calendario. Antes caía al octavo día, porque contaba desde que terminó
  la anterior. Con el botón «Actualizar datos» se hace como siempre, si ya toca.
* **El botón dice la verdad:** contesta 202 cuando la corrida ya empezó, y 409 si hay otra. Antes podía contestar 202 y dejar una corrida en error.
* **Datos ya guardados:** no se tocan, y no lleva migración: la fila nace con el candado tomado, así que no puede haber dos.

### 2026-12-22 (r) · La app pinta el dinero, no lo calcula

* **Qué cambia:** las cuotas justas de córners, jugadores, NBA, NFL y tenis, y el momio americano de tenis, las calcula el servidor. La app solo
  multiplica el monto que escribe la persona por lo que se cobra o se gana por unidad.
* **Los números son los mismos.** El momio americano redondea al más cercano y, a la mitad exacta, al de mayor número, como ya lo hacía la app.
* **Un cambio de redondeo:** las dos cuotas mínimas de «Analizar mi boleto» se leen redondeadas hacia arriba, como en las demás pantallas. Con 51.09 %
  el mínimo es 2.1047: se leía 2.10, que ya pierde, y ahora 2.11.
* **La API solo agrega campos.** Una app anterior funciona igual con el servidor nuevo. Una nueva con el servidor anterior muestra «—» en esas cuotas
  hasta que termina el despliegue.
* **En pantalla:** un monto negativo se lee «-$6.07» y el ejemplo del momio cabe completo en un celular de 375 px. La nota de córners y tarjetas ya no
  menciona al árbitro, que no entra en el partido que se predice.

### 2026-12-23 (a) · La app avisa si uno de sus procesos deja de trabajar

* **Motivo:** si el proceso de cierre o el hilo automático se quedaban atorados, nadie se enteraba hasta que faltaban cuotas. Tampoco se veía cuánta
  memoria ni cuánta base se está usando.
* **Una tabla y no solo una consulta:** el hilo automático puede pasar horas sin nada que hacer, y eso no deja filas atrasadas que contar. Por eso cada
  proceso reescribe su fila de `latidos`. Los cierres atrasados se cuentan además, porque un proceso puede dar señal y no estar tomando cuotas.
* **Sin falsas alarmas:** el margen es por proceso, y mayor si la última señal dice que va a la mitad de una etapa. Un aviso que suena sin motivo deja
  de leerse.
* **Solo avisa:** la sonda que mira Render sigue sin consultar nada. Reiniciar la app por un aviso podría dejarla reiniciándose sin fin.
* **Costo medido:** unos 3,500 latidos al día, de 0.1 ms cada uno en la base de pruebas; la tabla no pasa de 32 kB. Leer la memoria y el tamaño de la
  base suma menos de 1 ms a `/estado`.
* **El tamaño de la base no tiene aviso:** el espacio contratado no está en el repositorio. Con ese dato se le puede poner un tope.
* **La última actualización completa** se muestra etapa por etapa: antes, la calibración semanal o un reintento de una sola etapa parecían la completa.

### 2026-12-23 (b) · Cada porcentaje dice de dónde sale

* **Origen:** cada probabilidad de fútbol llega con `origen` y `origen_texto`: mercado, derivada del mercado o modelo propio, y cuánto pesa cada uno. Si
  faltó Pinnacle, dice que es un consenso.
* **Ninguna probabilidad cambia.** Los factores de club decían el efecto entero y se aplicaba una fracción: ahora dicen el aplicado. Las predicciones ya
  guardadas conservan su texto.
* **Parlays:** la comparación con varias casas se llama así, «mismo mercado». Una jugada que las casas no cotizan ya no sale «confirmada», sino
  «derivada»; el veto y las reservas no cambian. El registro distingue la regla nueva por su versión (`cerebro2-parlays-v2`).
* **Confianza:** en pantalla es «DATOS x/10» y «Muy probable» sustituye a «Segura». En «solo mercado» ya no depende del historial de los equipos, que no
  entra en esa probabilidad: por eso pueden entrar a los parlays partidos que antes quedaban fuera. También puede quedar fuera alguno que antes entraba
  porque el modelo conocía a sus equipos: sin Pinnacle, la confianza de «solo mercado» es ahora 3.8 y, si faltan titulares habituales, baja 0.5 o 1. Con
  3.3 o 2.8 no llega al mínimo de los parlays (3.5). Con Pinnacle es 5.0 y las bajas no bastan para dejarlo fuera.
* **Otros deportes y boleto leído:** NFL, NBA y tenis lo dicen en cada partido, y «Analizar mi boleto» en cada pierna y en cada cambio que propone. Los
  pies que describían una sola mezcla para toda la lista se quitan: hay partidos con solo el modelo, con solo el mercado o con el momio de otra casa.
* **Dashboard y Datos:** se quitan «vs ayer» y «días aprendiendo», que eran azar de un día a otro, y «calibrado: sí» cambia por el peso del modelo propio.
* **Ticket V3:** dice de dónde sale su probabilidad según la predicción con la que se armó, también en los ya guardados. Si esa predicción no está, dice que
  no quedó guardado.
* **Avisos de las actualizaciones:** `/estado` trae en `avisos_24h` los distintos del último día, con su etapa, en cuántas corridas salieron y la hora de la
  última vez. Antes solo se veían los de la última corrida, y hay decenas al día.
* **La API solo agrega campos** y un valor de estado; una app anterior sigue mostrando números correctos.

### 2026-12-23 (c) · Datos históricos: la hora que se perdía y las ligas sin partidos recientes

* **Hora repetida:** los partidos de la hora que se repite al terminar el horario de verano británico (la noche del sábado en América) se descartaban.
  Ahora se guardan con la segunda de las dos horas. Los que faltan entran con la siguiente carga del histórico (`scripts/cargar_historico.py`).
* **Fechas con el año primero** se leen como tales. Hoy el archivo no las trae.
* **La consulta diaria del CSV usa las reglas de la carga del histórico** (`ingesta/reglas_csv.py`): sin marcadores imposibles, filas repetidas ni
  mercados incompletos o con un margen imposible. Lo descartado queda en el registro.
* **Casas de 2026/27:** se leen cuatro más (Betfred, BetVictor, Paddy Power y Sky Bet), porque de las anteriores solo quedan dos. No son elegibles para
  el consenso de Cerebro 2. Los nombres de los prefijos, también el de `BW`, están por confirmar en `notes.txt`.
* **Liga sin base suficiente:** el total de partidos guardados no dice si son recientes. La Liga MX Femenil tiene más de mil y casi ninguno en el
  último año. Una liga entra al modelo si en los últimos 12 meses jugó al menos 15 partidos por equipo (`modelo.densidad_min`). Una temporada completa
  da de 29 a 38 y la Femenil tiene unos 2: 15 es la mitad de una temporada y no lo eligió ninguna rejilla.
* **Qué se ve:** esa liga deja de tener predicciones nuevas y la cobertura por liga dice por qué. No se reintenta su histórico cada día.

### 2026-12-23 (d) · «Al día» quiere decir que llegaron datos

* **Frescura:** una consulta que terminó bien sin traer cuotas ya no cuenta como reciente, y una liga caída ya no pone «Cuotas vencidas» a todas: la alerta
  dice cuál falló, y también nombra a las copas que no contestaron. La previa de un partido solo pide lo suyo, así que tampoco renueva la general. Si ya no
  quedaba ningún partido por empezar, no hay alerta hasta que toca la siguiente consulta; cuenta la hora del partido, no su estado.
* **Sin cuotas nuevas no se recalcula** en «solo cuotas» ni en la previa: saldrían las mismas predicciones otra vez. Las guardadas siguen a la vista. Si la
  consulta salió bien y no quedaba nada por empezar, sí: es lo que retira un ticket ya jugado.
* **El último día entra completo:** las cuotas se pedían hasta las 18:00 de la Ciudad de México y los partidos de esa noche quedaban fuera.
  Una liga cuesta lo mismo. Una copa cuyo único partido cae después de esa hora del último día se consulta un día antes que hasta hoy: 2 créditos más por
  consulta general.
* **Cada tarjeta dice de cuándo son sus cuotas.** El ámbar usa el mismo límite con el que un pick deja de usar su cuota.
* **Predicción anterior:** si el último recálculo no pudo con un partido, su tarjeta y su detalle lo dicen y no recomiendan nada. Tampoco entra
  a los parlays, al Ticket V3, a las soñadoras ni a las combinadas. En «Analizar mi boleto» se ve con su cuota y el motivo, y el cálculo es del resto. Es una
  sola regla para todos: `repo.con_prediccion_vieja`.
* **Límites por fuente** en `frescura.umbral_min`: 26 horas para resultados y lesiones, que van una vez al día, y 375 minutos para las cuotas:
  la consulta general más espaciada es cada 6 horas, más lo que tarda en repetirse una que falló. Con 60 la alerta salía varias horas al día aunque nada
  estuviera mal. El límite con el que un pick deja de usar su cuota sigue en 60.
* **La API solo agrega campos;** la app anterior y un servidor anterior siguen funcionando.

### 2026-12-23 (e) · Cada despliegue puede decir en qué casa apuesta

* **Catálogo:** `config/casas.yaml` trae Caliente, Draftea y Codere, donde se apuesta, y Pinnacle, que es la referencia y no se puede elegir (ADR 0009). De
  cada casa guarda las reglas de fútbol que ella publica. Lo que no se encontró va en `null`, y pedirlo es un error: no se supone. Las de Codere
  y el formato de los momios de las tres todavía no están.
* **`GOLMODEL_CASA` y `GOLMODEL_CASAS`:** la casa del despliegue y, si son varias, las que usa. Una que no existe detiene el arranque y el mensaje dice cuáles
  hay. Sin ellas la app arranca igual y `/estado` dice «casa sin identificar».
* **Nada cambia todavía:** ni probabilidades, ni picks, ni montos, ni liquidación, ni CLV, tampoco al elegir casa. Lo capturado sigue en la fila `manual` y el
  nombre en pantalla sigue siendo `mercado.casa_manual_nombre`.
* **Un solo lugar:** la clave `manual` como casa solo se escribe en `casas.py`, y `tests/test_arquitectura.py` lo comprueba sin excepciones.
* **La API solo agrega campos** a `/estado`: `casa_activa` y `casa_identificada`.

### 2026-12-23 (f) · Regresan cuatro ligas, solo con el mercado

Decisión del responsable, para abrir el panorama. Cambia la del 2026-11-20 (b) solo para Arabia Saudí, Championship, Turquía y Argentina; las demás ligas
menores siguen fuera.

* **Solo mercado:** la probabilidad es la de las casas sin margen y llevan su etiqueta. No generan picks, montos ni Ticket V3, y no cambian los de las otras
  ligas. Sí pueden entrar a «Qué meter», las soñadoras y los boletos del día, que mezclan todas: ahí la selección del día puede ser otra.
* **Resultados y alineaciones:** ESPN (`ksa.1`, `eng.2`, `tur.1`, `arg.1`), comprobado con lo jugado desde agosto. Bajas: FotMob (536, 48, 71 y 112),
  comprobado en la página de cada liga.
* **Clubes:** nadie se une por parecido. Cada liga declara su país. Los de la Championship que estaban en la base por la Premier con otro nombre van en
  `config/alias_equipos.yaml`: Norwich, West Ham y Wolves. Si en noviembre quedaron repetidos, se unen solos al arrancar; es la misma unión que hace
  `scripts/corregir_catalogo.py`, que después ya no los lista.
* **«Argentina» no se agrega a los países de la Libertadores y la Sudamericana:** ese dato sirve para unir con clubes de una liga con modelo, y no hay
  ninguna argentina. Entre competiciones solo mercado, un club es el mismo si las casas lo escriben idéntico, así que un homónimo de otro país en una copa
  compartiría nombre y escudo. No cambia ninguna probabilidad: cada partido usa sus propias cuotas.
* **Partidos del 20 al 23 de noviembre:** vuelven a contar. Los que siguen sin marcador no gastan créditos y salen en una sola alerta, «partidos jugados sin
  resultado», hasta correr `scripts/cerrar_pendientes_solo_mercado.py`. Los que ya tenían marcador regresan al Dashboard. De los 29 que quedaron sin
  marcador, el guion cerraba 20, no todos: ESPN escribe distinto a varios clubes de Turquía y Argentina. Con sus nombres en la tabla (2026-12-24, remates)
  cierra 27; los otros 2 terminaron en prórroga y en penales.
* **Gasto,** simulado con las reglas de actualización y el calendario de enero: +2,200 créditos en el mes (Championship 380, Arabia 700, Turquía 540 y
  Argentina 310 por separado; dos de ellas juegan solo parte del mes) y +800 en una semana con las cuatro completas, unos 3,200 en un mes así. Una cuarta
  parte es indirecta: hay más horas con un partido cerca y todas las ligas se consultan más seguido. Los topes no cambian.
* **Límite conocido:** ESPN marca distinto los partidos que terminan en prórroga o penales (liguilla argentina) y ese marcador no se toma de ahí.

### 2026-12-23 (g) · Una sola cuenta de lo que se gasta

* **La cuenta es la de la base** y la comparten todos los procesos, también el de cierre. Cada petición con costo aparta el suyo antes de salir y lo corrige con
  lo que cobró el proveedor. Los reintentos cuentan: si a API-Football le falla un punto, se detienen en la reserva del día.
* **Sin base no se gasta:** si no se puede ver cuánto queda, la petición no se hace y se dice «sin presupuesto». No pausa al proveedor.
* **Un cierre no se pierde por la cuenta:** con la base viva y la cuenta ocupada, sale contra su reserva y se anota después; lo general espera. Lo más que
  puede gastar sin verla es la reserva (1,500 créditos en The Odds API, 10 peticiones en API-Football), que nadie más toca.
* **Límite aceptado:** lo que un cierre gastó sin ver la cuenta se pierde de ella si el proceso muere antes de anotarlo (por ejemplo, con la tabla
  ocupada y el contenedor apagado de golpe). La cuenta queda corta, a lo más por una reserva cada vez, hasta que el proveedor dice cuánto queda.
* **Lo que salió y no contestó cuenta lo previsto** hasta que el proveedor vuelve a contestar, traiga o no su contador; si lo trae, manda el contador. Con
  API-Football muda, las consultas del día se detienen al llegar a la reserva y desde ahí cada corrida hace una sola petición de prueba, con costo 0 mientras no
  traiga respuesta, para que los cierres conserven su reserva. En cuanto contesta, sigue lo demás en esa misma corrida. Si lo que se acabó es el plan
  (peticiones contestadas o el contador), no hay pruebas.
* **Un proveedor que contesta una de cada tres:** con API-Football salen a lo más 270 peticiones en un día, 90 contestadas. Si cobra también las que no contesta,
  se detiene al llegar a 100 y en cuanto dice que ya no hay cupo (2 rechazadas en la medición). Con The Odds API son 2 de más por consulta contestada y su contador
  viene en cada respuesta: lo general se detiene en la reserva. Lo único que puede pasarla es la prueba de cada corrida, si la cobra sin contestar (2 o 3 créditos).
* **NFL, tenis y las competiciones sin modelo usan la misma cuenta** que las ligas y tampoco tocan la reserva de los cierres. Si no les alcanza, se guarda lo que
  sí llegó (el calendario y los resultados gratis siguen) y la corrida lo dice en vez de terminar «ok». La alerta de cuotas nombra a la competición que faltó.
* **Lo que el proveedor dijo ayer que quedaba no frena hoy** (o el mes pasado, en The Odds API).
* **El proceso de cierre ya no consulta el CSV de football-data:** sale días después del partido. Las cuotas de cierre que falten las sigue llenando la
  liquidación.

### 2026-12-23 (h) · Córners menos exagerados y boletos con lo confirmado primero

* **Córners:** `corners.l2` pasa de 2 a 15. Con 2, el modelo se alejaba de más del promedio de la liga. Pasó su prueba prerregistrada
  (`docs/prerregistro_corners_tarjetas.md`). Una misma jugada se mueve alrededor de 1 punto y cerca de una de cada seis cambia de línea o de lado. 1X2,
  goles, ambos anotan, picks y montos no usan este modelo.
* **Tarjetas:** no cambian. `tarjetas.l2` = 20, la tendencia y la dispersión del total mejoran, pero ninguna cumplió todo lo que se había fijado.
  Sus filas del registro conservan la versión que tenían.
* **Boletos de 7:** dentro de cada banda van primero las piernas que confirman varias casas y luego las de mayor probabilidad conservadora. Antes mandaba el
  porcentaje de la app, y una pierna sin comparar podía ocupar el lugar de una confirmada. A cambio, la probabilidad del boleto entero sale más baja: las
  confirmadas suelen ser menos probables que «Más de 1.5». Las bandas, el veto y «Qué meter» no cambian.
* **Rótulo «provisional»** en córners y tarjetas, junto a su cuota mínima: ninguna casa que se lea da su precio. Las tarjetas de Portugal llevan su propia
  advertencia, porque se cumplen menos de lo que dice el modelo.
* **NFL en los parlays** ya dice de dónde sale su probabilidad y con qué peso.
* **Combinada de un partido y soñadoras analíticas** (rutas sin pantalla): sin incertidumbre en los parámetros, la probabilidad conservadora ya no lleva el
  azar de la simulación y los mercados de goles se suman exactos. «Anota» implica al menos un tiro al arco. El resultado con los córners de un equipo se
  rechaza mientras no se mida cuánto se afectan. La etiqueta «De Valor» no cuenta la ventaja de las piernas ligadas, porque la casa la descuenta. Se
  quita `mercados_extendidos.rho_tiros_goles`, que ya no usa nadie.
* **Jugadores:** cada uno sale solo con su club actual. Lo que se lee de cada liga se recuerda aparte del club que se muestra. Con minutos en las dos
  ligas, su club es el de la liga donde los sumó después; si las lecturas no lo dicen, no sale en ninguno hasta que vuelva a jugar. El día que falla una de
  sus ligas conserva el club que ya se le conocía. Quien no cambia de liga queda igual que antes. Límites: quien pasa, dentro de su liga, a un club cuyo
  nombre no se reconoce sigue en el anterior hasta que se corrija. Solo se leen la Premier y la Serie A: quien se va a otra liga sigue saliendo con su
  equipo anterior, y el cambio de temporada no lo quita
  (`docs/operacion.md` §17).

### 2026-12-24 · Tope diario de lecturas de boletos

* **Cada foto que se manda a Anthropic queda en el registro de llamadas y cuenta para un tope por día** (`boleto.max_lecturas_dia`, hora de CDMX). Al
  llegar, la app lo dice y no se gasta más hasta el día siguiente.
* **El valor, 30, es provisional:** lo decide el responsable. Antes no se guardaba cuántas lecturas había, así que se eligió holgado: unos diez boletos al día
  con dos repeticiones cada uno. Con unas semanas de registro se podrá ajustar.

### 2026-12-24 · Regresan la Bundesliga y la Eredivisie, con modelo propio

Decisión del responsable, para abrir el panorama. Cambia la del 2026-11-20 solo para esas dos; Bélgica y Japón siguen fuera.

* **No les cambian nada a las demás.** Ajustadas todas juntas movían a las otras nueve hasta 0.0013 de probabilidad, porque comparten ρ y los promedios
  globales. Por eso van en `modelo.ligas_aparte`: primero se ajustan las demás igual que siempre y después estas dos, con esos parámetros fijos y los mismos
  hiperparámetros. La calibración semanal no las recorre. Medido con la copia de producción y los partidos en el mismo orden, los parámetros de las demás
  son idénticos; en una corrida normal difieren a lo más 2 en un millón, que es lo que ya cambiaba según cómo se ordenen los partidos de la misma hora. Con
  el Elo activo, ese orden mueve la probabilidad del modelo hasta 2 en diez mil. Pasaba desde antes de estas dos ligas y no toca la de decisión.
* **El hueco se llena solo.** Faltan los resultados desde el 9 de noviembre. La primera actualización completa baja la temporada de football-data.co.uk
  (126 y 151 partidos) y los guarda con sus tiros. Mientras a una de ellas le falten más de 3 marcadores de hace más de 3 días (`modelo.hueco`), no entra al
  modelo ni tiene predicciones, y la cobertura por liga lo dice.
* **Calidad fuera de muestra** (reajuste cada 14 días, agosto de 2023 a diciembre de 2026; pérdida logarítmica, menos es mejor):

| Liga | Mercado | Partidos con Pinnacle | Modelo | Pinnacle sin margen | Error de calibración, modelo y Pinnacle |
|---|---|---|---|---|---|
| BUN | 1X2 | 755 | 0.9906 | 0.9603 | 0.026 y 0.009 |
| ERE | 1X2 | 751 | 0.9487 | 0.9288 | 0.027 y 0.020 |
| BUN | Más/menos 2.5 | 723 | 0.6571 | 0.6514 | 0.013 y 0.033 |
| ERE | Más/menos 2.5 | 751 | 0.6630 | 0.6575 | 0.018 y 0.016 |

  El mercado gana, como en las demás: en 1X2 la distancia es 0.030 en la Bundesliga y 0.020 en la Eredivisie, contra 0.015 a 0.019 en La Liga, Ligue 1 y
  Portugal. α sigue en 0: manda el mercado. No se cambió ningún hiperparámetro.
* **Picks:** con α en 0 no habría salido ninguno en noviembre. Si un día α sube, las dos comparten el tope diario de `bankroll.exposicion_diaria_max_u` con
  las demás: el total no crece, pero un pick suyo puede quitarle lugar al de otra liga.
* **Dónde sí se mezclan:** «Qué meter», las soñadoras, los boletos del día y el Ticket V3 usan todas las ligas, así que su selección puede ser otra los días
  que juegan.
* **Resultados, alineaciones y bajas:** ESPN (`ger.1`, `ned.1`) y FotMob (54 y 57). Copas para la fatiga: las de la UEFA se siguen; la DFB-Pokal y la KNVB
  Beker no, así que su calendario no cuenta como completo.
* **Gasto,** simulado con las reglas de actualización y el calendario de ESPN: octubre de 2026, el mes más cargado, pasa de 10,756 a 12,280
  créditos de The Odds API; enero de 2027, de 5,590 a 6,960. El plan da 20,000 y no hay un tope nuevo. API-Football no cambia mientras conteste que el plan no
  cubre la temporada (una petición al día). Si la cubriera, la actualización completa pediría 28 en vez de 24. football-data.org pasa de 12 a 16 al día.
* **Memoria y duración** (macOS, copia de producción, proveedores simulados): la completa sube unos 7 MB (268 a 274 en promedio),
  el reajuste diario 3 (212 a 215) y la calibración semanal 2 (231 a 233), que sigue tardando lo mismo. Con la completa y 3 personas a la vez, API y cierre suman
  480 a 498 MB, contra 495 a 522 antes: ahí la variación entre corridas es mayor que el cambio. Si además coincide la calibración semanal, que hoy va sola a
  las 02:00, suman 515 a 569 (534 en promedio) contra 467 a 548 (507): unos 27 más, y las dos versiones pasan de los 512 de Render. Son cifras de macOS; en
  producción se han medido 227. Hay que vigilar `memoria` en `/estado` la primera semana. Si no cupiera, lo más barato es dejarlas como solo mercado.

### 2026-12-24 · Remates de las seis ligas que regresaron

* **Nombres de Turquía y Argentina:** 11 clubes que ESPN escribe distinto a The Odds API van en `config/alias_equipos.yaml`, cada uno comprobado con un partido
  de la misma fecha y hora. Championship: los 24 coinciden sin tabla. De Arabia solo se han visto dos en The Odds API, Al-Ahli y Al-Nassr, y coinciden;
  los que falten por comprobar, de Arabia y de Argentina, saldrán en «Nombres por revisar». «Independiente Rivadavia» y «Boca Juniors» no se unieron con nadie.
* **Copas para la fatiga:** a cada liga solo le cuentan las suyas. Antes, si fallaba cualquier competición, el calendario de todas las ligas quedaba incompleto y
  el CRS cambiaba sin motivo. La etapa de cuotas guarda qué competiciones no se revisaron (`mercado.sin_revisar`); una corrida anterior, que no lo dice, se
  juzga como antes. Medido con la copia de producción, del 20 de noviembre al 22 de diciembre: sin fallas no cambia nada. Con Turquía sin contestar
  cambiaban 89 predicciones de La Liga y la Liga MX (Málaga-Barcelona, de 35 a 44) y ahora ninguna. No se mueve ningún pick, monto ni Ticket V3.
* **El hueco de la Bundesliga y la Eredivisie no se cierra a medias.** El límite de `modelo.hueco` es el mismo. Cambia lo que se comprueba antes:
  * *Archivo atrasado:* si termina antes de los 7 días que cubre la consulta normal, se pregunta a ESPN si después se jugó algo. Con más de 3 partidos no se
    guarda nada; con 1 a 3 se guarda y se avisa. Si ESPN no contesta, tampoco se da por cerrado.
  * *Nombre desconocido:* no se da de alta ningún equipo ni se guarda nada. Va a «Nombres por revisar», y con la respuesta la siguiente actualización completa
    lo carga.
  * *Partidos que no se jugaron en su fecha:* si football-data ya pasó por ahí y ESPN, que contestó todos los días, tampoco los tiene, quedan como «pospuesto»,
    dejan de contar y el aviso los nombra. Sin esas dos comprobaciones siguen contando.
  * «Cobertura por liga» dice por qué sigue fuera, en lugar de prometer siempre que se piden solos.
