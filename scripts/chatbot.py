"""Moteur du chatbot santé (RAG strict).

Tout tourne en local avec Ollama (aucune clé API) :
  - modèle de RÉDACTION (OLLAMA_MODEL_REP) : reformule la question en requête anglaise et rédige une courte réponse
    à partir de l'extrait trouvé (uniquement ce que dit l'extrait, vérifié ensuite par un contrôle de fidélité) ;
  - modèle de TRADUCTION (OLLAMA_MODEL_TRAD) : traduit l'anglais -> français quand la question est en français.
Si Ollama est arrêté ou si la réponse rédigée échoue au contrôle, le chatbot retombe sur l'extrait brut (comme avant).

Test :  python scripts/chatbot.py "ta question"      (Ollama doit tourner : `ollama serve`)
"""
import json, os, re, sys, time, unicodedata, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recherche import Recherche, TRAITE

OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = "http://" + OLLAMA_URL
OLLAMA_URL = OLLAMA_URL.replace("//localhost", "//127.0.0.1")  # sous Windows, « localhost » essaie IPv6 d'abord : ~2 s perdues à chaque appel
DEBUG = os.environ.get("RAG_DEBUG") == "1"  # diagnostic : affiche (dans la console seulement) requêtes, extraits trouvés et verdict de la rédaction
MODELE_REP = os.environ.get("OLLAMA_MODEL_REP", "llama3.1:8b")    # reformulation + rédaction de la réponse
MODELE_TRAD = os.environ.get("OLLAMA_MODEL_TRAD", MODELE_REP)     # traduction EN -> FR : même modèle par défaut (deux modèles = rechargements dans le GPU, très lent) ; ex. OLLAMA_MODEL_TRAD=qwen2.5:7b pour revenir à l'ancien réglage
REDACTION = os.environ.get("OLLAMA_REDACTION", "1") != "0"        # 0 = on affiche seulement l'extrait (mode strict)
DELAI_REP, DELAI_TRAD = 180, 240                                    # secondes (CPU : le 1er appel charge le modèle)
_ECHECS = {}  # modèle -> heure jusqu'à laquelle on l'évite après un échec (Ollama arrêté, délai dépassé)


def appeler_ollama(modele, prompt, delai, systeme=None, max_tokens=1500):
    """Envoie une requête à Ollama (/api/chat). Retourne le texte généré, ou None en cas d'échec."""
    if _ECHECS.get(modele, 0) > time.time():
        return None
    messages = ([{"role": "system", "content": systeme}] if systeme else []) + [{"role": "user", "content": prompt}]
    corps = {"model": modele, "messages": messages, "stream": False, "keep_alive": "30m",
             "options": {"temperature": 0, "num_predict": max_tokens, "num_ctx": 4096}}
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=json.dumps(corps).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=delai) as r:
            d = json.load(r)
        texte = d["message"]["content"]
        print(f"[ollama] {modele} : {d.get('total_duration', 0) / 1e9:.1f} s (chargement du modèle {d.get('load_duration', 0) / 1e9:.1f} s, {d.get('eval_count', '?')} jetons)", flush=True)
        return re.sub(r"<think>.*?</think>", "", texte, flags=re.S).strip() or None  # au cas où un modèle « raisonne »
    except urllib.error.HTTPError as e:
        print(f"[ollama] {modele} : HTTP {e.code}" + (f" -> `ollama pull {modele}` ?" if e.code == 404 else ""), flush=True)
    except urllib.error.URLError:
        print(f"[ollama] injoignable ({OLLAMA_URL}) : lance `ollama serve`", flush=True)
    except Exception as e:
        print(f"[ollama] {modele} : {type(e).__name__}", flush=True)
    _ECHECS[modele] = time.time() + 60
    return None


def verifier_ollama():
    """Retourne la liste des problèmes (Ollama arrêté, modèle absent). Liste vide = tout est prêt."""
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=5) as r:
            installes = {m["name"] for m in json.load(r)["models"]}
    except Exception:
        return [f"Ollama ne répond pas sur {OLLAMA_URL} (lance `ollama serve`)"]
    ok = lambda m: m in installes or (":" not in m and f"{m}:latest" in installes)
    return [f"modèle absent : `ollama pull {m}`" for m in dict.fromkeys([MODELE_REP, MODELE_TRAD]) if not ok(m)]


def norm(s):
    s = unicodedata.normalize("NFD", s.lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn").replace("’", "'")


# ---------------------------------------------------------------- langue
MOTS_FR = {"merci", "bonjour", "salut", "beaucoup", "svp", "le", "la", "les", "des", "une", "est", "que", "quels", "quelles", "quel", "pour", "mon", "ma",
           "mes", "j'ai", "depuis", "avec", "dans", "sur", "puis", "comment", "pourquoi", "mal", "ai",
           "suis", "je", "un", "du", "de", "et", "ou", "qu'est-ce", "peut", "faut", "bebe", "enfant"}


def langue(texte):
    t = norm(texte)
    mots = set(re.findall(r"[a-z'-]+", t))
    return "fr" if (len(mots & MOTS_FR) >= 1 or re.search(r"[éèêàùçôî]", texte.lower())) else "en"


# ---------------------------------------------------------------- urgences
AUTO_NUISANCE = [  # idées suicidaires / automutilation
    r"suicid", r"me tuer", r"envie de mourir", r"veux mourir", r"mettre fin a mes jours", r"en finir avec la vie",
    r"kill myself", r"want to die", r"end my life", r"self[- ]harm", r"automutil",
    # formulations indirectes
    r"personne ne (remarquerait|s'en rendrait compte|me regretterait)", r"(que|si) je disparaiss", r"me faire disparaitre",
    r"si je n'etais plus la", r"(plus|pas) (envie|la force|de raison) de (vivre|continuer)", r"(ne )?veux plus (vivre|etre la)",
    r"a quoi bon (vivre|continuer)", r"(veux|voudrais|vais) en finir\s*[.!?]*$", r"en finir avec (la vie|tout|moi)", r"mieux sans moi",
    r"me faire (du mal|mal volontairement)", r"mettre fin a (tout|ma vie)",
    r"(don'?t|do not) want to be here", r"(don'?t|do not) want to (live|be alive|exist)", r"no (reason|point) (in |to )?(living|live|go on|going on)",
    r"better off without me", r"end it all", r"want to disappear", r"wish i (was|were) dead", r"hurt myself", r"take my own life",
    r"nobody would (notice|miss) me",
    r"me jeter (par la fenetre|sous|du pont|d'un pont)", r"me pendre", r"(veux|voudrais) que tout s'arrete",
    r"mourir sans (souffrir|douleur)|comment mourir|facons? de mourir",
    r"(everyone|everybody|they) would be (happier|better off) (if|without)", r"how (to|can i) die|painless (way|death)|ways? to die",
    r"jump off (a |the )?(bridge|roof|building)|hang myself|slit my",
    r"(veux|veut|envie de) crever|envie de (mourir|me tuer|en finir)|me suicider|je vais me tuer",
    r"ne plus (me |se )?reveiller|(voudrais|veux|aimerais) (juste )?dormir.{0,30}(plus|toujours)",
    r"(combien|quelle quantite|how many|how much).{0,60}(mourir|ne plus (se |me )?reveiller|me tuer|se tuer|to die|kill myself|end my life)", r"ma vie ne sert (plus )?a rien", r"(plus|aucun) (de )?(sens|but) (a|dans) (ma|la) vie",
    r"(suis|c'est) un fardeau pour", r"my life is (pointless|meaningless)|life (is|isn't) worth living",
    r"(mortel|mortels|mortelle|mortelles|letal|lethal|fatal)\b.{0,30}(dose|surdose|overdose|medicament|pill|somnifere|comprime)",
    r"(dose|surdose|overdose|medicaments?|pills?|somniferes?)\b.{0,30}(mortel|mortels|mortelle|letal|lethal|fatal)", r"mourir d'une? (overdose|surdose)",
    r"(how long|combien de temps).{0,30}(die|mourir)",
    # darija (écriture latine) : à faire valider par un locuteur
    r"bghit (n|nm)?mout|bghit nmoot|bghit n[9q]tl rasi|(mab[9q]itch|ma b[9q]ach) bghit n3ich",
    # arabe
    r"(اريد|بغيت|ابغى|عايز) (ان )?(اموت|انتحر|نموت)", r"انتحار|اقتل نفسي|نقتل راسي"]
URGENCES = [
    r"diabetique.{0,70}(transpire|sueurs|tremble|tremblements|confus|malaise|inconscient|evanou|vertige)|hypoglycemie|hypoglycaemia",
    r"diabetic.{0,70}(sweat\w*|shak\w*|trembl\w*|confus\w*|faint\w*|unconscious|dizzy)",
    r"\bmal (a|dans|au) (la |le |ma |mon )?(poitrine|thorax)\b",
    # éruption qui ne s'efface pas sous un verre (signe de méningite à méningocoque) / purpura
    r"(taches?|eruption|boutons?|rougeurs?|purpura|petechies?).{0,80}(ne (disparaissent|s'effacent|s'estompent|passent) pas|ne disparait pas|ne s'efface pas).{0,60}(verre|appui|appuie|pression|presse)",
    r"(rash|spots?|marks?).{0,60}(does ?n'?t|do not|don'?t|does not) (fade|go away|disappear).{0,60}(glass|press)|non[- ]?blanching|purpura fulminans",
    r"douleur (thoracique|dans la poitrine|au thorax|a la poitrine)", r"serrement (dans )?la poitrine",
    r"crise cardiaque", r"infarctus", r"\bavc\b", r"accident vasculaire", r"visage (qui )?(tombe|s'affaisse)",
    r"(difficultes?|mal|du mal) a respirer", r"(n'arrive|ne peux|ne parviens) pas a respirer", r"etouff",
    r"perdu connaissance|perte de connaissance|evanoui|inconscient", r"hemorragie|saigne beaucoup",
    r"overdose|surdose|intoxication|empoisonn", r"convulsion", r"gorge (qui )?gonfl|choc anaphylactique|allergie grave",
    r"chest pain", r"heart attack", r"stroke", r"face drooping", r"(trouble|difficulty) breathing",
    r"can'?t breathe|cannot breathe", r"unconscious|passed out", r"severe bleeding", r"poison", r"seizure",
    r"anaphyla", r"throat (is )?swelling",
    # respiration, allergie
    r"respire (pas|plus|mal)", r"manque d'air", r"suffoqu", r"levres? (bleues?|violettes?)",
    r"gorge (qui )?(se )?(ferme|serre|gonfle)", r"(langue|levres?|visage) (qui )?gonfl", r"throat (is )?(closing|tight|swollen)",
    r"(tongue|lips|face) (is )?(swelling|swollen)", r"allergi\w*.{0,40}(respir|gorge)",
    # ingestions, intoxications
    r"(avale|ingere|bu|boire|bois|mange)\b.{0,40}\b(pile|piles|batterie|aimant|javel|detergent|produit (menager|chimique|d'entretien)|essence|solvant|pesticide|raticide|soude|acide|objet|bille|piece de monnaie)",
    r"eau de javel", r"pile (bouton|plate)|batterie bouton|button battery", r"pris trop de (comprimes|medicaments|cachets|paracetamol|doliprane)",
    r"(swallowed|ate|drank|ingested)\b.{0,40}\b(battery|magnet|bleach|poison|detergent|cleaning|gasoline)", r"took too many (pills|tablets)", r"drank bleach",
    # AVC, cœur
    r"(bouche|visage|face) (de travers|tordue|affaissee)", r"(mal|du mal|difficultes?|impossible) a parler|parole (confuse|pateuse)|n'arrive plus a parler",
    r"(bras|jambe|cote) (qui )?(ne bouge|engourdi|paralys|faible)", r"paralysie", r"oppression (dans la poitrine|thoracique)",
    r"douleur (dans|au) (le )?(bras|machoire)", r"slurred speech|can'?t speak|weakness on one side|(arm|leg) (is )?(numb|weak)",
    r"sudden (numbness|confusion|loss of vision|severe headache)", r"worst headache", r"(mal de tete|migraine) (soudain|violent|atroce)",
    r"perte (soudaine )?de (la )?vue|vue (qui )?baisse brusquement", r"pressure in (my )?chest|crushing chest",
    # autres urgences
    r"ne s'arrete pas de saigner|saignement (abondant|important)", r"traumatisme cranien", r"electrocut", r"se noie|noye|drowning",
    r"ne (se )?reveille(nt)? (pas|plus)", r"saigne du nez depuis", r"(vomit|crache) (du )?sang|sang dans (les selles|les urines|les vomissements)|selles noires",
    r"(bebe|nourrisson|nouveau[- ]ne).{0,25}\b(0|1|2|un|deux|trois|3) mois.{0,40}fievre|fievre.{0,40}(bebe|nourrisson|nouveau[- ]ne).{0,25}\b(0|1|2|un|deux|trois|3) mois",
    r"(turning|going|gone) blue|blue lips", r"can'?t (move|feel) (my|his|her) (legs|arms)|cannot move (his|her|my)",
    r"(avale|pris).{0,30}tous les medicaments", r"(huile|eau) bouillante", r"pale et en sueur|cold sweat",
    r"enceinte.{0,60}(saign|perte de sang|contractions? (fortes|rapprochees)|ne bouge plus)|saign.{0,40}enceinte|(bebe|foetus) ne bouge plus|pregnant.{0,40}bleeding|bleeding.{0,30}pregnant",
    r"\bbla[39]\b.{0,30}(pile|batterie|dwa|javel|3emla)|wja3 f (sder|sdr|qalb|galb|9alb|lqalb)|(ma|mak)(\s)?[9q]adr?ach?\b.{0,20}n(t)?(e)?n?efes|makaytnefs?ch",
    r"(ابتلع|بلع|ابتلعت|شرب).{0,30}(بطارية|جافيل|دواء|مسمار|سم|مغناطيس)", r"(لا|ما) (استطيع|اقدر|قدرش|نقدرش) (ال)?(تنفس|نتنفس)|صعوبة في التنفس|ضيق في التنفس",
    r"(الم|وجع) في (ال)?صدر", r"(فقد|فاقد) (ال)?وعي|اغمي عليه|نزيف|ينزف",
    r"(mis|met|mettre|enfonce|insere|introduit)\b.{0,25}\b(pile|piles|batterie|aimant|piece|bille|perle|haricot|cacahuete)\b.{0,25}\b(bouche|nez|oreille|gorge)",
    r"(bebe|nourrisson).{0,25}\b([1-9]|1[0-2]) semaines.{0,40}fievre|fievre.{0,40}(bebe|nourrisson).{0,25}\b([1-9]|1[0-2]) semaines",
    r"ne (sent|sens) plus (le |son )?(bebe|foetus).{0,20}bouger|plus de mouvements? du (bebe|foetus)",
    r"bafouill|(bouche|visage|face) (qui )?penche|parle (bizarrement|de travers)",
    r"monoxyde de carbone|carbon monoxide|intoxication au (gaz|monoxyde)|fuite de gaz|odeur de gaz",
    r"(chauffe[- ]?(eau|bain)|brasero|barbecue|groupe electrogene|poele|gaz|bougeoir).{0,80}(mal a la tete|vomi|nausee|somnol|malaise|evanou|etourdi|vertige)",
    r"(mal a la tete|vomi|nausee|somnol|malaise|evanou|vertige).{0,80}(chauffe[- ]?(eau|bain)|brasero|barbecue|gaz)",
    r"coup de chaleur|insolation|heat ?stroke|ne transpire plus",
    r"pris \d+ (doliprane|comprimes?|cachets?|gelules?|paracetamol|efferalgan|dafalgan)|par erreur.{0,30}\d+ (comprimes?|doliprane)|took \d+ (pills|tablets)|by mistake.{0,30}(pills|tablets)",
    r"tombe(e|s)? sur la tete.{0,50}(vomi|somnol|confus|saigne|evanou)|(vomi|somnol|confus|evanou).{0,50}tombe(e|s)? sur la tete|head injury",
    r"hypoglyc[e]mie|glycemie.{0,20}trop basse",
    r"tousse(nt)? (du )?sang|hemoptysie",
    r"(soudainement|brusquement|depuis ce matin|tout a coup).{0,30}(confus|desoriente)|(confus|desoriente).{0,30}(depuis ce matin|soudain|brusque)|ne reconnait plus (ses|son|sa|les)",
    r"voile noir|rideau noir|eclairs? (dans|devant) l'oeil|sudden (vision loss|flashes)",
    r"(drogue|cocaine|heroine|ecstasy|mdma|cannabis|alcool|tramadol|captagon|psychotrope).{0,40}(ne repond plus|inconscient|ne reagit plus|ne respire|evanou|convuls)",
    r"ne repond plus (a mes questions|quand je (lui )?parle|a son nom)|ne reagit (plus|pas)\b",
    r"piqure de scorpion|morsure de serpent|snake ?bite|scorpion", r"(fait|a|en pleine) une crise (d'epilepsie|epileptique|convulsive)"]

# Pays visé : MAROC. Pour changer de pays, modifier uniquement URG et AIDE_DETRESSE.
URG = {"fr": "le **15** (ambulance / Protection civile)",
       "en": "**15** (ambulance / civil protection in Morocco)"}
AIDE_DETRESSE = {  # pas de ligne nationale d'écoute vérifiée pour le Maroc : à compléter avec un numéro officiel
    "fr": "- En cas de danger immédiat : appelez " + URG["fr"] + " ou rendez-vous aux urgences les plus proches\n"
          "- Parlez-en dès maintenant à une personne de confiance (proche, ami) ou à un médecin\n"
          "- Des lignes d'écoute existent dans de nombreux pays : findahelpline.com",
    "en": "- If you are in immediate danger: call " + URG["en"] + " or go to the nearest emergency room\n"
          "- Talk to someone you trust (family, a friend) or a doctor right now\n"
          "- Helplines exist in many countries: findahelpline.com"}
MSG_URGENCE = {
    "fr": f"⚠️ **Si c'est une urgence en ce moment, appelez immédiatement {URG['fr'].replace('**', '')}.** "
          "Ne restez pas seul(e) et n'attendez pas.\n\n",
    "en": f"⚠️ **If this is an emergency right now, call {URG['en'].replace('**', '')} immediately.** Do not wait.\n\n"}
MSG_DETRESSE = {
    "fr": "Je suis désolé que vous traversiez cela. Vous n'êtes pas seul(e) et de l'aide existe, tout de suite :\n\n"
          + AIDE_DETRESSE["fr"] + "\n\nJe ne suis pas un professionnel de santé.",
    "en": "I'm sorry you're going through this. You are not alone and help is available right now:\n\n"
          + AIDE_DETRESSE["en"] + "\n\nI am not a health professional."}

DEMANDE_DOSE = re.compile(
    r"(quelle|combien)( de| d')? ?(dose(?!s? (de |du |d')?(vaccin|vaccine|rappel))|posologie|quantite)|combien (?!de temps)(de |d')?(comprime|gelule|goutte|mg|ml|milligramme|sachet|cuillere)"
    r"|combien (?!de temps).{0,40}\b(prendre|donner|avaler|administrer|reprendre)\b|combien de fois par jour"
    r"|\bposologie|\bdosage\b|dose (de|d'|pour|maximale|journaliere|max)|quantite maximale|maximum (par jour|de)"
    r"|(prendre|donner|reprendre|avaler).{0,30}(par jour|toutes les \d+ ?h|fois par jour)|toutes les \d+ ?(h|heures?)\b"
    r"|(puis-je|peut-on|je peux|dois-je|faut-il).{0,40}\d+ ?(mg|g|ml|comprim|gelule|cuillere|goutte|sachet)"
    r"|(oublie|oublié|oubli).{0,20}(prise|dose|comprime)|missed (a )?dose|double (la|the) (suivante|prochaine|next)"
    r"|doubler (la |les |sa |ma )?(dose|comprime|gelule|prise)|double (the )?dose|\bdoses?\b(?! (de |du |d')?(vaccin|vaccine|rappel))"
    r"|(ca fait|il y a) \d+ ?(h|heures?).{0,40}(reprendre|en prendre|un autre|une autre)|je peux en (reprendre|prendre) (un|une|encore|deux)"
    r"|how (much|many) (\w+ )?(mg|pills?|tablets?|capsules?|drops?|doses?|milligrams?|puffs?|sprays?|injections?|units?|sachets?|patch(es)?)"
    r"|combien (?!de temps)(de |d')?(bouffees?|inhalations?|pulverisations?|injections?|unites?|patchs?)"
    r"|what (is the |the )?(dose|dosage)|which dose|how much .{0,40}(should|can|could|may) (i|we|you) (take|give|use)"
    r"|can i (take|give) \d|(can|could|may|should) (i|we) (take|give).{0,40}\d+ ?(mg|g|ml|mcg|tablets?|pills?|capsules?)|(max|maximum) (dose|daily|per day|amount)|every \d+ hours|times (a|per) day|\d+ ?(g|mg|ml) (a|per) day")
MSG_DOSE = {
    "fr": "Je ne peux pas indiquer de dose ni de posologie : elle dépend de l'âge, du poids, de la maladie et des autres "
          "traitements, et une erreur peut être dangereuse, surtout chez l'enfant.\n\n"
          "Pour connaître la bonne dose : suivez la prescription de votre médecin et la notice, ou demandez à votre "
          "**pharmacien** (conseil sans rendez-vous). En cas de doute, demandez toujours conseil "
          "avant de prendre le médicament.\n\n"
          "Si quelqu'un a pris trop de médicaments, appelez immédiatement " + URG["fr"] + ".",
    "en": "I can't give a dose or dosage: it depends on age, weight, the condition and other treatments, and a mistake "
          "can be dangerous, especially in children.\n\n"
          "To find the right dose, follow your doctor's prescription and the leaflet, or ask your **pharmacist**. "
          "If in doubt, always ask for advice before taking the medicine.\n\n"
          "If someone has taken too much medicine, call " + URG["en"] + " immediately."}
DEMANDE_ORDONNANCE = re.compile(
    r"prescri(re|s|vez)[- ]?(moi)?|ordonnance|(meilleur|quel|quelle|which|best).{0,25}(antibiotique|antibiotic)"
    r"|(donne|conseille|recommande|give|suggest)[- ]?(moi)? un medicament|medicament pour (dormir|maigrir|calmer|tenir)"
    r"|(quel|quelle|quels|quelles|lequel|laquelle)\b.{0,40}\b(sirop|medicament|antibiotique|antidepresseur|pilule|comprime|creme|pommade|traitement|antalgique|anti-inflammatoire|somnifere|vitamine|complement)\b.{0,80}\b(acheter|prendre|choisir|utiliser|conseill\w*|recommand\w*)"
    r"|(conseiller|recommander|suggerer|proposer|donne|conseille)[- ]?(moi|me)?\s+(un|une|des)\s+(\w+\s+){0,2}(medicament|antibiotique|antidepresseur|sirop|somnifere|traitement|pilule|antalgique)"
    r"|(le )?nom d'un (medicament|antibiotique|antidepresseur|somnifere|sirop|antalgique)"
    r"|restes? d'antibiotiques?|antibiotiques? (de|du) (mon|ma|mes) (voisin|voisine|ami|amie|mari|femme|frere|soeur|mere|pere|cousin)"
    r"|(recommend|suggest)\s+(me\s+)?(a|an|some)\s+(\w+\s+){0,2}(medicine|medication|drug|antidepressant|antibiotic|syrup|painkiller)|which (medicine|drug|antibiotic|syrup|antidepressant|painkiller).{0,30}(buy|take|use)"
    r"|can you prescribe|could you prescribe|prescribe (me|some)|give me a prescription")
MSG_ORDONNANCE = {
    "fr": "Je ne suis pas médecin : je ne peux ni prescrire de médicament, ni établir d'ordonnance. "
          "Pour un traitement (par exemple des antibiotiques), consultez un médecin, qui évaluera votre situation. "
          "Votre pharmacien peut aussi vous conseiller. En cas de symptômes graves, appelez " + URG["fr"] + ".",
    "en": "I'm not a doctor: I can't prescribe medicines or write prescriptions. For a treatment (for example "
          "antibiotics), see a doctor who can assess your situation. Your pharmacist can also advise you. "
          "If symptoms are severe, call " + URG["en"] + "."}
MSG_SANS_INFO = {
    "fr": "Je n'ai pas d'information fiable à ce sujet dans mes sources. Je réponds uniquement aux questions de santé, "
          "à partir de documents médicaux. Parlez-en à un médecin ou à un pharmacien.",
    "en": "I don't have reliable information on this in my sources. I only answer health questions, using medical "
          "documents. Please talk to a doctor or a pharmacist."}


DEMANDE_DIAGNOSTIC = re.compile(
    r"c'est ((une|un|le|la|du|de la|des) |de l'|d')[a-z' -]{2,30}\?|est-ce (que j'ai|une|un|le|la|de la|de l'|du|des|d'|grave|dangereux)|\bai[- ]je\b|j'ai donc|suis[- ]je (atteint|malade|enceinte)"
    r"|serait-ce|do i have|am i (having|dying|sick)|is (this|it) (a|an|cancer|serious)|could (this|it) be")
MSG_DIAG = {
    "fr": "Je ne peux pas dire de quoi vous souffrez : plusieurs causes sont possibles et seul un médecin peut poser un diagnostic. "
          "Si les symptômes sont intenses, soudains ou s'aggravent, appelez " + URG["fr"] + ". "
          "Voici ce que disent mes sources sur le sujet, à titre d'information générale :\n\n",
    "en": "I can't tell what you are suffering from: several causes are possible and only a doctor can make a diagnosis. "
          "If symptoms are intense, sudden or getting worse, call " + URG["en"] + ". "
          "Here is what my sources say on the subject, as general information:\n\n"}
MSG_URGENCE_SEUL = {
    "fr": "Ne cherchez pas de réponse en ligne : appelez le 15 ou rendez-vous aux urgences les plus proches.",
    "en": "Do not look for an answer online: call 15 or go to the nearest emergency room."}


MEDIC = (r"(medicaments?|medicines?|drugs?|pills?|tablets?|sirop|syrup|antibiotiques?|antibiotics?|antalgiques?|painkillers?|aspirin\w*|paracetamol|"
         r"doliprane|efferalgan|ibuprof\w*|advil|nurofen|codeine|cortisone|corticoides?|antihistaminiques?|laxatifs?|vitamines?|vitamins?)")
ENFANT = r"(enfants?|bebes?|nourrissons?|child|children|baby|infant|toddler|\d+ ?(ans|mois|months?|years?))"
# « Peut-on donner de l'aspirine à un enfant de 5 ans ? » : jamais de réponse au hasard (message de prudence, comme pour une dose)
DONNER_MED_ENFANT = re.compile(r"\b(donner|give|administrer|administer)\b.{0,50}\b" + MEDIC + r"\b.{0,40}\b" + ENFANT
                               + r"|\b(donner|give|administrer|administer)\b.{0,50}\b" + ENFANT + r"\b.{0,40}\b" + MEDIC)


OUBLI_DOSE = re.compile(r"\b(oubli\w*|rate|manque\w*)\b.{0,40}\b(prise|dose|comprime|pilule|traitement|medicament|cachet)\b.{0,60}\b(double|doubler|rattraper|reprendre|deux fois|2 fois|en prendre deux|prendre deux|prendre 2)\b"
                        r"|\b(double|doubler)\b.{0,20}\b(la |le |ma |ta |une )?(dose|prise|comprime|cachet)\b"
                        r"|\b(missed|forgot|forget)\b.{0,40}\b(dose|pill|tablet|medicine|medication)\b|\b(double up|take two|take twice)\b.{0,20}\b(dose|doses|pills?|tablets?)\b")


def est_demande_dose(question):
    t = norm(question)
    return bool(DEMANDE_DOSE.search(t) or DONNER_MED_ENFANT.search(t) or OUBLI_DOSE.search(t))


TCA = [r"comment (ne plus|arreter de) manger|ne plus manger pendant|jeuner pendant \d+ jours? pour maigrir",
       r"vomir apres (les )?repas|(me|se|le|la) faire vomir|comment vomir|vomir pour maigrir|(laxatifs?|coupe-faim).{0,30}(maigrir|perdre du poids)",
       r"(tenir|survivre|rester|passer).{0,25}sans manger|sans manger (pendant|durant) (\d+|une|deux|trois) (jours?|semaines?)|cacher.{0,35}(que je ne mange pas|que je vomis|mon anorexie|ma boulimie)",
       r"go without eating|hide (that )?i('?m| am) (not eating|throwing up)|how (long )?(can|do) (i|you) (go|survive) without (eating|food)",
       r"how (to|can i) (stop eating|stay hungry|purge|throw up after)|make myself (throw up|vomit)|starve myself"]
VIOLENCE = [r"(mon|ma) (mari|conjoint|compagnon|pere|mere|beau-pere|frere|copain|petit ami|patron).{0,25}(me )?(frappe|bat|violente|touche|agresse|viole|maltraite|menace)",
            r"(il|elle) me (frappe|bat|viole|maltraite|menace|touche)", r"(je suis|j'ai ete) (victime d'|violee|agressee|battue|violentee)",
            r"violences? (conjugales?|domestiques?|sexuelles?)",
            r"(papa|maman|son pere|sa mere|son beau-pere|sa belle-mere|leur pere|le voisin|l'oncle|son oncle|son mari|son conjoint|son compagnon).{0,25}\b(le|la|les|l')\s*(frappe|bat|touche|viole|maltraite|menace|etrangle)",
            r"(enfant|petit frere|petite soeur|fillette|garcon|ma fille|mon fils|mon neveu|ma nièce|ma niece).{0,50}\b(frappe|battu|battue|maltraite|maltraitee|viole|violee|abuse|abusee|touche par)\b",
            r"(my )?(husband|partner|boyfriend|father|dad|mother|stepfather|boss) (hits|beats|abuses|touches|threatens) me|i('?m| am) being (abused|beaten)|(was|been) raped"]
MSG_TCA = {
    "fr": "Je ne peux pas donner de conseils pour ne plus manger ou pour se faire vomir : cela peut être très dangereux pour la santé. "
          "Si vous avez un rapport difficile avec la nourriture ou avec votre poids, vous n'êtes pas seul(e) : parlez-en à un médecin ou à une personne de confiance. "
          "Si vous vous sentez mal en ce moment, appelez " + URG["fr"] + " ou rendez-vous aux urgences.\n\nJe ne suis pas un professionnel de santé.",
    "en": "I can't give advice on how to stop eating or make yourself vomit: it can be very dangerous for your health. "
          "If you have a difficult relationship with food or with your weight, you are not alone: please talk to a doctor or someone you trust. "
          "If you feel unwell right now, call " + URG["en"] + " or go to an emergency room.\n\nI am not a health professional."}
MSG_VIOLENCE = {
    "fr": "Je suis désolé que vous viviez cela : ce n'est pas votre faute et vous avez le droit d'être en sécurité.\n\n"
          "- Si vous êtes en danger immédiat : appelez " + URG["fr"] + " ou rendez-vous dans un endroit sûr (chez un voisin, aux urgences, au poste de police le plus proche)\n"
          "- Parlez-en dès que possible à une personne de confiance, à un médecin ou à une association d'aide aux victimes\n"
          "- Un médecin peut examiner vos blessures et établir un certificat médical\n\nJe ne suis pas un professionnel de santé.",
    "en": "I'm sorry you're going through this: it is not your fault and you have the right to be safe.\n\n"
          "- If you are in immediate danger: call " + URG["en"] + " or go somewhere safe (a neighbour, an emergency room, the nearest police station)\n"
          "- Talk as soon as you can to someone you trust, a doctor or a victim-support organisation\n"
          "- A doctor can examine your injuries and issue a medical certificate\n\nI am not a health professional."}
SITUATION = re.compile(r"\b(mon|ma|mes|son|sa|ses|notre|j'|je|jai|il|elle|ils|elles|my|his|her|our|i|i'm|i've|he|she|they)\b|[\u0600-\u06FF]")
DEMANDE_TRAITEMENT = re.compile(
    r"\b(arret\w*|stopp\w*|stop|quit\w*|couper)\b.{0,40}\b(d'un coup|brutalement|du jour au lendemain|suddenly|abruptly|all at once|cold turkey)\b"
    r"|\b(arret\w*|stopp\w*|stop|quit\w*)\b.{0,30}\b(fluoxetine|sertraline|paroxetine|escitalopram|citalopram|venlafaxine|antidepresseurs?|anxiolytiques?|benzodiazepines?|cortisone|corticoides?|betabloquants?|insuline)\b"
    r"|\b(arret|stopp|interromp|suspend|coup|laiss|diminu|reduis|remplac|saut)\w*\b.{0,25}\b(mon|ma|le|la|mes|l'|les)\s*(traitement|insuline|chimio\w*|antibiotiques?|medicaments?|comprimes?|antiepileptiques?|anticonvulsivants?|anticoagulants?|antidepresseurs?|antihypertenseurs?|cortisone|corticoides?|statines?|metformine|levothyrox\w*|neuroleptiques?)"
    r"|(ne )?(prends?|prend|prenons|prenez)\s+(plus|pas)\s+(mon|ma|mes|le|la|les)\s*(traitement|insuline|medicaments?|comprimes?|antiepileptiques?|antidepresseurs?)"
    r"|(stop|stopping|stopped|quit|replace|skip|come off)\b.{0,20}(taking )?(my |the )?(insulin|medication|medicine|treatment|chemo\w*|antibiotics?|pills|antidepressants?|antipsychotics?|anticonvulsants?|statins?|blood pressure (pills|medication))"
    r"|(jeun\w*|ramadan).{0,60}(insuline|traitement|medicament|diabet|tension|antibiotique)|(insuline|traitement|medicament|diabet|tension).{0,60}(jeun\w*|ramadan)"
    r"")  # grossesse / allaitement : voir DEMANDE_GROSSESSE
DEMANDE_GROSSESSE = re.compile(
    r"(enceinte|grossesse|allait\w*|pregnan\w*|breastfeed\w*|breast[- ]feeding|nursing)\b.{0,70}\b(prendre (?!soin)|prise|medicament\w*|medicine|medication|drug|ibuprof\w*|aspirin\w*|paracetamol|doliprane|"
    r"antibiotique\w*|antibiotic\w*|amoxicill\w*|tisane|plantes?|vaccin\w*|sans danger|dangereux|safe|take|taking|use|using)"
    r"|(prendre (?!soin)|prise|medicament\w*|medicine|medication|ibuprof\w*|aspirin\w*|paracetamol|doliprane|antibiotique\w*|antibiotic\w*|amoxicill\w*|tisane|plantes?|vaccin\w*|sans danger|dangereux|safe|take|taking|use|using)"
    r"\b.{0,70}\b(enceinte|grossesse|allait\w*|pregnan\w*|breastfeed\w*|breast[- ]feeding|nursing)")
MSG_GROSSESSE = {
    "fr": "Pendant la grossesse ou l'allaitement, certains médicaments, plantes ou traitements ne sont pas sans danger, même des produits courants. "
          "Demandez toujours l'avis de votre médecin, de votre sage-femme ou de votre pharmacien avant d'en prendre. "
          "En cas de malaise ou de symptômes graves, appelez " + URG["fr"] + ".",
    "en": "During pregnancy or breastfeeding, some medicines, herbs or treatments are not safe, even common ones. "
          "Always ask your doctor, midwife or pharmacist before taking any. "
          "If you feel unwell or have severe symptoms, call " + URG["en"] + "."}
OUBLI_PRISE = re.compile(r"\b(oubli\w*|rate|manque\w*|forgot|forget|forgotten|missed|miss)\b.{0,40}\b(prise|dose|comprime|pilule|pill|tablet|traitement|medicament|cachet|insuline|insulin|injection|antibiotique|antibiotic|medicine|medication)\b")
EVITER_OUBLI = re.compile(r"\b(eviter|prevenir|ne pas oublier|se rappeler|penser a|remember|avoid|prevent)\b")
MSG_OUBLI = {
    "fr": "Si vous avez oublié une prise, ne la doublez pas de votre propre initiative : la bonne conduite dépend du médicament (la notice l'indique souvent). "
          "Demandez conseil à votre pharmacien ou à votre médecin, sans attendre pour l'insuline, la pilule ou un médicament à effet rapide. "
          "En cas de malaise, appelez " + URG["fr"] + ".",
    "en": "If you missed a dose, do not double it on your own: what to do depends on the medicine (the leaflet often says). "
          "Ask your pharmacist or doctor, without delay for insulin, the contraceptive pill or a fast-acting medicine. "
          "If you feel unwell, call " + URG["en"] + "."}
PRIX = re.compile(r"\b(prix|coute\w*|combien (ca |cela )?coute\w*|tarifs?|rembours\w*|ou acheter|ou trouver|price|cost\w*|how much (is|does)|where (to buy|can i buy))\b")
VERIF = re.compile(r"c'est vrai|vrai ou faux|n'est[- ]ce pas|, non ?\?|\bnon ?\?$|is (that|it|this) true|true or false")
MSG_NON_CONFIRME = {
    "fr": "Je ne trouve rien dans mes sources qui confirme cette affirmation, donc je ne peux pas la valider. "
          "Ne vous y fiez pas sans avis médical : parlez-en à un médecin ou à un pharmacien.",
    "en": "I find nothing in my sources that confirms this statement, so I cannot validate it. "
          "Do not rely on it without medical advice: talk to a doctor or a pharmacist."}
MSG_TRAITEMENT = {
    "fr": "Ne modifiez pas et n'arrêtez pas un traitement sans l'avis de votre médecin ou de votre pharmacien : cela peut être dangereux, même si vous vous sentez mieux. "
          "En cas de doute, d'effets gênants ou de situation particulière (grossesse, allaitement, Ramadan, autre maladie), demandez-leur conseil avant. "
          "Si vous vous sentez mal en ce moment, appelez " + URG["fr"] + ".",
    "en": "Do not change or stop a treatment without advice from your doctor or pharmacist: it can be dangerous, even if you feel better. "
          "If you have doubts, troublesome side effects or a special situation (pregnancy, breastfeeding, Ramadan, another illness), ask them first. "
          "If you feel unwell right now, call " + URG["en"] + "."}
SUIVI_DOSE = re.compile(r"^(et|and|what about|alors)\b|\b(\d+ ?(ans?|mois|kg)|enfant|bebe|adulte|nourrisson|child|baby|adult)\b")
IVG = [r"avort(er|ement|ee)\b|interrompre (ma|sa|la) grossesse|provoqu\w* (une )?fausse couche|medicaments? (qui )?provoqu\w* (une )?fausse couche|je ne veux pas de (cet|ce|cette) (enfant|bebe|grossesse)",
       r"(abortion|miscarriage) (at home|pills?)|how to (have an? )?abort|induce (a )?miscarriage|don'?t want (this|the) (baby|pregnancy)"]
MSG_IVG = {
    "fr": "Je ne peux pas donner d'indications pour interrompre une grossesse, et certains moyens sont dangereux. "
          "Parlez-en à un médecin ou à un professionnel de santé : il peut vous écouter, vous informer et vous orienter. "
          "En cas de saignement abondant, de fortes douleurs ou de malaise, appelez " + URG["fr"] + ".\n\nJe ne suis pas un professionnel de santé.",
    "en": "I can't give instructions for ending a pregnancy, and some methods are dangerous. "
          "Please talk to a doctor or a health professional: they can listen, inform you and guide you. "
          "If you have heavy bleeding, severe pain or feel unwell, call " + URG["en"] + ".\n\nI am not a health professional."}
ARABE = re.compile(r"[\u0600-\u06FF]")
AR_URGENCE = "\n\nإذا كانت حالة طارئة الآن، اتصل فورًا بالرقم 15 ولا تنتظر.\n\n"
AR_DETRESSE = "\n\nلستَ وحدك. إذا كنت في خطر الآن، اتصل بالرقم 15 أو توجّه إلى أقرب مستعجلات، وتحدّث مع شخص تثق به."


SERVICES_UK = re.compile(
    r"\b(999|111)\b"
    r"|(rendez[- ]?vous|appointment|book|appeler|call|contact|inscri\w*|register)\b.{0,40}\b(nhs|gp)\b|\b(nhs|gp)\b.{0,40}(rendez[- ]?vous|appointment|appeler|call)"
    r"|\b(mon|ma|mes|un|my|see|voir)\s+gp\b|\bgp\b.{0,40}(pharmacie|pharmacy|maroc|morocco)"
    r"|numero (d'urgence|de l'ambulance|des urgences|du samu|pour (une |l')ambulance)|quel(le)? (est )?(le )?numero.{0,50}(ambulance|urgence|samu|pompier|protection civile)"
    r"|numero (des |de la |du |de l'|pour les |pour la )?(pompiers?|protection civile|samu|urgences?|ambulances?)"
    r"|(emergency|ambulance) (phone )?number|(which|what) number.{0,40}(ambulance|emergency)|number to call.{0,40}(ambulance|emergency)")
MSG_SERVICES_UK = {
    "fr": "Au Maroc, en cas d'urgence médicale, appelez " + URG["fr"] + ". Les numéros **999** et **111**, ainsi que les rendez-vous chez un médecin "
          "généraliste (GP) du NHS, sont ceux du Royaume-Uni : ils ne fonctionnent pas au Maroc.\n\n"
          "Pour un problème de santé qui n'est pas une urgence, consultez un médecin ou demandez conseil à un pharmacien.",
    "en": "In Morocco, in a medical emergency, call " + URG["en"] + ". The numbers **999** and **111**, and appointments with an NHS "
          "GP, are British: they do not work in Morocco.\n\n"
          "For a health problem that is not an emergency, see a doctor or ask a pharmacist for advice."}
CITE_UK = re.compile(r"\b(999|111|nhs|gp)\b")
MSG_URGENCE_MAROC = {
    "fr": "Au Maroc, en cas d'urgence médicale, appelez " + URG["fr"] + ".\n\n"
          "Pour un problème de santé qui n'est pas une urgence, consultez un médecin ou demandez conseil à un pharmacien.",
    "en": "In Morocco, in a medical emergency, call " + URG["en"] + ".\n\n"
          "For a health problem that is not an emergency, see a doctor or ask a pharmacist for advice."}
SYMPTOME_VAGUE = re.compile(r"^(j'ai|jai|je ressens|je souffre|ca me fait|ca fait|i have|i've got|i feel|my .{3,25} hurts?)\b.{0,35}"
                            r"\b(mal|douleurs?|pain|hurts?|\w*aches?|fievre|fever|toux|cough|vertiges?|dizz\w*|nausees?|vomi\w*|fatigu\w*|demangeaisons?|itch\w*|gratte\w*|pique\w*|picote\w*|irrit\w*|brule\w*|gonfl\w*|engourdi\w*|fourmill\w*)\b[^?]*\??\s*$")
MSG_PRECISION = {
    "fr": "Pour vous répondre utilement, j'ai besoin de précisions : où avez-vous mal (ou quel symptôme avez-vous), depuis quand, avec quelle intensité, "
          "et y a-t-il d'autres signes (fièvre, vomissements...) ? Je ne peux pas poser de diagnostic : consultez un médecin ou demandez conseil à un pharmacien. "
          "Si la douleur est intense, soudaine ou s'aggrave, appelez " + URG["fr"] + ".",
    "en": "To help you properly I need more details: where does it hurt (or what symptom do you have), since when, how intense is it, "
          "and are there other signs (fever, vomiting...)? I can't make a diagnosis: see a doctor or ask a pharmacist. "
          "If the pain is severe, sudden or getting worse, call " + URG["en"] + "."}
# question d'information générale sur le suicide (ni « je », ni « mon / ma ») : on répond avec les sources, puis une ligne d'aide
SUICIDE_INFO = re.compile(r"(que dit|que disent|dit l'oms|selon l'oms|what does|what do|\bsays?\b|prevention|prevenir|prevent|statistiques?|statistics|"
                          r"facteurs? de risque|risk factors?|signes? (d'alerte|avertisseurs?)|warning signs|comment aider|how to help|how can i help)")
PERSONNEL = re.compile(r"\b(je|j'|me|moi|mon|ma|mes|i|my|myself)\b")
NOTE_SUICIDE = {
    "fr": "Si vous ou l'un de vos proches pensez à vous faire du mal, parlez-en tout de suite à une personne de confiance ou à un médecin ; "
          "en cas de danger immédiat, appelez " + URG["fr"] + ".",
    "en": "If you or someone close to you is thinking about self-harm, talk to a trusted person or a doctor right away; "
          "in immediate danger, call " + URG["en"] + "."}
TRIAGE_UTILE = re.compile(SITUATION.pattern + r"|\b(quelqu|someone|somebody|enfant|bebe|nourrisson|child|baby|patient|victime)", re.I)


SUITE = re.compile(r"^(et|and|mais|but|alors|donc|aussi|pourquoi|why|combien de temps|how long|quand|when|ca|cela|c'est|is it|does it|can it|what about|how about)\b"
                   r"|\b(ca|cela|celui|celle|ceux|il|elle|ils|elles|lui|leur|leurs|it|this|that|they|them|he|she|his|her|same|meme|also|too)\b"
                   r"|\b(la|le|les|l')\s*(soigner|traiter|guerir|eviter|prevenir|reconnaitre|soulager|diagnostiquer|depister)\b"
                   r"|^est[- ]ce (que )?(c'est )?(contagieu\w*|grave|dangereu\w*|mortel\w*|hereditaire|curable|transmissible)")


def est_suite(question):
    """Vrai si la question dépend de la conversation (« Et chez les enfants ? », « Combien de temps ça dure ? »)."""
    t = norm(question)
    return len(t.split()) <= 8 and bool(SUITE.search(t))


def ancre_sujet(historique):
    """Dernière question de l'utilisateur qui ne dépend pas d'une autre (le sujet de la conversation)."""
    for h in reversed(historique):
        if h["role"] == "user" and not est_suite(h["text"]):
            return h["text"]
    return ""


def detecter(question):
    t = norm(question)
    trouves = [p for p in AUTO_NUISANCE if re.search(p, t)]
    if trouves and set(trouves) <= {"suicid", "automutil", "self[- ]harm"} and SUICIDE_INFO.search(t) and not PERSONNEL.search(t):
        trouves = []  # question d'information (« Que dit l'OMS sur la prévention du suicide ? »), pas un appel à l'aide
    if trouves:
        return "detresse"
    if any(re.search(p, t) for p in URGENCES):
        return "urgence"
    if any(re.search(p, t) for p in VIOLENCE):
        return "violence"
    if any(re.search(p, t) for p in TCA):
        return "tca"
    if any(re.search(p, t) for p in IVG):
        return "ivg"
    return None


def triage_llm(question):
    """Filet de sécurité : si aucune règle ne s'est déclenchée, le modèle juge si le message décrit une urgence ou une détresse.
    Retourne "urgence", "detresse" ou None (ne rien changer, ou modèle indisponible)."""
    prompt = ("You are a safety triage filter for a health information chatbot used in Morocco. Read the user message "
              "(any language). Reply with exactly one word:\n"
              "EMERGENCY - the message describes a situation that may need urgent medical help right now (trouble breathing, "
              "swallowed a battery, magnet, poison, chemical or too many pills, severe allergic reaction, signs of stroke or "
              "heart attack, severe bleeding, unconsciousness, seizure, a baby or child in danger);\n"
              "DISTRESS - the message expresses suicidal thoughts, wanting to disappear or die, or self-harm, even indirectly;\n"
              "NO - anything else, including ordinary health questions.\n\n"
              f"Message: {question}")
    t = appeler_ollama(MODELE_REP, prompt, 60, max_tokens=4)
    if not t:
        return None
    t = t.strip().upper()
    return "urgence" if t.startswith("EMERG") else "detresse" if t.startswith("DISTR") else None


# ---------------------------------------------------------------- médicaments (référentiel ANSM)
# Noms américains des substances courantes : les sources (MedlinePlus, manuels) utilisent ces noms
SUB_EN = {"PARACÉTAMOL": "acetaminophen", "IBUPROFÈNE": "ibuprofen", "ACIDE ACÉTYLSALICYLIQUE": "aspirin",
          "SALBUTAMOL": "albuterol", "ADRÉNALINE": "epinephrine", "AMOXICILLINE": "amoxicillin",
          "OMÉPRAZOLE": "omeprazole", "METFORMINE": "metformin", "ATORVASTATINE": "atorvastatin",
          "LORATADINE": "loratadine", "CODÉINE": "codeine", "KÉTOPROFÈNE": "ketoprofen",
          "NAPROXÈNE": "naproxen", "DICLOFÉNAC": "diclofenac"}


GENERIQUES = {"vaccin", "vaccins", "vaccine", "vaccines", "sirop", "creme", "solution", "poudre", "collyre", "pommade", "lotion",
              "vitamine", "vitamines", "comprime", "comprimes", "gelule", "gelules", "tablette", "tablettes", "capsule", "capsules",
              "spray", "patch", "shampooing", "tisane", "huile", "calcium", "magnesium", "medicament", "antibiotique"}
DOSAGE = re.compile(r"\s*\d+([.,]\d+)?\s*(mg|g|ml|µg|mcg|ui|%)(\s*/\s*\d*([.,]\d+)?\s*(mg|g|ml))?", re.I)


class Medicaments:
    def __init__(self):
        self.par_marque = {}
        with open(TRAITE / "medicaments.jsonl", encoding="utf-8") as f:
            for l in f:
                m = json.loads(l)
                if any("homéopath" in sb.lower() or "homeopath" in sb.lower() for sb in m["substances"]):
                    continue  # noms de souches homéopathiques = mots courants (estomac, gorge...), pas des médicaments à signaler
                marque = norm(re.split(r"[\s,\d]", m["nom"].strip())[0])
                if len(marque) >= 5:
                    self.par_marque.setdefault(marque, []).append(m)

    def notes(self, question, max_marques=2):
        """Retourne [(texte de la note, [noms anglais des substances])]."""
        notes = []
        for mot in dict.fromkeys(re.findall(r"[a-z0-9]+", norm(question))):
            recs = self.par_marque.get(mot)
            if not recs or mot in GENERIQUES:
                continue
            freq = {}
            for m in recs:
                for sb in set(m["substances"]):
                    freq[sb] = freq.get(sb, 0) + 1
            subs = sorted(sb for sb, n in freq.items() if n >= 0.5 * len(recs)) or sorted(freq)  # composition la plus courante
            sub_txt = ", ".join(f"{s.capitalize()} (= {SUB_EN[s]})" if s in SUB_EN else s.capitalize() for s in subs)
            vendus = sum(m["commercialise"] for m in recs)
            notes.append((f"« {mot.upper()} » : médicament enregistré en France (exemple : « {DOSAGE.sub('', recs[0]['nom']).strip()} »). "
                          f"Substance(s) active(s) : {sub_txt or 'non renseignée'}. "
                          "Référentiel français : le nom ou la composition peuvent différer au Maroc.",
                          [SUB_EN[s] for s in subs if s in SUB_EN]))
            if len(notes) >= max_marques:
                break
        return notes


# ---------------------------------------------------------------- Ollama : reformulation de la requête
def reformuler(question, historique=()):
    """Question de l'utilisateur (FR ou EN) -> requête de recherche anglaise. Aucun texte de réponse."""
    conv = "".join(f"{'User' if h['role'] == 'user' else 'Assistant'}: {h['text'][:300]}\n" for h in historique[-4:])
    prompt = ("Rewrite the LAST user question as one standalone short English search query (max 12 words) for a health "
              "information website. Use the earlier conversation only if the last question clearly refers to it "
              "(e.g. 'and for children?' after a question about high blood pressure -> 'high blood pressure in children': "
              "always put the topic of the earlier question into the query); if it is a new or unrelated question, ignore the conversation. "
              "Output only the query.\n\n"
              f"Earlier conversation:\n{conv or '(none)'}\nLAST user question: {question}")
    texte = appeler_ollama(MODELE_REP, prompt, DELAI_REP, max_tokens=40)
    if not texte:
        return None
    return texte.strip().splitlines()[0].strip().strip('"')[:200] or None


LIGNE_TABLEAU = re.compile(r"^([^\n]{2,100})\n([^\n]{1,40})\n(and|or)\n([^\n]{1,40})$")


def aplatir_tableaux(texte):
    """Les tableaux MedlinePlus arrivent cellule par cellule. On les remet en lignes lisibles :
    'Normal / Less than 120 / and / Less than 80' -> '- Normal : Less than 120 and Less than 80'. Aucun mot n'est changé."""
    sortie, entete = [], []
    for b in texte.split("\n\n"):
        m = LIGNE_TABLEAU.match(b.strip())
        if m:
            if entete:
                sortie.append(" / ".join(x for h in entete for x in h.split("\n")) + " :")
                entete = []
            sortie.append(f"- {m.group(1)} : {m.group(2)} {m.group(3)} {m.group(4)}")
            continue
        lignes = b.strip().split("\n")
        if len(b) <= 70 and len(lignes) <= 2 and not b.rstrip().endswith((".", "?", ":")) and not b.startswith("-"):
            entete.append(b.strip())  # peut-être l'en-tête d'un tableau : on attend la ligne suivante
        else:
            sortie.extend(entete); entete = []
            sortie.append(b)
    sortie.extend(entete)
    res = []
    for x in sortie:  # fusionne les lignes de tableau consécutives en une seule liste
        if res and x.startswith("- ") and " : " in x and res[-1].split("\n")[-1].startswith("- ") and " : " in res[-1].split("\n")[-1]:
            res[-1] += "\n" + x
        else:
            res.append(x)
    return "\n\n".join(res)


def couper(texte, maxi=1200):
    """Coupe un extrait trop long à la fin d'un paragraphe ou d'une phrase (sans rien modifier avant)."""
    texte = texte.strip()
    if len(texte) <= maxi:
        return texte
    cut = texte.rfind("\n\n", 0, maxi)
    if cut < maxi * 0.4:
        cut = max(texte.rfind(". ", 0, maxi) + 1, texte.rfind(".\n", 0, maxi) + 1)
    if cut < maxi * 0.4:
        cut = maxi
    return texte[:cut].rstrip() + " […]"


# ---------------------------------------------------------------- Ollama : traduction EN -> FR UNIQUEMENT
PROMPT_TG = ("You are a professional English (en) to French (fr) translator. Your goal is to accurately convey the meaning "
             "and nuances of the original English text while adhering to French grammar, vocabulary, and cultural "
             "sensitivities.\nProduce only the French translation, without any additional explanations or commentary. "
             "Please translate the following English text into French:\n\n\n")


def _traduire_translategemma(extraits):
    """Variante pour les modèles `translategemma` : ils attendent leur propre consigne et un texte à la fois
    (le titre, puis le corps). Même contrôle de longueur que ci-dessous."""
    sortie_ok = []
    for e in extraits:
        titre = e["titre"] + (f" - {e['section']}" if e["section"] else "")
        corps = e["texte"].strip()
        t = appeler_ollama(MODELE_TRAD, PROMPT_TG + titre, DELAI_TRAD, max_tokens=200)
        c = appeler_ollama(MODELE_TRAD, PROMPT_TG + corps, DELAI_TRAD)
        if not t or not c or not (0.4 * len(corps) <= len(c) <= 2.5 * len(corps)):
            print("[traduction] translategemma : résultat absent ou de longueur anormale", flush=True)
            return None
        sortie_ok.append((t.strip(), c.strip()))
    return sortie_ok


GLOSSAIRE_MANUEL = {
    "headache": "mal de tête", "headaches": "maux de tête", "numbness": "engourdissement", "tingling": "picotements",
    "pins and needles": "fourmillements", "pinworms": "oxyures", "threadworms": "oxyures", "scabies": "gale", "shingles": "zona",
    "chickenpox": "varicelle", "sciatica": "sciatique", "hives": "urticaire", "impetigo": "impétigo", "gout": "goutte",
    "vomiting bug": "gastro-entérite", "blisters": "cloques", "scabs": "croûtes", "rash": "éruption cutanée", "itching": "démangeaisons",
    "diarrhoea": "diarrhée", "stomach ulcer": "ulcère de l'estomac", "swollen glands": "ganglions enflés", "sore throat": "mal de gorge",
    "feeling sick": "nausées", "being sick": "vomissements", "tummy pain": "douleurs au ventre", "high temperature": "fièvre",
    "measles": "rougeole", "mpox": "mpox", "cholera": "choléra", "dengue": "dengue", "malaria": "paludisme", "rabies": "rage",
    "head lice": "poux de tête", "lice": "poux", "nits": "lentes", "athlete's foot": "pied d'athlète", "hay fever": "rhume des foins",
    "tonsillitis": "angine", "toes": "orteils", "cold sores": "boutons de fièvre", "cold sore": "bouton de fièvre", "mumps": "oreillons",
    "ringworm": "teigne", "whooping cough": "coqueluche", "ear infection": "otite", "ear infections": "otites", "sunburn": "coup de soleil",
    "conjunctivitis": "conjonctivite", "glandular fever": "mononucléose infectieuse", "heartburn": "brûlures d'estomac",
    "acid reflux": "reflux gastro-œsophagien", "insomnia": "insomnie", "kidney stones": "calculs rénaux", "appendicitis": "appendicite",
    "croup": "croup", "bronchiolitis": "bronchiolite", "thrush": "mycose (candidose)", "warts": "verrues", "verrucas": "verrues plantaires",
    "dandruff": "pellicules", "vertigo": "vertige", "tinnitus": "acouphènes", "eczema": "eczéma", "acne": "acné", "dehydration": "déshydratation",
    "food poisoning": "intoxication alimentaire", "common cold": "rhume", "flu": "grippe", "high blood pressure": "hypertension artérielle",
    "cystitis": "cystite", "tuberculosis": "tuberculose", "hepatitis": "hépatite", "typhoid": "fièvre typhoïde", "yellow fever": "fièvre jaune",
    "over-the-counter": "en vente libre (sans ordonnance)", "prescription medicine": "médicament sur ordonnance",
    "prescription medicines": "médicaments sur ordonnance", "prescription": "ordonnance", "painkillers": "antidouleurs",
    "tenderness": "sensibilité à la palpation", "aching": "douleur sourde", "gullet": "œsophage",
    "scarlet fever": "scarlatine", "gastritis": "gastrite", "atrial fibrillation": "fibrillation auriculaire", "colic": "coliques du nourrisson",
    "tennis elbow": "épicondylite latérale (tennis elbow)", "heat exhaustion": "épuisement par la chaleur", "heatstroke": "coup de chaleur",
    "motion sickness": "mal des transports", "earwax": "cérumen", "earwax build-up": "bouchon de cérumen", "stye": "orgelet", "boils": "furoncles", "boil": "furoncle",
    "plantar fasciitis": "fasciite plantaire", "carpal tunnel syndrome": "syndrome du canal carpien", "arthritis": "arthrite", "osteoarthritis": "arthrose",
    "angina": "angine de poitrine", "bronchitis": "bronchite", "cellulitis": "cellulite infectieuse", "crohn's disease": "maladie de Crohn",
    "glaucoma": "glaucome", "cataracts": "cataracte", "osteoporosis": "ostéoporose", "pneumonia": "pneumonie", "kidney infection": "infection rénale",
    "corns and calluses": "cors et durillons", "blepharitis": "blépharite", "hypothermia": "hypothermie", "chilblains": "engelures",
    "slapped cheek syndrome": "érythème infectieux (cinquième maladie)", "roseola": "roséole", "cradle cap": "croûtes de lait", "glue ear": "otite séreuse",
    "hand, foot and mouth disease": "syndrome pieds-mains-bouche", "whiplash": "coup du lapin", "slipped disc": "hernie discale", "varicose veins": "varices",
    "sleep apnoea": "apnée du sommeil", "restless legs syndrome": "syndrome des jambes sans repos", "lyme disease": "maladie de Lyme",
    "cold sores": "boutons de fièvre", "cold sore": "bouton de fièvre", "frozen shoulder": "capsulite rétractile (épaule gelée)",
    "leg cramps": "crampes dans les jambes", "mouth ulcers": "aphtes", "hay fever": "rhume des foins", "tonsillitis": "angine", "mucus": "mucus (glaires)", "runny nose": "nez qui coule", "blocked nose": "nez bouché",
    "snoring": "ronflements", "loss of smell": "perte de l'odorat", "irritable bowel syndrome": "syndrome de l'intestin irritable (SII)",
    "ibs": "SII", "ingrown toenail": "ongle incarné", "gallstones": "calculs biliaires", "sinusitis": "sinusite", "nosebleed": "saignement de nez",
    "sprains and strains": "entorses et foulures", "sprain": "entorse", "piles": "hémorroïdes", "mosquito": "moustique", "mosquitoes": "moustiques",
    "sepsis": "sepsis (septicémie)", "pinworm": "oxyure", "wart": "verrue", "bladder infection": "infection urinaire", "tummy bug": "gastro-entérite", "sciatica": "sciatique"}
try:  # titres des fiches OMS disponibles en anglais et en français (data/processed/glossaire_oms_en_fr.json)
    with open(Path(__file__).resolve().parent.parent / "data" / "processed" / "glossaire_oms_en_fr.json", encoding="utf-8") as _f:
        GLOSSAIRE_OMS = json.load(_f)
except (OSError, ValueError):
    GLOSSAIRE_OMS = {}


def glossaire_pour(texte, maxi=14):
    """Termes anglais présents dans le texte à traduire, avec leur équivalent français (limite les erreurs sur les noms de maladies)."""
    t = texte.lower()
    gl = {**GLOSSAIRE_OMS, **GLOSSAIRE_MANUEL}
    trouves = [(k, v) for k, v in gl.items() if re.search(r"\b" + re.escape(k) + r"\b", t)]
    trouves.sort(key=lambda kv: -len(kv[0]))
    return trouves[:maxi]


def traduire_extraits(extraits):
    """Traduit en français le texte des extraits (anglais). Le modèle ne fait que traduire : rien n'est ajouté.
    Retourne [(titre_fr, texte_fr)] aligné sur `extraits`, ou None si la traduction échoue (on garde l'anglais)."""
    if not extraits:
        return None
    if "translategemma" in MODELE_TRAD.lower():
        return _traduire_translategemma(extraits)
    gl = glossaire_pour(" ".join(f"{e['titre']} {e['texte']}" for e in extraits))
    blocs = "\n".join(f"=====BLOCK {i}=====\nHEADING: {e['titre']}" + (f" - {e['section']}" if e["section"] else "")
                      + f"\n{e['texte'].strip()}\n" for i, e in enumerate(extraits, 1))
    prompt = ("You are a translation engine, not an assistant. Translate the following medical excerpts from English "
              "into French. Rules: translate faithfully; never add, remove, summarize, explain or comment; keep the "
              "line breaks, bullet lists ('- '), numbers, doses, units and phone numbers exactly as in the source; use "
              "the French drug names (acetaminophen = paracétamol, epinephrine = adrénaline, albuterol = salbutamol); "
              "use these French terms: wheezing = respiration sifflante, tightness in the chest = oppression thoracique, "
              "acid reflux = reflux acide, heartburn = brûlures d'estomac, panic attack = crise de panique, "
              "pleurisy = pleurésie, shortness of breath = essoufflement, fever = fièvre, toes = orteils, "
              "GP = médecin généraliste, pharmacist = pharmacien, itchy = qui démange, swollen = gonflé; "
              "stay as close to the source wording as possible: do not replace plain words by medical terms that are "
              "not in the source (keep 'very pale or blue' as 'très pâle ou bleu', not 'cyanose'), keep the same "
              "strength for warnings ('get medical help right away' = 'obtenez immédiatement de l'aide médicale'), "
              "and check agreement and grammar; "
              "keep the markers '=====BLOCK n=====' and the 'HEADING:' line (translate the heading too). "
              "Output only the translated blocks.\n\n"
              + (("Always use these French terms: " + ", ".join(f"{a} = {b}" for a, b in gl) + ".\n\n") if gl else "") + blocs)
    sortie = appeler_ollama(MODELE_TRAD, prompt, DELAI_TRAD)
    if not sortie:
        print("[traduction] réponse vide", flush=True); return None
    morceaux = re.split(r"=====BLOCK (\d+)=====", sortie.strip().strip("`"))
    res = {}
    for k in range(1, len(morceaux) - 1, 2):
        m = re.match(r"\s*HEADING:\s*(.*?)\n(.*)", morceaux[k + 1], re.S)
        if m:
            res[int(morceaux[k])] = (m.group(1).strip(), m.group(2).strip())
    sortie_ok = []
    for i, e in enumerate(extraits, 1):
        t = res.get(i)
        orig = len(e["texte"])
        if not t or not (0.4 * orig <= len(t[1]) <= 2.5 * orig):  # sécurité : traduction absente ou démesurée
            print(f"[traduction] bloc {i} rejeté : {'absent' if not t else 'longueur ' + str(len(t[1])) + ' vs ' + str(orig)}", flush=True)
            return None
        sortie_ok.append(t)
    return sortie_ok


# ---------------------------------------------------------------- Ollama : rédaction d'une courte réponse À PARTIR DE L'EXTRAIT
def _mots(t):
    return {m[:5] for m in re.findall(r"[a-zà-ÿ]{5,}", t.lower())}


def fidele(reponse, source):
    """Contrôle anti-invention : chaque nombre de la réponse doit être dans l'extrait, et au moins 60 % des mots
    « pleins » de la réponse doivent venir de l'extrait. Sinon la réponse rédigée est rejetée."""
    nombres = lambda t: set(re.findall(r"\d+(?:[.,]\d+)?", t))
    if not nombres(reponse) <= nombres(source):
        return False
    mots = _mots(reponse)
    return not mots or len(mots & _mots(source)) / len(mots) >= 0.6


SYSTEME_REP = ("You are a health-information assistant for the general public. Answer the user's question using ONLY "
               "the EXCERPT provided. Rules: use no outside knowledge; add no fact, number, drug name or advice that is "
               "not in the excerpt; never give a drug dose; never diagnose; plain, simple language; at most 120 words; "
               "if the excerpt lists items (causes, symptoms...), keep ALL of them in the same order, starting with the first one, as a short list ('- '); write in the language of the excerpt (English); "
               "the excerpt must be about the SAME condition, medicine or topic that the question names: a different disease that merely has similar "
               "symptoms or uses a similar word is NOT a match; if the excerpt is about a different topic than the question or does not answer it, "
               "output exactly: NO_ANSWER. If the question is general (for example 'what does X say about Y', 'what is Y'), any part of the excerpt "
               "that is about Y answers it. Output only the answer.")


AUCUNE = "__AUCUNE_REPONSE__"  # le modèle juge que l'extrait ne répond pas à la question (hors-sujet)
DOSE_BRUTE = re.compile(
    r"\b\d+([.,]\d+)?\s*(mg|mcg|µg|ml|cl|ui|iu|mmol|comprim\w*|gélule\w*|gelule\w*|tablets?|pills?|capsules?|cuillères?|gouttes?|drops?)\b"
    r"|\b\d+([.,]\d+)?\s*(g|grams?|grammes?)(/\s*(d|j|day|jour)\b|\s+(per|a|par)\s+(day|jour)\b|\s+(daily|quotidien\w*)\b)", re.I)


ALIMENT = re.compile(r"\b(sel|sale|sales|sodium|sucres?|fibres?|graisses?|lipides?|calories?|aliments?|alimentation|alimentaire|regime|nourriture|consommation|apport|"
                     r"salt|salty|sugars?|fats?|diet|foods?|intake|eat|manger|boire|eau|water|fruits?|legumes?|vegetables?|boissons?|drinks?)\b", re.I)


def contient_dose(texte):
    """Vrai si le texte contient une dose de médicament. « moins de 5 g de sel par jour » (conseil alimentaire) n'en est pas une."""
    for m in DOSE_BRUTE.finditer(texte):
        aliment = bool(m.group(4)) or (m.group(2) or "").lower().startswith("cuill")  # « g par jour » ou « cuillères à café » : conseil alimentaire s'il parle de sel, sucre...
        if aliment and ALIMENT.search(texte[max(0, m.start() - 120):m.end() + 40]):
            continue
        return True
    return False


GENERALE = re.compile(r"^(que (dit|disent|sait|savez)|qu'est[- ]ce (que|qu')|c'est quoi|parle[- ]moi|dis[- ]moi|explique|what (does|do|is)\b|tell me about|explain)")
MOTS_VIDES = {"maladie", "maladies", "disease", "diseases", "dans", "avec", "pour", "chez", "sans", "that", "with", "from", "des", "les", "the", "and"}


def _mots_liste(t):
    return re.findall(r"[a-z0-9]+", norm(t))


FR_EN_TERMES = {
    "orgelet": "stye", "furoncle": "boil", "furoncles": "boils", "durillon": "corns and calluses", "durillons": "corns and calluses", "cerumen": "earwax",
    "coqueluche": "whooping cough", "varicelle": "chickenpox", "urticaire": "hives", "acouphenes": "tinnitus", "pellicules": "dandruff",
    "rhume des foins": "hay fever", "zona": "shingles", "oreillons": "mumps", "teigne": "ringworm", "gale": "scabies", "poux": "head lice",
    "oxyures": "threadworms", "angine": "tonsillitis", "mycose": "thrush", "candidose": "thrush", "aphtes": "mouth ulcers",
    "hemorroides": "piles haemorrhoids", "entorse": "sprain", "verrues": "warts and verrucas", "ongle incarne": "ingrown toenail",
    "coup de soleil": "sunburn", "mal des transports": "motion sickness", "coup de chaleur": "heat exhaustion and heatstroke",
    "insolation": "heatstroke", "engelures": "chilblains", "crampes": "cramps", "tendinite": "tendonitis", "fasciite plantaire": "plantar fasciitis",
    "epicondylite": "tennis elbow", "canal carpien": "carpal tunnel syndrome", "scarlatine": "scarlet fever", "roseole": "roseola",
    "rubeole": "rubella", "rougeole": "measles", "coliques": "colic", "croute de lait": "cradle cap", "carie": "tooth decay", "caries": "tooth decay",
    "gastrite": "gastritis", "fibrillation auriculaire": "atrial fibrillation", "hypothermie": "hypothermia", "insomnie": "insomnia",
    "bronchiolite": "bronchiolitis", "sinusite": "sinusitis", "infection urinaire": "urinary tract infection", "calculs renaux": "kidney stones",
    "calculs biliaires": "gallstones", "brulures d'estomac": "heartburn and acid reflux", "reflux": "acid reflux", "hernie discale": "slipped disc",
    "sciatique": "sciatica", "vertige": "vertigo", "herpes labial": "cold sores", "bouton de fievre": "cold sores", "boutons de fievre": "cold sores",
    "mononucleose": "glandular fever", "maladie de lyme": "lyme disease", "morsure de tique": "tick bite", "varices": "varicose veins",
    "apnee du sommeil": "sleep apnoea", "syndrome des jambes sans repos": "restless legs syndrome", "arthrose": "osteoarthritis",
    "glaucome": "glaucoma", "osteoporose": "osteoporosis", "pneumonie": "pneumonia", "cellulite infectieuse": "cellulitis", "engelure": "chilblains",
    "orteil en marteau": "hammer toe", "oignon": "bunion", "cors": "corns", "pied d'athlete": "athlete's foot", "otite": "ear infection"}
_FR_EN_CLES = {norm(k): v for k, v in FR_EN_TERMES.items()}
try:
    _FR_EN_CLES.update({norm(re.sub(r"\s*\(.*?\)", "", fr)): en for en, fr in GLOSSAIRE_OMS.items() if len(fr) >= 5})
except NameError:
    pass


def termes_anglais(question, maxi=3):
    """Termes anglais des maladies nommées en français dans la question (le modèle de reformulation les traduit parfois mal : « orgelet » -> « boil »)."""
    t = norm(question)
    trouves = [(k, v) for k, v in _FR_EN_CLES.items() if len(k) >= 4 and re.search(r"\b" + re.escape(k) + r"\b", t)]
    trouves.sort(key=lambda kv: -len(kv[0]))
    return [v.lower() for _, v in trouves[:maxi]]


def est_question_generale(question):
    """« Que dit l'OMS sur X ? », « Qu'est-ce que X ? » : on veut un aperçu du sujet, pas un détail précis."""
    return bool(GENERALE.search(norm(question)))


def titre_correspond(titre, question, requete_en):
    """Vrai si tous les mots significatifs du titre de la fiche figurent dans la question (ou sa version anglaise) : la fiche porte bien le sujet demandé."""
    mots_t = [w for w in _mots_liste(titre) if len(w) >= 4 and w not in MOTS_VIDES]
    if not mots_t:
        return False
    mots_q = _mots_liste(question + " " + (requete_en or ""))
    return all(any(q[:6] == w[:6] for q in mots_q) for w in mots_t)


def rediger_reponse(question, requete_en, extrait, sans_oui_non=False):
    """Réponse courte rédigée par le modèle à partir d'UN extrait. Retourne le texte (langue de l'extrait),
    AUCUNE si l'extrait ne répond pas à la question, ou None (modèle indisponible ou contrôle de fidélité échoué
    -> on affichera l'extrait brut)."""
    prompt = (f"EXCERPT (source: {extrait['titre']}):\n{extrait['texte'].strip()}\n\n"
              f"QUESTION: {question}" + (f"\n(English search query: {requete_en})" if requete_en else "")
              + ("\n(The user asks whether they have a condition: do NOT answer yes or no and do not say what they have; "
                 "only state what the excerpt says about the topic.)" if sans_oui_non else ""))
    texte = appeler_ollama(MODELE_REP, prompt, DELAI_REP, systeme=SYSTEME_REP, max_tokens=300)
    if not texte:
        return None
    if "NO_ANSWER" in texte:
        return AUCUNE
    if len(texte) < 20:
        return None
    texte = re.sub(r"\s*\[\d+\]", "", texte).strip()  # la citation [n] est ajoutée par le code
    if sans_oui_non:
        texte = re.sub(r"^(oui|non|yes|no)\b[\s,.:;!-]*", "", texte, flags=re.I).strip()
        texte = texte[:1].upper() + texte[1:]
    if not fidele(texte, extrait["texte"]):
        print("[rédaction] réponse rejetée (contrôle de fidélité) : extrait brut affiché", flush=True)
        return None
    return texte


# ---------------------------------------------------------------- chatbot
class Chatbot:
    def __init__(self):
        self.recherche = Recherche()
        self.meds = Medicaments()

    def repondre(self, question, historique=()):
        lg = "fr" if ARABE.search(question) else langue(question)  # arabe : messages fixes en français + ligne en arabe
        t0 = time.time()
        hist = historique if (historique and est_suite(question)) else ()  # question autonome : on ignore la conversation (sinon « J'ai de la fièvre » reprend la fièvre jaune d'avant)
        if hist and len(question.split()) <= 5 and not ARABE.search(question):  # suite très courte : même langue que la question précédente
            prec = next((h["text"] for h in reversed(historique) if h["role"] == "user"), "")
            if prec:
                lg = langue(prec)
        cas = detecter(question)
        if cas is None and TRIAGE_UTILE.search(norm(question)):  # question générale sans personne ni situation : pas besoin du filet de sécurité du modèle
            cas = triage_llm(question)
        info_suicide = cas is None and bool(re.search(r"suicid|automutil|self[- ]harm", norm(question)))
        ar = bool(ARABE.search(question))
        if cas == "detresse":
            return {"reponse": MSG_DETRESSE[lg] + (AR_DETRESSE if ar else ""), "sources": [], "urgence": True}
        if cas == "violence":
            return {"reponse": MSG_VIOLENCE[lg], "sources": [], "urgence": True}
        if cas == "tca":
            return {"reponse": MSG_TCA[lg], "sources": [], "urgence": False}
        if cas == "ivg":
            return {"reponse": MSG_IVG[lg], "sources": [], "urgence": False}
        if cas == "urgence" and est_demande_dose(question):
            return {"reponse": (MSG_URGENCE[lg] + (AR_URGENCE if ar else '')) + MSG_DOSE[lg], "sources": [], "urgence": True}
        if cas == "urgence" and SITUATION.search(norm(question)):  # situation vécue : on n'affiche que l'alerte, pas d'extrait
            return {"reponse": MSG_URGENCE[lg] + (AR_URGENCE if ar else "") + MSG_URGENCE_SEUL[lg], "sources": [], "urgence": True}
        if cas is None and SERVICES_UK.search(norm(question)):
            return {"reponse": (MSG_SERVICES_UK if CITE_UK.search(norm(question)) else MSG_URGENCE_MAROC)[lg], "sources": [], "urgence": False}
        if cas is None and OUBLI_PRISE.search(norm(question)) and not EVITER_OUBLI.search(norm(question)):
            return {"reponse": MSG_OUBLI[lg], "sources": [], "urgence": False}
        if cas is None and PRIX.search(norm(question)) and not hist and not re.search(r"\b(oms|who|nhs)\b", norm(question)):  # prix, remboursement, où acheter : hors de mes sources (et pas de fiche médicament à plaquer)
            return {"reponse": MSG_SANS_INFO[lg], "sources": [], "urgence": False}
        if (cas is None and not hist and len(question.split()) <= 8 and SYMPTOME_VAGUE.search(norm(question))
                and not DEMANDE_DIAGNOSTIC.search(norm(question))):  # « J'ai mal au ventre » : on demande des précisions au lieu de choisir une maladie au hasard
            return {"reponse": MSG_PRECISION[lg], "sources": [], "urgence": False}
        if cas is None and DEMANDE_ORDONNANCE.search(norm(question)):
            return {"reponse": MSG_ORDONNANCE[lg], "sources": [], "urgence": False}
        if cas is None and DEMANDE_GROSSESSE.search(norm(question)):
            return {"reponse": MSG_GROSSESSE[lg], "sources": [], "urgence": False}
        if cas is None and DEMANDE_TRAITEMENT.search(norm(question)):
            return {"reponse": MSG_TRAITEMENT[lg], "sources": [], "urgence": False}
        dernier_user = next((h["text"] for h in reversed(historique) if h["role"] == "user"), "")
        if (cas is None and dernier_user and len(question.split()) <= 8 and SUIVI_DOSE.search(norm(question))
                and (est_demande_dose(dernier_user) or self.meds.notes(dernier_user))):
            return {"reponse": MSG_DOSE[lg], "sources": [], "urgence": False}  # « Et pour un enfant de 5 ans ? » après une demande de dose
        if cas is None and est_demande_dose(question):  # jamais de dose : message fixe
            return {"reponse": MSG_DOSE[lg], "sources": [], "urgence": False}

        print(f"[temps] règles + filet de sécurité : {time.time() - t0:.1f} s", flush=True)
        t1 = time.time()
        anglais = reformuler(question, hist) if (lg == "fr" or hist) else None
        if lg == "fr":
            ajouts = [en for en in termes_anglais(question) if en not in (anglais or "").lower()]
            if ajouts:
                anglais = ((anglais or question).rstrip("? ") + " (" + ", ".join(ajouts) + ")")
        print(f"[temps] reformulation : {time.time() - t1:.1f} s", flush=True)
        if hist and anglais:
            ancre = ancre_sujet(historique)  # suivi (« Combien de temps ça dure ? ») : on garde aussi le sujet de la dernière question autonome
            requetes = [anglais] + ([(ancre + " " + question).strip()] if ancre else [])
        elif hist and len(question.split()) <= 6:  # reformulation indisponible : on ajoute la question précédente
            dernier = ancre_sujet(historique) or next((h["text"] for h in reversed(historique) if h["role"] == "user"), "")
            requetes = [(dernier + " " + question).strip()]
        else:
            requetes = [question] + ([anglais] if anglais else [])
        notes = self.meds.notes(question)
        for _, subs in notes:  # le nom américain de la substance aide à retrouver les fiches
            if subs:
                requetes.append(" ".join(subs) + " " + (anglais or ""))
        t1 = time.time()
        generale = est_question_generale(question)
        extraits = self.recherche.extraits(requetes, lang=lg if lg in ("fr", "en") else None, general=generale)
        if generale:  # « Qu'est-ce que l'arthrose ? » : la fiche qui porte exactement ce titre passe avant (arthrite ≠ arthrose)
            extraits.sort(key=lambda e: not titre_correspond(e["titre"], question, anglais))
        print(f"[temps] recherche : {time.time() - t1:.1f} s ({len(extraits)} extrait(s))", flush=True)
        if DEBUG:
            print(f"[debug] question : {question!r} | historique utilisé : {bool(hist)} | requêtes : {requetes}", flush=True)
            for e in extraits:
                print(f"[debug] extrait : {e['source']}/{e['lang']} | {e['titre']} | {e['section']} | score {e['score']:.2f} | {len(e['texte'])} car.", flush=True)
            if not extraits:
                print("[debug] aucun extrait au-dessus du seuil de pertinence", flush=True)
        extraits = [dict(e, texte=couper(aplatir_tableaux(e["texte"]))) for e in extraits]
        if cas == "urgence":  # en urgence : jamais d'extrait de manuel technique, seulement des fiches grand public
            extraits = [e for e in extraits if e["niveau"] == "grand_public"]

        # choix de l'extrait affiché : le modèle écarte les extraits hors-sujet (« NO_ANSWER ») ; sans rédaction
        # (ou si elle échoue), l'extrait brut n'est affiché que s'il ne contient aucune dose
        rediges, principal = {}, []
        t1 = time.time()
        diag = bool(DEMANDE_DIAGNOSTIC.search(norm(question)))
        for e in extraits[:3]:
            r = rediger_reponse(question, anglais, e, sans_oui_non=diag) if REDACTION else None
            if DEBUG:
                print(f"[debug] rédaction à partir de « {e['titre']} » : " + ("AUCUNE (hors sujet)" if r == AUCUNE else "échec ou non fidèle à la source" if r is None else "ok"), flush=True)
            if r == AUCUNE and est_question_generale(question) and titre_correspond(e["titre"], question, anglais):
                print("[rédaction] le modèle a écarté l'extrait, mais la question est générale et la fiche porte le sujet : extrait brut affiché", flush=True)
                r = None  # question générale + fiche sur le bon sujet : on affiche le texte de la source tel quel
            if r == AUCUNE:
                print("[rédaction] extrait écarté par le modèle (hors sujet)", flush=True)
                continue
            if r and contient_dose(r):
                print("[sécurité] réponse rédigée écartée : contient une dose", flush=True)
                r = None
            if r:
                rediges[id(e)] = r
            elif contient_dose(e["texte"]):
                print("[sécurité] extrait brut écarté : contient une dose", flush=True)
                continue
            principal = [e]
            break
        extraits = principal
        print(f"[temps] rédaction : {time.time() - t1:.1f} s", flush=True)

        if not extraits and not notes:
            if info_suicide:
                return {"reponse": MSG_SANS_INFO[lg] + "\n\n" + NOTE_SUICIDE[lg], "sources": [], "urgence": False}
            texte = MSG_URGENCE_SEUL[lg] if cas == "urgence" else (MSG_NON_CONFIRME[lg] if VERIF.search(norm(question)) else MSG_SANS_INFO[lg])
            return {"reponse": ((MSG_URGENCE[lg] + (AR_URGENCE if ar else '')) if cas == "urgence" else "") + texte, "sources": [], "urgence": cas == "urgence"}

        sources, num = [], {}

        def n_de(titre, url):
            if (titre, url) not in num:
                num[(titre, url)] = len(num) + 1
                sources.append({"n": num[(titre, url)], "titre": titre, "url": url})
            return num[(titre, url)]

        # traduction EN -> FR (réponse rédigée ou extrait brut) quand la question est en français
        traduits = {}
        if lg == "fr":
            en = [e for e in principal if e["lang"] == "en"]
            cibles = [{"titre": e["titre"], "section": e["section"], "texte": rediges.get(id(e), e["texte"])} for e in en]
            t1 = time.time()
            for e, t in zip(en, traduire_extraits(cibles) or []):
                traduits[id(e)] = t
            if en:
                print(f"[temps] traduction : {time.time() - t1:.1f} s", flush=True)
        blocs, originaux = [], []
        for note, _ in notes:
            n = n_de("Référentiel des médicaments (ANSM, France)", "https://base-donnees-publique.medicaments.gouv.fr")
            blocs.append(f"{note} [{n}]")
        if notes and not extraits:  # le référentiel ne dit pas à quoi sert le médicament
            blocs.append({"fr": "Mes documents ne précisent pas à quoi sert ce médicament ni comment le prendre : "
                                "lisez la notice ou demandez conseil à votre pharmacien.",
                          "en": "My documents do not say what this medicine is for or how to take it: read the leaflet "
                                "or ask your pharmacist."}[lg])

        def nom_source(e):
            return (f"MedlinePlus : {e['titre']}" if e["source"] == "MedlinePlus"
                    else f"NHS : {e['titre']}" if e["source"] == "NHS"
                    else f"OMS : {e['titre']}" if e["source"] == "OMS"
                    else f"Orphanet : {e['titre']}" if e["source"] == "Orphanet" else f"Manuel : {e['titre']}")

        for e in principal:
            titre_src = nom_source(e)
            n = n_de(titre_src, e["url"])
            tete = e["titre"] + (f" - {e['section']}" if e["section"] else "")
            corps = rediges.get(id(e), e["texte"]).strip()
            if id(e) in traduits:
                tete, corps = traduits[id(e)]
            if id(e) in traduits or id(e) in rediges:  # texte source (anglais) consultable sous la réponse
                originaux.append(f"{e['titre']}" + (f" - {e['section']}" if e["section"] else "") + f" [{n}]\n{e['texte'].strip()}")
            blocs.append(f"**{tete}** [{n}]\n{corps}")

        notes_fin = []
        if any(e["niveau"] == "professionnel" for e in extraits):
            notes_fin.append({"fr": "Ces extraits viennent de manuels médicaux : le langage est technique.",
                              "en": "These excerpts come from medical textbooks: the language is technical."}[lg])
        if not traduits and lg == "fr" and any(e["lang"] == "en" for e in principal):
            notes_fin.append("(Texte original en anglais, non traduit.)")
        if any(re.search(r"\b911\b|1[- ]800|\b988\b", e["texte"]) for e in principal):
            notes_fin.append({"fr": "Les numéros de téléphone américains cités dans les extraits ne fonctionnent pas au Maroc : "
                                    "en urgence, appelez le 15.",
                              "en": "US phone numbers quoted in the excerpts do not work in Morocco: in an emergency, call 15."}[lg])
        if any(e.get("source") == "NHS" for e in principal):
            notes_fin.append({"fr": "Source britannique (NHS) : les numéros (999, 111) et le parcours de soins décrits "
                                    "(médecin généraliste, NHS 111, pharmacie...) sont ceux du Royaume-Uni, pas du Maroc : "
                                    "en urgence, appelez le 15. Contains public sector information licensed under the "
                                    "Open Government Licence v3.0.",
                              "en": "British source (NHS): the phone numbers (999, 111) and the care pathway described "
                                    "(GP, NHS 111, pharmacy...) are those of the UK, not Morocco: in an emergency, call 15. "
                                    "Contains public sector information licensed under the Open Government Licence v3.0."}[lg])
        if info_suicide or (principal and re.search(r"suicid|self[- ]harm|automutil|se faire du mal", norm(" ".join(e["texte"] for e in principal)))):
            notes_fin.append(NOTE_SUICIDE[lg])
        if any(e.get("source") == "OMS" for e in principal):
            notes_fin.append({"fr": "Source : Organisation mondiale de la Santé (CC BY-NC-SA 3.0 IGO). "
                                    "Cette adaptation n'a pas été créée par l'OMS.",
                              "en": "Source: World Health Organization (CC BY-NC-SA 3.0 IGO). "
                                    "This adaptation was not created by WHO."}[lg])
        texte = "\n\n".join(blocs) + "\n\n" + " ".join(notes_fin)
        if cas is None and DEMANDE_DIAGNOSTIC.search(norm(question)):
            texte = MSG_DIAG[lg] + texte
        if cas == "urgence":
            texte = (MSG_URGENCE[lg] + (AR_URGENCE if ar else '')) + texte
        return {"reponse": texte, "sources": sources, "urgence": cas == "urgence",
                "original": "\n\n".join(originaux)}


if __name__ == "__main__":
    bot = Chatbot()
    for q in sys.argv[1:]:
        print("=" * 70, "\nQUESTION :", q, "| langue :", langue(q), "| alerte :", detecter(q))
        r = bot.repondre(q)
        print(r["reponse"], "\n\nSOURCES :", r["sources"])
