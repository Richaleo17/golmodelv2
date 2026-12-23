-- Segunda defensa contra usar información posterior (invariante 1; R9 y R31 en docs/arquitectura/). La primera es el código.
--   * `predicciones.escrita_en`: la hora del servidor al escribir la fila, sin importar lo que mande la app.
--   * Una predicción que dice qué captura usó (`lote_cuotas`) no puede ser anterior a ella. La versión anterior de la app no lo dice.
--   * Un pick coincide con su predicción y con su cuota, y esa cuota es de antes del inicio del partido.
--   * Una cuota de cierre no se captura después del inicio.
-- Los triggers solo miran las filas que se agregan: lo ya guardado se queda como está. Para quitar la defensa basta otra migración que borre
-- estos tres triggers. Idempotente.
--
-- Agregar un trigger espera a quien esté escribiendo en esa tabla; agregar la columna espera además a quien la esté leyendo. Van en el orden en
-- que escribe la app (cuotas, predicción, pick), como en la 024.

-- `partidos.inicio` puede cambiar entre que el proceso de cierre lo lee y escribe, y ese proceso trabaja hasta un minuto después del inicio
-- (jobs/cierre.py). Los cierres del archivo de football-data no traen su hora de captura: llevan la de inicio que dice el archivo.
CREATE OR REPLACE FUNCTION validar_cierre() RETURNS trigger
LANGUAGE plpgsql AS
$$
DECLARE v_inicio timestamptz;
BEGIN
    SELECT inicio INTO v_inicio FROM partidos WHERE id = NEW.partido_id;
    IF NEW.capturada_en > v_inicio + interval '1 minute' THEN
        RAISE EXCEPTION 'No es una cuota de cierre: se capturó (%) después del inicio del partido % (%)', NEW.capturada_en, NEW.partido_id, v_inicio
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER trg_cuotas_cierre BEFORE INSERT ON cuotas
    FOR EACH ROW WHEN (NEW.tipo = 'cierre' AND NEW.fuente <> 'football_data_csv') EXECUTE FUNCTION validar_cierre();

-- En dos pasos: con el valor por defecto en el ADD COLUMN, las predicciones que ya estaban quedarían con la hora de la migración. NULL = se
-- escribió antes de esta migración.
ALTER TABLE predicciones ADD COLUMN IF NOT EXISTS escrita_en timestamptz;
ALTER TABLE predicciones ALTER COLUMN escrita_en SET DEFAULT clock_timestamp();

CREATE OR REPLACE FUNCTION defender_prediccion() RETURNS trigger
LANGUAGE plpgsql AS
$$
DECLARE v_capturada timestamptz;
BEGIN
    NEW.escrita_en := clock_timestamp();
    IF NEW.lote_cuotas IS NOT NULL THEN
        SELECT max(capturada_en) INTO v_capturada FROM cuotas WHERE partido_id = NEW.partido_id AND lote = NEW.lote_cuotas;
        IF v_capturada IS NULL THEN
            RAISE EXCEPTION 'Las cuotas % de la predicción no son de ese partido (%)', NEW.lote_cuotas, NEW.partido_id
                USING ERRCODE = 'check_violation';
        ELSIF v_capturada > NEW.info_hasta THEN
            RAISE EXCEPTION 'La predicción del partido % (info_hasta %) es anterior a sus cuotas (%)', NEW.partido_id, NEW.info_hasta, v_capturada
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER trg_predicciones_defensa BEFORE INSERT ON predicciones
    FOR EACH ROW EXECUTE FUNCTION defender_prediccion();

CREATE OR REPLACE FUNCTION validar_pick_coherencia() RETURNS trigger
LANGUAGE plpgsql AS
$$
DECLARE pr record; q record; v_inicio timestamptz;
BEGIN
    SELECT partido_id, info_hasta, lote_cuotas INTO pr FROM predicciones WHERE id = NEW.prediccion_id;
    SELECT partido_id, casa_id, seleccion, cuota, capturada_en INTO q FROM cuotas WHERE id = NEW.cuota_id;
    SELECT inicio INTO v_inicio FROM partidos WHERE id = NEW.partido_id;
    IF pr.partido_id IS DISTINCT FROM NEW.partido_id THEN
        RAISE EXCEPTION 'El pick es del partido % y su predicción del %', NEW.partido_id, pr.partido_id USING ERRCODE = 'check_violation';
    END IF;
    IF (q.partido_id, q.casa_id, q.seleccion, q.cuota) IS DISTINCT FROM (NEW.partido_id, NEW.casa_id, NEW.seleccion, NEW.cuota_sugerida) THEN
        RAISE EXCEPTION 'El pick (partido %, casa %, % a %) no coincide con su cuota %', NEW.partido_id, NEW.casa_id, NEW.seleccion,
                        NEW.cuota_sugerida, NEW.cuota_id USING ERRCODE = 'check_violation';
    END IF;
    IF q.capturada_en >= v_inicio THEN
        RAISE EXCEPTION 'La cuota del pick (%) no es de antes del inicio del partido % (%)', q.capturada_en, NEW.partido_id, v_inicio
            USING ERRCODE = 'check_violation';
    END IF;
    IF pr.lote_cuotas IS NOT NULL AND q.capturada_en > pr.info_hasta THEN
        RAISE EXCEPTION 'La cuota del pick (%) es posterior a la predicción % (%)', q.capturada_en, NEW.prediccion_id, pr.info_hasta
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER trg_picks_coherencia BEFORE INSERT ON picks
    FOR EACH ROW EXECUTE FUNCTION validar_pick_coherencia();
