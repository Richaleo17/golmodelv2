-- Un alias de equipo puede valer solo en una liga: dos clubes se llaman igual en países distintos (docs/arquitectura/03_datos.md).
--   * Con `fuente` y sin `liga_id`: así llama esa fuente al equipo, en cualquier liga. Son todos los que ya hay; ninguno cambia.
--   * Con `liga_id` y sin `fuente`: en esa liga ese nombre es ese equipo, lo diga la fuente que lo diga. Manda sobre el anterior.
-- La llave (fuente, nombre_externo) se queda: impide repetir los del primer tipo y es la que nombra la versión anterior de la app en sus
-- ON CONFLICT. Los del segundo no chocan con ella porque su `fuente` es NULL; a ellos los cuida el índice nuevo. Idempotente.
--
-- Primero espera la tabla de alias sin tener nada más. Después necesita `ligas`, y ahí se rinde antes de que la base busque un abrazo mortal
-- (deadlock_timeout, 1 s): así, si el contenedor anterior está a media corrida, quien vuelve a intentar es la migración.
LOCK TABLE equipo_alias IN ACCESS EXCLUSIVE MODE;
SET LOCAL lock_timeout = '500ms';

ALTER TABLE equipo_alias ADD COLUMN IF NOT EXISTS liga_id smallint REFERENCES ligas(id);

DO $$
DECLARE repetidos text;
BEGIN
    SELECT string_agg(format('«%s» (%s)', nombre_externo, coalesce(fuente, 'liga ' || liga_id)), ', ' ORDER BY nombre_externo, fuente, liga_id)
        INTO repetidos
        FROM (SELECT fuente, liga_id, nombre_externo FROM equipo_alias GROUP BY 1, 2, 3 HAVING count(*) > 1) r;
    IF repetidos IS NOT NULL THEN
        RAISE EXCEPTION 'hay alias repetidos en equipo_alias: %. No se cambió nada; deja una fila de cada uno', repetidos
            USING ERRCODE = 'unique_violation';
    END IF;
    IF to_regclass('equipo_alias_fuente_nombre_externo_key') IS NULL THEN
        ALTER TABLE equipo_alias ADD CONSTRAINT equipo_alias_fuente_nombre_externo_key UNIQUE (fuente, nombre_externo);
    END IF;
END $$;

ALTER TABLE equipo_alias ALTER COLUMN fuente DROP NOT NULL;
ALTER TABLE equipo_alias DROP CONSTRAINT IF EXISTS equipo_alias_alcance_check;
ALTER TABLE equipo_alias ADD CONSTRAINT equipo_alias_alcance_check CHECK ((fuente IS NULL) <> (liga_id IS NULL));
CREATE UNIQUE INDEX IF NOT EXISTS ux_equipo_alias_liga ON equipo_alias (liga_id, nombre_externo);
