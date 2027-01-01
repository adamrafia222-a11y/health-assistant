"""Prétraitement : data/raw -> data/processed.

Sorties :
  corpus.jsonl       passages {id, title, text, source, lang, audience, url}
  medicaments.jsonl  référentiel des médicaments français (pas du contenu de conseil)
"""
import csv, glob, html, json, re, xml.etree.ElementTree as ET
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
BRUT = RACINE / "data" / "raw"
SORTIE = RACINE / "data" / "processed"
MIN_CAR, MAX_CAR = 100, 1000
SORTIE.mkdir(parents=True, exist_ok=True)


def nettoyer(t):
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" ?\n ?", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def html_vers_texte(h):
    t = html.unescape(h or "")
    t = re.sub(r"(?i)<li[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)</(p|h\d|ul|ol|div)>|<br\s*/?>", "\n\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    return nettoyer(html.unescape(t))


def decouper(texte, taille=MAX_CAR):
    """Découpe par paragraphes en blocs <= taille caractères."""
    blocs, courant = [], ""
    for para in re.split(r"\n\s*\n", texte):
        para = para.strip()
        if not para:
            continue
        while len(para) > taille:
            coupe = para.rfind(". ", 0, taille)
            coupe = coupe + 1 if coupe > taille // 2 else taille
            if courant:
                blocs.append(courant); courant = ""
            blocs.append(para[:coupe].strip()); para = para[coupe:].strip()
        if courant and len(courant) + len(para) + 2 > taille:
            blocs.append(courant); courant = ""
        courant = f"{courant}\n\n{para}" if courant else para
    if courant:
        blocs.append(courant)
    return blocs


def medlineplus():
    racine = ET.parse(BRUT / "mplus_topics_2026-11-13.xml").getroot()
    for t in racine:
        if t.get("language") != "English":  # l'espagnol n'aide pas le chatbot FR/EN
            continue
        texte = html_vers_texte(t.findtext("full-summary"))
        if len(texte) < MIN_CAR:
            continue
        for i, bloc in enumerate(decouper(texte)):
            if len(bloc) < MIN_CAR and i > 0:
                continue
            yield {"id": f"medlineplus_{t.get('id')}_{i}", "title": t.get("title"), "text": bloc,
                   "source": "MedlinePlus", "lang": "en", "audience": "grand_public",
                   "url": t.get("url")}


def textbooks():
    vus = set()
    for fichier in sorted(glob.glob(str(BRUT / "textbooks" / "*.jsonl"))):
        with open(fichier, encoding="utf-8") as f:
            for l in f:
                p = json.loads(l)
                texte = nettoyer(p["content"])
                if len(texte) < MIN_CAR or "�" in texte or texte in vus:
                    continue
                vus.add(texte)
                yield {"id": p["id"], "title": p["title"], "text": texte,
                       "source": "Textbook:" + p["title"], "lang": "en",
                       "audience": "professionnel", "url": None}


def medlineplus_fr():
    """Fiches MedlinePlus traduites en français (traduction automatique, voir translate_medlineplus.py)."""
    fichier = BRUT / "medlineplus_fr.jsonl"
    if not fichier.exists():
        return
    for l in open(fichier, encoding="utf-8"):
        r = json.loads(l)
        for i, bloc in enumerate(decouper(nettoyer(r["text_fr"]))):
            if len(bloc) < MIN_CAR and i > 0:
                continue
            yield {"id": f"medlineplus_fr_{r['id']}_{i}", "title": r["title_fr"], "text": bloc,
                   "source": "MedlinePlus (traduction automatique)", "lang": "fr",
                   "audience": "grand_public", "url": r["url"]}


def orphanet():
    """Définitions des maladies rares (Orphanet, FR, CC BY 4.0)."""
    racine = ET.parse(BRUT / "orphanet_fr_product1.xml").getroot()
    for d in racine.find("DisorderList"):
        code = d.findtext("OrphaCode")
        nom = (d.findtext("Name") or "").strip()
        defs = [nettoyer(html_vers_texte(s.findtext("Contents")))
                for s in d.findall(".//TextSection")
                if (s.findtext("TextSectionType/Name") or "").startswith("D")]
        defs = [x for x in defs if len(x) >= 60]
        if not defs:
            continue
        syn = [s.text.strip() for s in d.findall("SynonymList/Synonym") if s.text]
        texte = defs[0] + (f"\n\nSynonymes : {'; '.join(syn)}" if syn else "")
        for i, bloc in enumerate(decouper(texte)):
            yield {"id": f"orphanet_{code}_{i}", "title": nom, "text": bloc,
                   "source": "Orphanet", "lang": "fr", "audience": "professionnel",
                   "url": f"https://www.orpha.net/fr/disease/detail/{code}"}


def medicaments():
    compo = {}
    for r in csv.reader(open(BRUT / "CIS_COMPO_bdpm.txt", encoding="cp1252", newline=""), delimiter="\t"):
        if len(r) > 6 and r[6] == "SA":  # SA = substance active
            compo.setdefault(r[0], set()).add(r[3].strip())
    for r in csv.reader(open(BRUT / "CIS_bdpm.txt", encoding="cp1252", newline=""), delimiter="\t"):
        if len(r) < 11 or not r[4].startswith("Autorisation active"):
            continue
        yield {"cis": r[0], "nom": r[1].strip(), "forme": r[2].strip(), "voie": r[3].strip(),
               "commercialise": r[6].startswith("Commercialis"), "laboratoire": r[10].strip(),
               "substances": sorted(compo.get(r[0], []))}


def ecrire(chemin, lignes):
    n = 0
    with open(chemin, "w", encoding="utf-8") as f:
        for x in lignes:
            f.write(json.dumps(x, ensure_ascii=False) + "\n"); n += 1
    return n


if __name__ == "__main__":
    def tout():
        yield from medlineplus()
        yield from orphanet()
        yield from textbooks()
        yield from medlineplus_fr()  # à la FIN : l'ordre des passages existants ne change pas (embeddings valides)
    print("passages dans corpus.jsonl :", ecrire(SORTIE / "corpus.jsonl", tout()))
    print("medicaments actifs         :", ecrire(SORTIE / "medicaments.jsonl", medicaments()))
