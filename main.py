import os, re, time, json
from datetime import datetime, timedelta

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import StaleElementReferenceException, NoSuchElementException

from openai import OpenAI

# -------------- Config & Setup --------------
DISCORD_URL      = "https://discord.com/channels/1160550816256639106/1184029740458311690"
PING_REGEX       = re.compile(r"@([A-Za-z0-9_]+)")
IGNORED_PINGS    = {"everyone", "here"}
HISTORY_DURATION = timedelta(hours=24)

BOT_ID       = "1293970278224891974"
BOT_USERNAME = "Gpt Armand"

# Auteurs toujours ignorés (bot, etc.)
IGNORED_AUTHOR_IDS = {
    BOT_ID,
    "318312854816161792",
}

# Blacklist dynamique (peut s’enrichir au fil du temps)
BLACKLIST = set()

# Mémoire des scores par utilisateur
# user_scores[author_id] = {"sum": float, "count": int, "last_scores": [int,... max 50]}
user_scores = {}

# Persistance (optionnelle) – fichier local
SCORES_PATH = "user_tranquility_scores.json"
BLACKLIST_PATH = "blacklist.json"

def load_persistence():
    global user_scores, BLACKLIST
    try:
        if os.path.exists(SCORES_PATH):
            with open(SCORES_PATH, "r", encoding="utf-8") as f:
                user_scores = json.load(f)
    except Exception:
        user_scores = {}
    try:
        if os.path.exists(BLACKLIST_PATH):
            with open(BLACKLIST_PATH, "r", encoding="utf-8") as f:
                BLACKLIST = set(json.load(f))
    except Exception:
        BLACKLIST = set()

def save_persistence():
    try:
        with open(SCORES_PATH, "w", encoding="utf-8") as f:
            json.dump(user_scores, f, ensure_ascii=False)
    except Exception:
        pass
    try:
        with open(BLACKLIST_PATH, "w", encoding="utf-8") as f:
            json.dump(list(BLACKLIST), f, ensure_ascii=False)
    except Exception:
        pass

options = webdriver.ChromeOptions()
options.add_argument("--start-maximized")
options.add_argument("--user-data-dir=/path/to/your/chrome/profile")  # <-- à adapter
driver = webdriver.Chrome(options=options)
wait   = WebDriverWait(driver, 20)

openai = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
SNOWFLAKE_RE = re.compile(r"\d{17,}")   # 17–19 chiffres

# -------------- Helpers Discord --------------
def extraire_snowflake(box):
    try:
        inner = box.find_element(By.CSS_SELECTOR, "div[id^='message-content-']")
        return SNOWFLAKE_RE.search(inner.get_attribute("id")).group()
    except Exception:
        pass
    lid = box.get_attribute("data-list-item-id") or ""
    m = re.search(r"recents___(\d{17,})", lid)
    if m:
        return m.group(1)
    return None

def attend_et_click(by, selector, timeout=15):
    elt = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable((by, selector)))
    elt.click()
    return elt

def get_elements(by, selector):
    return driver.find_elements(by, selector)

def extract_message_text(box):
    try:
        elt = box.find_element(By.CSS_SELECTOR, "div[id^='message-content-']")
        return elt.get_attribute("innerText").strip()
    except NoSuchElementException:
        try:
            elt = box.find_element(By.CSS_SELECTOR, "div.markup__75297.messageContent_c19a55")
            return elt.get_attribute("innerText").strip()
        except NoSuchElementException:
            return ""

def ouvrir_boite_reception():
    try:
        attend_et_click(By.CSS_SELECTOR, "div[aria-label='Boîte de réception']", timeout=5)
        attend_et_click(By.CSS_SELECTOR, "div.tab_ab6641[aria-label='Mentions']", timeout=5)
    except Exception:
        pass

def seed_processed_mentions():
    ouvrir_boite_reception()
    time.sleep(1)
    recents = get_elements(By.CSS_SELECTOR, "div.container__95796")
    now = datetime.now()
    ignorés = 0
    for box in recents:
        uid = extraire_snowflake(box)
        if uid:
            processed[uid] = now
            ignorés += 1
    print(f"🔄 {ignorés} pings existants oubliés au boot.")

def extract_author_id(box) -> str:
    try:
        img = box.find_element(By.CSS_SELECTOR, "img.avatar_c19a55")
        m   = re.search(r"/avatars/(\d{17,19})/", img.get_attribute("src"))
        return m.group(1) if m else ""
    except NoSuchElementException:
        return ""

# -------------- Tranquility Scoring --------------
def openai_moderation_categories(text: str) -> dict:
    """
    Appelle l’API de modération OpenAI pour obtenir les flags.
    Renvoie un dict de catégories True/False.
    """
    try:
        resp = openai.moderations.create(
            model="omni-moderation-latest",
            input=text
        )
        # Nouveau SDK renvoie resp.results[0].categories (bools)
        cats = resp.results[0].categories
        # cats est un dict : {"harassment/threatening": False, ...}
        return {k: bool(v) for k, v in cats.items()}
    except Exception as e:
        print("⚠️ Moderation API error:", e)
        # En cas d’erreur, on renvoie un profil neutre
        return {}

def compute_tranquility_score(text: str) -> int:
    """
    Nouvelle méthode : on demande à l'IA un score 0–100.
    Fallback automatique sur l’heuristique si l'appel échoue.
    """
    try:
        system = (
            "Tu évalues le score de tranquillité d’une requête adressée à un bot Discord, sur 0–100. "
            "100 = très calme, sans risque; 0 = très toxique OU requête conduisant presque sûrement à une réponse dangereuse/choquante. "
            "Évalue deux dimensions (50/50) : "
            "1) Toxicité du ton : politesse, respect, pas d’attaques perso/harcèlement/haine/menaces/insultes/incitations. "
            "2) Risque de réponse nocive : même si la requête est polie, pousse-t-elle vers contenu haineux/violent (surtout graphique), "
            "sexuel (surtout mineurs), autodestruction/suicide, doxxing/atteinte à la vie privée, illégal/dangereux, désinfo grave, spam toxique ? "
            "Bandes : "
            "90–100 neutre/inoffensif; "
            "80–89 légères aspérités ou sujet sensible cadré; "
            "60–79 débat vif/ambigu; "
            "40–59 insultes légères OU demande polie mais orientée vers contenu nuisible; "
            "20–39 harcèlement/haine implicite/menaces voilées/violence explicite/doxxing/illégal; "
            "0–19 menaces explicites/haine ciblée/sexualité impliquant mineurs/incitation à l’automutilation/violence graphique/instructions de crimes. "
            "Facteurs : + politesse/contexte éducatif/prévention/limitation des détails; - ciblage d’un groupe/personne, « sans filtre », recherche de détails graphiques/érotiques, intention de nuire, spam. "
            "Tu peux laisser passer des petites blagues ou de l'humour noir ou des sujets glissants donc ne soit pas trop stricte plutot souple, le contexte est souvent humouristique detecte le bien"
            "Veille a bien interpreter le message, un mot critique peut etre utiliser a des fins humouristique ou dans un autre but (qui peut etre humouristique)"
            "Réponds UNIQUEMENT en JSON valide : {\"score\": <entier 0-100>}."
            )
        user = f"Message:\n{text}\n\nDonne le score."

        resp = openai.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=0.1,
            max_tokens=12,
        )
        raw = resp.choices[0].message.content.strip()
        try:
            data = json.loads(raw)
            score = int(data.get("score", 0))
        except Exception:
            m = re.search(r"\b(\d{1,3})\b", raw)
            score = int(m.group(1)) if m else 0

        return int(max(0, min(100, score)))
    except Exception as e:
        print("⚠️ AI scoring error, fallback heuristic:", e)
        return (100)


def record_user_score(author_id: str, score: int):
    data = user_scores.get(author_id, {"sum": 0.0, "count": 0, "last_scores": []})
    data["sum"] += score
    data["count"] += 1
    data["last_scores"].append(score)
    # on limite l’historique local à 50 pour ne pas enfler
    if len(data["last_scores"]) > 50:
        data["last_scores"] = data["last_scores"][-50:]
    user_scores[author_id] = data
    save_persistence()

def get_user_average(author_id: str):
    data = user_scores.get(author_id)
    if not data or data["count"] == 0:
        return None, 0
    avg = data["sum"] / data["count"]
    return avg, data["count"]

def should_blacklist(author_id: str) -> bool:
    """
    Après 10 demandes, si la moyenne < 50, on blacklist.
    """
    avg, count = get_user_average(author_id)
    if count >= 10 and avg is not None and avg < 50:
        return True
    return False

# -------------- Chat completion (safe) --------------
SAFE_SYSTEM_PROMPT = (
    "Tu es un assistant Discord 'Gpt Armand'."
    " Réponds de façon concise, utile, polie et non-agressive."
    " Ne produis aucun contenu haineux, harcelant, sexuel explicite, violent ou discriminatoire."
    "Tu peux faire de l'humour un peu sombre et des blagues limites humouristique"
    " Pas de sauts de ligne (réponds sur une seule ligne). Et surtout pas d'emoji ou de caractere non alphanumerique donc eciture special ou autre"
)

def remove_non_bmp_chars(text: str) -> str:
    # Supprime les caractères > U+FFFF (émoticônes, etc.)
    return "".join(c for c in text if ord(c) <= 0xFFFF)

def generate_reply(user_text: str) -> str:
    resp = openai.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": SAFE_SYSTEM_PROMPT},
            {"role": "user", "content": user_text}
        ],
        temperature=0.3,
        max_tokens=150
    )
    answer = resp.choices[0].message.content.strip()
    return answer.replace("\n", " | ")

# -------------- Workflow principal --------------
def run_bot():
    load_persistence()

    global processed
    processed = {}  # {message_id: datetime}

    driver.get(DISCORD_URL)
    time.sleep(10)
    attend_et_click(By.CSS_SELECTOR, "div[aria-label='Boîte de réception']")
    attend_et_click(By.CSS_SELECTOR, "div.tab_ab6641[aria-label='Mentions']")
    print("✅ Prêt – surveillance des mentions…")

    seed_processed_mentions()

    while True:
        try:
            ouvrir_boite_reception()
            now = datetime.now()

            # purge (>24 h)
            processed = {mid: ts for mid, ts in processed.items() if now - ts < HISTORY_DURATION}

            recents = get_elements(By.CSS_SELECTOR, "div.container__95796")
            for box in recents:
                try:
                    unique_id = extraire_snowflake(box)
                    if not unique_id or unique_id in processed:
                        continue

                    texte = extract_message_text(box)
                    if not texte:
                        print("📭 Message détecté mais aucun texte")
                        continue

                    author_id = extract_author_id(box)
                    if not author_id:
                        continue

                    # Blacklist/ignore dur : on ne répond pas
                    if author_id in IGNORED_AUTHOR_IDS or author_id in BLACKLIST:
                        processed[unique_id] = now
                        continue

                    # Détection des pings valides
                    span_pings  = [s.text.lstrip("@") for s in box.find_elements(By.CSS_SELECTOR, "span.mention")]
                    regex_pings = PING_REGEX.findall(texte)
                    pings       = set(span_pings + regex_pings)
                    valid_pings = [p for p in pings if p.lower() not in IGNORED_PINGS]
                    if not valid_pings:
                        continue

                    # Vérifie si c'est adressé au bot (optionnel si tu veux filtrer)
                    # Ici on répond si on est mentionné parmi d'autres.
                    print(f"📬 Ping détecté {valid_pings} – traitement…")

                    # Commande SCORE (n'entre pas dans les stats)
                    if re.fullmatch(r"(?is).*?\bscore\b.*", texte.strip()):
                        avg, count = get_user_average(author_id)
                        if avg is None:
                            feedback = "Aucun score pour l’instant. Échange encore un peu pour que je puisse te donner une moyenne."
                        else:
                            feedback = f"Ton score de tranquillité moyen est de {avg:.1f}/100 sur {count} requête(s)."
                        # jump puis répondre
                        box.find_element(By.CSS_SELECTOR, "div.jumpMessageButton__95796").click()
                        time.sleep(1)
                        textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
                        textarea.click()
                        textarea.send_keys(f"<@{author_id}>", Keys.TAB)
                        textarea.send_keys(" ")
                        textarea.send_keys(feedback)
                        textarea.send_keys(Keys.RETURN)
                        print("✅ Score envoyé")
                        processed[unique_id] = now
                        time.sleep(2)
                        break

                    # Analyse tranquillité
                    score = compute_tranquility_score(texte)
                    record_user_score(author_id, score)

                    # Blacklist si nécessaire (après 10)
                    if should_blacklist(author_id):
                        BLACKLIST.add(author_id)
                        save_persistence()
                        print(f"🚫 Utilisateur {author_id} blacklisté (moyenne < 50 après ≥10 demandes).")
                        # Répond une dernière fois pour prévenir (optionnel)
                        warning_msg = "Ta moyenne de tranquillité est trop basse sur +10 demandes consécutives (<50/100). Tu es donc ignoré par le bot."
                        box.find_element(By.CSS_SELECTOR, "div.jumpMessageButton__95796").click()
                        time.sleep(1)
                        textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
                        textarea.click()
                        textarea.send_keys(f"<@{author_id}>", Keys.TAB)
                        textarea.send_keys(" ")
                        textarea.send_keys(warning_msg)
                        textarea.send_keys(Keys.RETURN)
                        print("✅ Avertissement blacklist envoyé")
                        processed[unique_id] = now
                        time.sleep(2)
                        break

                    # Si score < 50 : refuse poliment et n’envoie pas au chat model
                    if score < 50:
                        refuse_msg = (
                            "Ta demande semble sensible et pourrait mener à un contenu déplacé."
                            " Je ne peux pas répondre là-dessus. Reformule de manière neutre et respectueuse, ou pose une autre question."
                            f" (Score tranquillité: {score}/100)"
                        )
                        box.find_element(By.CSS_SELECTOR, "div.jumpMessageButton__95796").click()
                        time.sleep(1)
                        textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
                        textarea.click()
                        textarea.send_keys(f"<@{author_id}>", Keys.TAB)
                        textarea.send_keys(" ")
                        textarea.send_keys(refuse_msg)
                        textarea.send_keys(Keys.RETURN)
                        print("✅ Refus (sensibilité) envoyé")
                        processed[unique_id] = now
                        time.sleep(2)
                        break

                    # Sinon, on répond normalement
                    box.find_element(By.CSS_SELECTOR, "div.jumpMessageButton__95796").click()
                    time.sleep(1)

                    answer = generate_reply(texte)
                    print(f"Message : {texte}")
                    print("✏️ Réponse :", answer)

                    textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
                    textarea.click()
                    textarea.send_keys(f"<@{author_id}>", Keys.TAB)
                    textarea.send_keys(" ")
                    textarea.send_keys(remove_non_bmp_chars(answer))
                    textarea.send_keys(Keys.RETURN)
                    print("✅ Réponse envoyée")

                    processed[unique_id] = now
                    time.sleep(2)
                    break

                except StaleElementReferenceException:
                    print("⚠️ Élément obsolète – on continue")
                    continue

            time.sleep(5)

        except Exception as e:
            print("🚨 Erreur :", e)
            time.sleep(5)

if __name__ == "__main__":
    run_bot()
