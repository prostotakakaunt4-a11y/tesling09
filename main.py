"""Бот для владельца канала и группы.

Перевод: владелец присылает текст на русском, бот показывает вариант на английском
и по кнопке публикует оба варианта в канал.
Связь с администратором: пользователи пишут боту в личку. Частые вопросы бот
отвечает сам, остальное пересылается владельцу, и владелец отвечает реплаем.
Группа: новичок не может писать, пока не подпишется на канал.
"""

import html
import json
import logging
import os
import re
import sys
import time

import requests
import telebot
from telebot import types
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("translate_bot")


# ---------- Настройки ----------

def _env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Не задана переменная {name}. Заполните .env или настройки хостинга.")
    return value


def _number(raw, name):
    """Принимает '-1003868643305', 'ID: -1003868643305' и т.п."""
    m = re.search(r"-?\d+", raw)
    if not m:
        sys.exit(f"{name} должен быть числом, сейчас: {raw!r}")
    return int(m.group())


def _channel_username(raw):
    """Принимает '@my_channel', 'my_channel' или 'https://t.me/my_channel'."""
    m = re.search(r"([A-Za-z0-9_]{5,})/?$", raw.strip())
    if not m:
        sys.exit(f"CHANNEL_ID должен быть именем канала, например @my_channel, сейчас: {raw!r}")
    return m.group(1)


BOT_TOKEN = _env("BOT_TOKEN")
OWNER_ID = _number(_env("OWNER_ID"), "OWNER_ID")
GROUP_ID = _number(_env("GROUP_ID"), "GROUP_ID")
def _channel_list(raw):
    """Несколько каналов через запятую или пробел."""
    return [_channel_username(x) for x in re.split(r"[,\s]+", raw.strip()) if x]


CHANNEL = "@" + _channel_username(_env("CHANNEL_ID"))  # сюда публикуем переводы
# Каналы, которые новичок обязан подписать. По умолчанию это основной канал.
REQUIRED = ["@" + n for n in _channel_list(os.environ.get("REQUIRED_CHANNELS", "").strip() or _env("CHANNEL_ID"))]
RULES_URL = os.environ.get("RULES_URL", "").strip()  # ссылка на правила чата, необязательно
DEEPL_KEY = _env("DEEPL_API_KEY")
# Бесплатные ключи заканчиваются на ':fx' и работают через api-free.
DEEPL_URL = ("https://api-free.deepl.com" if DEEPL_KEY.endswith(":fx") else "https://api.deepl.com") + "/v2/translate"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

TG_LIMIT = 4096
SUBSCRIBED = ("member", "administrator", "creator")
MEDIA = ["text", "photo", "document", "voice", "video", "audio", "sticker", "video_note"]
PERMS = [
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes",
    "can_send_polls", "can_send_other_messages", "can_add_web_page_previews",
]

# Частые вопросы: (тема, ключевые слова, ответ). Замените тексты на свои.
FAQ = [
    ("Цены", ("цена", "стоимость", "сколько стоит"), "Ответ про цены. Замените этот текст."),
    ("График", ("график", "часы работы"), "Ответ про график. Замените этот текст."),
]

bot = telebot.TeleBot(BOT_TOKEN)

# Состояние, которое нужно пережить перезапуск: ответы владельцу и черновики постов.
state = {"forwarded": {}, "pending": {}, "users": [], "newcomers": {}, "warns": {}}
# В памяти: что владелец сейчас делает в админ-панели.
admin = {"mode": None, "draft": None}


# ---------- Состояние ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        log.warning("не удалось прочитать %s: %s", STATE_FILE, e)
        return
    state["forwarded"] = {int(k): v for k, v in data.get("forwarded", {}).items()}
    state["pending"] = {int(k): v for k, v in data.get("pending", {}).items()}
    state["users"] = [int(x) for x in data.get("users", [])]
    state["newcomers"] = dict(data.get("newcomers", {}))
    state["warns"] = {str(k): int(v) for k, v in data.get("warns", {}).items()}


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def remember_user(user_id):
    if user_id not in state["users"]:
        state["users"].append(user_id)
        save_state()


def remember_newcomer(user_id, name):
    state["newcomers"][str(user_id)] = name or "без имени"
    save_state()


def forget_newcomer(user_id):
    if state["newcomers"].pop(str(user_id), None) is not None:
        save_state()


# ---------- Вызовы Telegram и DeepL ----------

def tg(method, **params):
    """Прямой вызов Bot API. Нужен для ограничения участников: так не зависим от версии библиотеки."""
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "ошибка Telegram"))
    return data["result"]


def translate_to_en(text):
    r = requests.post(
        DEEPL_URL,
        headers={"Authorization": f"DeepL-Auth-Key {DEEPL_KEY}"},
        data={"text": text, "source_lang": "RU", "target_lang": "EN-US"},
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"DeepL вернул {r.status_code}: {r.text[:200]}")
    return r.json()["translations"][0]["text"]


def notify_owner(text):
    try:
        bot.send_message(OWNER_ID, text)
    except Exception as e:
        log.warning("не могу написать владельцу: %s", e)


# ---------- Группа и подписка ----------

def is_subscribed(chat, user_id):
    try:
        return tg("getChatMember", chat_id=chat, user_id=user_id)["status"] in SUBSCRIBED
    except Exception as e:
        log.warning("не удалось проверить подписку %s: %s", user_id, e)
        return False


def set_can_write(user_id, allowed):
    try:
        tg("restrictChatMember", chat_id=GROUP_ID, user_id=user_id,
           permissions={p: allowed for p in PERMS})
        return True
    except Exception as e:
        log.warning("не удалось изменить права %s: %s", user_id, e)
        action = "открыть" if allowed else "ограничить"
        notify_owner(f"Не удалось {action} запись для пользователя {user_id}: {e}")
        return False


def check_setup():
    """Возвращает список проблем с настройкой. Пустой список значит, что всё в порядке."""
    try:
        me = tg("getMe")["id"]
    except Exception as e:
        return [f"токен не работает: {e}"]
    problems = []
    for ch in dict.fromkeys([CHANNEL] + REQUIRED):
        try:
            status = tg("getChatMember", chat_id=ch, user_id=me)["status"]
            if status != "administrator":
                problems.append(f"бот должен быть администратором канала {ch}")
        except Exception as e:
            problems.append(f"канал {ch}: {e}")
    try:
        info = tg("getChatMember", chat_id=GROUP_ID, user_id=me)
        if info["status"] != "administrator" or not info.get("can_restrict_members"):
            problems.append("в группе бот должен быть администратором с правом «Ограничивать участников»")
    except Exception as e:
        problems.append(f"группа {GROUP_ID}: {e}")
    return problems


def find_faq(text):
    t = text.lower()
    for _, keywords, answer in FAQ:
        if any(k in t for k in keywords):
            return answer
    return None


def is_private(m):
    return m.chat.type == "private"


def is_owner(m):
    return m.from_user.id == OWNER_ID


def is_command(m):
    return (m.text or "").startswith("/")


def missing_channels(user_id):
    """Обязательные каналы, на которые пользователь ещё не подписан."""
    return [ch for ch in REQUIRED if not is_subscribed(ch, user_id)]


def welcome_text(mention):
    lines = [f"{mention}, добро пожаловать!", "", "Чтобы начать писать в группе:"]
    step = 1
    if RULES_URL:
        lines.append(f"{step}. Прочитайте правила чата (кнопка ниже).")
        step += 1
    if REQUIRED:
        lines.append(f"{step}. Подпишитесь на каналы (кнопки ниже).")
        step += 1
    lines.append(f"{step}. Нажмите «✅ Я всё выполнил».")
    return "\n".join(lines)


def join_keyboard(user_id):
    kb = types.InlineKeyboardMarkup()
    if RULES_URL:
        kb.add(types.InlineKeyboardButton("📜 Правила чата", url=RULES_URL))
    for ch in REQUIRED:
        kb.add(types.InlineKeyboardButton(f"📢 {ch}", url=f"https://t.me/{ch[1:]}"))
    kb.add(types.InlineKeyboardButton("✅ Я всё выполнил", callback_data=f"check:{user_id}"))
    return kb


@bot.message_handler(content_types=["new_chat_members"], func=lambda m: m.chat.id == GROUP_ID)
def on_join(message):
    for user in message.new_chat_members:
        if user.is_bot:
            continue
        mention = f'<a href="tg://user?id={user.id}">{html.escape(user.first_name or "друг")}</a>'
        if not missing_channels(user.id):
            set_can_write(user.id, True)
            bot.send_message(GROUP_ID, f"Добро пожаловать, {mention}!", parse_mode="HTML")
            continue
        set_can_write(user.id, False)
        remember_newcomer(user.id, user.first_name)
        bot.send_message(
            GROUP_ID,
            welcome_text(mention),
            parse_mode="HTML",
            reply_markup=join_keyboard(user.id),
        )


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("check:"))
def on_check(call):
    uid = int(call.data.split(":", 1)[1])
    if call.from_user.id != uid:
        bot.answer_callback_query(call.id, "Эта кнопка не для вас")
        return
    missing = missing_channels(uid)
    if missing:
        bot.answer_callback_query(call.id, "Ещё не подписаны: " + ", ".join(missing), show_alert=True)
        return
    if not set_can_write(uid, True):
        bot.answer_callback_query(call.id, "Не удалось открыть доступ. Сообщите администратору", show_alert=True)
        return
    forget_newcomer(uid)
    bot.answer_callback_query(call.id, "Готово, можно писать")
    try:
        bot.edit_message_text(
            "✅ Всё выполнено, теперь можно писать в группе.",
            call.message.chat.id,
            call.message.message_id,
        )
    except Exception:
        pass


# ---------- Личка: команды и вопросы ----------

@bot.message_handler(commands=["start", "help"])
def on_start(message):
    if not is_private(message):
        return
    if is_owner(message):
        bot.reply_to(
            message,
            "Пришлите текст на русском, я переведу его и покажу предпросмотр.\n"
            "Вопросы пользователей приходят сюда. Чтобы ответить, используйте реплай на сообщение.\n"
            "Панель управления: /admin",
        )
    else:
        bot.reply_to(
            message,
            "Здравствуйте! Напишите вопрос, и я постараюсь ответить сразу. "
            "Если ответа нет, вопрос уйдёт администратору.\n\nТемы: /faq",
        )


@bot.message_handler(commands=["faq"])
def on_faq(message):
    if not is_private(message):
        return
    topics = ", ".join(title for title, _, _ in FAQ)
    bot.reply_to(message, f"Частые вопросы: {topics}. Или напишите свой вопрос.")


@bot.message_handler(content_types=MEDIA, func=lambda m: is_private(m) and not is_owner(m) and not is_command(m))
def on_user_message(message):
    remember_user(message.from_user.id)
    if message.content_type == "text":
        answer = find_faq(message.text)
        if answer:
            bot.reply_to(message, answer)
            return
    user = message.from_user
    who = html.escape(user.first_name or "")
    tag = f" @{user.username}" if user.username else ""
    header = bot.send_message(
        OWNER_ID,
        f"Вопрос от {who}{tag} (id {user.id}). Ответьте реплаем на это сообщение или на пересланное ниже.",
        parse_mode="HTML",
    )
    fwd = bot.forward_message(OWNER_ID, message.chat.id, message.message_id)
    state["forwarded"][header.message_id] = user.id
    state["forwarded"][fwd.message_id] = user.id
    save_state()
    bot.reply_to(message, "Ваш вопрос отправлен администратору. Ответ придёт сюда.")


# ---------- Владелец: ответы пользователям и перевод ----------

@bot.message_handler(content_types=MEDIA, func=lambda m: is_private(m) and is_owner(m) and not is_command(m))
def on_owner_message(message):
    replied = message.reply_to_message
    if replied and replied.message_id in state["forwarded"]:
        uid = state["forwarded"][replied.message_id]
        try:
            bot.copy_message(uid, OWNER_ID, message.message_id)
            bot.reply_to(message, "Отправлено пользователю.")
        except Exception as e:
            bot.reply_to(message, f"Не удалось отправить: {e}")
        return

    if admin["mode"] == "modid":
        admin["mode"] = None
        raw = (message.text or "").strip()
        if not raw.isdigit():
            bot.reply_to(message, "Нужен числовой ID. Откройте /admin и попробуйте снова.")
            return
        uid = int(raw)
        bot.reply_to(message, mod_card_text(uid), reply_markup=mod_kb(uid))
        return
    if admin["mode"] == "broadcast" and message.content_type == "text":
        admin["mode"] = None
        if len(message.text) > TG_LIMIT:
            bot.reply_to(message, "Текст рассылки слишком длинный. Отправьте короче.")
            return
        admin["draft"] = message.text
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton(f"✅ Отправить ({len(state['users'])})", callback_data="adm:bc_send"))
        kb.add(types.InlineKeyboardButton("❌ Отмена", callback_data="adm:bc_cancel"))
        bot.reply_to(message, f"Так будет выглядеть рассылка:\n\n{message.text}\n\nОтправить всем?", reply_markup=kb)
        return
    if message.content_type != "text":
        return
    try:
        en = translate_to_en(message.text)
    except Exception as e:
        bot.reply_to(message, f"Ошибка перевода: {e}")
        return
    if len(message.text) + len(en) + 4 > TG_LIMIT:
        bot.reply_to(message, "Текст слишком длинный для одного поста. Разбейте его на части.")
        return
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Опубликовать", callback_data="publish"))
    sent = bot.reply_to(message, f"{message.text}\n\n{en}", reply_markup=kb)
    state["pending"][sent.message_id] = [message.text, en]
    save_state()


@bot.callback_query_handler(func=lambda c: c.data == "publish")
def on_publish(call):
    if call.from_user.id != OWNER_ID:
        return
    item = state["pending"].pop(call.message.message_id, None)
    if item is None:
        bot.answer_callback_query(call.id, "Пост уже опубликован или устарел")
        return
    ru, en = item
    try:
        bot.send_message(CHANNEL, f"{ru}\n\n{en}")
    except Exception as e:
        state["pending"][call.message.message_id] = item
        bot.answer_callback_query(call.id, f"Не удалось опубликовать: {e}", show_alert=True)
        return
    save_state()
    bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    bot.answer_callback_query(call.id, "Опубликовано в канал")


# ---------- Модерация группы (только владелец) ----------

MUTE_DEFAULT = 3600        # мут по умолчанию: 1 час
WARN_LIMIT = 3             # на столько предупреждений бот мутит пользователя
WARN_MUTE = 86400          # и мутит на сутки
TIME_UNITS = {"m": 60, "м": 60, "мин": 60, "min": 60, "h": 3600, "ч": 3600, "d": 86400, "д": 86400}


def parse_duration(token):
    """'30m', '2h', '1d', '2ч', '15мин' -> секунды. Непонятный формат -> None."""
    m = re.fullmatch(r"(\d+)(мин|min|m|м|ч|h|д|d)", token.lower())
    if not m:
        return None
    return int(m.group(1)) * TIME_UNITS[m.group(2)]


def fmt_seconds(seconds):
    if seconds % 86400 == 0:
        return f"{seconds // 86400} д"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч"
    return f"{max(1, seconds // 60)} мин"


def is_staff(user_id):
    # Если статус не получен, ошибка пойдёт наверх: лучше не действовать, чем трогать администратора.
    status = tg("getChatMember", chat_id=GROUP_ID, user_id=user_id)["status"]
    return status in ("administrator", "creator")


def mute(user_id, seconds):
    tg("restrictChatMember", chat_id=GROUP_ID, user_id=user_id,
       permissions={p: False for p in PERMS}, until_date=int(time.time()) + seconds)


def unmute(user_id):
    tg("restrictChatMember", chat_id=GROUP_ID, user_id=user_id, permissions={p: True for p in PERMS})


def ban(user_id):
    tg("banChatMember", chat_id=GROUP_ID, user_id=user_id)


def unban(user_id):
    tg("unbanChatMember", chat_id=GROUP_ID, user_id=user_id, only_if_banned=True)


def warn(user_id):
    key = str(user_id)
    count = state["warns"].get(key, 0) + 1
    if count >= WARN_LIMIT:
        mute(user_id, WARN_MUTE)
        state["warns"][key] = 0
        result = f"получил {count}-е предупреждение и замучен на {fmt_seconds(WARN_MUTE)}"
    else:
        state["warns"][key] = count
        result = f"получил предупреждение {count} из {WARN_LIMIT}"
    save_state()
    return result


def apply_action(action, user_id, arg=None):
    """Выполняет действие модерации и возвращает текст для владельца. Ошибки пробрасываются."""
    if is_staff(user_id):
        raise RuntimeError("нельзя применять к администратору группы")
    if action == "mute":
        seconds = arg or MUTE_DEFAULT
        mute(user_id, seconds)
        return f"замучен на {fmt_seconds(seconds)}"
    if action == "unmute":
        unmute(user_id)
        return "размучен"
    if action == "ban":
        ban(user_id)
        return "забанен"
    if action == "unban":
        unban(user_id)
        return "разбанен"
    if action == "kick":
        ban(user_id)
        unban(user_id)
        return "исключён из группы (может вернуться по ссылке)"
    if action == "warn":
        return warn(user_id)
    raise ValueError(f"неизвестное действие: {action}")


GROUP_COMMANDS = ["ban", "unban", "mute", "unmute", "kick", "warn", "warns"]


@bot.message_handler(commands=GROUP_COMMANDS, func=lambda m: m.chat.id == GROUP_ID and is_owner(m))
def on_group_command(message):
    parts = message.text.split()
    cmd = parts[0].lstrip("/").split("@")[0]
    args = parts[1:]
    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user.id
    elif args and args[0].isdigit():
        target = int(args.pop(0))
    else:
        bot.reply_to(message, "Ответьте на сообщение нарушителя или укажите ID, например: /ban 123456")
        return
    if cmd == "warns":
        bot.reply_to(message, f"Предупреждений: {state['warns'].get(str(target), 0)} из {WARN_LIMIT}")
        return
    arg = None
    if cmd == "mute":
        arg = parse_duration(args[0]) if args else MUTE_DEFAULT
        if arg is None:
            bot.reply_to(message, "Срок укажите так: /mute 30m, /mute 2h или /mute 1d")
            return
    try:
        result = apply_action(cmd, target, arg)
    except Exception as e:
        bot.reply_to(message, f"Не получилось: {e}")
        return
    bot.reply_to(message, f"Пользователь {target} {result}.")


def mod_card_text(user_id):
    return f"Пользователь {user_id}\nПредупреждений: {state['warns'].get(str(user_id), 0)} из {WARN_LIMIT}"


def mod_kb(user_id):
    def cb(action, arg=0):
        return f"mod:{action}:{user_id}:{arg}"
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton("🔇 Мут 1 ч", callback_data=cb("mute", MUTE_DEFAULT)),
           types.InlineKeyboardButton("🔇 Мут 1 д", callback_data=cb("mute", 86400)))
    kb.row(types.InlineKeyboardButton("🔈 Размут", callback_data=cb("unmute")),
           types.InlineKeyboardButton("⚠️ Предупреждение", callback_data=cb("warn")))
    kb.row(types.InlineKeyboardButton("⛔ Бан", callback_data=cb("ban")),
           types.InlineKeyboardButton("✅ Разбан", callback_data=cb("unban")))
    kb.row(types.InlineKeyboardButton("👢 Кик", callback_data=cb("kick")))
    kb.row(types.InlineKeyboardButton("⬅️ В меню", callback_data="adm:menu"))
    return kb


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("mod:"))
def on_mod_button(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != OWNER_ID:
        return
    _, action, uid_s, arg_s = call.data.split(":")
    user_id, arg = int(uid_s), int(arg_s) or None
    try:
        result = f"Пользователь {user_id} {apply_action(action, user_id, arg)}."
    except Exception as e:
        result = f"Не получилось: {e}"
    try:
        bot.edit_message_text(f"{result}\n\n{mod_card_text(user_id)}",
                              call.message.chat.id, call.message.message_id, reply_markup=mod_kb(user_id))
    except Exception as e:
        log.info("не удалось обновить карточку: %s", e)


# ---------- Админ-панель (только владелец) ----------

MENU_TEXT = "🛠 Админ-панель"


def admin_menu_kb():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📊 Статистика", callback_data="adm:stats"))
    kb.add(types.InlineKeyboardButton("🔒 Новички ждут подписки", callback_data="adm:newcomers"))
    kb.add(types.InlineKeyboardButton("🛡 Модерация", callback_data="adm:mod"))
    kb.add(types.InlineKeyboardButton("📢 Рассылка пользователям", callback_data="adm:broadcast"))
    kb.add(types.InlineKeyboardButton("⚙️ Настройки", callback_data="adm:settings"))
    return kb


def back_kb():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ В меню", callback_data="adm:menu"))
    return kb


def stats_text():
    return (
        "📊 Статистика\n"
        f"Пользователей писали боту: {len(state['users'])}\n"
        f"Новичков ждут подписки: {len(state['newcomers'])}\n"
        f"Черновиков на публикацию: {len(state['pending'])}"
    )


def settings_text():
    deepl = "бесплатный ключ" if DEEPL_KEY.endswith(":fx") else "платный ключ"
    return (
        "⚙️ Настройки\n"
        f"Группа: {GROUP_ID}\n"
        f"Канал для публикаций: {CHANNEL}\n"
        f"Обязательные каналы: {', '.join(REQUIRED) or 'нет'}\n"
        f"Правила: {RULES_URL or 'не заданы'}\n"
        f"DeepL: {deepl}\n\n"
        "Настройки меняются в .env и применяются после перезапуска."
    )


def newcomers_view():
    kb = types.InlineKeyboardMarkup()
    items = list(state["newcomers"].items())
    for uid, name in items[:20]:
        kb.add(types.InlineKeyboardButton(f"✅ Разрешить: {name}"[:60], callback_data=f"adm:allow:{uid}"))
    kb.add(types.InlineKeyboardButton("⬅️ В меню", callback_data="adm:menu"))
    if not items:
        text = "Новичков, которые ждут подписки, нет."
    else:
        text = f"Ждут подписки: {len(items)}. Нажмите на имя, чтобы разрешить писать вручную."
        if len(items) > 20:
            text += "\nПоказаны первые 20."
    return text, kb


def broadcast(text):
    ok, failed = 0, 0
    for uid in list(state["users"]):
        try:
            bot.send_message(uid, text)
            ok += 1
        except Exception as e:
            failed += 1
            if "403" in str(e):  # пользователь заблокировал бота, больше не пишем
                state["users"].remove(uid)
            log.info("рассылка %s не доставлена: %s", uid, e)
        time.sleep(0.05)  # Telegram не любит слишком частые сообщения
    save_state()
    return ok, failed


@bot.message_handler(commands=["admin"])
def on_admin(message):
    if not (is_private(message) and is_owner(message)):
        return
    admin["mode"] = None
    admin["draft"] = None
    bot.reply_to(message, MENU_TEXT, reply_markup=admin_menu_kb())


@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("adm:"))
def on_admin_button(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != OWNER_ID:
        return
    chat_id, msg_id = call.message.chat.id, call.message.message_id

    def show(text, kb=None):
        try:
            bot.edit_message_text(text, chat_id, msg_id, reply_markup=kb)
        except Exception as e:
            log.info("не удалось обновить панель: %s", e)

    action = call.data.split(":", 1)[1]
    if action == "menu":
        admin["mode"] = None
        show(MENU_TEXT, admin_menu_kb())
    elif action == "stats":
        show(stats_text(), back_kb())
    elif action == "settings":
        show(settings_text(), back_kb())
    elif action == "newcomers":
        show(*newcomers_view())
    elif action.startswith("allow:"):
        uid = int(action.split(":", 1)[1])
        if set_can_write(uid, True):
            forget_newcomer(uid)
        show(*newcomers_view())
    elif action == "mod":
        admin["mode"] = "modid"
        admin["draft"] = None
        show("Пришлите числовой ID пользователя.\n"
             "ID видно в сообщениях «Вопрос от …». В группе проще ответить на сообщение нарушителя "
             "командой, например /ban.\nОтмена: /admin", back_kb())
    elif action == "broadcast":
        admin["mode"] = "broadcast"
        admin["draft"] = None
        show("Пришлите текст рассылки следующим сообщением.\nОтмена: /admin", back_kb())
    elif action == "bc_send":
        text = admin.get("draft")
        admin["draft"] = None
        if not text:
            show("Текста для рассылки нет. Начните заново.", back_kb())
            return
        show("Рассылка идёт, подождите…")
        ok, failed = broadcast(text)
        show(f"Рассылка готова.\nДоставлено: {ok}\nНе доставлено: {failed}", back_kb())
    elif action == "bc_cancel":
        admin["mode"] = None
        admin["draft"] = None
        show(MENU_TEXT, admin_menu_kb())


# ---------- Запуск ----------

def main():
    load_state()
    problems = check_setup()
    if problems:
        log.warning("проверка настроек: %s", problems)
        notify_owner("Бот запущен, но есть проблемы:\n" + "\n".join(f"• {p}" for p in problems))
    else:
        notify_owner("Бот запущен, проверка настроек пройдена.")
    bot.infinity_polling(skip_pending=True)


if __name__ == "__main__":
    main()
