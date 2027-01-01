"""Diagnostic : suit une question étape par étape (sans serveur ni navigateur).

  python scripts/diagnostic.py "Comment soulager les acouphènes ?" "Que dit l'OMS sur la santé bucco-dentaire ?"

Affiche, pour chaque question : règles déclenchées, requêtes de recherche, extraits trouvés (source, section, score),
verdict de la rédaction (AUCUNE = jugé hors sujet par le modèle) et durée de chaque étape, puis le début de la réponse.
"""
import os
import sys

os.environ["RAG_DEBUG"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    from chatbot import Chatbot
    bot = Chatbot()
    for q in sys.argv[1:]:
        print("\n" + "=" * 70 + f"\nQUESTION : {q}\n" + "-" * 70, flush=True)
        rep = bot.repondre(q, [])
        print("-" * 70 + f"\nRÉPONSE (début) : {rep['reponse'][:400]!r}\nSOURCES : {[s.get('titre') if isinstance(s, dict) else s for s in rep.get('sources', [])]}", flush=True)
