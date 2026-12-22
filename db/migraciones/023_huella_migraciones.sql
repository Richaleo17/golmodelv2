-- Huella (sha256) de cada archivo al aplicarse: con ella se nota si uno ya aplicado cambió después. La llena src/golmodel/migraciones.py,
-- también en las filas anteriores a esta columna. Idempotente.
ALTER TABLE migraciones ADD COLUMN IF NOT EXISTS huella text;
