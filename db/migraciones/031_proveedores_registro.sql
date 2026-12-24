-- `llamadas_api` acepta a los proveedores que faltaban: anthropic (con costo), open_meteo y github (gratis). La lista anterior (019) va completa,
-- así que ninguna fila guardada deja de valer y la versión anterior de la app sigue escribiendo igual. Quitar y poner la regla es una sola orden: la
-- tabla se aparta una vez y nunca queda sin regla. Quien esté anotando una llamada en ese instante la guarda en su cola y la escribe después. Idempotente.
ALTER TABLE llamadas_api
    DROP CONSTRAINT IF EXISTS llamadas_api_proveedor_check,
    ADD CONSTRAINT llamadas_api_proveedor_check CHECK (proveedor IN
        ('api_football','odds_api','understat','football_data_csv','football_data_org','thesportsdb','nflverse','tennis_data','espn','fotmob',
         'sackmann','livescore','anthropic','open_meteo','github'));
