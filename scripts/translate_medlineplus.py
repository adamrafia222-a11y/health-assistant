"""Traduit les fiches MedlinePlus (EN) en français avec l'API Gemini (traduction des DOCUMENTS, pas de réponses).

Utilisation (PowerShell, dans le dossier du projet) :
  $env:GEMINI_API_KEY = "ta_clé"            # ne jamais écrire la clé dans un fichier
  python scripts/translate_medlineplus.py --max 5        # essai sur 5 fiches
  python scripts/translate_medlineplus.py                # tout traduire (reprend si interrompu)
  python scripts/translate_medlineplus.py --parallele 6  # plus vite si ta limite le permet (défaut 4)

Sortie : data/raw/medlineplus_fr.jsonl (une ligne par fiche).
"""
import argparse, json, os, sys, threading, time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import preprocess as pp  # réutilise html_vers_texte

XML = pp.BRUT / "mplus_topics_2026-11-13.xml"
SORTIE = pp.BRUT / "medlineplus_fr.jsonl"
API = "https://generativelanguage.googleapis.com/v1beta"

CONSIGNE = (
    "Traduis en français ce texte de santé destiné au grand public. Règles : "
    "traduction fidèle, sans rien ajouter, retirer ni interpréter ; langage simple et clair ; "
    "garde exactement la structure (paragraphes, listes commençant par '- ', questions-titres) ; "
    "garde les chiffres, les doses, les unités et les numéros de téléphone tels quels ; "
    "utilise les noms français des médicaments (acetaminophen = paracétamol, epinephrine = adrénaline, "
    "albuterol = salbutamol). Réponds uniquement avec le résultat, au format :\n"
    "TITRE: <titre traduit>\n\n<texte traduit>\n\nTitre : {titre}\n\nTexte :\n{texte}"
)


def appel(cle, chemin, corps=None):
    req = urllib.request.Request(f"{API}/{chemin}", method="POST" if corps else "GET",
                                 data=json.dumps(corps).encode() if corps else None,
                                 headers={"x-goog-api-key": cle, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def traduire(cle, modele, titre, texte, essais=8):
    corps = {"contents": [{"parts": [{"text": CONSIGNE.format(titre=titre, texte=texte)}]}],
             "generationConfig": {"temperature": 0.1}}
    for i in range(essais):
        try:
            rep = appel(cle, f"models/{modele}:generateContent", corps)
            return rep["candidates"][0]["content"]["parts"][0]["text"].strip()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and i < essais - 1:
                time.sleep(min(15 * (i + 1), 90)); continue
            return None
        except (TimeoutError, urllib.error.URLError):
            time.sleep(10 * (i + 1))
        except (KeyError, IndexError):
            return None  # réponse bloquée
    return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=None)
    ap.add_argument("--parallele", type=int, default=4)
    ap.add_argument("--modele", default=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    a = ap.parse_args()
    cle = os.environ.get("GEMINI_API_KEY")
    if not cle:
        raise SystemExit("Définis d'abord la variable GEMINI_API_KEY (voir l'en-tête du script).")

    faits = set()
    if SORTIE.exists():
        faits = {json.loads(l)["id"] for l in open(SORTIE, encoding="utf-8")}
    sujets = [t for t in ET.parse(XML).getroot() if t.get("language") == "English"]
    a_faire = []
    for t in sujets:
        texte = pp.html_vers_texte(t.findtext("full-summary"))
        if t.get("id") not in faits and len(texte) >= pp.MIN_CAR:
            a_faire.append((t, texte))
    if a.max is not None:
        a_faire = a_faire[:a.max]
    print(f"{len(sujets)} fiches, {len(faits)} déjà traduites, {len(a_faire)} à traduire, "
          f"modèle {a.modele}, {a.parallele} en parallèle")

    verrou, ok, echecs = threading.Lock(), 0, []

    def travail(t, texte):
        sortie = traduire(cle, a.modele, t.get("title"), texte)
        if not sortie or not sortie.startswith("TITRE:"):
            return t, None
        titre_fr, _, corps_fr = sortie[6:].partition("\n")
        return t, {"id": t.get("id"), "title_en": t.get("title"), "title_fr": titre_fr.strip(),
                   "text_fr": corps_fr.strip(), "url": t.get("url")}

    with ThreadPoolExecutor(max_workers=a.parallele) as ex:
        futurs = [ex.submit(travail, t, texte) for t, texte in a_faire]
        for f in as_completed(futurs):
            t, r = f.result()
            if r is None:
                echecs.append(t.get("title")); print("  échec :", t.get("title")); continue
            with verrou:
                with open(SORTIE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                ok += 1
            print(f"{ok}/{len(a_faire)} : {r['title_en']} -> {r['title_fr']}")
    print(f"Terminé : {ok} traduites, {len(echecs)} échecs. Relance le script pour reprendre les échecs.")
