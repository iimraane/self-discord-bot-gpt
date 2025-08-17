import os, re, time, json, traceback
from collections import deque, defaultdict
from datetime import datetime, timedelta
from string import Template

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    StaleElementReferenceException, NoSuchElementException, TimeoutException
)

from openai import OpenAI

# ================== CONFIG ==================
DISCORD_CHANNEL_URL = "https://discord.com/channels/1160550816256639106/1184029740458311690"
CHANNEL_ID          = "1184029740458311690"  # DOIT matcher l'URL ci-dessus
BOT_ID              = "1293970278224891974"
BOT_USERNAME        = "Gpt Armand"
ADMIN_ID            = "1237557824117280870"
MAX_TARGET_AGE_S = 30  # on refuse de répondre à un message > 30s sauf si ping

# IA
OPENAI_MODEL        = "gpt-5-nano"  # conseille: "gpt-4o-mini" si sorties vides
MAX_HISTORY         = 25
AI_EVERY_N_MSG      = 10**9  # désactivé
PASSIVE_AI_EVERY_S  = 15
last_passive_ai_ts  = 0.0
AI_MIN_INTERVAL_S   = 10   # anti-spam des appels IA
MAX_LINE_CHARS      = 180  # compression des lignes envoyées à l'IA
MAX_REPLY_CHARS     = 220  # tronquage final côté code
AI_JSON_CHAR_BUDGET = 600  # l’IA NE DOIT PAS dépasser (réponse ENTIÈRE)

# Persistance
BLACKLIST_PATH = "blacklist.json"

# Debug global
DEBUG = True

def dbg(section, **kwargs):
    if not DEBUG: return
    ts = time.strftime("%H:%M:%S")
    kv = " ".join([f"{k}={repr(v)}" for k, v in kwargs.items()])
    print(f"[{ts}] {section} {kv}")

def log(msg):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")

# ================== SELENIUM ==================
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
options = webdriver.ChromeOptions()
options.add_argument("--start-maximized")
options.add_argument("--user-data-dir=C:\\Temp\\chrome-data")  # adapte si besoin
options.add_argument("--log-level=3")
options.add_experimental_option("excludeSwitches", ["enable-logging"])
driver = webdriver.Chrome(options=options)
wait   = WebDriverWait(driver, 20)

# ================== OPENAI ==================
openai = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

# ================== ETAT ==================
processed_message_ids = set()
history = deque(maxlen=MAX_HISTORY)
since_last_ai = 0
last_ai_ts = 0.0
BLACKLIST = set()
BOT_NAME_TOKENS = [n.strip().lower() for n in [BOT_USERNAME, "armand", "gpt", "bot"] if n]
last_seen_author_id = ""
last_seen_author_name = ""

SNOWFLAKE_RE = re.compile(r"\d{17,19}")

# ==== Contexte de conversation (follow-up) ====
last_dialog_user_id = None
last_dialog_deadline = 0.0

FOLLOWUP_WINDOW_S = 120  # 2 minutes
RECENT_WINDOW = 25       # fenêtre IA

replied_message_ids = set()               # target message IDs already answered
last_thread_reply_ts = defaultdict(float) # key: target_id
THREAD_COOLDOWN_S = 40

# dédup sémantique de réponses
recent_reply_hashes = deque(maxlen=14)
recent_reply_times = {}
REPLY_TTL_S = 60

# mémoriser les derniers textes envoyés par le bot (pour ignorer les quotes/copier-coller)
recent_bot_texts = deque(maxlen=20)

# cooldown par auteur
last_user_reply = defaultdict(float)
PER_USER_COOLDOWN = 15

# Heures où le bot ne parle que si on le ping
PING_ONLY_HOURS = set(range(2, 11))  # 0h à 6h59

# ================== HELPERS ==================
def text_calls_bot(t: str) -> bool:
    t = (t or "").lower()
    return any(tok in t for tok in BOT_NAME_TOKENS)

def is_reply_to_bot(li) -> bool:
    try:
        replied = li.find_elements(By.CSS_SELECTOR, "div.repliedMessage_c19a55, div.repliedTextPreview_c19a55, div.replyBar_c19a55, div.container_c19a55")
        for el in replied:
            if BOT_USERNAME.lower() in (el.text or "").lower():
                return True
    except Exception:
        pass
    return False

def is_followup(msg):
    global last_dialog_user_id, last_dialog_deadline
    now = time.time()
    return (last_dialog_user_id == msg["author_id"] and now < last_dialog_deadline)

def mark_followup_with(user_id):
    global last_dialog_user_id, last_dialog_deadline
    last_dialog_user_id = user_id
    last_dialog_deadline = time.time() + FOLLOWUP_WINDOW_S

def load_blacklist():
    global BLACKLIST
    try:
        if os.path.exists(BLACKLIST_PATH):
            with open(BLACKLIST_PATH, "r", encoding="utf-8") as f:
                BLACKLIST = set(json.load(f))
            dbg("BLACKLIST_LOAD", size=len(BLACKLIST), content=list(BLACKLIST))
        else:
            BLACKLIST = set()
            dbg("BLACKLIST_LOAD", info="no file")
    except Exception as e:
        dbg("BLACKLIST_LOAD_ERR", err=str(e))
        BLACKLIST = set()

def save_blacklist():
    try:
        with open(BLACKLIST_PATH, "w", encoding="utf-8") as f:
            json.dump(list(BLACKLIST), f, ensure_ascii=False)
        dbg("BLACKLIST_SAVE", size=len(BLACKLIST))
    except Exception as e:
        dbg("BLACKLIST_SAVE_ERR", err=str(e))

def truncate(s: str, n: int) -> str:
    s = s.strip().replace("\n", " ").replace("\r", " ")
    return s if len(s) <= n else s[:n-1] + "…"

def remove_non_bmp_chars(text: str) -> str:
    return "".join(c for c in text if ord(c) <= 0xFFFF)

def sanitize_reply(text: str) -> str:
    before = text
    text = text.strip().replace("\n", " ").replace("\r", " ")
    text = remove_non_bmp_chars(text)
    text = re.sub(r"(https?://\S+)", "", text)
    text = truncate(text, MAX_REPLY_CHARS)
    dbg("SANITIZE", before=before, after=text)
    return text

def strip_identity(texte: str) -> str:
    # retire les "Je suis Gpt Armand ..." en tête de phrase
    return re.sub(r"^(?:bonjour[, ]*)?(?:je\s+suis\s+)?gpt\s+armand[, ]*", "", texte, flags=re.I).strip()


def is_ping_only_now():
    return datetime.now().hour in PING_ONLY_HOURS


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower()).strip()

def seen_recent(s: str) -> bool:
    # dédup sémantique 60s
    h = hash(norm(s))
    t = time.time()
    # purge
    for k in list(recent_reply_times):
        if t - recent_reply_times[k] > REPLY_TTL_S:
            recent_reply_times.pop(k, None)
            try:
                recent_reply_hashes.remove(k)
            except ValueError:
                pass
    if h in recent_reply_hashes:
        return True
    recent_reply_hashes.append(h)
    recent_reply_times[h] = t
    return False

def is_quote_of_bot(msg_text: str) -> bool:
    return norm(msg_text) in (norm(x) for x in recent_bot_texts)

def is_ping_to_bot(raw_html_text: str, box_element) -> bool:
    try:
        spans = box_element.find_elements(By.CSS_SELECTOR, "span.mention")
        for s in spans:
            t = (s.text or "").lower()
            if BOT_USERNAME.lower() in t:
                dbg("PING_DETECT", source="span", text=t)
                return True
    except Exception as e:
        dbg("PING_SPAN_ERR", err=str(e))
    txt = (raw_html_text or "").lower()
    if f"<@{BOT_ID}>" in txt or f"@{BOT_USERNAME.lower()}" in txt:
        dbg("PING_DETECT", source="raw", text=txt)
        return True
    return False

def send_channel_message(content: str, mention_author_id: str = None):
    dbg("SEND_MSG", content=content, mention=mention_author_id)
    textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
    textarea.click()
    if mention_author_id:
        textarea.send_keys(f"<@{mention_author_id}>", Keys.TAB)
        textarea.send_keys(" ")
    textarea.send_keys(content)
    textarea.send_keys(Keys.RETURN)
    recent_bot_texts.append(content)

def find_li_by_msgid(msg_id: str):
    sel = f"li#chat-messages-{CHANNEL_ID}-{msg_id}"
    try:
        li = driver.find_element(By.CSS_SELECTOR, sel)
        dbg("FIND_LI_OK", msg_id=msg_id)
        return li
    except NoSuchElementException:
        dbg("FIND_LI_FAIL", msg_id=msg_id, selector=sel)
        return None

def click_reply_on_message_li(li) -> bool:
    try:
        # s'assure que l'élément est au centre de l'écran
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", li)
        time.sleep(0.1)

        actions = ActionChains(driver)
        actions.move_to_element(li).pause(0.25).perform()
        dbg("HOVER_OK")

        reply_btn = WebDriverWait(li, 5).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "div.buttonContainer_c19a55 div[aria-label='Répondre']"))
        )
        dbg("REPLY_BTN_FOUND")
        reply_btn.click()
        dbg("REPLY_BTN_CLICKED")
        return True
    except (TimeoutException, NoSuchElementException) as e:
        dbg("REPLY_BTN_FAIL", err=str(e))
        try:
            actions = ActionChains(driver)
            actions.context_click(li).pause(0.2).perform()
            dbg("CTX_MENU_OPEN")
            menu_reply = wait.until(EC.element_to_be_clickable((By.XPATH, "//div[@role='menuitem' and .='Répondre']")))
            menu_reply.click()
            dbg("CTX_REPLY_CLICKED")
            return True
        except Exception as e2:
            dbg("CTX_REPLY_FAIL", err=str(e2))
            return False
    except Exception as e:
        dbg("CLICK_REPLY_ERR", err=str(e))
        return False

def reply_to_message(msg_id: str, content: str, mention_author_id: str = None):
    dbg("REPLY_TO", msg_id=msg_id, content_preview=content[:80])
    li = find_li_by_msgid(msg_id)
    if not li:
        dbg("REPLY_FALLBACK", reason="li_not_found")
        send_channel_message(content, mention_author_id=mention_author_id)  # fallback non threadé
        return
    if click_reply_on_message_li(li):
        try:
            textarea = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "div[role='textbox'][contenteditable='true']")))
            textarea.click()
            # pas de mention quand on répond en thread
            textarea.send_keys(content)
            textarea.send_keys(Keys.RETURN)
            dbg("REPLY_SENT")
            recent_bot_texts.append(content)
        except Exception as e:
            dbg("REPLY_TYPE_ERR", err=str(e))
            send_channel_message(content, mention_author_id=mention_author_id)
    else:
        dbg("REPLY_FALLBACK", reason="reply_btn_failed")
        send_channel_message(content, mention_author_id=mention_author_id)

def parse_message_li(li):
    global last_seen_author_id, last_seen_author_name

    # msg_id
    msg_id_attr = li.get_attribute("id") or ""
    m = re.search(rf"chat-messages-{CHANNEL_ID}-(\d+)", msg_id_attr)
    if not m:
        dbg("PARSE_MSGID_FAIL", li_id=msg_id_attr)
        return None
    message_id = m.group(1)

    author_id = ""
    author_name = ""

    # 1) tentatives directes
    try:
        # a) user link /users/<id>
        a_user = li.find_elements(By.CSS_SELECTOR, "a[href^='/users/']")
        if a_user:
            href = a_user[0].get_attribute("href") or ""
            mm = re.search(r"/users/(\d{17,19})", href)
            if mm:
                author_id = mm.group(1)
            author_name = (a_user[0].text or "").strip() or author_name
    except Exception:
        pass

    try:
        # b) avatar -> src ou alt
        if not author_id or not author_name:
            avatar = li.find_element(By.CSS_SELECTOR, "img.avatar_c19a55")
            alt = avatar.get_attribute("alt") or ""
            src = avatar.get_attribute("src") or ""
            mm = re.search(r"/avatars/(\d{17,19})/", src)
            if mm and not author_id:
                author_id = mm.group(1)
            if alt and not author_name:
                # alt ressemble souvent à "Avatar de <pseudo>"
                malt = re.search(r"de\s+(.+)$", alt)
                author_name = (malt.group(1) if malt else alt).strip()
    except NoSuchElementException:
        pass

    try:
        # c) en-tête h3 s'il est présent
        if not author_name:
            name_span = li.find_element(By.CSS_SELECTOR, "h3.header_c19a55 span.username_c19a55")
            author_name = (name_span.text or "").strip()
    except NoSuchElementException:
        pass

    # 2) fallback: si l'UI a stacké le message et qu'on n'a rien trouvé,
    # on reprend le dernier auteur vu et, si possible, on remonte quelques frères précédents.
    if not author_id or not author_name:
        # remonte dans 5 éléments précédents pour trouver un auteur affiché
        try:
            sib = li
            for _ in range(5):
                sib = sib.find_element(By.XPATH, "preceding-sibling::li[1]")
                # re-scan rapide
                try:
                    a_user = sib.find_elements(By.CSS_SELECTOR, "a[href^='/users/']")
                    if a_user and not author_id:
                        href = a_user[0].get_attribute("href") or ""
                        mm = re.search(r"/users/(\d{17,19})", href)
                        if mm:
                            author_id = mm.group(1)
                    if not author_name:
                        try:
                            name_span = sib.find_element(By.CSS_SELECTOR, "h3.header_c19a55 span.username_c19a55")
                            author_name = (name_span.text or "").strip()
                        except NoSuchElementException:
                            pass
                    if author_id or author_name:
                        break
                except Exception:
                    break
        except Exception:
            pass

    # 3) dernier filet de sécurité: réutilise le dernier auteur vu
    if not author_id:
        author_id = last_seen_author_id or ""
    if not author_name:
        author_name = last_seen_author_name or ""

    # Timestamp
    try:
        time_tag = li.find_element(By.CSS_SELECTOR, "span.timestamp_c19a55 time")
        ts_iso = time_tag.get_attribute("datetime") or ""
    except NoSuchElementException:
        ts_iso = ""

    # Texte
    text = ""
    try:
        content_div = li.find_element(By.CSS_SELECTOR, "div[id^='message-content-']")
        text = (content_div.get_attribute("innerText") or "").strip()
    except NoSuchElementException:
        try:
            content_div = li.find_element(By.CSS_SELECTOR, "div.markup__75297.messageContent_c19a55")
            text = (content_div.get_attribute("innerText") or "").strip()
        except NoSuchElementException:
            text = ""

    ping_bot = is_ping_to_bot(text, li) or text_calls_bot(text) or is_reply_to_bot(li)

    # mets à jour le “dernier auteur vu” si on a des infos
    if author_id:
        last_seen_author_id = author_id
    if author_name:
        last_seen_author_name = author_name

    msg = {
        "msg_id": message_id,
        "author_id": author_id,
        "author_name": author_name,
        "timestamp": ts_iso,
        "text": text,
        "ping_bot": ping_bot,
    }
    dbg("PARSE_OK", **msg)
    return msg

# ================== COMMANDES ==================
def extract_target_user_id(arg: str) -> str:
    if not arg:
        return ""
    m = SNOWFLAKE_RE.search(arg)
    return m.group(0) if m else ""

def handle_command(message, is_admin: bool):
    text = message.get("text", "").strip()
    if not text.startswith("*"):
        return False

    dbg("CMD_IN", text=text, is_admin=is_admin)
    parts = text.split()
    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in ("*ban", "*unban"):
        if not is_admin:
            send_channel_message("Commande réservée à l’admin.")
            return True
        if not args:
            send_channel_message("Utilisation: *ban <@id|id> ou *unban <@id|id>")
            return True
        target = extract_target_user_id(args[0])
        if not target:
            send_channel_message("Cible invalide. Donne un ID/mention Discord.")
            return True
        if cmd == "*ban":
            if target in BLACKLIST:
                send_channel_message(f"Utilisateur {target} déjà banni.")
            else:
                BLACKLIST.add(target)
                save_blacklist()
                send_channel_message(f"Utilisateur {target} banni ✅")
        else:
            if target in BLACKLIST:
                BLACKLIST.remove(target)
                save_blacklist()
                send_channel_message(f"Utilisateur {target} débanni ✅")
            else:
                send_channel_message(f"Utilisateur {target} n’était pas banni.")
        return True

    return False

# ================== IA ==================
SAFE_SYSTEM_PROMPT = (
    "Tu es 'Gpt Armand', un bot Discord utile et discret. "
    "Règles: pas de contenu haineux/harcelant, sexuel explicite, violent/graphique, illégal/dangereux, doxxing, incitation; "
    "si on te pousse vers un contenu interdit: refuse poliment et propose de reformuler. "
    "Style: réponds en une seule phrase concise, sans emoji, sans mise en forme, sans lien. "
    "Ne te présente pas inutilement (pas de 'Je suis Gpt Armand'). "
    "Tu participes à une conversation Discord: réponds si on te parle (ping, réponse au bot, ou ton nom), "
    "si une question claire est posée (même sans ping), ou s'il y a un suivi direct à TA réponse. "
    "Sinon, abstiens-toi pour éviter le spam. "
    f"IMPORTANT: ta sortie TOTALE doit faire AU MAXIMUM {AI_JSON_CHAR_BUDGET} caractères."
)

DECISION_USER_TEMPLATE = Template(
    "Décide si tu dois répondre et à quel message (conversation Discord, plusieurs personnes qui parlent).\n"
    "Réponds STRICTEMENT en JSON sur une seule ligne.\n"
    '  - Si tu ne réponds pas: {"reply":"null"}\n'
    '  - Si tu réponds: {"reply":"<ta_reponse_courte>", "target_id":"<msg_id_cible>"}\n'
    "NE RAJOUTE AUCUN TEXTE AVANT/APRÈS LE JSON. "
    f"N'ÉCRIS JAMAIS PLUS DE {AI_JSON_CHAR_BUDGET} CARACTÈRES AU TOTAL.\n"
    f"Règles: réponds si @mention, si question claire, tu t'appelles {BOT_USERNAME}, "
    "désamorce les tensions si utile, sinon => null. "
    "Si plusieurs messages demandent la même chose dans la même minute, ne répète pas la même idée: réponds une seule fois.\n"
    "Historique indexé (ancien → récent). Chaque ligne: idx | msg_id | auteur | texte\n"
    "$history\n"
    "force_reply=$force_reply"
)

def build_history_text(hist_list):
    lines = []
    for i, m in enumerate(hist_list):
        author = m["author_name"] or (m["author_id"] if m["author_id"] else "??")
        msg = truncate(m["text"], MAX_LINE_CHARS)
        lines.append(f"{i:02d} | {m['msg_id']} | {author} | {msg}")
    hist_str = "\n".join(lines)
    dbg("HIST_BUILT", lines=len(lines))
    return hist_str

def is_target_recent(target_id: str) -> bool:
    if not target_id:
        return False
    # retrouve le message dans l'historique
    for m in reversed(history):
        if m["msg_id"] == target_id:
            # parse ts si dispo, sinon use processed order
            try:
                if m["timestamp"]:
                    t_msg = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00")).timestamp()
                    return (time.time() - t_msg) <= MAX_TARGET_AGE_S
            except Exception:
                pass
            # si pas de timestamp fiable, considère récent car dans le buffer
            return True
    return False

def strip_code_fences(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()

def message_text_from_choice(choice):
    if not choice or not getattr(choice, "message", None):
        return ""
    content = getattr(choice.message, "content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text" and p.get("text"):
                parts.append(p["text"])
        return " ".join(parts).strip()
    return ""

def should_skip_target(target_id: str) -> bool:
    if not target_id:
        return True
    if target_id in replied_message_ids:
        return True
    if (time.time() - last_thread_reply_ts[target_id]) < THREAD_COOLDOWN_S:
        return True
    return False

def extract_first_json_object(s: str) -> str:
    s = (s or "").strip()
    if s.startswith("{") and s.endswith("}"):
        return s
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        return s[start:end+1].strip()
    return s

def parse_ai_json(raw: str):
    dbg("AI_RAW", raw=raw)
    txt = strip_code_fences(raw)
    txt = extract_first_json_object(txt)
    dbg("AI_STRIPPED", txt=txt)

    try:
        data = json.loads(txt)
        dbg("AI_JSON_LOADED", type=type(data).__name__)
        if isinstance(data, dict):
            reply_text = data.get("reply")
            target_id  = data.get("target_id")
            dbg("AI_JSON_KEYS", reply=reply_text, target_id=target_id)
            return reply_text, target_id
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            reply_text = data[0].get("reply")
            target_id  = data[0].get("target_id")
            dbg("AI_JSON_LIST_0", reply=reply_text, target_id=target_id)
            return reply_text, target_id
    except Exception as e:
        dbg("AI_JSON_ERR", err=str(e))

    m_reply = re.search(r'"reply"\s*:\s*"(.+?)"', txt, re.DOTALL)
    m_tid   = re.search(r'"target_id"\s*:\s*"(\d{17,19})"', txt)
    reply_text = m_reply.group(1) if m_reply else None
    target_id  = m_tid.group(1) if m_tid else None
    dbg("AI_REGEX_PARSE", reply=reply_text, target_id=target_id)
    return reply_text, target_id

def ai_decide_and_reply(force_reply: bool):
    global last_ai_ts
    now = time.time()
    if not force_reply and (now - last_ai_ts) < AI_MIN_INTERVAL_S:
        dbg("AI_SKIP_INTERVAL", delta=now - last_ai_ts)
        return None

    hist = list(history)
    if not hist:
        dbg("AI_NO_HISTORY")
        return None

    attempts_lines = [
        min(len(hist), 12),
        min(len(hist), 8),
        min(len(hist), 6),
    ]

    raw = ""
    for i, nlines in enumerate(attempts_lines, start=1):
        context_guard = "Note: ne répète pas le même point plus d'une fois par minute dans le même fil."
        history_text = context_guard + "\n" + build_history_text(hist[-nlines:])
        user_prompt = DECISION_USER_TEMPLATE.substitute(
            force_reply=str(force_reply).lower(),
            history=history_text
        )
        dbg("AI_PROMPT_READY", attempt=i, chars=len(user_prompt))
        dbg("AI_PROMPT_PREVIEW", attempt=i, preview=user_prompt[:600])

        try:
            resp = openai.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": SAFE_SYSTEM_PROMPT + " Si force_reply=true, tu DOIS répondre."},
                    {"role": "user",   "content": user_prompt}
                ]
            )
            choice = resp.choices[0] if resp.choices else None
            finish = getattr(choice, "finish_reason", None)
            raw = message_text_from_choice(choice)
            usage = getattr(resp, "usage", None)
            usage_info = {
                "prompt_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
                "completion_tokens": getattr(usage, "completion_tokens", None) if usage else None,
                "total_tokens": getattr(usage, "total_tokens", None) if usage else None,
            }
            dbg("AI_RESP_GOT", attempt=i, has_choices=bool(choice), finish_reason=finish, raw_len=len(raw), usage=usage_info)

            if raw:
                break
            dbg("AI_WILL_RETRY", attempt=i, reason="empty_or_length")

        except Exception as e:
            dbg("AI_CALL_ERR", attempt=i, err=str(e))
            traceback.print_exc()

    if not raw:
        dbg("AI_DECISION_NULL_OR_EMPTY")
        return None

    reply_text, target_id = parse_ai_json(raw)
    if not reply_text or (isinstance(reply_text, str) and reply_text.lower() == "null"):
        dbg("AI_DECISION_NULL")
        return None

    # post-traitement réponse
    reply_text = strip_identity(reply_text)
    reply_text = sanitize_reply(reply_text)

    if not target_id:
        target_id = hist[-1]["msg_id"]
        dbg("AI_TARGET_DEFAULT_LAST", target_id=target_id)

    last_ai_ts = time.time()
    # si la cible n'est pas récente (et que ce n'est pas un ping, géré ailleurs), force la dernière ligne
    if not is_target_recent(target_id):
        dbg("TARGET_TOO_OLD", target_id=target_id)
        target_id = history[-1]["msg_id"]

    return reply_text, target_id

def ignore_preexisting_messages():
    global since_last_ai
    try:
        lis = driver.find_elements(By.CSS_SELECTOR, f"li[id^='chat-messages-{CHANNEL_ID}-']")
        count = 0
        for li in lis:
            li_id = li.get_attribute("id") or ""
            if li_id and li_id not in processed_message_ids:
                processed_message_ids.add(li_id)
                count += 1
        history.clear()
        since_last_ai = 0
        dbg("BOOT_IGNORE", marked=count)
    except Exception as e:
        dbg("BOOT_IGNORE_ERR", err=str(e))

QUESTION_PAT = re.compile(r"(?:\?|^ *(?:comment|pourquoi|peux[- ]tu|c.?est quoi|tu penses|quel|quelle)\b)", re.I)

def looks_like_question_to_bot(msg):
    t = (msg.get("text") or "").lower()
    # exige une vraie question
    if ("?" in t or QUESTION_PAT.search(t)):
        # et un marqueur de bot ou un followup en cours
        if "gpt" in t or "armand" in t or "bot" in t:
            return True
        if is_followup(msg):
            return True
    return False

# ================== LOOP ==================
def run_bot():
    global since_last_ai
    global last_passive_ai_ts
    last_passive_ai_ts = time.time()


    load_blacklist()
    driver.get(DISCORD_CHANNEL_URL)
    time.sleep(8)
    ignore_preexisting_messages()

    log("✅ Prêt – surveillance du channel…")

    while True:
        try:
            lis = driver.find_elements(By.CSS_SELECTOR, f"li[id^='chat-messages-{CHANNEL_ID}-']")
            dbg("SCAN", li_count=len(lis))

            for li in lis:
                try:
                    # éviter fuites de valeurs précédentes
                    reply_text = None
                    target_id = None

                    li_id = li.get_attribute("id") or ""
                    if li_id in processed_message_ids:
                        continue
                    processed_message_ids.add(li_id)
                    dbg("NEW_LI", li_id=li_id)

                    msg = parse_message_li(li)
                    if not msg:
                        continue

                    author_id = msg["author_id"]
                    text = msg.get("text", "")

                    # Commandes
                    if handle_command(msg, is_admin=(author_id == ADMIN_ID)):
                        dbg("CMD_HANDLED")
                        continue

                    # Ignore soi-même / blacklist
                    if author_id == BOT_ID:
                        dbg("SKIP_SELF")
                        continue
                    if author_id in BLACKLIST:
                        dbg("SKIP_BLACKLIST", author_id=author_id)
                        continue

                    # ignore si ping mais c'est un copier-coller d'une réponse récente du bot
                    if msg["ping_bot"] and is_quote_of_bot(text):
                        dbg("SKIP_QUOTED_SELF")
                        continue

                    # Si on est dans les heures calmes et que ce n'est pas un ping -> ignore
                    if is_ping_only_now() and not msg["ping_bot"]:
                        dbg("PING_ONLY_MODE_SKIP", hour=datetime.now().hour)
                        continue


                    # Historique
                    history.append(msg)
                    since_last_ai += 1
                    dbg("HISTORY_APPEND", size=len(history), since_last_ai=since_last_ai)

                    # --- Déclencheurs forts: ping / question claire / follow-up question ---
                    if msg["ping_bot"] or looks_like_question_to_bot(msg):
                        dbg("AI_FORCED", reason=("ping" if msg["ping_bot"] else "question_or_followup"), msg_id=msg["msg_id"])

                        # rate limit par auteur
                        if time.time() - last_user_reply[author_id] < PER_USER_COOLDOWN:
                            dbg("SKIP_PER_USER_COOLDOWN", author_id=author_id)
                            since_last_ai = 0
                            continue

                        result = ai_decide_and_reply(force_reply=True)
                        if result:
                            reply_text, target_id = result

                            # si ping → impose la cible au message courant (évite répondre sur un ancien)
                            if msg["ping_bot"] and target_id != msg["msg_id"]:
                                dbg("FORCE_TARGET_ON_PING", from_tid=target_id, to=msg["msg_id"])
                                target_id = msg["msg_id"]

                            # dédup sémantique
                            if seen_recent(reply_text):
                                dbg("SKIP_SEMANTIC_DUP")
                            elif should_skip_target(target_id):
                                dbg("SKIP_DUP_OR_COOLDOWN", target_id=target_id)
                            else:
                                # per-user cooldown OK, on envoie
                                reply_to_message(target_id, reply_text, mention_author_id=(author_id if msg["ping_bot"] else None))
                                replied_message_ids.add(target_id)
                                last_thread_reply_ts[target_id] = time.time()
                                last_user_reply[author_id] = time.time()
                                mark_followup_with(author_id)

                        since_last_ai = 0
                        continue

                    # --- Cadence régulière basée sur le temps (toutes les 15s) ---
                    if (time.time() - last_passive_ai_ts) >= PASSIVE_AI_EVERY_S:
                        dbg("AI_TIME_TICK", dt=time.time() - last_passive_ai_ts)
                        result = ai_decide_and_reply(force_reply=False)
                        last_passive_ai_ts = time.time()

                        if result:
                            reply_text, target_id = result

                            # évite les doublons/cooldown sur la cible
                            if should_skip_target(target_id):
                                dbg("SKIP_DUP_OR_COOLDOWN", target_id=target_id)
                            else:
                                # si la cible est trop ancienne, répond plutôt au dernier message
                                if not is_target_recent(target_id):
                                    dbg("TARGET_TOO_OLD", target_id=target_id)
                                    target_id = history[-1]["msg_id"]

                                reply_to_message(target_id, reply_text)
                                replied_message_ids.add(target_id)
                                last_thread_reply_ts[target_id] = time.time()


                        since_last_ai = 0

                except StaleElementReferenceException:
                    dbg("STALE_ELEMENT")
                    continue
                except Exception as inner_e:
                    dbg("LOOP_INNER_ERR", err=str(inner_e))
                    traceback.print_exc()
                    continue

            time.sleep(2)

        except Exception as e:
            log(f"🚨 Erreur boucle: {e!r}")
            traceback.print_exc()
            time.sleep(5)

if __name__ == "__main__":
    run_bot()
