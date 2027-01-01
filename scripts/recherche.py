"""Recherche dans le corpus (bge-m3) et extraction des passages qui servent de réponse.

Utilisation :
  python scripts/recherche.py "mal de tête depuis 3 jours" "symptômes de l'asthme"
"""
import json, os, re, sys, unicodedata
from pathlib import Path
import numpy as np

RACINE = Path(__file__).resolve().parent.parent
TRAITE = RACINE / "data" / "processed"
# Manuels de révision d'examens : pas adaptés à des patients
EXCLUS = {"Textbook:First_Aid_Step1", "Textbook:First_Aid_Step2", "Textbook:Pathoma_Husain"}
# sections NHS sans contenu médical (description d'une vidéo, liens) : elles ressortaient en tête pour « comment soigner... » sans rien répondre
SANS_CONTENU = re.compile(r"(videos?|useful resources|related conditions)\b", re.I)
# crédits photo et légendes d'images restés dans les pages NHS (« Long description, image 1. », liens shutterstock...) : sans intérêt médical
IMAGE_LIGNE = re.compile(r"shutterstock\.com|sciencephoto\.com|SCIENCE PHOTO LIBRARY|istockphoto|^Long description, image \d+\.?\s*$|^Media last reviewed"
                         r"|^R[ée]f[ée]rences? bibliographiques?\s*$|^References?\s*$|\b(19|20)\d\d\b.*\(https?://", re.I)  # + références bibliographiques OMS
def _finir_proprement(texte):
    """Un morceau de passage peut se terminer au milieu d'un mot (le découpage du jeu de données n'a pas de chevauchement) : on coupe à la dernière fin de phrase ou d'élément de liste."""
    t = texte.rstrip()
    if not t or t[-1] in ".!?;:»)\"”’]…" or t[-1].isdigit():
        return t
    coupe = max(t.rfind("."), t.rfind(";"), t.rfind("\n"))
    if coupe >= len(t) * 0.4:
        return t[:coupe + 1].rstrip() + " […]"
    espace = max(t.rfind(" "), t.rfind("\n"))  # sinon : on ne finit jamais au milieu d'un mot
    return (t[:espace].rstrip() + " […]") if espace > 0 else t


def _n(t):
    return re.sub(r"[^a-z0-9 ]", "", unicodedata.normalize("NFKD", (t or "").lower().replace("’", "'")).encode("ascii", "ignore").decode())


# intertitres usuels des fiches OMS (anglais -> français) : sert à retrouver la même section dans la fiche jumelle quand les deux n'ont pas le même nombre de sections
_PAIRES_TITRES = [("Key facts", ["L’essentiel", "Principaux faits"]), ("Overview", ["Vue d’ensemble"]), ("Introduction", ["Introduction"]),
                  ("Symptoms", ["Symptômes"]), ("Signs and symptoms", ["Signes et symptômes"]), ("Transmission", ["Transmission"]),
                  ("Prevention", ["Prévention"]), ("Prevention and control", ["Prévention et lutte", "Prévention et traitement"]), ("Treatment", ["Traitement"]),
                  ("Diagnosis", ["Diagnostic"]), ("Risk factors", ["Facteurs de risque"]), ("Causes", ["Causes"]),
                  ("Causes and risk factors", ["Cause et facteurs de risque", "Causes et facteurs de risque"]),
                  ("WHO response", ["Action de l’OMS", "Réponse de l’OMS", "Réponse de l'OMS", "Riposte"]), ("Complications", ["Complications"]),
                  ("Epidemiology", ["Épidémiologie"]), ("Vaccination", ["Vaccination"]), ("Challenges", ["Défis", "Difficultés"])]
TITRES_EN_FR = {_n(en): [_n(f) for f in fr] for en, fr in _PAIRES_TITRES}
TITRES_FR_EN = {_n(f): [_n(en)] for en, fr in _PAIRES_TITRES for f in fr}
MAX_SECTIONS = 16  # sections réellement encodées à chaque question (les plus proches d'après les scores des passages)
BONUS_LANGUE = 0.0  # désactivé : un bonus de 0,03 faisait passer « fièvre de la vallée du Rift » devant la fiche NHS sur la grippe (le français est déjà favorisé par le modèle)
SEUIL = 0.52  # en dessous : rien de pertinent (hors sujet : max 0.49 ; questions médicales : 0.56 et plus)
TITRE_SECTION = re.compile(r"^(?:##\s+[^\n]{2,200}|[^\n\-][^\n]{4,130}\?)$")  # MedlinePlus : « What are the symptoms of asthma? » ; NHS / OMS : « ## Symptoms of asthma »


class Recherche:
    def __init__(self):
        import torch
        from transformers import AutoModel, AutoTokenizer
        self.torch = torch
        with open(TRAITE / "corpus.jsonl", encoding="utf-8") as f:
            self.passages = [json.loads(l) for l in f]
        self.emb = np.load(TRAITE / "corpus_bge_m3.npy").astype("float32")
        assert len(self.passages) == len(self.emb), "corpus et embeddings ne correspondent pas"
        src = np.array([p["source"] for p in self.passages])
        aud = np.array([p["audience"] for p in self.passages])
        self.idx_public = np.where(aud == "grand_public")[0]
        self.idx_pro = np.where((aud == "professionnel") & ~np.isin(src, list(EXCLUS)))[0]
        self.freres = {}
        for j in self.idx_public:
            self.freres.setdefault(self._fiche_de(self.passages[j]["id"]), []).append(int(j))
        self.lang_arr = np.array([p["lang"] for p in self.passages])
        self.tok = AutoTokenizer.from_pretrained("BAAI/bge-m3")
        self.modele = AutoModel.from_pretrained("BAAI/bge-m3").eval()
        self.device = "cuda" if torch.cuda.is_available() and os.environ.get("RAG_CPU") != "1" else "cpu"
        if self.device == "cuda":
            self.modele = self.modele.half().to(self.device)  # ~1 Go de mémoire GPU ; l'encodage des sections passe de plusieurs secondes à moins d'une
        print(f"[recherche] bge-m3 sur {self.device.upper()}" + ("" if self.device == "cuda" else " (lent : voir RAG_CPU / pilote GPU)"), flush=True)

    # ------------------------------------------------------------ encodage
    def encoder_lot(self, textes, taille=8):
        sortie = []
        with self.torch.no_grad():
            for i in range(0, len(textes), taille):
                enc = self.tok(textes[i:i + taille], truncation=True, max_length=512, padding=True, return_tensors="pt").to(self.device)
                v = self.modele(**enc).last_hidden_state[:, 0]
                sortie.append(self.torch.nn.functional.normalize(v.float(), dim=-1).cpu().numpy())
        return np.concatenate(sortie).astype("float32")

    def encoder(self, texte):
        return self.encoder_lot([texte])[0]

    @staticmethod
    def _fiche_de(id_):
        return id_.rsplit("_", 1)[0]

    # ------------------------------------------------------------ recherche
    def scores(self, requetes):
        qv = self.encoder_lot(list(requetes))
        return np.max(self.emb @ qv.T, axis=1), qv

    @staticmethod
    def _top(scores, indices, k):
        ordre = np.argsort(-scores[indices])[:k]
        return [(int(indices[i]), float(scores[indices][i])) for i in ordre]

    def _decouper(self, id_fiche):
        """Découpe une fiche en sections : [(intertitre, texte, indices des passages qui la contiennent)]."""
        lignes = []
        freres = self.freres[id_fiche]
        for k, j in enumerate(freres):
            lignes += [(l, j) for l in self.passages[j]["text"].split("\n") if not IMAGE_LIGNE.search(l)]
            if k < len(freres) - 1:
                lignes.append(("", j))  # les passages sont séparés par une ligne vide
        sections, titre, corps, idx = [], None, [], set()
        for ligne, j in lignes:
            if TITRE_SECTION.match(ligne.strip()) and not ligne.startswith(("-", " ")):
                if corps:
                    sections.append((titre, "\n".join(corps).strip(), idx))
                titre, corps, idx = ligne.strip().lstrip("# ").strip(), [], {j}
            else:
                corps.append(ligne); idx.add(j)
        if corps:
            sections.append((titre, "\n".join(corps).strip(), idx))
        fusion = []  # NHS / OMS : un passage long répète son « ## intertitre » : on regroupe les morceaux consécutifs d'une même section
        for t, c, i in sections:
            if fusion and t is not None and fusion[-1][0] == t:
                f = fusion[-1]
                fusion[-1] = (t, f[1] + "\n" + c, f[2] | i, f[3] + [(c, i)])
            else:
                fusion.append((t, c, i, [(c, i)]))
        return [(t, c, i, parts) for t, c, i, parts in fusion if len(c) >= 60 and not SANS_CONTENU.match(t or "")]

    def _jumeau(self, id_fiche, k, nsec, titre, vers):
        """Même section de la fiche OMS dans l'autre langue (« oms_en_x » <-> « oms_fr_x »), ou None si on ne peut pas l'aligner sûrement."""
        if vers == "fr" and id_fiche.startswith("oms_en_"):
            jumeau = "oms_fr_" + id_fiche[7:]
        elif vers == "en" and id_fiche.startswith("oms_fr_"):
            jumeau = "oms_en_" + id_fiche[7:]
        else:
            return None
        if jumeau not in self.freres:
            return None
        secs = self._decouper(jumeau)
        eq = (TITRES_EN_FR if vers == "fr" else TITRES_FR_EN).get(_n(titre), [])
        if len(secs) == nsec:  # même plan : même position (vérifiée par l'intertitre quand on le connaît)
            if not eq or _n(secs[k][0]) in eq:
                return jumeau, secs[k]
        trouves = [sc for sc in secs if eq and _n(sc[0]) in eq]
        return (jumeau, trouves[0]) if trouves else None

    def _sections(self, id_fiche):
        """Sections d'une fiche (intertitre + texte)."""
        return [(t, c) for t, c, _, _ in self._decouper(id_fiche)]

    def extraits(self, requetes, n_public=3, n_pro=2, marge=0.07, lang=None, general=False):
        """Retourne les extraits des documents qui répondent (liste vide si rien de pertinent).
        Chaque extrait : {titre, section, texte, url, source, lang, niveau, score}."""
        s, qv = self.scores(requetes)
        if s.max() < SEUIL:
            return []
        s_pref = s + BONUS_LANGUE * (self.lang_arr == lang) if lang else s  # préférence de langue : sert à ordonner, jamais à passer le seuil
        # 1) fiches grand public les plus proches (une par titre)
        fiches, vus = [], set()
        for j, sc in self._top(s_pref, self.idx_public, 12):
            p = self.passages[j]
            if s[j] >= SEUIL and p["title"] not in vus:
                vus.add(p["title"]); fiches.append((self._fiche_de(p["id"]), sc))
            if len(fiches) == 3:
                break
        fiches = [f for f in fiches if f[1] >= fiches[0][1] - marge] if fiches else []
        # 2) sections de ces fiches, classées par proximité avec la question
        candidats = []
        for id_fiche, _ in fiches:
            base = self.passages[self.freres[id_fiche][0]]
            secs = self._decouper(id_fiche)
            for k, (titre_sec, corps, idx, parts) in enumerate(secs):
                candidats.append((base, titre_sec, corps, max(float(s[j]) for j in idx), parts, id_fiche, k, len(secs)))
        if len(candidats) > MAX_SECTIONS:  # on n'encode que les sections dont les passages sont les plus proches de la question
            candidats = sorted(candidats, key=lambda c: -c[3])[:MAX_SECTIONS]
        res = []
        if candidats:
            textes = [f"{c[0]['title']}. {c[1] or ''}\n{c[2]}" for c in candidats]
            sc_sec = (self.encoder_lot(textes) @ qv.T).max(axis=1)
            # section longue (plusieurs passages) : son embedding ne voit que le début ; on y ajoute le meilleur score de ses passages
            longue = np.array([len(c[4]) > 1 for c in candidats])
            sc_sec = np.where(longue, np.maximum(sc_sec, np.array([c[3] for c in candidats])), sc_sec)
            sc_ord = sc_sec + (BONUS_LANGUE * np.array([c[0]["lang"] == lang for c in candidats]) if lang else 0)
            ordre = np.argsort(-sc_ord)
            meilleur = sc_ord[ordre[0]]
            for i in ordre[:n_public]:
                if sc_sec[i] >= SEUIL and sc_ord[i] >= meilleur - marge:
                    b, t, c, _, parts, id_fiche, k, nsec = candidats[i]
                    pos = 0
                    if len(parts) > 1:  # section longue : le morceau le plus proche de la question ; pour une question générale (« Que dit l'OMS sur X ? »), le début de la section
                        bons = [pc for pc in parts if len(pc[0]) >= 60] or parts
                        meilleur_pc = bons[0] if general else max(bons, key=lambda pc: max(float(s[j]) for j in pc[1]))
                        c, pos = meilleur_pc[0], parts.index(meilleur_pc)
                        if c.rstrip().endswith(":") and pos + 1 < len(parts):
                            c = c.rstrip() + "\n" + parts[pos + 1][0]  # la liste annoncée par « : » est dans le morceau suivant
                        c = _finir_proprement(c)
                    if lang in ("fr", "en") and b["source"] == "OMS" and b["lang"] != lang:  # fiche OMS dans l'autre langue : on prend le texte officiel jumeau (pas de traduction automatique)
                        jum = self._jumeau(id_fiche, k, nsec, t, lang)
                        if jum:
                            id2, (t2, c2, _i2, parts2) = jum
                            b = self.passages[self.freres[id2][0]]
                            t = t2
                            c = parts2[min(pos, len(parts2) - 1)][0] if len(parts) > 1 and len(parts2) > 1 else c2
                    if any(x["titre"] == b["title"].replace("\ufeff", "").strip() and x["section"] == t for x in res):
                        continue  # même section déjà retenue (fiches EN et FR de l'OMS ramenées à la même)
                    res.append({"titre": b["title"].replace("\ufeff", "").strip(), "section": t, "texte": c, "url": b["url"], "source": b["source"],
                                "lang": b["lang"], "niveau": "grand_public", "score": float(sc_sec[i]),
                                "pays": b.get("pays"), "licence": b.get("licence")})
        # 3) sinon : manuels / Orphanet (niveau professionnel)
        if not res:
            for j, sc in self._top(s, self.idx_pro, n_pro):
                if sc >= SEUIL:
                    p = self.passages[j]
                    nom = p["title"] if p["source"] == "Orphanet" else p["source"].split(":")[-1]
                    res.append({"titre": nom, "section": None, "texte": p["text"], "url": p["url"],
                                "source": p["source"], "lang": p["lang"], "niveau": "professionnel", "score": sc,
                                "pays": p.get("pays"), "licence": p.get("licence")})
        return res


if __name__ == "__main__":
    r = Recherche()
    for question in sys.argv[1:]:
        print("=" * 70, "\nQUESTION :", question)
        for e in r.extraits([question]):
            print(f"\n[{e['niveau']}] {e['titre']} | {e['section']} | score {e['score']:.2f}")
            print("  ", e["texte"][:300].replace("\n", " "))
