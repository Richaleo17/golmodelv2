# 07 · Capas de decisión: de la probabilidad a la sugerencia

Reglas: R1, R6, R10, R21, R29, R30, R31, R32. Decisiones: [ADR 0009](adr/0009-tres-probabilidades-y-casas.md),
[0010](adr/0010-dos-auditores-cerebro-2.md), [0015](adr/0015-activar-solo-con-prueba-prerregistrada.md),
[0016](adr/0016-perfil-de-impuestos-por-despliegue.md), [0017](adr/0017-regla-de-dinero-real.md). Los diseños matemáticos
están en `docs/v3_*.md`; aquí está **dónde entra cada capa, qué consume y qué produce**.

## Tres probabilidades por partido

| Nombre | Qué es | Dónde nace | Quién la usa |
|---|---|---|---|
| Matriz del modelo | Matriz de marcadores Dixon-Coles guardada en `predicciones`. En una competición «solo mercado» la fila guarda la matriz implícita del mercado, mezclada con el modelo de selecciones si lo hay | `servicios/prediccion.py`: `construir` y `construir_mercado` | Ticket V3 (`integracion/candidatas.py`) |
| `p_modelo` | Probabilidad por selección; en 1X2 puede llevar el ensamble con Elo | `predicciones_seleccion.p_modelo` | Comparación modelo contra mercado |
| `p_adj` | **La p de decisión**: `α·p_modelo + (1−α)·p_mercado`; α de la liga en ese mercado → α 1X2 de la liga × `mercado.factor_alpha_no_calibrado` → agrupado de todas las ligas (el de ese mercado o, con el mismo factor, el de 1X2) → `mercado.alpha_por_defecto` (`servicios/modelo.py::alpha_para`). En selecciones nacionales, α fijo | `predicciones_seleccion.p_adj` | Diario, Ranking, parlays del usuario, EV de los picks y «Analizar mi boleto» |

- `p_mercado` = casa de referencia sin margen o, si falta, la mediana sin margen de 3 o más casas; nunca incluye la cuota
  capturada a mano (`servicios/prediccion.py::probs_mercado`).
- **Clubes:** `mercado.alpha_por_defecto` es 0. Si no hay un α medido, ni de la liga ni agrupado, manda el mercado. Cuando
  la calibración semanal no junta partidos para medir el α de 1X2, el motivo se guarda con la versión del modelo
  (`alpha_motivo`, de `servicios/modelo.py::calibrar_alpha`) y la app lo avisa (`servicios/vistas.py::estado`).
- **Sin mercado no hay p de decisión:** `p_adj` queda vacía, no nace ningún pick y el panel muestra `p_modelo` con la
  fuente «solo modelo».
- **Liga sin base suficiente:** si en los últimos 12 meses jugó menos de `modelo.densidad_min` partidos por equipo, no entra al
  ajuste (`servicios/modelo.py::reajustar`) y no tiene `p_modelo` ni predicción nueva. Cuáles son se guarda con la versión del
  modelo (`sin_base`) y se avisa en la cobertura por liga (`servicios/vistas.py::cobertura_ligas`).
- **Ligas aparte** (`modelo.ligas_aparte`): es el mismo modelo con los mismos hiperparámetros, pero se ajustan después de las demás y con
  sus parámetros globales fijos, así que no les mueven nada (`servicios/modelo.py::reajustar`). La calibración semanal no las recorre.
- **Liga aparte con hueco:** si le faltan más marcadores ya jugados de los que admite `modelo.hueco` (`repositorio.py::huecos`), no entra al
  ajuste ni tiene predicción nueva hasta que `resultados_xg` los llena con el CSV de football-data. Se guarda en `con_hueco`. El hueco no se cierra
  con un archivo atrasado ni con nombres sin reconocer; los que ni el archivo ni ESPN tienen en su fecha pasan a `pospuesto`, con aviso
  (`ingesta/pipeline.py::_llenar_hueco`). El motivo por liga queda en `huecos_pendientes`, en el resumen de la etapa.
- **Selecciones nacionales: ahí no manda solo el mercado.** Si el modelo propio de selecciones tiene historial de los dos
  equipos, la p de decisión mezcla con un α fijo, `selecciones_modelo.alpha` (0.35 en `config/config.yaml`), que no está
  calibrado (`servicios/prediccion.py::construir_mercado`). Es una excepción conocida de R32. En las demás competiciones
  «solo mercado» α es 0.
- Las tarjetas del Diario aplican encima la calibración por KPI cuando está activa (`servicios/calibracion_kpi.py`) y
  conservan la probabilidad original. Hoy está en modo sombra (`calibracion_kpi.modo` en `config/config.yaml`): se calcula y
  se guarda, pero no cambia ninguna cifra.
- Quien muestre o use una probabilidad dice cuál de las tres es. Código nuevo no inventa una cuarta (requiere ADR).

## Casa de referencia y casa de ejecución
- **Referencia:** la casa que define el mercado (`mercado.casa_referencia`, Pinnacle). De ella salen `p_mercado` y el
  cierre para el CLV.
- **Ejecución:** la casa donde de verdad se apuesta. Contra su cuota se miden EV, umbral y stake.
- **La referencia nunca es ejecución (R30). (objetivo)** Hoy `mercado.casa_ejecucion` vale `pinnacle`; esa clave se
  retira y Pinnacle queda solo como `casa_referencia` (decisión del dueño, 21-dic-2026). Sin cuota de la casa de
  ejecución no hay pick: la de referencia se muestra rotulada como referencia.
- La casa de cada despliegue sale de `GOLMODEL_CASA` (`casas.py::casa_activa`) y la dice `/estado`. Sin la variable no se adivina:
  vale la fila `manual`. Guardar las capturas, los picks y la liquidación con esa casa es objetivo: hoy, con la variable o sin
  ella, lo capturado va a la fila `manual`.
  `mercado.casa_manual_nombre` es solo el nombre que se ve en pantalla.

## El dinero (R29)
**Se cumple hoy: en parte.** El fútbol ya lo cumple en picks, panel, detalle y piernas de parlay; lo que falta está en la tabla
de excepciones de abajo.
- **Una sola fórmula por cifra.** EV, cuota mínima, stake y ganancia salen solo de `motor/valor.py` y
  `motor/bankroll.py`. Ni servicios ni pantallas los recalculan.
- **Siempre con cuota neta**, la que queda después de impuestos. El perfil por defecto es `mx_cdmx`: 7% (1% ISR + 6%
  CDMX) sobre el **pago bruto**, así que `cuota_neta = cuota × 0.93`. Una devolución (push) no lleva retención; en un
  parlay se aplica una vez por boleto. Detalle en el [ADR 0016](adr/0016-perfil-de-impuestos-por-despliegue.md).
- **Cuota mínima** de una selección, en neto: `1 + (umbral + p_pierde) / p_gana`, con las p de decisión. Es la
  fórmula general, con devolución (push) o sin ella; sin devolución, `p_pierde = 1 − p_gana` y se reduce a
  `(1 + umbral) / p_gana`. La pantalla muestra su equivalente en cuota bruta de la casa (la neta entre 0.93), redondeado
  hacia arriba. Ejemplo: gana 0.50, pierde 0.30, se devuelve 0.20 y el umbral es 4%: neta 1.68, bruta 1.81.
- **Lo que ya se cumple en el fútbol:** la cuota mínima del panel, el detalle, los mosaicos, los parlays y el boleto leído sale
  de una sola función, `motor/valor.py::cuota_minima`, con el umbral de cada selección. El servidor la redondea hacia arriba, en decimal
  y en americano (`momios.py::momio_minimo`), y las pantallas solo la pintan. EV, umbral, «con valor», Kelly y stake salen de
  la cuota neta. La cuota que se guarda y se muestra es la que publica la casa.
- **«Analizar mi boleto»** (`servicios/boleto.py`) usa la p de decisión: las λ del mercado o, si no ajustan, la conjunta llevada
  al nivel de `p_adj`. Sin mercado, el partido no entra. EV, cuota mínima y stake van en neto, una vez por boleto; el stake solo
  sale si el EV pesimista pasa `umbral_ev_cons_ticket`.
- **Parlays del usuario:** el momio justo, el mínimo del boleto (EV neto 0) y lo que se cobra por unidad salen de `motor/valor.py`, con una
  sola retención sobre el boleto. La ganancia usa el momio que escribe la persona (`GET /pago_boleto`), nunca el justo.
- **Siguen en bruto a propósito:** quitar el margen, el consenso, el CLV, la comprobación aritmética al leer un boleto y la
  señal de EV sospechoso, que duda del dato y no mide dinero.
- **Un pick no cambia de cuenta.** Los registrados antes de descontar impuestos se revalúan con la cuenta con la que
  nacieron y contra su umbral (`servicios/prediccion.py::_cuenta_del_pick`); su EV y su stake guardados no se tocan.
- El perfil de impuestos **no** entra a la huella del modelo; **sí** a la de las reglas de decisión que lleva cada pick
  (`casas.py::hash_reglas`), para no mezclar regímenes al medir. La casa hará lo mismo (objetivo).

## Excepciones conocidas de R29, R30 y R32
Igual que las demás listas, solo se encogen ([README](README.md), «Cómo se cambia la arquitectura»). La prueba de
arquitectura comprueba R29 y R30 en Python y, de R32, quién elige con una rejilla; `web/app.js` lo comprueba
`tests/test_pwa_no_calcula.py`. A mano se revisan si la cuota va en neto y los valores fijos del YAML; el modo sombra lo
comprueban las pruebas de cada calibrador.

| Regla | Dónde se incumple hoy |
|---|---|
| R29 · escribe su propia fórmula de EV, cuota mínima, stake o ganancia | `servicios/liquidacion.py`, `integracion/mercados_extendidos.py`, `integracion/sonadoras.py`, `motor/tickets.py`, `motor/sonadoras.py`, `motor/sonadoras_analiticas.py`, `cerebro2/riesgo.py`, `cerebro2/metacalibracion.py`, `motor_nfl/servicio.py`, `motor_nba/servicio.py`, `motor_tenis/servicio.py` |
| R30 · leen `mercado.casa_ejecucion`, la casa fija que se retira | `servicios/prediccion.py`, `servicios/sugerencias.py`, `servicios/vistas.py`, `integracion/candidatas.py`, `integracion/mercados_extendidos.py` |
| R32 · los elige el código en cada calibración | α de clubes (`servicios/modelo.py::calibrar_alpha`), ξ y `w_xg` (`servicios/modelo.py::calibrar`), Elo (`modelos/elo_clubes.py`) |
| R32 · valores fijos de `config/config.yaml`, puestos antes de esta norma | α de selecciones nacionales (`selecciones_modelo.alpha`) y los demás coeficientes de `selecciones_modelo`; `modelo.xg_tiros`; la regularización (`modelo.l2_lambda_inicial`, `modelo.l2_ascendidos` y las claves `l2` de cada modelo); `mercado.metodo_devig`; `corners` (menos `corners.l2`, que pasó su prueba: `docs/prerregistro_corners_tarjetas.md`), `tarjetas` y `props`; `factores_partido`, `nfl` y `tenis` |

## El recorrido

```mermaid
flowchart TB
  PRED["servicios/prediccion::recalcular<br/>(dentro del pipeline)"] --> PS[("predicciones<br/>predicciones_seleccion")]
  PRED --> SIM["simples()<br/>EV ≥ umbral, Kelly, exposición"] --> PK[("picks")]
  PRED --> A["CAMINO A · Ticket V3<br/>integracion/benchmark::generar_decision_v3"]
  A --> CAND["integracion/candidatas<br/>p de la matriz + cuota de ejecución"]
  CAND --> TK["motor/tickets + motor/dependencia<br/>conjunta real, cota conservadora"]
  TK -->|solo si hay ticket| RG["cerebro2/riesgo::evaluar<br/>AUDITOR DE RIESGO DEL TICKET"]
  TK --> PER["cerebro2/persistencia"]
  RG --> PER --> AUD[("auditoria_decisiones<br/>evaluaciones_riesgo")]
  PS --> PANEL["servicios/sugerencias::panel<br/>(al leer; no guarda)"]
  PANEL --> B["CAMINO B · Parlays del usuario<br/>servicios/parlays_usuario::armar"]
  DEP["motor_nfl · motor_nba · motor_tenis<br/>piernas_parlay"] --> B
  B --> C2P["cerebro2/parlays<br/>AUDITOR DE PIERNAS"]
  B -->|solo el job| REG[("parlays_registro")]
  BT["backtest/ + integracion/backtest_oos<br/>(scripts manuales)"] --> VC[("versiones_calibrador_tickets")]
  VC --> A
  WF["backtest/walkforward<br/>(dentro del ajuste)"] --> VM[("versiones_modelo: α, ξ, w_xg, Elo")]
  VM --> PRED
```

## Qué consume y qué produce cada capa

| Capa | Módulos | Consume | Produce |
|---|---|---|---|
| Ajuste del modelo | `servicios/modelo.py`, `backtest/walkforward.py`, `modelos/` | `partidos`, cuotas previas de la casa de referencia | `versiones_modelo`, `parametros_*` (α nace aquí) |
| Predicción | `servicios/prediccion.py::construir` | Versión vigente, cuotas vigentes, bajas, CRS | `predicciones`, `predicciones_seleccion` |
| Picks simples | `servicios/prediccion.py::simples`, `motor/valor.py`, `motor/bankroll.py` | `p_adj`, cuota de ejecución vigente | `picks`, `pick_eventos` |
| Candidatas V3 | `integracion/candidatas.py::construir_candidatas` | Última predicción, `parametros_equipo`, cuotas de ejecución | `Candidata` con p de la matriz |
| Ticket V3 | `integracion/benchmark.py`, `motor/tickets.py`, `motor/dependencia.py` | Candidatas, calibrador, `config/v3_umbrales.yaml` | Ticket o abstención con motivo |
| Auditor de riesgo del ticket | `cerebro2/riesgo.py`, `benchmark_mercado.py`, `decision.py` | Ticket y consenso de mercado por pierna | Veredicto con compuertas |
| Registro de decisiones | `cerebro2/persistencia.py` | Salida del ticket y veredicto | `auditoria_decisiones`, `evaluaciones_riesgo` |
| Panel | `servicios/sugerencias.py::panel` | Última predicción, `calibracion_kpi`, cuotas vigentes, alineaciones | Confianza, cuota mínima, mosaicos (no se guarda) |
| Parlays del usuario | `servicios/parlays_usuario.py::armar` | Panel de 3 días y `piernas_parlay` de cada deporte | Boletos de 7, Qué meter, Soñadoras |
| Auditor de piernas | `cerebro2/parlays.py` | Cuotas vigentes por partido, p de la app | Estado por pierna; el registro lo guarda con sus umbrales y la huella de su configuración |
| Liquidación y CLV | `servicios/liquidacion.py::liquidar` | Resultado confirmado, cuota de cierre | `pick_liquidaciones` |
| Backtest fuera de muestra | `integracion/backtest_oos.py`, `cestas_historicas.py`, `backtest/calibracion_tickets.py` | Historial de la base | `versiones_calibrador_tickets` (a mano) |
| Metacalibración | `cerebro2/metacalibracion.py` | `auditoria_decisiones` y `partidos` | Métricas del auditor (a mano) |

El Ticket V3 está declarado experimental (`modo_experimental` en `config/v3_umbrales.yaml`): que exista no quiere decir
que esté validado para apostar.

## Reglas de esta capa
1. **La matemática va en la capa de cálculo**: sin base, sin red, sin reloj (R6, R21).
2. **`cerebro2` audita, no decide por su cuenta ni conoce a `servicios`** (R1). **Se cumple hoy: sí.**
3. **Un solo dueño por registro de decisión** (R10): picks en `servicios/prediccion.py`; decisiones V3 en
   `cerebro2/persistencia.py`; registro de parlays en `servicios/parlays_usuario.py`.
4. **Sin margen antes de comparar.** Una probabilidad que sale de cuotas va siempre sin margen; el método de cada deporte
   está en [06_deportes.md](06_deportes.md). El EV y el stake sí usan la cuota que paga la casa.
5. **(objetivo)** Lo que se sugiere se guarda con lo necesario para reconstruirlo: versión del modelo, configuración,
   reglas y cuotas usadas.
6. **El backtest y la calibración entran por la base, no por archivos.** Producen una versión y producción lee la última
   válida.
7. **Un parámetro nuevo entra en modo sombra** (R32): se calcula y se guarda, no cambia lo que se muestra ni el stake,
   hasta pasar su prueba prerregistrada.
8. **Nombres.** «Cerebro 2» son dos componentes ([ADR 0010](adr/0010-dos-auditores-cerebro-2.md)): el **auditor de riesgo
   del ticket** y el **auditor de piernas**. Al escribir código, documentos o textos de pantalla, di cuál.
9. **De dónde sale cada probabilidad del panel y del boleto leído** (`servicios/prediccion.py::procedencia`): «mercado» si esa jugada tiene
   precio propio, «derivada» si se calcula con las λ de esos precios y «modelo» si solo la da el modelo propio. En «solo
   mercado» nada es del modelo, salvo la mezcla de selecciones nacionales, que dice su peso.
10. **El auditor de piernas compara precios; no da una segunda opinión**: lee el mismo mercado del que sale la probabilidad.
    «confirmada» pide que las casas coticen esa jugada; si las dos cuentas salen de otras cuotas, el estado es «derivada».

## Las 15 invariantes
Son **promesas del producto, no el estado del código**: ninguna tarea las debilita. Donde hoy falta algo se marca «en
parte» u «(objetivo)». Lo marcado «precisión» aclara la promesa original.

1. **No mirar el futuro.** Ningún ajuste, predicción, calibración o backtest usa datos posteriores al instante de decisión.
   «Previo» se decide siempre por hora y lo defiende también la base (R31). *(objetivo):* las probabilidades de córners y
   tarjetas, que hoy se calculan al leer, se registran antes del inicio. El ajuste y el backtest usan solo resultados
   conocidos en su fecha de corte, y cada versión del modelo guarda la huella de sus datos (T81).
2. **Inmutabilidad.** Predicciones, picks y cuotas registrados no se modifican (R9; ahí está la única excepción).
3. **SGP.** En los mercados de goles se calcula sumando celdas de la matriz de marcadores, nunca multiplicando
   probabilidades. Con córners o jugadores tampoco se multiplica: la conjunta sale de `motor/dependencia_mercados.py`.
   Entre partidos la calcula `motor/dependencia.py`. En modo sombra corre `motor/dependencia_v2.py`: la incertidumbre de cada
   pierna ensancha la conjunta sin mover su media, y lo que la separa del producto es solo lo que las piernas comparten.
4. **Margen.** Se quita antes de comparar. Sin Pinnacle, `p_mercado` es la mediana sin margen de 3 o más casas y el umbral
   de los picks sube 0.02. Con menos de 3 casas no hay `p_mercado` y no se apuesta.
   Con consenso, α se trata siempre como no calibrado, y el panel sube el umbral selección por selección.
   *Precisión (objetivo):* las 3 casas son **3 operadores independientes**, de la **misma captura** y con **edad
   máxima**.
5. **Banca.** Kelly 0.25 en simples y 0.10 en parlays; tope de 2u por simple y 0.5u por parlay; exposición diaria máxima
   de 5u. *Precisión:* el tope diario cuenta todo pick del día con stake, liquidado o no, salvo anulado o descartado, e
   incluye el Ticket V3. Si no cabe todo, el orden es: lo ya comprometido, luego el ticket del día y al final las simples
   nuevas (`servicios/prediccion.py::recalcular`).
6. **CRS.** Veta las selecciones del favorito con CRS de 70 o más. La probabilidad mostrada no se altera (modo sombra).
7. **Hándicap asiático** ±1.0 y ±1.5 con devolución (push) correcta. **En parte.**
8. **Un resultado sin confirmar no liquida. En parte.** La liquidación solo toma resultados confirmados y sin conflicto; lo
   que falta es una sola política para confirmarlos (R10b). *(objetivo):* TheSportsDB solo confirma si otra fuente da el
   mismo marcador, y si dos fuentes discrepan el partido queda en conflicto. *Precisión (objetivo):* un partido con
   prórroga o penales queda «finalizado sin confirmar», y ESPN no confirma sola en eliminatorias.
9. **Interruptor de proveedores.** 3 fallas transitorias seguidas lo abren 15 minutos; un rechazo de la llave o del plan,
   24 horas; quedarse sin presupuesto no es una falla.
10. **Presupuesto.** API-Football reserva 10 peticiones al día y The Odds API reserva créditos para los cierres.
    *Precisión:* la reserva se valida contra el plan de cada llave y es **como máximo el 30%** de ese plan. Estado:
    reservado.
11. **Competiciones «solo mercado». En parte.** Sin picks, sin CRS y sin «rompe parlays»; p = mercado sin margen.
    Hoy hay dos diferencias: en selecciones nacionales con modelo propio la p mezcla ese modelo con el α fijo de arriba
    (excepción de R32), y el aviso «rompe parlays» todavía puede salir por empate alto o por confianza baja.
12. **Liga MX Femenil. En parte.** Todo equipo lleva el sufijo «Femenil» y nunca se une al club varonil. Se cumple con los
    nombres que llegan de los proveedores, en esta liga y en cualquier otra competición femenil. *(objetivo):* el sufijo se
    pone antes de emparejar también al capturar cuotas por texto.
13. **Dinero real** solo con 300 o más partidos independientes y la cota inferior del CLV medio mayor que 0.
    *Precisión (objetivo; [ADR 0017](adr/0017-regla-de-dinero-real.md)):* el CLV es **neto**, de la casa de ejecución
    y de un solo conjunto de reglas; los picks cuyo cierre se midió con el consenso de casas no cuentan para el veredicto y
    se reportan aparte; se mira solo en hitos fijos, con corrección por varias miradas y error agrupado por semana; los
    parlays cuentan por boleto; existe el estado «No».
14. **Acceso.** Dos roles, administrador y lector; el lector no modifica nada; sin credenciales configuradas la app no
    muestra datos; hay freno a los intentos fallidos; cambiar una contraseña cierra las sesiones. Estado: reservado.
15. **Diagnóstico.** Sin su token no responde, solo hace consultas fijas y no muestra llaves. Estado: reservado.
