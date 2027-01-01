# Chatbot santé RAG (grand public, FR / EN)

Prototype d'un chatbot d'information santé. **Principe : les réponses viennent des documents.** Tout tourne en local
avec **Ollama** (aucune clé API) : un modèle de rédaction reformule la question en requête anglaise et rédige une courte
réponse *uniquement à partir de l'extrait trouvé* (contrôle de fidélité automatique) ; un modèle de traduction
passe l'anglais en français. La recherche (bge-m3) est multilingue : on peut poser la question en français.

## Comment ça marche
1. Question → détection d'urgence / détresse / demande de dose / demande d'ordonnance → **messages fixes** (sans IA).
2. Sinon : reformulation (Ollama) → recherche dans le corpus (embeddings BAAI/bge-m3) → choix de **la section la plus
   pertinente** d'une fiche MedlinePlus (seuil de pertinence 0,52 ; sous le seuil : « pas d'information »).
3. Extrait coupé à ~900 caractères → courte réponse rédigée par le modèle (rejetée si elle contient un nombre ou des
   mots absents de l'extrait → on affiche alors l'extrait brut) → traduite (Ollama, traduction seule) si la question
   est en français ; texte source consultable sous la réponse, source citée.
4. Médicaments : note du référentiel ANSM (nom → substance active), sans indication ni dose.

Numéro d'urgence affiché : **15** (Maroc).

## Données (`data/`)
| Fichier | Contenu |
|---|---|
| `raw/` | sources brutes : MedlinePlus (XML), Orphanet, ANSM (BDPM), manuels médicaux (MedRAG), benchmark MIRAGE |
| `raw/nhs_oms/` | dataset NHS + OMS déjà nettoyé : `nhs_oms.jsonl` (16 632 passages), `urls_sources.csv`, `README_DATASET.md` (format, licences) |
| `processed/corpus.jsonl` | 151 090 passages nettoyés (`id, title, text, source, lang, audience, url` ; les passages NHS / OMS ont en plus `pays` et `licence`) |
| `processed/corpus_bge_m3.npy` | embeddings (151 090 × 1024, float16) + `.manifest.json` |
| `processed/medicaments.jsonl` | référentiel des médicaments français |
| `eval/questions.jsonl` | 50 questions de test avec résultat attendu ; `grille_evaluation.md/.csv` |

Licences et points à vérifier : voir `SOURCES.md`.

## Installation et lancement
0. Dézipper `projet_RAG_code.zip` puis `projet_RAG_donnees.zip` dans le même dossier, et créer `corpus.jsonl` :
   `python -c "import gzip,shutil; shutil.copyfileobj(gzip.open('data/processed/corpus.jsonl.gz'), open('data/processed/corpus.jsonl','wb'))"`
Python 3.12 ; `pip install numpy torch transformers` (le modèle bge-m3 est téléchargé au premier lancement, ~2 Go).

1. Installer Ollama (https://ollama.com) puis télécharger les deux modèles :
   ```
   ollama pull qwen2.5:7b      # traduction EN -> FR
   ollama pull llama3.1:8b     # reformulation + rédaction de la réponse
   ```
2. PowerShell, dans le dossier du projet (Ollama doit tourner : `ollama serve`) :
   ```
   python scripts/serveur.py
   ```
   Autres modèles : `$env:OLLAMA_MODEL_TRAD = "..."`, `$env:OLLAMA_MODEL_REP = "..."` ;
   mode strict (extrait seul, sans rédaction) : `$env:OLLAMA_REDACTION = "0"`.
3. Ouvrir http://localhost:8000 (chargement : 1 à 2 minutes).

Test en ligne de commande : `python scripts/chatbot.py "Comment arrêter de fumer ?"`.
Sans Ollama, le chatbot fonctionne mais sans reformulation ni rédaction, et les extraits restent en anglais.
Éviter les modèles « raisonneurs » (qwen3, deepseek-r1) : trop lents pour ce usage.

## Comptes et conversations enregistrées
- Chaque personne crée un compte (email + mot de passe) ; ses conversations sont enregistrées et retrouvées à la
  prochaine connexion, même après avoir fermé le navigateur. Menu de gauche : nouvelle conversation, renommer, supprimer.
- Stockage : `data/app.db` (SQLite). Mots de passe : scrypt + sel (jamais en clair). Session : cookie HttpOnly valable 30 jours.
- **`data/app.db` contient des questions de santé et des emails : ne jamais le partager, l'envoyer ou le mettre dans un zip/Git.**
- « Supprimer mon compte » efface le compte et toutes ses conversations.
- Le serveur écoute seulement sur cet ordinateur (127.0.0.1). Pour y accéder depuis d'autres appareils : `RAG_HOST` et `RAG_PORT`,
  et surtout HTTPS (reverse proxy) + `COOKIE_SECURE=1`, sinon les mots de passe circulent en clair.
- Les questions sont traitées une par une (un seul GPU) : plusieurs utilisateurs en même temps font la queue.

## Ajouter le dataset NHS + OMS (une seule fois)
Les 16 632 passages (NHS en anglais, fiches OMS en anglais et en français) sont ajoutés **à la fin** du corpus : les 134 458 embeddings existants sont conservés.
```
python scripts/ajout_nhs_oms.py       # ajoute les passages à data/processed/corpus.jsonl (relançable sans risque)
python scripts/embeddings_ajout.py    # calcule seulement les 16 632 nouveaux embeddings (GPU utilisé s'il y en a un)
```
Sur CPU, le deuxième script prend plusieurs heures : le lancer plutôt sur Google Colab (GPU). **Le serveur ne démarre pas entre les deux étapes**
(le corpus et les embeddings n'ont plus la même taille). Ensuite : `python scripts/tester_securite.py` puis `python scripts/evaluer.py`.
Pour les fiches OMS qui existent en français et en anglais, le texte affiché est toujours celui de la langue de la question (la section jumelle est reprise telle quelle, sans traduction automatique). Précautions : le NHS décrit un parcours de soins britannique et cite le 999 / 111 (une note s'affiche sous la réponse) ; les fiches OMS sont sous licence
CC BY-NC-SA 3.0 IGO (usage non commercial) : **ne pas publier le dataset** (voir `SOURCES.md` et `data/raw/nhs_oms/README_DATASET.md`).

## Vitesse de réponse
Au démarrage, le serveur affiche `[recherche] bge-m3 sur CUDA` : si c'est écrit `CPU`, la recherche est lente (plusieurs secondes par question). Chaque réponse écrit ensuite dans la console,
sans aucun texte de la question, la durée de chaque étape (`[temps] recherche`, `[temps] rédaction`, `[temps] traduction`) et de chaque appel Ollama (avec le temps de chargement du modèle).
Un « chargement du modèle » de plusieurs secondes à chaque question veut dire que deux modèles se chassent dans la mémoire du GPU.
Par défaut, la traduction utilise maintenant le même modèle que la rédaction (`OLLAMA_MODEL_TRAD` = `OLLAMA_MODEL_REP`) ; pour revenir à l'ancien réglage : `$env:OLLAMA_MODEL_TRAD="qwen2.5:7b"` (PowerShell) avant `python scripts/serveur.py`.
Pour comprendre pourquoi une question n'a pas de réponse : lancer le serveur avec `$env:RAG_DEBUG="1"` (PowerShell) : la console affiche alors la question, les requêtes, les extraits trouvés (source, section, score) et le verdict de la rédaction (`AUCUNE` = jugé hors sujet par le modèle). À réserver au débogage : la question apparaît dans la console. Plus simple, sans serveur ni navigateur : `python scripts/diagnostic.py "ta question" "une autre question"` suit chaque question étape par étape (règles, requêtes, extraits et scores, verdict de la rédaction, durées) ; `python scripts/recherche.py "ta question"` montre seulement les extraits.

## Reconstruire les données
- `python scripts/preprocess.py` : brut → `processed/corpus.jsonl`.
- `notebooks/01_embeddings_colab.ipynb` : calcule les embeddings sur GPU (Google Colab), à partir de `corpus.jsonl.gz`.

## Fichiers
`scripts/recherche.py` (recherche et choix de section), `scripts/chatbot.py` (sécurité, Ollama, assemblage),
`scripts/serveur.py` + `scripts/comptes.py` + `web/index.html` (serveur, comptes, interface), `scripts/evaluer.py` (contrôles automatiques sur `eval/`), `scripts/tester_securite.py` (tests des règles d'urgence, de détresse, de dose et de diagnostic : à relancer après toute modification de `chatbot.py`).
`ajout_nhs_oms.py` (ajout du dataset NHS + OMS au corpus) et `embeddings_ajout.py` (embeddings des passages ajoutés à la fin du corpus).
`translate_medlineplus.py` ne sert plus : la traduction se fait à la demande.

## Limites connues (à lire avant d'évaluer)
- Corpus surtout **anglais**, américain (MedlinePlus) et britannique (NHS) : certaines réponses citent des chiffres ou numéros étrangers
  (les numéros 911/988 et 999/111 sont signalés comme inutilisables au Maroc ; les parcours de soins du NHS sont ceux du Royaume-Uni).
- Les fiches OMS en français sont affichées sans traduction automatique ; les passages NHS / OMS n'ont pas été relus par des professionnels de santé.
- Fiches MedlinePlus parfois minces (ex. « Fever » : pas de signes d'alerte, rien de spécifique au nourrisson).
- La traduction automatique peut contenir de petites erreurs (ex. « Élévée ») : le texte original est affiché à la demande.
- Le référentiel des médicaments est **français** ; il ne donne ni indication ni dose.
- Pas de numéro d'écoute marocain vérifié pour la détresse (le message fixe renvoie au 15 et à findahelpline.com).
- Arabe non géré. Licences des manuels et de MIRAGE à vérifier.
- La réponse rédigée par un modèle local peut rester imparfaite malgré le contrôle de fidélité (qualité du modèle de traduction à tester).
- Les détections d'urgence et de détresse reposent sur des règles de mots-clés plus un contrôle par le modèle : elles ne sont pas exhaustives et ne remplacent pas une validation médicale.
- **Non validé par des professionnels de santé** : ne pas utiliser publiquement en l'état.
- Temps de réponse variable (10 à 80 s) selon la machine (CPU/GPU) et les modèles Ollama.
