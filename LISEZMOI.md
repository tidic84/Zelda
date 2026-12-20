# telephone-mcp

Un serveur MCP qui tourne dans Termux sur ton téléphone, pour que Claude puisse :
lire et envoyer des SMS, ouvrir une appli, lancer de la musique dans Spotify, chercher un lieu
ou un itinéraire dans Google Maps, donner ta position, lire tes notifications,
régler le volume et voir la batterie.

Il se met à jour tout seul (au démarrage du téléphone et chaque nuit à 4 h), et
quand tu demandes à Claude « mets à jour le MCP du téléphone », l'outil
`update_server` fait un `git pull` puis redémarre le serveur.

Rien à installer avec pip : seulement Python et Termux:API.

## Comment Claude joint le téléphone

L'appli Tailscale officielle d'Android ne fait pas de Funnel. On utilise donc
**TailSocks** (F-Droid), un client Tailscale libre qui sait faire Funnel :

Claude → Funnel de TailSocks (https://<nom-du-téléphone>.<ton-tailnet>.ts.net) → 127.0.0.1:8766 dans Termux

Ça marche partout où le téléphone a internet, en 4G dans la voiture aussi, sans PC allumé.
Le serveur n'écoute que sur le téléphone lui-même, et sans le secret il répond « Not found ».

## 1. Sur le téléphone

1. Depuis F-Droid : **Termux**, **Termux:API**, **Termux:Boot** et **TailSocks**.
   Ouvre Termux:Boot une fois. Dans TailSocks, connecte-toi au même compte Tailscale
   que ton PC et active le démarrage au boot.
2. Réglages Android :
   - Termux:API : autoriser **SMS** et **Position**, et lui donner
     l'**accès aux notifications**.
   - Termux : autoriser **Afficher par-dessus les autres applis**, sinon il ne peut
     pas ouvrir Spotify ou Maps quand l'écran est sur une autre appli.
   - Termux, Termux:API, Termux:Boot et TailSocks : batterie **Pas de restrictions**, et sur un
     Xiaomi, activer le **démarrage automatique**.
3. Dans Termux :

   ```
   pkg update && pkg install python git termux-api
   git clone https://github.com/tidic84/Zelda.git ~/telephone-mcp
   cd ~/telephone-mcp
   mkdir -p ~/.termux/boot
   cp boot/telephone-mcp.sh ~/.termux/boot/ && chmod +x ~/.termux/boot/telephone-mcp.sh
   sh demarrer.sh
   python serveur.py --show-url
   ```

   La dernière commande affiche le chemin secret, `/…/mcp`. Garde-le pour l'étape 3.

Commandes utiles : `sh demarrer.sh`, `sh arreter.sh`, `tail journal.txt`.

## 2. Funnel dans TailSocks

Dans TailSocks, écran **Serve** : touche **+**, choisis un service local (proxy HTTP),
cible `127.0.0.1:8766`, port `443`, et active **Public internet (Funnel)**.

Si le bouton Funnel refuse, c'est que ton tailnet n'autorise pas encore Funnel
pour ce téléphone : ajoute-le dans la console d'admin Tailscale (attribut `funnel`
dans `nodeAttrs`). Ton PC Arch l'a déjà, donc ça devrait passer directement.

## 3. Dans Claude

Ajoute un connecteur personnalisé avec l'adresse que TailSocks affiche pour la règle,
suivie du chemin secret :

```
https://<nom-du-téléphone>.<ton-tailnet>.ts.net/<chemin secret>/mcp
```

## Plan B : relais par un PC toujours allumé

Si TailSocks ne te convient pas, un PC du tailnet peut servir de relais
(le serveur MCP du téléphone se lance alors avec `--host 0.0.0.0`, à ajouter dans
`superviseur.sh`). Le fichier `pc-arch/telephone-relais.service` et la commande
`sudo tailscale funnel --bg --https=8443 http://127.0.0.1:8767` font ce relais,
mais le PC doit rester allumé.

## Bon à savoir

- **Validation :** au premier appel, une notification « Autoriser Claude ? » arrive sur
  le téléphone. « Autoriser 1 h » ouvre l'accès pour une heure, et une notification
  « Claude a accès » permet de le couper avant. Sans appui dans les 30 secondes, l'outil
  répond « en attente de validation ». `server_version` et `update_server` n'en ont pas besoin.

- La première fois qu'un outil lit les SMS ou la position, Android peut afficher
  une demande d'autorisation sur le téléphone.
- `play_spotify` demande à Spotify de jouer la recherche. Si Spotify ne démarre pas
  la lecture tout seul, la recherche reste ouverte à l'écran.
- Pour changer le secret : `python serveur.py --new-secret --show-url`, puis
  `sh arreter.sh && sh demarrer.sh`, et mets à jour l'adresse du connecteur.
- `send_sms` envoie un SMS en ton nom, derrière la validation par bouton. Claude doit te
  montrer le message et le numéro, et attendre ton accord, avant de l'appeler. Il ne passe aucun appel.
