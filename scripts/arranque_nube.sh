#!/bin/sh
# Un solo contenedor: base lista → proceso de cierre, vigilado → la app pública (API + PWA en /app/) en $PORT.
# La API exige contraseña en todo menos /salud, /_stcore/health, /auth/* y los archivos de /app/ (fail-closed:
# sin APP_PASSWORD o sin APP_SECRET responde 503 y el log dice cuál falta). Streamlit ya no se expone aquí; sigue
# disponible en local (docker compose).
#
# Este guion se queda al frente del contenedor: cuando Render lo apaga (SIGTERM), avisa a los dos procesos y espera a que
# terminen. Si la app termina sola, apaga el cierre y sale con el código de la app, para que Render levante otro contenedor.
set -e
export UI_BIND=0.0.0.0
python scripts/iniciar_nube.py

# Pide a esos procesos que terminen y espera a que lo hagan. Insiste: un aviso que llega a un proceso que apenas nace se pierde.
# Con `plazo`, al que siga ahí pasados esos segundos lo termina a la fuerza.
plazo=0
terminar() {
    for p in "$@"; do kill "$p" 2>/dev/null || :; done
    for p in "$@"; do
        van=0
        while kill "$p" 2>/dev/null; do
            sleep 1
            van=$((van + 1))
            [ "$van" -ne "$plazo" ] || { echo "No atendió el aviso en $plazo s y se termina a la fuerza: $p"; kill -9 "$p" 2>/dev/null || :; }
        done
    done
}

# El proceso de cierre no termina solo. Si termina, aquí se dice cómo y se lanza otro a los 10 s; si dura menos de un minuto una y otra vez,
# la espera se duplica hasta 160 s para no quitarle el procesador a la app.
# El de cierre se da 20 s para despedirse (jobs/cierre.py) y Render espera 30: a los 25 ya no va a atender el aviso.
vigilar_cierre() {
    plazo=25
    # $! es lo último que se lanzó: el proceso o la pausa. El aviso se atiende una vez: repetido, en dash volvería a empezar la cuenta.
    trap 'trap "" TERM; terminar $!; exit 0' TERM
    pausa=10
    while :; do
        desde=$(date +%s)
        python -m golmodel.jobs.cierre &
        codigo=0
        wait $! || codigo=$?
        duro=$(($(date +%s) - desde))
        [ "$duro" -lt 60 ] || pausa=10
        echo "cierre: el proceso terminó con código $codigo a los $duro s; se lanza otro en $pausa s"
        sleep "$pausa" &
        wait $! || :
        [ "$pausa" -ge 160 ] || pausa=$((pausa * 2))
    done
}

vigilar_cierre &
vigilante=$!
# uvicorn atiende el aviso y al final se lo repite a sí mismo: con el aviso apagado de origen, termina como cualquier programa y alcanza a
# guardar lo pendiente.
(trap '' TERM; exec uvicorn golmodel.api.main:app --host 0.0.0.0 --port "${PORT:-8000}") &
api=$!
trap 'terminar "$api" "$vigilante"; exit 0' TERM INT
codigo=0
wait "$api" || codigo=$?
echo "app: el proceso terminó con código $codigo"
terminar "$vigilante"
exit "$codigo"
