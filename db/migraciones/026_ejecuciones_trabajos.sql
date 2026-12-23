-- Los demás trabajos de fondo también dejan su fila en `ejecuciones` (R22 en docs/arquitectura/04_procesos.md):
--   * se aceptan sus tipos; los que ya había siguen igual, así que el contenedor anterior no nota el cambio;
--   * el tope de un botón en curso pasa a ser por grupo, uno por candado: el fútbol entero es un grupo, como hasta ahora.
-- No toca las ejecuciones terminadas. Idempotente.
ALTER TABLE ejecuciones DROP CONSTRAINT IF EXISTS ejecuciones_tipo_check;
ALTER TABLE ejecuciones ADD CONSTRAINT ejecuciones_tipo_check CHECK (tipo IN
    ('actualizar_todo','solo_cuotas','solo_alineaciones','recalcular','snapshot_cierre','backtest','previa_partido',
     'nfl','nba','tenis','tenis_calendario','parlays_registro'));

-- Antes de rehacer el índice se cierran las que quedaron abiertas sin nadie corriéndolas: las de más de 6 horas y, si hubiera dos botones en
-- curso, todos menos el último. Mientras alguien tenga el candado del fútbol (db.py::bloqueo) hay una corrida viva y no se cierra ninguna. El
-- candado se mira sin tomarlo: tomarlo le diría «ocupado» a la corrida que empiece en ese momento en el otro contenedor.
DO $$
DECLARE
    futbol CONSTANT text[] := ARRAY['actualizar_todo','solo_cuotas','solo_alineaciones','recalcular','snapshot_cierre','backtest','previa_partido'];
    sobran bigint[];
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND classid = 0 AND objid = 727100 AND objsubid = 1
                   AND database = (SELECT oid FROM pg_database WHERE datname = current_database())) THEN
        WITH abiertas AS (
            SELECT id, iniciada_en, disparada_por, row_number() OVER (PARTITION BY disparada_por ORDER BY id DESC) AS puesto
            FROM ejecuciones WHERE estado = 'en_curso' AND tipo = ANY (futbol)
        ), cerradas AS (
            UPDATE ejecuciones e SET estado = 'error', terminada_en = now() FROM abiertas a
            WHERE e.id = a.id AND (a.iniciada_en < now() - interval '6 hours' OR (a.disparada_por = 'usuario' AND a.puesto > 1))
            RETURNING e.id
        )
        SELECT array_agg(id) INTO sobran FROM cerradas;
        UPDATE ejecucion_etapas SET estado = 'error', terminada_en = now(), error = 'interrumpida: nadie la estaba corriendo'
        WHERE ejecucion_id = ANY (sobran) AND estado IN ('pendiente','en_curso');
    ELSIF (SELECT count(*) > 1 FROM ejecuciones WHERE estado = 'en_curso' AND disparada_por = 'usuario' AND tipo = ANY (futbol)) THEN
        -- No se sabe cuál es la viva. Con este código el arranque lo reintenta (migraciones.py) hasta que termine.
        RAISE EXCEPTION 'hay una actualización corriendo y otra sin cerrar' USING ERRCODE = 'lock_not_available';
    END IF;
END $$;

DROP INDEX IF EXISTS ux_una_ejecucion_manual;
CREATE UNIQUE INDEX ux_una_ejecucion_manual ON ejecuciones ((CASE
        WHEN tipo IN ('actualizar_todo','solo_cuotas','solo_alineaciones','recalcular','snapshot_cierre','backtest','previa_partido') THEN 'futbol'
        WHEN tipo = 'tenis_calendario' THEN 'tenis'
        ELSE tipo END))
    WHERE estado = 'en_curso' AND disparada_por = 'usuario';
