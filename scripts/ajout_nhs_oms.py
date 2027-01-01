"""Ajoute à la FIN du corpus les passages NHS + OMS (data/raw/nhs_oms/nhs_oms.jsonl), déjà nettoyés.

  python scripts/ajout_nhs_oms.py            # ajoute les passages manquants à data/processed/corpus.jsonl
  python scripts/embeddings_ajout.py         # calcule SEULEMENT les embeddings des nouveaux passages

Le script peut être relancé sans danger : les identifiants déjà présents sont ignorés.
Les anciens passages ne sont pas modifiés, donc les embeddings existants restent valables (c'est ce que vérifie embeddings_ajout.py).
Attention : tant que embeddings_ajout.py n'a pas été lancé, le serveur refuse de démarrer
(le corpus et le fichier d'embeddings n'ont plus le même nombre de lignes).
"""
import json
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
SOURCE = RACINE / "data" / "raw" / "nhs_oms" / "nhs_oms.jsonl"
CORPUS = RACINE / "data" / "processed" / "corpus.jsonl"
OBLIGATOIRES = ("id", "title", "text", "source", "lang", "audience", "url")


def main():
    if not SOURCE.exists() or not CORPUS.exists():
        sys.exit(f"Fichier introuvable : {SOURCE if not SOURCE.exists() else CORPUS}")
    with open(CORPUS, encoding="utf-8") as f:
        presents = {json.loads(l)["id"] for l in f if l.strip()}
    nouveaux, vus = [], set()
    with open(SOURCE, encoding="utf-8") as f:
        for n, ligne in enumerate(f, 1):
            if not ligne.strip():
                continue
            p = json.loads(ligne)
            manquants = [k for k in OBLIGATOIRES if not p.get(k)]
            if manquants:
                sys.exit(f"Ligne {n} de {SOURCE.name} : champ(s) manquant(s) ou vide(s) : {manquants}")
            if p["id"] in presents or p["id"] in vus:
                continue
            vus.add(p["id"])
            nouveaux.append(p)
    if not nouveaux:
        sys.exit("Rien à ajouter : tous les passages NHS / OMS sont déjà dans le corpus.")
    with open(CORPUS, "rb") as f:  # le corpus doit se terminer par un retour à la ligne avant d'ajouter
        f.seek(-1, 2)
        fin_ok = f.read(1) == b"\n"
    with open(CORPUS, "a", encoding="utf-8", newline="\n") as f:
        if not fin_ok:
            f.write("\n")
        f.write("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in nouveaux))
    par_source = {}
    for p in nouveaux:
        cle = f"{p['source']} ({p['lang']})"
        par_source[cle] = par_source.get(cle, 0) + 1
    print(f"{len(nouveaux)} passages ajoutés à {CORPUS.name} :", ", ".join(f"{k} : {v}" for k, v in par_source.items()))
    print("Étape suivante : python scripts/embeddings_ajout.py  (le serveur ne démarre pas avant)")


if __name__ == "__main__":
    main()
