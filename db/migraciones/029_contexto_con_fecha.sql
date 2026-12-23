-- Lo que acompaña a una predicción queda guardado con su hora: los córners y tarjetas que muestra el Diario, y cada cambio en las bajas de un
-- partido (docs/arquitectura/03_datos.md). Solo agrega. Idempotente.
--
-- Primero espera `partidos`, que piden las llaves foráneas, sin tener nada más. Después necesita `bajas_partido`, y ahí se rinde antes de que la
-- base busque un abrazo mortal (deadlock_timeout, 1 s): si el contenedor anterior está a media corrida, quien vuelve a intentar es la migración.
LOCK TABLE partidos IN SHARE ROW EXCLUSIVE MODE;
SET LOCAL lock_timeout = '500ms';
LOCK TABLE bajas_partido IN ACCESS EXCLUSIVE MODE;

CREATE TABLE IF NOT EXISTS mercados_extra_registro (
    id             bigserial PRIMARY KEY,
    partido_id     bigint           NOT NULL REFERENCES partidos(id),
    mercado        text             NOT NULL CHECK (mercado IN ('corners', 'tarjetas')),
    lado           text             NOT NULL CHECK (lado IN ('mas', 'menos')),       -- de la línea, en el total del partido
    linea          numeric(4,1)     NOT NULL,
    p              double precision NOT NULL CHECK (p > 0 AND p < 1),
    version        text             NOT NULL,                                        -- del modelo (modelos/corners.py)
    registrado_en  timestamptz      NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_mercados_extra_registro ON mercados_extra_registro (partido_id, mercado, registrado_en DESC);
CREATE OR REPLACE TRIGGER trg_mercados_extra_registro_inmutable BEFORE UPDATE OR DELETE ON mercados_extra_registro
    FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_mercados_extra_registro_truncate BEFORE TRUNCATE ON mercados_extra_registro
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();

-- Bajas: `partido_id` queda solo en la lista vigente y la que deja de estarlo pasa a `partido_id` NULL con su `retirada_en`. La versión anterior
-- de la app busca y borra por `partido_id`: sigue viendo una sola lista, sin repetidos, y no alcanza el historial. `captura_partido_id` dice de
-- qué partido es cada fila, vigente o no; si quien inserta no la conoce, la llena el trigger.
ALTER TABLE bajas_partido ADD COLUMN IF NOT EXISTS captura_partido_id bigint REFERENCES partidos(id);
ALTER TABLE bajas_partido ADD COLUMN IF NOT EXISTS retirada_en timestamptz;
UPDATE bajas_partido SET captura_partido_id = partido_id WHERE captura_partido_id IS NULL;

CREATE OR REPLACE FUNCTION bajas_partido_de_quien() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.captura_partido_id := COALESCE(NEW.captura_partido_id, NEW.partido_id);
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER trg_bajas_partido_de_quien BEFORE INSERT ON bajas_partido
    FOR EACH ROW EXECUTE FUNCTION bajas_partido_de_quien();

ALTER TABLE bajas_partido DROP CONSTRAINT IF EXISTS bajas_partido_pkey;
ALTER TABLE bajas_partido ALTER COLUMN partido_id DROP NOT NULL;
ALTER TABLE bajas_partido ADD CONSTRAINT bajas_partido_pkey PRIMARY KEY (captura_partido_id, lado, jugador, capturado_en);
CREATE UNIQUE INDEX IF NOT EXISTS ux_bajas_partido_vigente ON bajas_partido (partido_id, lado, jugador);
ALTER TABLE bajas_partido DROP CONSTRAINT IF EXISTS bajas_partido_vigente_check;
ALTER TABLE bajas_partido ADD CONSTRAINT bajas_partido_vigente_check
    CHECK (CASE WHEN partido_id IS NULL THEN retirada_en IS NOT NULL ELSE partido_id = captura_partido_id AND retirada_en IS NULL END);
