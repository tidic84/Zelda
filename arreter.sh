#!/data/data/com.termux/files/usr/bin/sh
# Arrête le superviseur puis le serveur.
cd "$(dirname "$0")" || exit 1
for f in superviseur.pid serveur.pid; do
    [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null
    rm -f "$f"
done
termux-wake-unlock
echo "Serveur arrêté."
