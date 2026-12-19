#!/data/data/com.termux/files/usr/bin/sh
# Garde le serveur en vie : récupère la dernière version, le lance,
# et le relance 5 secondes après s'il s'arrête (mise à jour, plantage).
cd "$(dirname "$0")" || exit 1
while true; do
    # Le journal ne grossit pas au-delà de 1 Mo.
    if [ -f journal.txt ] && [ "$(wc -c < journal.txt)" -gt 1000000 ]; then
        tail -n 500 journal.txt > journal.old && mv journal.old journal.txt
    fi
    echo "--- $(date '+%d/%m %H:%M:%S') démarrage" >> journal.txt
    git pull --ff-only -q >> journal.txt 2>&1
    python serveur.py >> journal.txt 2>&1
    sleep 5
done
