"""Calcule les embeddings des passages AJOUTÉS à la fin du corpus (ex. fiches traduites) et les ajoute au fichier .npy.

  python scripts/embeddings_ajout.py

Les embeddings existants ne sont pas recalculés. Le script vérifie que les anciens passages n'ont pas changé.
Sur CPU : compter environ 10 à 30 minutes pour ~3 000 passages (plusieurs heures pour les ~16 600 passages NHS + OMS).
Un GPU (ex. Google Colab) est utilisé automatiquement s'il est disponible.
"""
import hashlib, json, os, sys
from pathlib import Path
import numpy as np

TRAITE = Path(__file__).resolve().parent.parent / "data" / "processed"
CORPUS, NPY, MANIFESTE = TRAITE / "corpus.jsonl", TRAITE / "corpus_bge_m3.npy", TRAITE / "corpus_bge_m3.manifest.json"


def empreinte(ids):
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


if __name__ == "__main__":
    import torch
    from transformers import AutoModel, AutoTokenizer
    passages = [json.loads(l) for l in open(CORPUS, encoding="utf-8")]
    emb = np.load(NPY)
    n0 = len(emb)
    man = json.load(open(MANIFESTE, encoding="utf-8"))
    assert man["n"] == n0, "le manifeste ne correspond pas au fichier d'embeddings"
    assert len(passages) >= n0 and empreinte([p["id"] for p in passages[:n0]]) == man["sha"], \
        "les anciens passages ont changé : il faut recalculer tous les embeddings (notebook Colab)"
    nouveaux = passages[n0:]
    if not nouveaux:
        raise SystemExit("Rien à ajouter : le fichier d'embeddings est à jour.")
    print(f"{n0} embeddings existants, {len(nouveaux)} passages à ajouter")

    tok = AutoTokenizer.from_pretrained("BAAI/bge-m3")
    device = "cuda" if torch.cuda.is_available() else "cpu"
    modele = AutoModel.from_pretrained("BAAI/bge-m3").eval().to(device)
    textes = [f"{p['title']}\n{p['text']}" for p in nouveaux]  # même format que le notebook Colab
    ordre = np.argsort([len(t) for t in textes])
    ajout = np.zeros((len(nouveaux), emb.shape[1]), dtype=np.float16)
    with torch.no_grad():
        for i in range(0, len(ordre), 16):
            idx = ordre[i:i + 16]
            enc = tok([textes[j] for j in idx], truncation=True, max_length=512, padding=True, return_tensors="pt").to(device)
            v = modele(**enc).last_hidden_state[:, 0]
            ajout[idx] = torch.nn.functional.normalize(v, dim=-1).cpu().numpy().astype(np.float16)
            if (i // 16) % 10 == 0:
                print(f"{min(i + 16, len(ordre))}/{len(ordre)}", flush=True)
    complet = np.concatenate([emb, ajout])
    tmp = NPY.with_suffix(".tmp.npy")
    np.save(tmp, complet)
    os.replace(tmp, NPY)  # remplace seulement une fois le nouveau fichier entièrement écrit
    json.dump({"n": len(complet), "sha": empreinte([p["id"] for p in passages])}, open(MANIFESTE, "w", encoding="utf-8"))
    print("Terminé :", complet.shape)
