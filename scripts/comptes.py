"""Comptes, sessions et conversations enregistrées (SQLite, bibliothèque standard uniquement).

Base : data/app.db (variable RAG_DB pour changer le chemin). Rien n'est stocké en clair côté mot de passe :
scrypt + sel aléatoire ; le jeton de session n'est stocké que sous forme de hash SHA-256.
"""
import hashlib, hmac, json, os, re, secrets, sqlite3, threading, time, uuid
from contextlib import contextmanager
from pathlib import Path

DB = Path(os.environ.get("RAG_DB", Path(__file__).resolve().parent.parent / "data" / "app.db"))
DUREE_SESSION = 30 * 86400          # 30 jours
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,200}\.[^@\s]{2,}$")
MAX_CONVERSATIONS = 500


class ErreurCompte(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message, self.code = message, code


@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, nom TEXT NOT NULL DEFAULT '',
            sel BLOB NOT NULL, hash BLOB NOT NULL, cree REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions (
            jeton TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            cree REAL NOT NULL, expire REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            titre TEXT NOT NULL, cree REAL NOT NULL, maj REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, maj DESC);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY, conv_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role TEXT NOT NULL, texte TEXT NOT NULL, sources TEXT, original TEXT, urgence INTEGER NOT NULL DEFAULT 0,
            cree REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conv_id, id);
        """)
        c.execute("DELETE FROM sessions WHERE expire < ?", (time.time(),))


# ------------------------------------------------------------------ mots de passe
def _hash(mdp, sel):
    return hashlib.scrypt(mdp.encode("utf-8"), salt=sel, n=2 ** 14, r=8, p=1, dklen=32)


_FAUX_SEL = os.urandom(16)  # pour garder le même temps de calcul quand l'email est inconnu
_echecs, _verrou = {}, threading.Lock()


def _trop_d_echecs(cle):
    with _verrou:
        t = [x for x in _echecs.get(cle, []) if x > time.time() - 600]
        _echecs[cle] = t
        return len(t) >= 5


def _noter_echec(cle):
    with _verrou:
        _echecs.setdefault(cle, []).append(time.time())


def _utilisateur(row):
    return {"id": row["id"], "email": row["email"], "nom": row["nom"]}


def creer_compte(email, nom, mdp):
    email = (email or "").strip().lower()
    nom = (nom or "").strip()[:60]
    if not EMAIL.match(email):
        raise ErreurCompte("Adresse email invalide.")
    if not (8 <= len(mdp or "") <= 128):
        raise ErreurCompte("Le mot de passe doit faire entre 8 et 128 caractères.")
    sel = os.urandom(16)
    try:
        with db() as c:
            cur = c.execute("INSERT INTO users(email, nom, sel, hash, cree) VALUES (?,?,?,?,?)",
                            (email, nom, sel, _hash(mdp, sel), time.time()))
            return {"id": cur.lastrowid, "email": email, "nom": nom}
    except sqlite3.IntegrityError:
        raise ErreurCompte("Un compte existe déjà avec cet email.", 409)


def verifier_connexion(email, mdp, ip):
    email = (email or "").strip().lower()
    cle = (ip, email)
    if _trop_d_echecs(cle):
        raise ErreurCompte("Trop de tentatives. Réessayez dans quelques minutes.", 429)
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    h = _hash(mdp or "", row["sel"] if row else _FAUX_SEL)
    if row and hmac.compare_digest(h, row["hash"]):
        return _utilisateur(row)
    _noter_echec(cle)
    raise ErreurCompte("Email ou mot de passe incorrect.", 401)


def supprimer_compte(user_id, mdp):
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row or not hmac.compare_digest(_hash(mdp or "", row["sel"]), row["hash"]):
            raise ErreurCompte("Mot de passe incorrect.", 401)
        c.execute("DELETE FROM users WHERE id = ?", (user_id,))  # supprime aussi sessions, conversations, messages


# ------------------------------------------------------------------ sessions
def _h(jeton):
    return hashlib.sha256(jeton.encode()).hexdigest()


def creer_session(user_id):
    jeton = secrets.token_urlsafe(32)
    now = time.time()
    with db() as c:
        c.execute("INSERT INTO sessions(jeton, user_id, cree, expire) VALUES (?,?,?,?)",
                  (_h(jeton), user_id, now, now + DUREE_SESSION))
    return jeton


def utilisateur_de_session(jeton):
    if not jeton:
        return None
    with db() as c:
        row = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.jeton = ? AND s.expire > ?",
                        (_h(jeton), time.time())).fetchone()
    return _utilisateur(row) if row else None


def fermer_session(jeton):
    if jeton:
        with db() as c:
            c.execute("DELETE FROM sessions WHERE jeton = ?", (_h(jeton),))


# ------------------------------------------------------------------ conversations
def _titre(message):
    t = " ".join(message.split())
    return t if len(t) <= 60 else t[:59].rstrip() + "…"


def lister(user_id):
    with db() as c:
        rows = c.execute("SELECT id, titre, maj FROM conversations WHERE user_id = ? ORDER BY maj DESC LIMIT ?",
                         (user_id, MAX_CONVERSATIONS)).fetchall()
    return [{"id": r["id"], "titre": r["titre"], "maj": r["maj"]} for r in rows]


def creer_conversation(user_id, premier_message):
    cid, now = uuid.uuid4().hex, time.time()
    with db() as c:
        if c.execute("SELECT COUNT(*) FROM conversations WHERE user_id = ?", (user_id,)).fetchone()[0] >= MAX_CONVERSATIONS:
            raise ErreurCompte("Trop de conversations : supprimez-en quelques-unes.", 400)
        c.execute("INSERT INTO conversations(id, user_id, titre, cree, maj) VALUES (?,?,?,?,?)",
                  (cid, user_id, _titre(premier_message), now, now))
    return cid


def obtenir(user_id, cid):
    """Conversation + messages, ou None si elle n'existe pas ou n'appartient pas à cet utilisateur."""
    with db() as c:
        conv = c.execute("SELECT id, titre, maj FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)).fetchone()
        if not conv:
            return None
        msgs = c.execute("SELECT role, texte, sources, original, urgence FROM messages WHERE conv_id = ? ORDER BY id", (cid,)).fetchall()
    return {"id": conv["id"], "titre": conv["titre"], "maj": conv["maj"],
            "messages": [{"role": m["role"], "reponse": m["texte"], "sources": json.loads(m["sources"] or "[]"),
                          "original": m["original"] or "", "urgence": bool(m["urgence"])} for m in msgs]}


def ajouter_message(user_id, cid, role, texte, sources=None, original="", urgence=False):
    now = time.time()
    with db() as c:
        if not c.execute("SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)).fetchone():
            raise ErreurCompte("Conversation introuvable.", 404)
        c.execute("INSERT INTO messages(conv_id, role, texte, sources, original, urgence, cree) VALUES (?,?,?,?,?,?,?)",
                  (cid, role, texte, json.dumps(sources or [], ensure_ascii=False), original or "", int(bool(urgence)), now))
        c.execute("UPDATE conversations SET maj = ? WHERE id = ?", (now, cid))


def historique_modele(user_id, cid, n=6):
    """Derniers messages pour que le chatbot comprenne les questions de suivi."""
    with db() as c:
        rows = c.execute("SELECT m.role, m.texte FROM messages m JOIN conversations v ON v.id = m.conv_id "
                         "WHERE m.conv_id = ? AND v.user_id = ? ORDER BY m.id DESC LIMIT ?", (cid, user_id, n)).fetchall()
    return [{"role": r["role"], "text": r["texte"][:1500]} for r in reversed(rows)]


def renommer(user_id, cid, titre):
    titre = " ".join((titre or "").split())[:80]
    if not titre:
        raise ErreurCompte("Titre vide.")
    with db() as c:
        if not c.execute("UPDATE conversations SET titre = ? WHERE id = ? AND user_id = ?", (titre, cid, user_id)).rowcount:
            raise ErreurCompte("Conversation introuvable.", 404)


def supprimer(user_id, cid):
    with db() as c:
        if not c.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (cid, user_id)).rowcount:
            raise ErreurCompte("Conversation introuvable.", 404)
