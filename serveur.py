#!/usr/bin/env python3
"""
telephone-mcp : serveur MCP pour piloter ton téléphone Android depuis Claude.

Il tourne dans Termux, avec Termux:API, et n'utilise que la bibliothèque
standard de Python (rien à installer avec pip).

Transport : MCP « Streamable HTTP », en mode simple (sans état, réponses JSON).
Adresse   : http://<téléphone>:8766/<secret>/mcp
Accès     : TailSocks (appli Tailscale de F-Droid) publie le port 8766 avec
            Tailscale Funnel, directement depuis le téléphone.
Sécurité  : le secret dans l'adresse (ou « Authorization: Bearer <secret> »).
            Par défaut le serveur n'écoute que sur le téléphone lui-même
            (127.0.0.1) ; avec --host 0.0.0.0, seules les machines de ton
            réseau Tailscale (100.x.y.z) sont acceptées.

Validation : au premier appel, une notification « Autoriser Claude ? » arrive sur
            le téléphone ; un appui sur « Autoriser 1 h » ouvre l'accès pour une heure.

Lancement : ./demarrer.sh (qui relance le serveur tout seul s'il s'arrête).
"""

import argparse
import datetime as dt
import hmac
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "0.3.0"
REPO = Path(__file__).resolve().parent
CONFIG = Path.home() / ".config" / "telephone-mcp" / "config.json"
PID_FILE = REPO / "serveur.pid"

PROTOCOLES = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

# Réseaux autorisés : Tailscale (IPv4 et IPv6) et le téléphone lui-même.
RESEAUX_OK = [ipaddress.ip_network(n) for n in
              ("100.64.0.0/10", "fd7a:115c:a1e0::/48", "127.0.0.0/8", "::1/128")]

# Noms courants -> nom de paquet Android, pour open_app.
APPS_CONNUES = {
    "spotify": "com.spotify.music",
    "maps": "com.google.android.apps.maps",
    "google maps": "com.google.android.apps.maps",
    "youtube": "com.google.android.youtube",
    "youtube music": "com.google.android.apps.youtube.music",
    "whatsapp": "com.whatsapp",
    "messages": "com.google.android.apps.messaging",
    "chrome": "com.android.chrome",
    "gmail": "com.google.android.gm",
    "agenda": "com.google.android.calendar",
    "calendar": "com.google.android.calendar",
    "appareil photo": "com.android.camera",
    "camera": "com.android.camera",
    "discord": "com.discord",
    "instagram": "com.instagram.android",
    "waze": "com.waze",
    "termux": "com.termux",
}


# --------------------------------------------------------------------------- outils système

def lancer(cmd, timeout=20, avec_erreurs=True, entree=None):
    """Lance une commande (liste d'arguments, jamais de shell) et rend (code, sortie)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=entree)
    except FileNotFoundError:
        return 127, f"Commande introuvable : {cmd[0]} (Termux:API est-il installé ?)"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]} n'a pas répondu en {timeout} s."
    sortie = p.stdout or ""
    if p.stderr.strip() and (avec_erreurs or p.returncode != 0):
        sortie += "\n" + p.stderr
    return p.returncode, sortie.strip()


def termux_json(cmd, timeout=20):
    code, out = lancer(cmd, timeout, avec_erreurs=False)
    if code != 0:
        raise RuntimeError(out or f"{cmd[0]} a échoué (code {code}).")
    try:
        return json.loads(out) if out else None
    except json.JSONDecodeError:
        raise RuntimeError(out)


def ouvrir_intent(action, data=None, paquet=None, extras=None):
    """Ouvre une activité Android avec « am start »."""
    cmd = ["am", "start", "-a", action]
    if data:
        cmd += ["-d", data]
    for k, v in (extras or {}).items():
        cmd += ["-e", k, v]
    if paquet:
        cmd.append(paquet)
    code, out = lancer(cmd)
    if code != 0 or "Error" in out:
        raise RuntimeError(out or "am start a échoué.")
    return out


def git(*args, timeout=60):
    return lancer(["git", "-C", str(REPO), *args], timeout)


def commit_actuel():
    code, out = git("rev-parse", "--short", "HEAD")
    return out if code == 0 else "?"


def quitter_bientot(delai=1.5):
    """Arrête le serveur juste après la réponse ; le superviseur le relance."""
    def _stop():
        time.sleep(delai)
        os._exit(0)
    threading.Thread(target=_stop, daemon=True).start()


# --------------------------------------------------------------------------- validation sur le téléphone
#
# Tant que tu n'as pas appuyé sur « Autoriser » dans la notification, les outils
# refusent de travailler (sauf server_version et update_server). Le bouton de la
# notification écrit sa réponse dans un petit fichier que le serveur relit.

SESSION_DUREE = 3600                       # durée d'une autorisation, en secondes
ATTENTE_MAX = 30                           # temps laissé pour appuyer sur le bouton
SANS_VALIDATION = {"server_version", "update_server"}
REPONSE = CONFIG.parent / "reponse"        # écrit par les boutons de la notification
SESSION = CONFIG.parent / "session.json"   # garde l'autorisation après un redémarrage
NOTIF_ID = "telephone-mcp"


class Validation:
    def __init__(self):
        self.verrou = threading.Lock()
        self.jeton = None          # jeton de la notification en attente
        self.demande_le = 0.0
        self.refus_le = 0.0
        self.minuteur = None
        try:
            self.jusqua = float(json.loads(SESSION.read_text())["jusqua"])
        except (OSError, ValueError, KeyError):
            self.jusqua = 0.0

    def _notifier(self, *args):
        lancer(["termux-notification", "--id", NOTIF_ID, *args])

    def _bouton(self, texte):
        """Commande lancée par un bouton : écrit « texte » dans le fichier de réponse."""
        return f"echo {texte} > '{REPONSE}'"

    def _ouvrir(self):
        self.jusqua = time.time() + SESSION_DUREE
        self.jeton = None
        SESSION.write_text(json.dumps({"jusqua": self.jusqua}))
        fin = dt.datetime.fromtimestamp(self.jusqua)
        self._notifier("--title", "Claude a accès au téléphone",
                       "--content", f"Jusqu'à {fin:%H:%M}", "--ongoing", "--alert-once",
                       "--button1", "Couper l'accès", "--button1-action", self._bouton("couper"))
        if self.minuteur:
            self.minuteur.cancel()
        self.minuteur = threading.Timer(SESSION_DUREE, self._fermer)
        self.minuteur.daemon = True
        self.minuteur.start()

    def _fermer(self):
        self.jusqua = 0.0
        SESSION.unlink(missing_ok=True)
        lancer(["termux-notification-remove", NOTIF_ID])

    def _lire_reponse(self):
        """Lit ce qu'un bouton a écrit : ok:<jeton>, non:<jeton> ou couper."""
        try:
            texte = REPONSE.read_text().strip()
        except OSError:
            return
        REPONSE.unlink(missing_ok=True)
        if texte == "couper":
            self._fermer()
        elif self.jeton and texte == f"ok:{self.jeton}":
            self._ouvrir()
        elif self.jeton and texte == f"non:{self.jeton}":
            self.jeton = None
            self.refus_le = time.time()
            lancer(["termux-notification-remove", NOTIF_ID])

    def _demander(self, outil):
        self.jeton = secrets.token_hex(8)
        self.demande_le = time.time()
        self._notifier("--title", "Autoriser Claude ?",
                       "--content", f"Claude veut utiliser ton téléphone ({outil}) pendant 1 heure.",
                       "--priority", "high", "--vibrate", "200,100,200",
                       "--button1", "Autoriser 1 h", "--button1-action", self._bouton(f"ok:{self.jeton}"),
                       "--button2", "Refuser", "--button2-action", self._bouton(f"non:{self.jeton}"))

    def verifier(self, outil):
        """Laisse passer si l'accès est ouvert, sinon demande et attend le bouton."""
        with self.verrou:
            self._lire_reponse()
            if self.jusqua and time.time() >= self.jusqua:
                self._fermer()
            if time.time() < self.jusqua:
                return
            if time.time() - self.refus_le < 60:
                raise RuntimeError("Accès refusé sur le téléphone. Réessaie dans une minute.")
            if not self.jeton or time.time() - self.demande_le > 120:
                self._demander(outil)
            fin = time.time() + ATTENTE_MAX
            while time.time() < fin:
                time.sleep(1)
                self._lire_reponse()
                if time.time() < self.jusqua:
                    return
                if not self.jeton:  # refusé pendant l'attente
                    raise RuntimeError("Accès refusé sur le téléphone.")
            raise RuntimeError("En attente de validation : appuie sur « Autoriser 1 h » dans la "
                               "notification du téléphone, puis redemande.")


VALIDATION = None


# --------------------------------------------------------------------------- outils MCP

OUTILS = {}


def outil(description, proprietes=None, requis=(), lecture=True, externe=False):
    def deco(fn):
        OUTILS[fn.__name__] = {
            "fn": fn,
            "def": {
                "name": fn.__name__,
                "description": description,
                "inputSchema": {"type": "object", "properties": proprietes or {},
                                "required": list(requis)},
                "annotations": {"readOnlyHint": lecture, "openWorldHint": externe,
                                "destructiveHint": externe},
            },
        }
        return fn
    return deco


@outil("Niveau et état de la batterie du téléphone.")
def battery_status():
    b = termux_json(["termux-battery-status"])
    return (f"Batterie : {b.get('percentage')} %, {b.get('status', '').lower()}, "
            f"branché : {b.get('plugged', '?')}, température : {b.get('temperature', '?')} °C.")


@outil("Lit les SMS du téléphone, les plus récents d'abord.",
       {"limit": {"type": "integer", "description": "Nombre de SMS (défaut 10, max 100)"},
        "box": {"type": "string", "enum": ["inbox", "sent", "all"],
                "description": "Reçus (inbox, défaut), envoyés (sent) ou tous (all)"},
        "number": {"type": "string", "description": "Seulement les SMS de ce numéro"}})
def read_sms(limit=10, box="inbox", number=None):
    limit = max(1, min(int(limit), 100))
    cmd = ["termux-sms-list", "-l", str(limit), "-t", box]
    if number:
        cmd += ["-f", number]
    sms = termux_json(cmd, timeout=30) or []
    if not sms:
        return "Aucun SMS."
    lignes = []
    for m in sms:
        qui = m.get("sender") or m.get("number") or "?"
        lignes.append(f"[{m.get('received', '?')}] {qui} ({m.get('type', '')}) : {m.get('body', '')}")
    return "\n".join(lignes)


@outil("Envoie un SMS depuis le téléphone, en ton nom. Avant d'appeler cet outil, montre "
       "le message exact et le numéro à l'utilisateur, et attends son accord explicite.",
       {"number": {"type": "string", "description": "Numéro du destinataire (ex : +33612345678)"},
        "text": {"type": "string", "description": "Texte du SMS, envoyé tel quel"}},
       requis=["number", "text"], lecture=False, externe=True)
def send_sms(number, text):
    numero = number.replace(" ", "").replace(".", "")
    if not numero or not all(c.isdigit() or c == "+" for c in numero) or "," in number:
        raise RuntimeError("Numéro invalide : un seul numéro, chiffres et + seulement.")
    if not text.strip():
        raise RuntimeError("Le SMS est vide.")
    # Le texte passe par l'entrée standard, pour être envoyé tel quel.
    code, out = lancer(["termux-sms-send", "-n", numero], timeout=30, entree=text)
    if code != 0:
        raise RuntimeError(out or "termux-sms-send a échoué.")
    return f"SMS envoyé à {numero} ({len(text)} caractères)."


@outil("Liste les applis installées (noms de paquet), pour ensuite en ouvrir une.",
       {"filter": {"type": "string", "description": "Ne garder que les paquets contenant ce mot"}})
def list_apps(filter=None):
    code, out = lancer(["pm", "list", "packages", "-3"])
    if code != 0:
        raise RuntimeError(out)
    paquets = sorted(l.removeprefix("package:") for l in out.splitlines() if l.startswith("package:"))
    if filter:
        paquets = [p for p in paquets if filter.lower() in p.lower()]
    return "\n".join(paquets) or "Aucune appli trouvée."


@outil("Ouvre une appli sur le téléphone, par son nom courant (spotify, maps, youtube...) "
       "ou par son nom de paquet (com.spotify.music).",
       {"app": {"type": "string", "description": "Nom de l'appli ou nom de paquet"}},
       requis=["app"], lecture=False)
def open_app(app):
    paquet = APPS_CONNUES.get(app.strip().lower(), app.strip())
    code, out = lancer(["am", "start", "-a", "android.intent.action.MAIN",
                        "-c", "android.intent.category.LAUNCHER", paquet])
    if code != 0 or "Error" in out:
        # Plan B : monkey trouve tout seul l'écran de lancement de l'appli.
        code2, out2 = lancer(["monkey", "-p", paquet, "-c", "android.intent.category.LAUNCHER", "1"])
        if code2 != 0:
            raise RuntimeError(f"Impossible d'ouvrir {paquet} :\n{out}\n{out2}")
    return f"{paquet} ouvert."


@outil("Ouvre un lien sur le téléphone (page web, lien Spotify, lien geo:).",
       {"url": {"type": "string", "description": "Lien http(s), spotify: ou geo:"}},
       requis=["url"], lecture=False)
def open_url(url):
    schema = urllib.parse.urlparse(url).scheme.lower()
    if schema not in ("http", "https", "spotify", "geo"):
        raise RuntimeError("Seuls les liens http, https, spotify et geo sont acceptés.")
    ouvrir_intent("android.intent.action.VIEW", data=url)
    return f"Lien ouvert : {url}"


@outil("Lance de la musique dans Spotify à partir d'une recherche (titre, artiste, playlist). "
       "Si Spotify ne lance pas la lecture tout seul, la recherche reste ouverte à l'écran.",
       {"query": {"type": "string", "description": "Ce qu'il faut jouer"}},
       requis=["query"], lecture=False)
def play_spotify(query):
    try:
        ouvrir_intent("android.media.action.MEDIA_PLAY_FROM_SEARCH", paquet="com.spotify.music",
                      extras={"query": query,
                              "android.intent.extra.focus": "vnd.android.cursor.item/*"})
        return f"Spotify lance : {query}"
    except RuntimeError:
        ouvrir_intent("android.intent.action.VIEW",
                      data="spotify:search:" + urllib.parse.quote(query))
        return f"Recherche Spotify ouverte : {query} (il reste à appuyer sur lecture)."


@outil("Cherche un lieu dans Google Maps sur le téléphone.",
       {"query": {"type": "string", "description": "Lieu ou recherche (ex : boulangerie Graveson)"}},
       requis=["query"], lecture=False)
def maps_search(query):
    url = "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(query)
    ouvrir_intent("android.intent.action.VIEW", data=url, paquet="com.google.android.apps.maps")
    return f"Google Maps ouvert sur : {query}"


@outil("Ouvre un itinéraire dans Google Maps depuis la position actuelle du téléphone.",
       {"destination": {"type": "string", "description": "Adresse ou lieu d'arrivée"},
        "mode": {"type": "string", "enum": ["driving", "walking", "bicycling", "transit"],
                 "description": "Voiture (défaut), à pied, vélo, transports"},
        "start_navigation": {"type": "boolean",
                             "description": "Lancer directement le guidage (défaut : non)"}},
       requis=["destination"], lecture=False)
def maps_directions(destination, mode="driving", start_navigation=False):
    params = {"api": "1", "destination": destination, "travelmode": mode}
    if start_navigation:
        params["dir_action"] = "navigate"
    url = "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(params)
    ouvrir_intent("android.intent.action.VIEW", data=url, paquet="com.google.android.apps.maps")
    return f"Itinéraire ({mode}) vers {destination} ouvert dans Google Maps."


@outil("Donne la position actuelle du téléphone.",
       {"provider": {"type": "string", "enum": ["network", "gps"],
                     "description": "network (rapide, défaut) ou gps (précis, plus lent)"}})
def get_location(provider="network"):
    pos = termux_json(["termux-location", "-p", provider, "-r", "once"], timeout=60)
    if not pos:
        pos = termux_json(["termux-location", "-p", provider, "-r", "last"])
    if not pos:
        return "Position introuvable."
    lat, lon = pos.get("latitude"), pos.get("longitude")
    return (f"Position : {lat}, {lon} (précision {round(pos.get('accuracy', 0))} m)\n"
            f"https://www.google.com/maps/search/?api=1&query={lat},{lon}")


@outil("Liste les notifications affichées sur le téléphone.")
def list_notifications():
    notifs = termux_json(["termux-notification-list"]) or []
    lignes = [f"[{n.get('when', '')}] {n.get('packageName', '')} : {n.get('title', '')} "
              f"{n.get('content', '')}".strip() for n in notifs]
    return "\n".join(lignes) or "Aucune notification."


@outil("Lit le volume du téléphone, ou le change si level est donné.",
       {"stream": {"type": "string",
                   "enum": ["music", "ring", "notification", "alarm", "system", "call"],
                   "description": "Quel volume (défaut music)"},
        "level": {"type": "integer", "description": "Nouveau niveau (0 au maximum du flux)"}},
       lecture=False)
def set_volume(stream="music", level=None):
    if level is not None:
        code, out = lancer(["termux-volume", stream, str(int(level))])
        if code != 0:
            raise RuntimeError(out)
    flux = termux_json(["termux-volume"]) or []
    for f in flux:
        if f.get("stream") == stream:
            return f"Volume {stream} : {f.get('volume')}/{f.get('max_volume')}"
    return json.dumps(flux, ensure_ascii=False)


@outil("Version du serveur MCP du téléphone (numéro, commit git, date).")
def server_version():
    code, date = git("log", "-1", "--format=%cd", "--date=format:%d/%m/%Y %H:%M")
    return (f"telephone-mcp {VERSION}, commit {commit_actuel()}"
            + (f" du {date}" if code == 0 else "")
            + f", démarré le {DEMARRE:%d/%m/%Y à %H:%M}.")


@outil("Met à jour le serveur MCP du téléphone : récupère la dernière version (git pull) "
       "puis redémarre le serveur. La connexion revient quelques secondes après.",
       {"force_restart": {"type": "boolean",
                          "description": "Redémarrer même s'il n'y a rien de nouveau"}},
       lecture=False)
def update_server(force_restart=False):
    avant = commit_actuel()
    code, out = git("pull", "--ff-only")
    if code != 0:
        raise RuntimeError(f"git pull a échoué :\n{out}")
    apres = commit_actuel()
    if avant == apres and not force_restart:
        return f"Déjà à jour (commit {apres}). Rien à redémarrer."
    _, journal = git("log", "--oneline", f"{avant}..{apres}") if avant != apres else (0, "")
    quitter_bientot()
    msg = (f"Mis à jour : {avant} -> {apres}.\n{journal}\n" if avant != apres
           else "Pas de nouvelle version, ")
    return msg + "Le serveur redémarre, il répond de nouveau dans environ 10 secondes."


# --------------------------------------------------------------------------- MCP (JSON-RPC)

def traiter(msg):
    """Traite un message JSON-RPC ; rend la réponse, ou None pour une notification."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Requête invalide"}}
    ident, methode, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if ident is None:  # notification (ex : notifications/initialized)
        return None

    def ok(resultat):
        return {"jsonrpc": "2.0", "id": ident, "result": resultat}

    if methode == "initialize":
        demande = params.get("protocolVersion")
        return ok({
            "protocolVersion": demande if demande in PROTOCOLES else PROTOCOLES[1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "telephone-mcp", "version": VERSION},
            "instructions": ("Outils pour le téléphone Android de l'utilisateur : lire et envoyer "
                             "des SMS (montre toujours le brouillon et attends son accord avant "
                             "send_sms), applis, "
                             "Spotify, Google Maps, position, notifications, volume, batterie. "
                             "update_server met le serveur à jour et le redémarre."),
        })
    if methode == "ping":
        return ok({})
    if methode == "tools/list":
        return ok({"tools": [o["def"] for o in OUTILS.values()]})
    if methode == "tools/call":
        nom, args = params.get("name"), params.get("arguments") or {}
        if nom not in OUTILS:
            return {"jsonrpc": "2.0", "id": ident,
                    "error": {"code": -32602, "message": f"Outil inconnu : {nom}"}}
        try:
            if nom not in SANS_VALIDATION:
                VALIDATION.verifier(nom)
            texte, erreur = str(OUTILS[nom]["fn"](**args)), False
        except TypeError as e:
            texte, erreur = f"Arguments invalides : {e}", True
        except Exception as e:  # l'erreur est rendue à Claude, le serveur continue
            texte, erreur = str(e), True
        return ok({"content": [{"type": "text", "text": texte}], "isError": erreur})
    return {"jsonrpc": "2.0", "id": ident,
            "error": {"code": -32601, "message": f"Méthode inconnue : {methode}"}}


class Gestionnaire(BaseHTTPRequestHandler):
    server_version = "telephone-mcp"

    def log_message(self, fmt, *args):  # journal discret
        ligne = (fmt % args).replace(SECRET, "<secret>") if SECRET else fmt % args
        sys.stderr.write(f"{dt.datetime.now():%d/%m %H:%M:%S} {self.client_address[0]} {ligne}\n")

    def _repondre(self, code, corps=None):
        data = json.dumps(corps, ensure_ascii=False).encode() if corps is not None else b""
        self.send_response(code)
        if corps is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _autorise(self):
        """Vrai si la machine est sur Tailscale et que le secret est bon. Rend le chemin MCP."""
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
        except ValueError:
            return None
        if not any(ip in r for r in RESEAUX_OK):
            return None
        chemin = urllib.parse.urlsplit(self.path).path
        if chemin.startswith("/telephone/"):  # si le Funnel est monté sur /telephone
            chemin = chemin[len("/telephone"):]
        prefixe = f"/{SECRET}"
        if chemin.startswith(prefixe + "/") and hmac.compare_digest(chemin[:len(prefixe)], prefixe):
            return chemin[len(prefixe):]
        jeton = self.headers.get("Authorization", "")
        if hmac.compare_digest(jeton, f"Bearer {SECRET}"):
            return chemin
        return None

    def do_POST(self):
        chemin = self._autorise()
        if chemin is None:
            return self._repondre(404, {"error": "Not found"})
        if chemin.rstrip("/") != "/mcp":
            return self._repondre(404, {"error": "Not found"})
        try:
            taille = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(taille) or b"null")
        except (ValueError, json.JSONDecodeError):
            return self._repondre(400, {"jsonrpc": "2.0", "id": None,
                                        "error": {"code": -32700, "message": "JSON invalide"}})
        if isinstance(msg, list):
            reponses = [r for r in map(traiter, msg) if r is not None]
            return self._repondre(200, reponses) if reponses else self._repondre(202)
        reponse = traiter(msg)
        return self._repondre(200, reponse) if reponse is not None else self._repondre(202)

    def do_GET(self):
        # Pas de flux SSE : le client se contente des réponses JSON.
        if self._autorise() is None:
            return self._repondre(404, {"error": "Not found"})
        self._repondre(405, {"error": "Utilise POST"})

    do_DELETE = do_GET


# --------------------------------------------------------------------------- démarrage

def lire_secret(nouveau=False):
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    if nouveau or not cfg.get("secret"):
        cfg["secret"] = secrets.token_urlsafe(32)
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(cfg, indent=2))
        CONFIG.chmod(0o600)
    return cfg["secret"]


def mise_a_jour_nocturne(heure=4):
    """Chaque nuit à 4 h : git pull, et redémarrage s'il y a du nouveau."""
    while True:
        maintenant = dt.datetime.now()
        cible = maintenant.replace(hour=heure, minute=0, second=0, microsecond=0)
        if cible <= maintenant:
            cible += dt.timedelta(days=1)
        time.sleep((cible - maintenant).total_seconds())
        avant = commit_actuel()
        code, out = git("pull", "--ff-only")
        sys.stderr.write(f"Mise à jour de la nuit : {out}\n")
        if code == 0 and commit_actuel() != avant:
            os._exit(0)  # le superviseur relance la nouvelle version


DEMARRE = dt.datetime.now()
SECRET = ""


def main():
    global SECRET, VALIDATION
    ap = argparse.ArgumentParser(description="Serveur MCP pour ton téléphone Android.")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 avec TailSocks ; 0.0.0.0 pour un relais par un autre PC")
    ap.add_argument("--new-secret", action="store_true",
                    help="Changer le secret (l'ancienne adresse ne marche plus)")
    ap.add_argument("--show-url", action="store_true", help="Afficher l'adresse et quitter")
    args = ap.parse_args()

    SECRET = lire_secret(args.new_secret)
    if args.show_url:
        print(f"Chemin du connecteur (garde-le secret) : /{SECRET}/mcp")
        return
    PID_FILE.write_text(str(os.getpid()))
    VALIDATION = Validation()
    threading.Thread(target=mise_a_jour_nocturne, daemon=True).start()
    serveur = ThreadingHTTPServer((args.host, args.port), Gestionnaire)
    print(f"telephone-mcp {VERSION} ({commit_actuel()}) écoute sur le port {args.port}", flush=True)
    serveur.serve_forever()


if __name__ == "__main__":
    main()
