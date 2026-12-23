-- La última señal de vida de cada proceso (docs/arquitectura/04_procesos.md). Una fila por proceso, que se reescribe: dice si sigue vivo, no guarda
-- historia. `detalle` trae la corrida que lleva a la mitad, si lleva una. Solo agrega. Idempotente.
CREATE TABLE IF NOT EXISTS latidos (
    proceso  text        PRIMARY KEY,
    ultimo   timestamptz NOT NULL,
    detalle  jsonb
);

-- La primera señal la da la migración: mientras arranca el contenedor nuevo nadie late (el anterior no sabe hacerlo) y eso no es una alarma. Si
-- después un proceso nunca llega a dar la suya, sí se nota.
INSERT INTO latidos (proceso, ultimo) VALUES ('cierre', now()), ('auto', now()) ON CONFLICT (proceso) DO NOTHING;
