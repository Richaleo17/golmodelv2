-- Códigos personales con caducidad y bitácora de lo que hace el administrador (docs/arquitectura/03_datos.md). Solo agrega. Idempotente.
--
-- `codigo_caduca_en`: el valor por defecto llena también las filas que ya estaban, así que los códigos vigentes caducan a los 90 días de aplicar
-- esta migración. Después la app escribe el suyo (config.yaml, usuarios.codigo_dias); el de aquí solo lo usa la versión anterior de la app, que
-- no conoce la columna.
ALTER TABLE usuarios_app ADD COLUMN IF NOT EXISTS codigo_caduca_en timestamptz NOT NULL DEFAULT now() + interval '90 days';
-- `tokens_desde`: las sesiones que esa persona abrió antes de este segundo ya no valen. NULL = nunca se le ha cambiado el código.
ALTER TABLE usuarios_app ADD COLUMN IF NOT EXISTS tokens_desde timestamptz;

CREATE TABLE IF NOT EXISTS acciones_admin (
    id          bigserial PRIMARY KEY,
    hecho_en    timestamptz NOT NULL DEFAULT now(),
    actor       text        NOT NULL,        -- 'admin', o el guion que lo hizo
    ip          text,
    dispositivo text,
    accion      text        NOT NULL,        -- 'usuario_alta', 'alias_resuelto', 'conflicto_resuelto'…
    objeto      text        NOT NULL,        -- sobre qué: 'usuario:7', 'conflicto:12'…
    antes       jsonb,                       -- el valor que había (NULL si es algo nuevo)
    despues     jsonb
);
CREATE OR REPLACE TRIGGER trg_acciones_admin_inmutable BEFORE UPDATE OR DELETE ON acciones_admin
    FOR EACH ROW EXECUTE FUNCTION bloquear_mutacion();
CREATE OR REPLACE TRIGGER trg_acciones_admin_truncate BEFORE TRUNCATE ON acciones_admin
    FOR EACH STATEMENT EXECUTE FUNCTION bloquear_mutacion();
