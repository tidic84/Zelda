#!/data/data/com.termux/files/usr/bin/sh
# Copié dans ~/.termux/boot/ : lancé par Termux:Boot au démarrage du téléphone.
termux-wake-lock
sleep 30   # laisse le temps au Wi-Fi et à Tailscale de se connecter
exec "$HOME/telephone-mcp/demarrer.sh"
