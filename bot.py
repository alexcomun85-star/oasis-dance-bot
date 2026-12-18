#!/usr/bin/env python3
"""
Telegram-бот шоу-балета Oasis Dance (@oasisdance_show_bot).
Запуск: python3 bot.py  (настройки — в файле .env)
"""
import html
import logging
import os
import sys
import threading
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler

import config

LOG_FILE = os.path.join(config.DATA_DIR, "bot.log")
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[logging.StreamHandler(),
              RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")],
)
logger = logging.getLogger("oasis")


class _RedactSecrets(logging.Filter):
    """Убирает токен бота и ключ Gemini из любых строк журнала (сетевые ошибки содержат адрес запроса)."""
    def filter(self, record):
        secrets = [s for s in (config.TELEGRAM_BOT_TOKEN, config.ADMIN_BOT_TOKEN, config.GEMINI_API_KEY,
                               config.VK_SERVICE_TOKEN, config.AI_FALLBACK_KEY) if s]
        if secrets:
            msg = record.getMessage()
            for secret in secrets:
                msg = msg.replace(secret, "***")
            record.msg, record.args = msg, None
        return True


for _h in logging.getLogger().handlers:
    _h.addFilter(_RedactSecrets())

import admin  # noqa: E402
import calendar_ics  # noqa: E402
import crm  # noqa: E402
import extras  # noqa: E402
import ui  # noqa: E402
import channel  # noqa: E402
import contract  # noqa: E402
import sources  # noqa: E402
import ai  # noqa: E402
import order_form  # noqa: E402
import storage  # noqa: E402
import tg  # noqa: E402

REMOVE_KB = ui.MAIN_REPLY_KB  # вместо удаления клавиатуры возвращаем нижнее меню

# Клиенты, которые нажали «Перезвоните мне» и ещё не прислали номер
_callback_wait = set()
_state_lock = threading.Lock()


# ---------- отправка набора сообщений ----------

def render(chat_id, msgs, edit_id=None):
    """msgs — список (текст, клавиатура). Первое сообщение по возможности редактирует edit_id."""
    for i, (text, kb) in enumerate(msgs or []):
        inline_or_none = kb is None or "inline_keyboard" in kb
        if i == 0 and edit_id and inline_or_none:
            tg.edit_message(chat_id, edit_id, text, kb)
        else:
            tg.send_message(chat_id, text, kb)


# ---------- главное меню и разделы ----------

WELCOME_IMAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "welcome.jpg")


def main_keyboard(chat_id=None):
    """То же главное меню, но кнопками в сообщении (для экранов «В начало»)."""
    rows = [
        [{"text": ui.BTN_ORDER, "callback_data": "order"}, {"text": ui.BTN_DATE, "callback_data": "date"}],
        [{"text": ui.BTN_NUMBERS, "callback_data": "numbers"}, {"text": ui.BTN_ASK, "callback_data": "ask"}],
        [{"text": ui.BTN_CALLME, "callback_data": "callme"}, {"text": ui.BTN_MORE, "callback_data": "more"}],
    ]
    return {"inline_keyboard": rows}


def back_kb(*extra_rows):
    return {"inline_keyboard": [*extra_rows, ui.home_row()]}


def manager_row(text="✉️ Написать менеджеру"):
    return [{"text": text, "url": config.MANAGER_URL}]


def welcome_text(user):
    name = html.escape(user.get("first_name") or "")
    text = (f"👋 Здравствуйте{', ' + name if name else ''}!\n\n"
            "Это бот шоу-балета <b>Oasis Dance</b> из Санкт-Петербурга.\n\n"
            "🎭 <b>Заказать шоу</b> — заявка за минуту\n"
            "📅 <b>Свободна ли дата?</b> — узнайте до заявки\n"
            "💃 <b>Номера и видео</b> — выберите номер\n")
    if ai.is_available():
        text += "💬 <b>Вопрос</b> — просто напишите, ассистент ответит сразу\n"
    text += "\nКнопки — внизу экрана 👇"
    return text


def send_welcome(chat_id, user, kb=None):
    """Приветствие с баннером и нижним меню. Баннер загружается один раз, дальше — по file_id."""
    kb = kb or ui.MAIN_REPLY_KB
    caption = welcome_text(user)
    if kb is ui.CLIENT_PREVIEW_KB:
        caption += "\n\n<i>Это режим просмотра для менеджера. Вернуться — кнопка внизу или /manager.</i>"
    photo = storage.get_setting("welcome_file_id") or (WELCOME_IMAGE if os.path.exists(WELCOME_IMAGE) else None)
    if photo:
        r = tg.send_photo(chat_id, photo, caption, kb)
        if r and r.get("ok"):
            sizes = r["result"].get("photo") or []
            if sizes and not storage.get_setting("welcome_file_id"):
                storage.set_setting("welcome_file_id", sizes[-1]["file_id"])
            return
        storage.set_setting("welcome_file_id", "")
    tg.send_message(chat_id, caption, kb)


# ---------- режим менеджера ----------

def staff(chat_id) -> bool:
    """Менеджер в своём интерфейсе. При отдельном боте менеджера в клиентском боте он — обычный клиент."""
    return admin.is_admin(chat_id) and (not tg.split_mode() or tg.current() == "admin")


def manager_mode(chat_id) -> bool:
    """Администратор видит меню менеджера; клиентское — только в режиме просмотра (если бот один)."""
    if not staff(chat_id):
        return False
    return tg.split_mode() or storage.get_setting(f"mode_{chat_id}", "manager") == "manager"


def to_manager(chat_id, user):
    storage.set_setting(f"mode_{chat_id}", "manager")
    tg.send_message(chat_id, "🧑‍💼 <b>Меню менеджера</b> — кнопки внизу экрана 👇", ui.manager_kb(tg.split_mode()))
    tg.send_message(chat_id, *crm.home(user))


def to_client_preview(chat_id, user):
    storage.set_setting(f"mode_{chat_id}", "client")
    send_welcome(chat_id, user, ui.CLIENT_PREVIEW_KB)


def manager_button(chat_id, text, user=None):
    key = ui.ADMIN_BUTTONS[text]
    if key == "home":
        res = crm.home(user or {})
    elif key.startswith("adm_"):
        res = admin.handle_callback(chat_id, None, key)
    elif key == "ch_menu":
        res = channel.start(chat_id)
    else:
        res = sources.status_screen()
    if res:
        tg.send_message(chat_id, *res)


MANAGER_HINT = ("Это меню менеджера: здесь заявки, календарь, посты и настройки — кнопки внизу экрана.\n\n"
                "• Перешлите сюда любой пост — подготовлю его для канала.\n"
                "• Проверить, как бот отвечает клиентам, — откройте клиентского бота "
                "(или «👀 Как видит клиент», если бот один).")


def start_screen(chat_id, user):
    """Главное меню внутри сообщения (кнопка «В начало»)."""
    return [("Чем могу помочь? Выберите раздел — или нажмите кнопку внизу экрана.", main_keyboard(chat_id))]


def help_screen(chat_id):
    text = ("📌 <b>Что умеет бот</b>\n\n"
            "🎭 /order — заказать шоу\n"
            "📅 /date — проверить, свободна ли дата\n"
            "💃 /numbers — номера и видео\n"
            "📞 /callme — попросить перезвонить\n"
            "📱 /contact — контакты\n"
            "🔒 /privacy — персональные данные\n"
            "↩️ /cancel — отменить текущее действие\n")
    if ai.is_available():
        text += "\nЛюбой вопрос можно просто написать — ассистент ответит."
    if manager_mode(chat_id):
        text += ("\n\n<b>Для менеджера:</b>\n/admin — кабинет заявок\n/orders — новые заявки\n"
                 "/stats — статистика\n/export — выгрузка в Excel\n/post — пост в канал\n"
                 "/sources — соцсети → канал\n/status — что подключено\n"
                 "Перешлите боту любой пост — он подготовит его для канала.")
    return [(text, back_kb())]


def more_screen(chat_id):
    share = ("https://t.me/share/url?url=" + f"https://t.me/{config.BOT_USERNAME}"
             + "&text=" + "Шоу-балет Oasis Dance — заявка на выступление за минуту")
    rows = [
        [{"text": "📱 Контакты", "callback_data": "contact"}, {"text": "👩‍💼 Сотрудничество", "callback_data": "partnership"}],
        [{"text": "📢 Наш канал", "url": config.CHANNEL_URL}, {"text": "👥 ВКонтакте", "url": config.VK_URL}],
        [{"text": "📄 Договор для организации", "callback_data": "contract"}],
        [{"text": "📤 Поделиться ботом", "url": share}],
        [{"text": "🔒 Персональные данные", "callback_data": "privacy"}, {"text": "❓ Помощь", "callback_data": "help"}],
    ]
    rows.append(ui.home_row())
    return [("☰ <b>Ещё</b>", {"inline_keyboard": rows})]


def video_screen():
    return [ui.numbers_screen()]


def contact_screen():
    lines = ["📱 <b>Контакты</b>\n",
             "Менеджер ответит на вопросы о программах, свободных датах и стоимости.\n",
             f"✉️ Telegram: @{config.MANAGER_USERNAME}"]
    if config.MANAGER_PHONE:
        lines.append(f"☎️ Телефон: {config.MANAGER_PHONE}")
    if config.MANAGER_EMAIL:
        lines.append(f"📧 Email: {config.MANAGER_EMAIL}")
    if config.WORK_HOURS:
        lines.append(f"\n🕙 {config.WORK_HOURS}")
    return [("\n".join(lines), back_kb(manager_row(), [{"text": "📞 Перезвоните мне", "callback_data": "callme"}]))]


def partnership_screen():
    return [("👩‍💼 <b>Сотрудничество</b>\n\n"
             "Мы открыты для ивент-агентств, площадок, ресторанов и организаторов. "
             "Напишите менеджеру — обсудим условия.", back_kb(manager_row()))]


QUICK_QUESTIONS = {
    "q_price": "Сколько стоит выступление?",
    "q_where": "Вы выезжаете в другие города и в область?",
    "q_numbers": "Какие номера подойдут на свадьбу?",
    "q_corp": "Что вы предложите на новогодний корпоратив?",
}


def ask_screen():
    if not ai.is_available():
        return [("Напишите ваш вопрос менеджеру — он ответит.", back_kb(manager_row()))]
    rows = [[{"text": q, "callback_data": key}] for key, q in QUICK_QUESTIONS.items()]
    return [("💬 <b>Задайте вопрос</b>\n\nПросто напишите его сообщением — ассистент ответит сразу. "
             "Или выберите частый вопрос:", back_kb(*rows))]


def privacy_screen():
    op = html.escape(config.OPERATOR_NAME)
    text = ("🔒 <b>Обработка персональных данных</b>\n\n"
            f"Оператор: {op}.\n\n"
            "<b>Что мы получаем:</b> имя и имя пользователя Telegram, номер телефона (если вы его отправили), "
            "сведения о мероприятии из заявки, вопросы ассистенту.\n\n"
            "<b>Зачем:</b> чтобы связаться с вами по заявке и подготовить предложение. "
            "Данные не передаются третьим лицам для рекламы.\n\n"
            "<b>Ассистент:</b> вопросы, которые вы пишете ассистенту, обрабатываются сервисом Google Gemini. "
            "Не указывайте в них лишние личные данные.\n\n"
            "<b>Хранение:</b> заявки хранятся, пока нужны для работы с вами; технический журнал бота "
            "не содержит текстов ваших сообщений и перезаписывается.\n\n"
            "<b>Удаление:</b> команда /forget удалит ваши данные из бота. Уже полученные менеджером "
            "уведомления о заявке удалите, попросив его об этом.")
    return [(text, back_kb())]


# ---------- «Перезвоните мне» ----------

def callme_start(chat_id):
    if storage.too_many_submits(chat_id):
        return order_form.LIMIT_MSG
    with _state_lock:
        _callback_wait.add(chat_id)
    return [("📞 <b>Перезвоним вам</b>\n\nНажмите кнопку «Отправить номер» внизу экрана "
             "или напишите номер сообщением." + order_form.consent_line(),
             {"keyboard": [[{"text": order_form.BTN_SEND_PHONE, "request_contact": True}],
                           [{"text": order_form.BTN_CANCEL}]],
              "resize_keyboard": True, "one_time_keyboard": True})]


def callme_finish(chat_id, user, phone, name=None):
    with _state_lock:
        _callback_wait.discard(chat_id)
    u = {k: user.get(k) for k in ("id", "username", "first_name", "last_name")}
    data = {"contact_phone": phone,
            "contact_name": name or " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)}
    oid = storage.add_order(chat_id, "callback", u, data)
    storage.log_event(chat_id, "callback")
    sent = admin.notify_new(oid)
    text = "✅ Спасибо! Менеджер перезвонит вам в ближайшее время."
    if not sent:
        text += f"\nЕсли срочно — напишите @{config.MANAGER_USERNAME}."
    return [(text, REMOVE_KB), ("Пока ждёте звонка — посмотрите наши выступления 👇", main_keyboard(chat_id))]


def waiting_callback(chat_id) -> bool:
    with _state_lock:
        return chat_id in _callback_wait


# ---------- ИИ-ассистент ----------

AI_KB = {"inline_keyboard": [
    [{"text": ui.BTN_ORDER, "callback_data": "order!"}, {"text": ui.BTN_DATE, "callback_data": "date!"}],
    [{"text": "✉️ Спросить менеджера", "url": config.MANAGER_URL}],
]}


def ai_answer(chat_id, text):
    if not ai.is_available():
        return [("Чтобы задать вопрос, напишите менеджеру или выберите раздел в меню.",
                 back_kb(manager_row()))]
    hour_ago, day_ago = time.time() - 3600, time.time() - 86400
    if (storage.count_events("ai", hour_ago, chat_id) >= config.AI_LIMIT_PER_USER_HOUR
            or storage.count_events("ai", day_ago) >= config.AI_LIMIT_PER_DAY):
        return [("Ассистент сейчас отдыхает 🙂 Напишите, пожалуйста, менеджеру — он ответит.",
                 back_kb(manager_row()))]
    history = storage.get_history(chat_id)
    stop = threading.Event()

    def keep_typing():
        waited = 0
        while not stop.is_set():
            tg.typing(chat_id)
            stop.wait(4)
            waited += 4
            if waited == 12 and not stop.is_set():
                tg.send_message(chat_id, "⏳ Секунду, готовлю ответ…")
    threading.Thread(target=keep_typing, daemon=True).start()
    try:
        answer = ai.generate(text, history)
    except Exception as e:
        logger.error("Ассистент не ответил: %s", e)
        return [("Извините, ассистент сейчас не может ответить. Напишите менеджеру — он поможет.",
                 back_kb(manager_row()))]
    finally:
        stop.set()
    storage.log_event(chat_id, "ai")
    storage.save_history(chat_id, history + [{"role": "user", "content": text},
                                             {"role": "assistant", "content": answer}])
    return [(html.escape(answer.replace("**", "")), AI_KB)]


# ---------- обработка входящих ----------

def cancel_all(chat_id):
    with _state_lock:
        _callback_wait.discard(chat_id)
    admin.cancel_reply(chat_id)
    admin.client_cancel(chat_id)
    extras._review_wait.pop(chat_id, None)
    if contract.is_filling(chat_id):
        return contract.cancel(chat_id)
    if order_form.is_filling(chat_id):
        return order_form.cancel(chat_id)
    return [("Отменил. Чем ещё помочь? Кнопки — внизу экрана 👇", REMOVE_KB)]


def on_command(chat_id, user, cmd):
    if cmd == "/start":
        admin.cancel_reply(chat_id)
        channel.cancel(chat_id)
        if manager_mode(chat_id):
            to_manager(chat_id, user)
        elif staff(chat_id):
            send_welcome(chat_id, user, ui.CLIENT_PREVIEW_KB)
        else:
            send_welcome(chat_id, user)
        return []
    if cmd == "/manager" and staff(chat_id):
        to_manager(chat_id, user)
        return []
    if manager_mode(chat_id) and cmd in ("/order", "/date", "/numbers", "/callme", "/ask", "/oasis",
                                          "/video", "/contact", "/partnership"):
        return [("Это раздел для клиентов. Чтобы посмотреть его, нажмите «👀 Как видит клиент».", None)]
    if cmd == "/cancel":
        channel.cancel(chat_id)
        crm.cancel(chat_id)
        return cancel_all(chat_id)
    if cmd == "/help":
        return help_screen(chat_id)
    if cmd == "/contract":
        return contract.start_manager(chat_id) if manager_mode(chat_id) else contract.start(chat_id, user)
    if cmd == "/order":
        return order_form.start(chat_id, user)
    if cmd == "/callme":
        return callme_start(chat_id)
    if cmd == "/date":
        return extras.date_check_start()
    if cmd == "/numbers":
        return [ui.numbers_screen()]
    if cmd == "/video":
        return video_screen()
    if cmd == "/contact":
        return contact_screen()
    if cmd == "/partnership":
        return partnership_screen()
    if cmd in ("/ask", "/oasis"):
        return ask_screen()
    if cmd == "/privacy":
        return privacy_screen()
    if cmd == "/forget":
        return [("Удалить ваши данные из бота (незаконченную заявку, историю вопросов ассистенту, "
                 "контактные данные в заявках)? Это нельзя отменить.",
                 {"inline_keyboard": [[{"text": "🗑 Да, удалить", "callback_data": "forget_yes"},
                                       {"text": "Нет", "callback_data": "main_menu"}]]})]
    if cmd == "/myid":
        return [(f"Ваш Telegram ID: <code>{chat_id}</code>", None)]
    if staff(chat_id):
        if cmd == "/admin":
            return [admin.menu_screen()]
        if cmd == "/orders":
            return [admin.list_screen("new", 0)]
        if cmd == "/stats":
            return [admin.stats_screen()]
        if cmd == "/post":
            return [channel.start(chat_id)]
        if cmd == "/status":
            return [admin.status_screen()]
        if cmd == "/calendar":
            return [admin.calendar_screen()]
        if cmd == "/settings":
            return [admin.settings_screen()]
        if cmd == "/export":
            extras.export_orders(chat_id)
            return []
        if cmd == "/sources":
            return [sources.status_screen()]
    return help_screen(chat_id)


TEXT_SHORTCUTS = {"меню": "main_menu", "главное меню": "main_menu", "start": "main_menu",
                  "заказать": "order", "заказ": "order", "заказать шоу": "order",
                  "контакты": "contact", "видео": "numbers", "номера": "numbers", "дата": "date"}


def on_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]
    user = msg.get("from", {})
    if tg.split_mode() and tg.current() == "admin" and not admin.is_admin(chat_id):
        tg.send_message(chat_id, "Это служебный бот шоу-балета Oasis Dance. Чтобы заказать шоу, "
                                 f"откройте @{config.BOT_USERNAME}.")
        return
    storage.touch_user(user)

    # Администратор готовит пост в канал (принимаем и фото, и видео)
    if staff(chat_id) and channel.active(chat_id) and channel.on_message(chat_id, msg):
        return
    # Администратор переслал пост — готовим черновик для канала
    if (staff(chat_id) and msg.get("forward_origin") and not admin.awaiting_reply(chat_id)
            and sources.from_forward(chat_id, msg)):
        return

    # Геолокация площадки
    if msg.get("location"):
        res = order_form.process_location(chat_id, msg["location"])
        render(chat_id, res or [("Спасибо! Геолокация пригодится в заявке — нажмите «🎭 Заказать шоу».", None)])
        return

    # Номер, отправленный кнопкой
    if msg.get("contact"):
        contact = dict(msg["contact"])
        if contact.get("user_id") != user.get("id"):
            contact["phone_number"] = f'{contact.get("phone_number", "")} (номер другого человека)'
        res = order_form.process_contact(chat_id, contact)
        if res is None and waiting_callback(chat_id):
            res = callme_finish(chat_id, user, contact["phone_number"], contact.get("first_name"))
        if res is None:
            res = [("Спасибо! Чтобы менеджер перезвонил, нажмите «Перезвоните мне».", main_keyboard(chat_id))]
        render(chat_id, res)
        return

    text = (msg.get("text") or "").strip()
    if not text:
        render(chat_id, [("Я понимаю текстовые сообщения 🙂 Выберите раздел:", main_keyboard(chat_id))])
        return
    logger.info("Сообщение от %s (%s симв.)", chat_id, len(text))

    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start" and len(text.split()) > 1:
            payload = text.split()[1][:20]
            if payload.startswith("o_") and staff(chat_id) and payload[2:].isdigit():
                res = admin.handle_callback(chat_id, None, f"adm_open_{payload[2:]}_work")
                if res:
                    tg.send_message(chat_id, *res)
                return
            storage.log_event(chat_id, "src_channel" if payload.startswith("ch") else "src_" + payload)
            target = {"ch_order": "order", "order": "order", "date": "date", "numbers": "numbers",
                      "contract": "contract"}.get(payload)
            if target:
                tg.send_message(chat_id, "👋 Здравствуйте! Это бот шоу-балета Oasis Dance.", ui.MAIN_REPLY_KB)
                render(chat_id, on_callback_data(chat_id, user, target))
                return
        render(chat_id, on_command(chat_id, user, cmd))
        return

    # Администратор пишет ответ клиенту
    if staff(chat_id) and admin.awaiting_reply(chat_id):
        admin.send_to_client(chat_id, text)
        return
    # Клиент отвечает менеджеру
    if admin.client_awaiting(chat_id):
        if admin.forward_client_reply(chat_id, text):
            render(chat_id, [("✅ Передали менеджеру. Он ответит здесь же.", back_kb())])
        else:
            render(chat_id, [("⚠️ Не удалось передать сообщение. Напишите менеджеру напрямую.",
                              back_kb(manager_row()))])
        return
    # Администратор: переключение режимов и меню менеджера (клиентский интерфейс сюда не попадает)
    if staff(chat_id):
        if text == ui.ABTN_TO_CLIENT and not tg.split_mode():
            to_client_preview(chat_id, user)
            return
        if text == ui.BTN_TO_MANAGER:
            to_manager(chat_id, user)
            return
        if manager_mode(chat_id):
            if text in ui.ADMIN_BUTTONS:
                crm.cancel(chat_id)
                manager_button(chat_id, text, user)
            elif contract.is_filling(chat_id):
                render(chat_id, contract.process_text(chat_id, text) or [])  # договор: реквизиты и условия
            elif crm.awaiting(chat_id):
                crm.process_input(chat_id, text)  # заметка или сумма к заявке
            else:
                tg.send_message(chat_id, *crm.search_screen(text))  # любой текст — поиск по заявкам
            return

    # Кнопки нижнего меню работают всегда (незаконченная заявка сохраняется)
    if text in ui.MENU_BUTTONS:
        with _state_lock:
            _callback_wait.discard(chat_id)
        extras._review_wait.pop(chat_id, None)
        render(chat_id, on_callback_data(chat_id, user, ui.MENU_BUTTONS[text]))
        return
    # Клиент пишет отзыв после выступления
    if extras.review_waiting(chat_id):
        res = extras.review_text(chat_id, text)
        if res:
            render(chat_id, res)
            return
    # Реквизиты для договора
    if contract.is_filling(chat_id):
        res = contract.process_text(chat_id, text)
        if res:
            render(chat_id, res)
            return
    # Заполнение заявки
    if order_form.is_filling(chat_id):
        res = order_form.process_text(chat_id, text)
        if res:
            render(chat_id, res)
            return
    # Ждём номер для обратного звонка
    if waiting_callback(chat_id):
        if text == order_form.BTN_CANCEL or text.lower() in ("отмена", "отменить"):
            render(chat_id, cancel_all(chat_id))
            return
        phone = order_form._parse_phone(text)
        if phone:
            render(chat_id, callme_finish(chat_id, user, phone))
        else:
            render(chat_id, [("⚠️ Не похоже на номер. Нажмите «Отправить номер» или напишите номер, "
                              "например +7 900 123-45-67. Отмена — /cancel", None)])
        return

    key = TEXT_SHORTCUTS.get(text.lower())
    if key:
        render(chat_id, on_callback_data(chat_id, user, key))
        return
    render(chat_id, ai_answer(chat_id, text))


def on_callback_data(chat_id, user, data):
    """Кнопки клиента. Возвращает список сообщений."""
    if data == "main_menu":
        return start_screen(chat_id, user)
    if data == "order":
        return order_form.start(chat_id, user)
    if data == "contract":
        return contract.start(chat_id, user)
    if data == "callme":
        return callme_start(chat_id)
    if data == "ask":
        return ask_screen()
    if data in ("video", "numbers"):
        return [ui.numbers_screen()]
    if data.startswith("num_"):
        return [ui.number_card(data[4:])]
    if data.startswith("want_"):
        n = ui.number_by_id(data[5:])
        return order_form.start(chat_id, user, preset={"wish": n["title"]} if n else None)
    if data == "date":
        return extras.date_check_start()
    if data.startswith("dc_"):
        return extras.date_check_callback(chat_id, user, data) or start_screen(chat_id, user)
    if data.startswith("rv_"):
        return extras.review_skip(chat_id) if data == "rv_skip" else extras.review_callback(chat_id, data)
    if data in QUICK_QUESTIONS:
        return ai_answer(chat_id, QUICK_QUESTIONS[data])
    if data == "more":
        return more_screen(chat_id)
    if data == "help":
        return help_screen(chat_id)
    if data == "privacy":
        return privacy_screen()
    if data == "contact":
        return contact_screen()
    if data == "partnership":
        return partnership_screen()
    if data == "forget_yes":
        storage.forget_user(chat_id)
        return [("🗑 Ваши данные удалены. Если захотите вернуться — нажмите /start.", None)]
    return start_screen(chat_id, user)


def on_callback(cq):
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    data = cq.get("data") or ""
    user = cq.get("from", {})
    if not chat_id or (msg.get("chat") or {}).get("type") != "private" or chat_id != user.get("id"):
        tg.answer_callback(cq["id"])
        return
    if tg.split_mode() and tg.current() == "admin" and not admin.is_admin(chat_id):
        tg.answer_callback(cq["id"])
        return
    storage.touch_user(user)

    if data.startswith(("adm_", "crm_")):
        if not staff(chat_id):
            tg.answer_callback(cq["id"], "Недоступно")
            return
        tg.answer_callback(cq["id"])
        res = admin.handle_callback(chat_id, message_id, data)
        if res:
            tg.edit_message(chat_id, message_id, *res)
        return

    if data.startswith("ch_"):
        if not staff(chat_id):
            tg.answer_callback(cq["id"], "Недоступно")
            return
        tg.answer_callback(cq["id"])
        res = channel.handle_callback(chat_id, data)
        if res:
            tg.edit_message(chat_id, message_id, *res)
        return

    if data.startswith(("dr_", "src_")):
        if not staff(chat_id):
            tg.answer_callback(cq["id"], "Недоступно")
            return
        if data == "dr_noop":
            tg.answer_callback(cq["id"])
            return
        tg.answer_callback(cq["id"], "Готовлю…" if data.startswith(("dr_regen", "src_bf", "src_check")) else None)
        note = sources.handle_callback(chat_id, message_id, data)
        if note:
            tg.send_message(chat_id, html.escape(note))
        return

    if data.startswith(("ct_", "ctm_")):
        if data.startswith("ctm_") and not staff(chat_id):
            tg.answer_callback(cq["id"], "Недоступно")
            return
        tg.answer_callback(cq["id"])
        keep = data.startswith(("ctm_terms_", "ctm_go_", "ctm_doc_", "ctm_new", "ctm_ord_", "ct_ord_"))
        render(chat_id, contract.handle_callback(chat_id, data, user), None if keep else message_id)
        return

    if data.startswith("cal_my_"):
        tg.answer_callback(cq["id"])
        try:
            order = storage.get_order(int(data[7:]))
        except ValueError:
            order = None
        if order and order["chat_id"] == chat_id:
            admin.send_order_ics(chat_id, order["id"], for_client=True)
        return

    if data.startswith("cli_rep_"):
        tg.answer_callback(cq["id"])
        try:
            ok = admin.client_start_reply(chat_id, int(data[8:]))
        except ValueError:
            ok = False
        tg.send_message(chat_id, "✍️ Напишите ответ менеджеру одним сообщением. Отмена — /cancel"
                        if ok else "Эта переписка уже недоступна. Напишите менеджеру напрямую.")
        return

    tg.answer_callback(cq["id"])
    if data.startswith("of_"):
        render(chat_id, order_form.handle_callback(chat_id, data, user), message_id)
        return
    if data == "order" and order_form.is_filling(chat_id):
        render(chat_id, order_form.start(chat_id, user), message_id)
        return
    # Разделы меню открываем на месте текущего сообщения, чтобы не засорять чат
    # «!» в конце — открыть раздел новым сообщением (например, из ответа ассистента, чтобы ответ не пропал)
    keep = data.endswith("!") or data.startswith(("q_", "callme", "rv_"))
    data = data.rstrip("!")
    render(chat_id, on_callback_data(chat_id, user, data), None if keep else message_id)


# ---------- профиль бота в Telegram ----------

USER_COMMANDS = [
    ("start", "🏠 Главное меню"), ("order", "🎭 Заказать шоу"), ("date", "📅 Свободна ли дата?"),
    ("numbers", "💃 Номера и видео"), ("callme", "📞 Перезвоните мне"), ("help", "❓ Помощь и контакты"),
]
MANAGER_COMMANDS = [
    ("start", "🧑‍💼 Меню менеджера"), ("orders", "📥 Новые заявки"), ("calendar", "📅 Календарь"),
    ("post", "📢 Пост в канал"), ("stats", "📊 Статистика"), ("settings", "⚙️ Настройки"),
]
ADMIN_COMMANDS = MANAGER_COMMANDS + [("manager", "🔁 Вернуться в меню менеджера")]
DESCRIPTION = ("Шоу-балет Oasis Dance — шоу-балет премиум-класса для свадеб, корпоративов и праздников.\n\n"
               "Здесь можно оставить заявку на выступление за минуту, попросить перезвонить "
               "или задать вопрос ассистенту.")
SHORT_DESCRIPTION = "Шоу-балет Oasis Dance: заявка на выступление за минуту 💃"


ADMIN_BOT_DESCRIPTION = ("Служебный бот шоу-балета Oasis Dance для менеджера: заявки, календарь выступлений, "
                         "посты в канал. Клиентам — в основного бота.")


def setup_profile():
    def cmds(lst):
        return [{"command": c, "description": d} for c, d in lst]
    with tg.via("client"):
        tg.call("setMyCommands", {"commands": cmds(USER_COMMANDS), "scope": {"type": "all_private_chats"}})
        for admin_id in config.ADMIN_CHAT_IDS:
            if tg.split_mode():  # у менеджера свой бот — здесь он видит меню клиента
                tg.call("deleteMyCommands", {"scope": {"type": "chat", "chat_id": admin_id}})
            else:
                tg.call("setMyCommands", {"commands": cmds(ADMIN_COMMANDS),
                                          "scope": {"type": "chat", "chat_id": admin_id}})
        _setup_descriptions()
    if tg.split_mode():
        with tg.via("admin"):
            tg.call("setMyCommands", {"commands": cmds(MANAGER_COMMANDS), "scope": {"type": "all_private_chats"}})
            cur = tg.call("getMyDescription") or {}
            if (cur.get("result") or {}).get("description") != ADMIN_BOT_DESCRIPTION:
                tg.call("setMyDescription", {"description": ADMIN_BOT_DESCRIPTION})


def _setup_descriptions():
    cur = tg.call("getMyDescription") or {}
    if (cur.get("result") or {}).get("description") != DESCRIPTION:
        tg.call("setMyDescription", {"description": DESCRIPTION})
    cur = tg.call("getMyShortDescription") or {}
    if (cur.get("result") or {}).get("short_description") != SHORT_DESCRIPTION:
        tg.call("setMyShortDescription", {"short_description": SHORT_DESCRIPTION})


# ---------- запуск ----------

_chat_locks = defaultdict(threading.Lock)


def _chat_of(upd):
    if "callback_query" in upd:
        return ((upd["callback_query"].get("message") or {}).get("chat") or {}).get("id")
    return (upd.get("message") or {}).get("chat", {}).get("id")


def handle_update(upd, bot="client"):
    # Сообщения одного чата обрабатываем по очереди, разных чатов — параллельно
    with tg.via(bot), _chat_locks[(bot, _chat_of(upd))]:
        try:
            if "callback_query" in upd:
                on_callback(upd["callback_query"])
            elif "message" in upd:
                on_message(upd["message"])
        except Exception:
            logger.error("Ошибка обработки обновления:\n%s", traceback.format_exc())


_last_poll = {"client": time.time()}
WATCHDOG_SEC = 300


def watchdog():
    while True:
        time.sleep(30)
        for bot, ts in list(_last_poll.items()):
            if time.time() - ts > WATCHDOG_SEC:
                logger.error("Приём сообщений (%s) не отвечает %s сек — перезапуск", bot, WATCHDOG_SEC)
                os._exit(1)  # systemd (Restart=always) поднимет бота заново


def background():
    next_sources = time.time() + 60  # первая проверка соцсетей через минуту после запуска
    while True:
        try:
            admin.check_abandoned()
            extras.morning_digest()
            crm.check_sla()
            crm.check_reminders()
        except Exception:
            logger.error("Ошибка фоновой проверки:\n%s", traceback.format_exc())
        if time.time() >= next_sources:
            next_sources = time.time() + config.SOURCE_CHECK_MINUTES * 60
            try:
                sources.check_all()
            except Exception:
                logger.error("Ошибка проверки соцсетей:\n%s", traceback.format_exc())
        time.sleep(60)


def poll(bot, pool, ack_pool):
    """Приём обновлений одного бота (клиентского или бота менеджера)."""
    offset = None
    while True:
        try:
            params = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            _last_poll[bot] = time.time()
            with tg.via(bot):
                resp = tg.call("getUpdates", params, timeout=40)
            if not resp or not resp.get("ok"):
                if resp and resp.get("error_code") == 409:
                    logger.error("Конфликт 409 (%s): бот запущен ещё где-то (например, в Replit).", bot)
                time.sleep(5)
                continue
            for upd in resp["result"]:
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    ack_pool.submit(_ack, bot, upd["callback_query"]["id"])
                pool.submit(handle_update, upd, bot)
        except Exception:
            logger.error("Ошибка цикла (%s):\n%s", bot, traceback.format_exc())
            time.sleep(5)


def _ack(bot, callback_id):
    with tg.via(bot):
        tg.answer_callback(callback_id)


def run():
    if not config.TELEGRAM_BOT_TOKEN:
        logger.error("Не задан TELEGRAM_BOT_TOKEN в файле .env")
        sys.exit(1)
    me = tg.call("getMe")
    if not (me and me.get("ok")):
        logger.error("Не удалось подключиться к Telegram (проверьте токен и интернет на сервере)")
        sys.exit(1)
    config.BOT_USERNAME = me["result"]["username"]
    if tg.split_mode():
        with tg.via("admin"):
            me_admin = tg.call("getMe")
        if me_admin and me_admin.get("ok"):
            config.ADMIN_BOT_USERNAME = me_admin["result"]["username"]
        else:
            logger.error("Токен бота менеджера (ADMIN_BOT_TOKEN) не работает — меню менеджера будет в общем боте")
            config.ADMIN_BOT_TOKEN = ""
            tg._TOKENS["admin"] = config.TELEGRAM_BOT_TOKEN

    imported = storage.migrate_jsonl(os.path.join(config.DATA_DIR, "orders.jsonl"))
    if imported:
        logger.info("Перенесено заявок из прошлой версии: %s", imported)
    logger.info("Бот @%s запущен%s. ИИ-ассистент: %s. Администраторы: %s", config.BOT_USERNAME,
                f", бот менеджера @{config.ADMIN_BOT_USERNAME}" if tg.split_mode() else "",
                "включён" if ai.is_available() else "выключен", config.ADMIN_CHAT_IDS or "не заданы")
    bots = ["client"] + (["admin"] if tg.split_mode() else [])
    for bot in bots:
        with tg.via(bot):
            tg.call("deleteWebhook", {"drop_pending_updates": False})
    try:
        setup_profile()
    except Exception:
        logger.error("Не удалось обновить профиль бота:\n%s", traceback.format_exc())
    threading.Thread(target=background, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    calendar_ics.start_server()

    pool = ThreadPoolExecutor(max_workers=16)
    ack_pool = ThreadPoolExecutor(max_workers=4)  # мгновенно убирает «часики» на кнопках
    if "admin" in bots:
        threading.Thread(target=poll, args=("admin", pool, ack_pool), daemon=True).start()
    try:
        poll("client", pool, ack_pool)
    except KeyboardInterrupt:
        logger.info("Остановлено")


if __name__ == "__main__":
    run()
