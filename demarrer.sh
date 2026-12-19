#!/data/data/com.termux/files/usr/bin/sh
# Lance le serveur MCP en arrière-plan (une seule fois).
cd "$(dirname "$0")" || exit 1
if [ -f superviseur.pid ] && kill -0 "$(cat superviseur.pid)" 2>/dev/null; then
    echo "Le serveur tourne déjà. Journal : $(pwd)/journal.txt"
    exit 0
fi
termux-wake-lock
nohup sh superviseur.sh > /dev/null 2>&1 &
echo $! > superviseur.pid
echo "Serveur lancé. Journal : $(pwd)/journal.txt"
