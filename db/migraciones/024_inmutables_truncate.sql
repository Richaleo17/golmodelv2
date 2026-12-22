-- Completa la protección de las tablas que solo reciben filas nuevas (R9 en docs/arquitectura/03_datos.md):
--   * TRUNCATE se rechaza igual que UPDATE y DELETE, también cuando llega en cascada desde otra tabla.
--   * Los parámetros de cada versión del modelo quedan protegidos como hijos de versiones_modelo. La purga de un backtest los borra en
--     cascada, como a las demás hijas.
-- Solo agrega triggers, con las funciones que ya trae db/schema.sql; no toca ninguna fila. Idempotente.
--
-- Agregar un trigger espera a quien esté escribiendo en esa tabla; quien solo lee no espera. Van en el orden en que escribe la app (cuotas,
-- versión del modelo, predicción y lo que cuelga de ella): así, si el contenedor anterior está a media corrida, la migración la espera sin
-- ocuparle lo que todavía le falta escribir.

CREATE OR REPLACE TRIGGER trg_cuotas_truncate BEFORE TRUNCATE ON cuotas
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_cuotas_sgp_truncate BEFORE TRUNCATE ON cuotas_sgp
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_versiones_modelo_truncate BEFORE TRUNCATE ON versiones_modelo
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parametros_liga_inmutable BEFORE UPDATE OR DELETE ON parametros_liga
    FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion_hijo('versiones_modelo', 'version_id');
CREATE OR REPLACE TRIGGER trg_parametros_liga_truncate BEFORE TRUNCATE ON parametros_liga
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parametros_equipo_inmutable BEFORE UPDATE OR DELETE ON parametros_equipo
    FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion_hijo('versiones_modelo', 'version_id');
CREATE OR REPLACE TRIGGER trg_parametros_equipo_truncate BEFORE TRUNCATE ON parametros_equipo
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_predicciones_truncate BEFORE TRUNCATE ON predicciones
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_predicciones_seleccion_truncate BEFORE TRUNCATE ON predicciones_seleccion
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_auditoria_decisiones_truncate BEFORE TRUNCATE ON auditoria_decisiones
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_evaluaciones_riesgo_truncate BEFORE TRUNCATE ON evaluaciones_riesgo
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_picks_truncate BEFORE TRUNCATE ON picks
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_pick_eventos_truncate BEFORE TRUNCATE ON pick_eventos
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_pick_liquidaciones_truncate BEFORE TRUNCATE ON pick_liquidaciones
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parlays_sugeridos_truncate BEFORE TRUNCATE ON parlays_sugeridos
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parlay_bloques_truncate BEFORE TRUNCATE ON parlay_bloques
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parlay_eventos_truncate BEFORE TRUNCATE ON parlay_eventos
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parlay_liquidaciones_truncate BEFORE TRUNCATE ON parlay_liquidaciones
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_versiones_calibrador_tickets_truncate BEFORE TRUNCATE ON versiones_calibrador_tickets
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_parlays_registro_truncate BEFORE TRUNCATE ON parlays_registro
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
