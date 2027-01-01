"""Serveur local du chatbot avec comptes et conversations enregistrées (aucune dépendance en plus).

  ollama serve                       (si Ollama n'est pas déjà lancé)
  python scripts/serveur.py          puis ouvre http://localhost:8000

Variables facultatives : RAG_HOST (127.0.0.1 par défaut), RAG_PORT (8000), RAG_DB (chemin de la base),
COOKIE_SECURE=1 (à mettre dès que le site est servi en HTTPS).
"""
import json, os, re, sys, threading, time, traceback
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import comptes
from comptes import ErreurCompte
from chatbot import Chatbot, verifier_ollama, appeler_ollama, MODELE_REP, MODELE_TRAD, REDACTION

PAGE = Path(__file__).resolve().parent.parent / "web" / "index.html"
bot = None
VERROU_BOT = threading.Lock()   # une question à la fois : le modèle et le GPU sont partagés entre tous les comptes
SECURE = os.environ.get("COOKIE_SECURE") == "1"
CONV = re.compile(r"^/api/conversations/([0-9a-f]{32})(/rename|/delete)?$")
CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class Handler(BaseHTTPRequestHandler):
    # ------------------------------------------------------------ utilitaires
    def _envoyer(self, code, corps, type_="application/json; charset=utf-8", entetes=()):
        data = corps if isinstance(corps, bytes) else json.dumps(corps, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if type_.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        else:
            self.send_header("Cache-Control", "no-store")
        for k, v in entetes:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _jeton(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c["session"].value if "session" in c else None

    def _cookie(self, jeton, duree):
        return ("Set-Cookie", f"session={jeton}; HttpOnly; SameSite=Lax; Path=/; Max-Age={duree}" + ("; Secure" if SECURE else ""))

    def _utilisateur(self):
        return comptes.utilisateur_de_session(self._jeton())

    def _corps_json(self):
        """Lit le JSON de la requête. Refuse ce qui n'est pas du JSON ou vient d'un autre site (protection CSRF)."""
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise ErreurCompte("Requête invalide.", 415)
        origine = self.headers.get("Origin")
        if origine and origine.split("://", 1)[-1] != self.headers.get("Host"):
            raise ErreurCompte("Origine refusée.", 403)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20000:
            raise ErreurCompte("Requête trop grande.", 413)
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ErreurCompte("JSON invalide.")
        return d if isinstance(d, dict) else {}

    def _protege(self, f):
        try:
            return f()
        except ErreurCompte as e:
            self._envoyer(e.code, {"erreur": e.message})
        except (ConnectionError, BrokenPipeError):
            print("le navigateur a fermé la connexion avant la réponse (la réponse est quand même enregistrée)", flush=True)
        except Exception as e:
            traceback.print_exc()
            try:
                self._envoyer(500, {"erreur": str(e)[:200]})
            except ConnectionError:
                pass

    def _exiger_utilisateur(self):
        u = self._utilisateur()
        if not u:
            raise ErreurCompte("Non connecté.", 401)
        return u

    # ------------------------------------------------------------ GET
    def do_GET(self):
        self._protege(self._get)

    def _get(self):
        if self.path in ("/", "/index.html"):
            return self._envoyer(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/me":
            return self._envoyer(200, {"user": self._exiger_utilisateur()})
        if self.path == "/api/conversations":
            u = self._exiger_utilisateur()
            return self._envoyer(200, {"conversations": comptes.lister(u["id"])})
        m = CONV.match(self.path)
        if m and not m.group(2):
            u = self._exiger_utilisateur()
            conv = comptes.obtenir(u["id"], m.group(1))
            if not conv:
                raise ErreurCompte("Conversation introuvable.", 404)
            return self._envoyer(200, conv)
        self._envoyer(404, {"erreur": "introuvable"})

    # ------------------------------------------------------------ POST
    def do_POST(self):
        self._protege(self._post)

    def _post(self):
        d = self._corps_json()
        if self.path == "/api/register":
            u = comptes.creer_compte(d.get("email"), d.get("nom"), str(d.get("password", "")))
            return self._envoyer(200, {"user": u}, entetes=[self._cookie(comptes.creer_session(u["id"]), comptes.DUREE_SESSION)])
        if self.path == "/api/login":
            u = comptes.verifier_connexion(d.get("email"), str(d.get("password", "")), self.client_address[0])
            return self._envoyer(200, {"user": u}, entetes=[self._cookie(comptes.creer_session(u["id"]), comptes.DUREE_SESSION)])
        if self.path == "/api/logout":
            comptes.fermer_session(self._jeton())
            return self._envoyer(200, {"ok": True}, entetes=[self._cookie("", 0)])
        if self.path == "/api/account/delete":
            u = self._exiger_utilisateur()
            comptes.supprimer_compte(u["id"], str(d.get("password", "")))
            return self._envoyer(200, {"ok": True}, entetes=[self._cookie("", 0)])
        m = CONV.match(self.path)
        if m and m.group(2):
            u = self._exiger_utilisateur()
            if m.group(2) == "/rename":
                comptes.renommer(u["id"], m.group(1), d.get("titre"))
            else:
                comptes.supprimer(u["id"], m.group(1))
            return self._envoyer(200, {"ok": True})
        if self.path == "/chat":
            return self._chat(d)
        self._envoyer(404, {"erreur": "introuvable"})

    def _chat(self, d):
        u = self._exiger_utilisateur()
        question = str(d.get("message", "")).strip()[:1000]
        if not question:
            raise ErreurCompte("Message vide.")
        cid = d.get("conversation_id")
        if cid:
            if not (isinstance(cid, str) and re.fullmatch(r"[0-9a-f]{32}", cid)) or not comptes.obtenir(u["id"], cid):
                raise ErreurCompte("Conversation introuvable.", 404)
        else:
            cid = comptes.creer_conversation(u["id"], question)
        hist = comptes.historique_modele(u["id"], cid)
        comptes.ajouter_message(u["id"], cid, "user", question)      # enregistré tout de suite : rien n'est perdu si la page se ferme
        t0 = time.time()
        with VERROU_BOT:
            rep = bot.repondre(question, hist)
        print(f"réponse prête en {time.time() - t0:.1f} s", flush=True)  # durée seulement, pas la question
        comptes.ajouter_message(u["id"], cid, "assistant", rep["reponse"], rep.get("sources"), rep.get("original", ""), rep.get("urgence"))
        conv = comptes.obtenir(u["id"], cid)
        self._envoyer(200, dict(rep, conversation_id=cid, titre=conv["titre"]))

    def log_message(self, *a):  # pas de journal des requêtes (vie privée)
        pass


if __name__ == "__main__":
    comptes.init()
    for probleme in verifier_ollama():
        print("ATTENTION :", probleme, "(sans cela : extraits en anglais, pas de reformulation)")
    print(f"Modèles Ollama : rédaction = {MODELE_REP if REDACTION else '(désactivée)'} | traduction = {MODELE_TRAD}")
    print(f"Base des comptes et conversations : {comptes.DB}")
    print("Chargement (corpus, embeddings, modèle)... patiente 1 à 2 minutes.")
    bot = Chatbot()
    def _chauffer():  # charge les modèles Ollama en mémoire pendant que le serveur démarre
        for m in dict.fromkeys([MODELE_REP, MODELE_TRAD]):
            appeler_ollama(m, "ok", 300, max_tokens=1)
    threading.Thread(target=_chauffer, daemon=True).start()
    hote, port = os.environ.get("RAG_HOST", "127.0.0.1"), int(os.environ.get("RAG_PORT", "8000"))
    print(f"Prêt : ouvre http://localhost:{port}")
    ThreadingHTTPServer((hote, port), Handler).serve_forever()
