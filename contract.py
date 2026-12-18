"""
Договор с заказчиком-организацией или ИП.

Клиент заполняет в боте реквизиты, дату и место выступления, менеджер вписывает цену и условия,
бот собирает договор Word из шаблона assets/contract_template.docx (типовой договор Oasis Dance)
и по кнопке отправляет его клиенту.

Функции возвращают список сообщений [(текст, клавиатура), ...] — их отправляет bot.py.
"""
import html
import io
import json
import logging
import os
import re
import time
import zipfile
from datetime import date, datetime, timedelta

import config
import storage
import tg

logger = logging.getLogger(__name__)

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "contract_template.docx")
BLANK = "____________"
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря"]

ORG, IP, PERSON = "Организация (ООО, АО и др.)", "Индивидуальный предприниматель", "Частное лицо"
REST_TERMS = ["не позднее чем за 1 рабочий день до Мероприятия", "в день Мероприятия до начала выступления"]
DEFAULT_STAGE = "размер по согласованию"

# Шаги: ключ → (подпись в сводке, вопрос, варианты-кнопки, можно пропустить)
STEPS = {
    "ctype": ("Заказчик", "Кто заключает договор?", [ORG, IP, PERSON], False),
    "inn": ("ИНН", "Напишите <b>ИНН</b> {who}.", [], False),
    "name": ("Наименование", "{name_q}", [], False),
    "kpp": ("КПП", "Напишите <b>КПП</b> (9 цифр).", [], True),
    "ogrn": ("ОГРН", "Напишите <b>{ogrn_word}</b> ({ogrn_len} цифр).", [], True),
    "address": ("Адрес", "Напишите <b>юридический адрес</b> с индексом.", [], False),
    "signer": ("Подписант", "Кто подписывает договор? Напишите должность и ФИО <b>в родительном падеже</b> "
                            "(кого?).\nНапример: <i>Генерального директора Иванова Ивана Ивановича</i>", [], False),
    "basis": ("Основание", "На основании чего действует подписант? Выберите или напишите, например "
                           "<i>Доверенности № 5 от 01.12.2026</i>.", ["Устава", "Доверенности"], False),
    "bank": ("Банк", "Пришлите <b>банковские реквизиты</b> одним сообщением: расчётный счёт, БИК, "
                     "название банка, корр. счёт. Можно скопировать из карточки организации.", [], True),
    "email": ("E-mail", "Напишите <b>e-mail</b> для документов.", [], True),
    "contact": ("Контактное лицо", "Кто будет на связи в день мероприятия? Напишите <b>имя и телефон</b>.\n"
                                   "Например: <i>Анна, +7 900 123-45-67</i>", [], False),
    "event_date": ("Дата", "📅 Выберите <b>дату мероприятия</b>.", [], False),
    "place": ("Место", "📍 Где пройдёт мероприятие? Напишите <b>адрес и зал</b>.", [], False),
    "time": ("Начало", "⏰ Во сколько <b>начало выступления</b>? Выберите или напишите, например 19:30.",
             ["17:00", "18:00", "19:00", "20:00", "21:00", "22:00"], False),
    # Условия — заполняет менеджер
    "price": ("Цена", "💰 Цена выступления в рублях, например <i>63600</i>.", [], False),
    "program": ("Программа", "💃 Программа: номера, длительность, количество артистов. "
                             "Каждый номер — с новой строки.", [], False),
    "arrival": ("Прибытие", "🚗 Когда артисты приезжают на площадку? Выберите или напишите время.",
                ["За 30 минут до начала", "За 1 час до начала"], False),
    "wait_rate": ("Ожидание", "⏳ Ставка за ожидание (каждые полные 15 минут сверх допустимых), руб.",
                  ["3 000", "5 000", "6 000"], False),
    "rest_term": ("Остаток", "📆 Когда заказчик платит вторые 50 %?",
                  ["За 1 рабочий день до мероприятия", "В день мероприятия до начала"], False),
    "stage": ("Сцена", "📐 Размер сцены (площадки), например <i>не менее 4 × 3 м</i>. "
                       "Или нажмите «Пропустить» — будет «по согласованию».", [], True),
    "extra": ("Дополнительно", "✍️ Что-то ещё в Заявку (транспорт за город, особые условия)? "
                               "Или «Пропустить».", [], True),
}
CLIENT_ORG = ["ctype", "inn", "name", "kpp", "ogrn", "address", "signer", "basis", "bank", "email",
              "contact", "event_date", "place", "time"]
CLIENT_IP = ["ctype", "inn", "name", "ogrn", "address", "bank", "email", "contact", "event_date", "place", "time"]
TERMS = ["price", "program", "arrival", "wait_rate", "rest_term", "stage", "extra"]
MENU_KB = {"inline_keyboard": [[{"text": "🏠 Главное меню", "callback_data": "main_menu"}]]}


# ---------- состояние ----------

def _get(chat_id):
    return storage.get_cform(chat_id)


def _save(chat_id, form):
    storage.save_cform(chat_id, form)


def is_filling(chat_id) -> bool:
    return bool(_get(chat_id))


def cancel(chat_id):
    storage.delete_cform(chat_id)
    return [("Оформление договора отменено. Вернуться к нему можно в разделе «☰ Ещё».", MENU_KB)]


def _p(form):
    return "ct" if form["mode"] == "client" else "ctm"


def _keys_for(form):
    t = form["data"].get("ctype")
    base = CLIENT_IP if t == IP else CLIENT_ORG
    if form["mode"] == "client":
        keys = base
    elif form["mode"] == "terms":
        keys = TERMS
    else:  # менеджер заполняет всё сам
        keys = base + TERMS
    return keys


def _pending(form):
    """Ключи, которые ещё нужно спросить (уже заполненные из заявки пропускаем)."""
    return [k for k in _keys_for(form) if k not in form["data"]]


# ---------- вопросы ----------

def _question(form, key):
    t = form["data"].get("ctype")
    _, q, _, _ = STEPS[key]
    return q.format(
        who="организации (10 цифр)" if t != IP else "предпринимателя (12 цифр)",
        name_q=("Напишите <b>полное наименование</b> организации, как в документах.\n"
                "Например: <i>Общество с ограниченной ответственностью «Ромашка»</i>") if t != IP else
               "Напишите <b>ФИО предпринимателя</b> полностью, например <i>Иванов Иван Иванович</i>.",
        ogrn_word="ОГРНИП" if t == IP else "ОГРН", ogrn_len=15 if t == IP else 13)


def _options(form, key):
    opts = STEPS[key][2]
    if key == "ctype" and form["mode"] != "client":
        opts = [ORG, IP]
    return opts


def _ask(form, prefix=""):
    pend = _pending(form)
    if not pend:
        return _confirm_screen(form)
    key = pend[0]
    p = _p(form)
    total = len(_keys_for(form))
    done = total - len(pend) + 1
    text = f"{prefix}📄 <b>Договор · шаг {done} из {total}</b>\n\n" + _question(form, key)
    rows = []
    opts = _options(form, key)
    row = []
    for i, o in enumerate(opts):
        row.append({"text": o, "callback_data": f"{p}_opt_{i}"})
        if len(row) == (3 if len(o) <= 6 else 1):
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if key == "event_date" and form["mode"] == "client":
        import order_form
        d = date.today()
        y, m = form.get("cal", (d.year, d.month))
        cal = order_form.calendar_kb(y, m, prefix="ct")["inline_keyboard"][:-1]  # без «В начало»
        rows = cal + rows
    elif key == "event_date":
        text += "\nНапишите дату в виде <i>28.12.2026</i>."
    if STEPS[key][3]:
        rows.append([{"text": "⏭ Пропустить", "callback_data": f"{p}_skip"}])
    nav = []
    if form.get("hist"):
        nav.append({"text": "⬅️ Назад", "callback_data": f"{p}_back"})
    nav.append({"text": "❌ Отменить", "callback_data": f"{p}_cancel"})
    rows.append(nav)
    return [(text, {"inline_keyboard": rows})]


def _val(key, v):
    if key == "bank" and isinstance(v, dict):
        return ", ".join(x for x in (v.get("account"), v.get("bank"), v.get("bik") and "БИК " + v["bik"],
                                     v.get("ks") and "к/с " + v["ks"]) if x) or "—"
    return str(v)


def summary(data: dict, keys) -> str:
    lines = []
    for k in keys:
        if k in data and data[k] not in (None, ""):
            v = _val(k, data[k])
            lines.append(f"<b>{STEPS[k][0]}:</b> {html.escape(v)}")
    return "\n".join(lines)


def _confirm_screen(form):
    p = _p(form)
    keys = _keys_for(form)
    btn = "✅ Отправить менеджеру" if form["mode"] == "client" else "📄 Сформировать договор"
    text = "📄 <b>Проверьте данные для договора</b>\n\n" + summary(form["data"], keys)
    if form["mode"] == "client":
        text += ("\n\n<i>Отправляя данные, вы соглашаетесь на их обработку "
                 f"({html.escape(config.OPERATOR_NAME)}) для подготовки договора. Подробнее: /privacy</i>")
    return [(text, {"inline_keyboard": [[{"text": btn, "callback_data": f"{p}_send"}],
                                        [{"text": "⬅️ Исправить последний ответ", "callback_data": f"{p}_back"}],
                                        [{"text": "❌ Отменить", "callback_data": f"{p}_cancel"}]]})]


# ---------- запуск ----------

def _latest_order(chat_id, order_id=None):
    if order_id:
        o = storage.get_order(order_id)
        return o if o and (o["chat_id"] == chat_id or chat_id is None) else None
    rows = storage._q("SELECT id FROM orders WHERE chat_id=? AND kind='form' AND status IN ('new','work') "
                      "ORDER BY id DESC LIMIT 1", (chat_id,))
    return storage.get_order(rows[0]["id"]) if rows else None


def _prefill_from_order(form, order):
    d = order["data"] or {}
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", d.get("event_date") or ""):
        form["data"]["event_date"] = d["event_date"]
    if d.get("event_location"):
        form["data"]["place"] = d["event_location"]
    if re.fullmatch(r"\d{1,2}:\d{2}", d.get("event_time") or ""):
        form["data"]["time"] = d["event_time"]
    if d.get("contact_phone") and "Telegram" not in d["contact_phone"]:
        name = d.get("contact_name") or ""
        form["data"]["contact"] = ", ".join(x for x in (name, d["contact_phone"]) if x)
    form["order_id"] = order["id"]
    form["event"] = d.get("event_type")


def start(chat_id, user: dict, order_id=None):
    """Клиент начинает заполнять реквизиты для договора."""
    old = _get(chat_id)
    if old and old["mode"] == "client" and old.get("hist"):
        return [("У вас есть незаконченные данные для договора. Продолжим?", {"inline_keyboard": [
            [{"text": "✏️ Продолжить", "callback_data": "ct_continue"}],
            [{"text": "🔄 Начать заново", "callback_data": "ct_restart"}],
            [{"text": "❌ Отменить", "callback_data": "ct_cancel"}]]})]
    form = {"mode": "client", "data": {}, "hist": [], "order_id": None,
            "user": {k: user.get(k) for k in ("id", "username", "first_name", "last_name")}}
    order = _latest_order(chat_id, order_id)
    intro = ("📄 <b>Договор на выступление</b>\nЗаполните реквизиты — менеджер впишет цену и условия "
             "и пришлёт готовый договор сюда, в чат. Это займёт 3–5 минут; карточка организации под рукой "
             "ускорит дело.\n")
    if order:
        _prefill_from_order(form, order)
        intro += f"Дату и место возьму из заявки №{order['id']}.\n"
    _save(chat_id, form)
    return _ask(form, intro + "\n")


def start_manager(chat_id, order_id=None):
    """Менеджер сам заполняет договор целиком (например, реквизиты прислали почтой)."""
    form = {"mode": "manager", "data": {}, "hist": [], "order_id": None, "user": {}}
    intro = "📄 <b>Новый договор</b>\nЗаполните реквизиты заказчика и условия — пришлю готовый файл Word.\n"
    if order_id:
        order = storage.get_order(order_id)
        if order:
            _prefill_from_order(form, order)
            intro += f"Дату, место и контакт взял из заявки №{order_id}.\n"
    _save(chat_id, form)
    return _ask(form, intro + "\n")


def start_terms(chat_id, cid):
    c = storage.get_contract(cid)
    if not c:
        return [("Договор не найден.", None)]
    form = {"mode": "terms", "cid": cid, "data": {k: v for k, v in c["data"].items() if k not in TERMS},
            "hist": []}
    _save(chat_id, form)
    return _ask(form, f"📄 <b>Условия договора № {number(cid)}</b>\n"
                      f"Заказчик: {html.escape(form['data'].get('name', ''))}\n\n")


# ---------- ответы ----------

def _digits(t):
    return re.sub(r"\D", "", t)


def parse_bank(text: str) -> dict:
    nums = re.findall(r"\d{9,20}", text.replace(" ", ""))
    res = {}
    for n in nums:
        if len(n) == 20 and n.startswith("301"):
            res.setdefault("ks", n)
        elif len(n) == 20:
            res.setdefault("account", n)
        elif len(n) == 9 and n.startswith("04"):
            res.setdefault("bik", n)
    name = re.sub(r"(?i)(р/с|р\.с\.|расч[её]тный сч[её]т|к/с|корр?\.? ?сч[её]т|корреспондентский сч[её]т|"
                  r"\bбик\b|\bсч[её]т\b|\bбанк\s*:|наименование банка\s*:?|\bв\s+(?=[А-ЯA-Z«\"]))", " ", text)
    name = re.sub(r"[\d:;№]+", " ", name)
    name = re.sub(r"[\s,.]+", " ", name).strip(" ,.")
    if len(name) >= 3:
        res["bank"] = name[:150]
    return res


def _check(form, key, t):
    """Проверяет ответ. Возвращает (значение, ошибка)."""
    ctype = form["data"].get("ctype")
    if key == "inn":
        n = _digits(t)
        need = 12 if ctype == IP else 10
        return (n, None) if len(n) == need else (None, f"ИНН должен состоять из {need} цифр.")
    if key == "kpp":
        n = _digits(t)
        return (n, None) if len(n) == 9 else (None, "КПП — 9 цифр.")
    if key == "ogrn":
        n = _digits(t)
        need = 15 if ctype == IP else 13
        return (n, None) if len(n) == need else (None, f"{'ОГРНИП' if ctype == IP else 'ОГРН'} — {need} цифр.")
    if key == "email":
        return (t, None) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", t) else (None, "Не похоже на e-mail.")
    if key == "bank":
        b = parse_bank(t)
        return (b, None) if b.get("account") else (None, "Не нашёл расчётный счёт (20 цифр). "
                                                         "Пришлите реквизиты ещё раз или нажмите «Пропустить».")
    if key == "contact":
        return (t, None) if len(_digits(t)) >= 10 else (None, "Добавьте, пожалуйста, телефон.")
    if key == "event_date":
        try:
            d = datetime.strptime(t.strip(), "%d.%m.%Y").date()
        except ValueError:
            return None, "Напишите дату в виде 28.12.2026."
        return (d.strftime("%d.%m.%Y"), None) if d >= date.today() else (None, "Эта дата уже прошла.")
    if key == "time":
        m = re.fullmatch(r"(\d{1,2})[:.\s](\d{2})", t.strip())
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            return f"{int(m.group(1)):02d}:{m.group(2)}", None
        return None, "Напишите время в виде 19:30."
    if key in ("price", "wait_rate"):
        n = _digits(t.split(",")[0].split(".")[0])
        return (int(n), None) if n and int(n) > 0 else (None, "Напишите сумму цифрами, например 63600.")
    if key in ("name", "address", "signer", "basis", "place", "program", "arrival", "stage", "extra"):
        return (t[:600], None) if len(t) >= 2 else (None, "Слишком коротко.")
    return t[:300], None


def _store(chat_id, form, key, value, prefix="✅ Принято.\n\n"):
    form["data"][key] = value
    form.setdefault("hist", []).append(key)
    _save(chat_id, form)
    if key == "ctype" and value == PERSON:
        return _person(chat_id, form)
    return _ask(form, prefix)


def process_text(chat_id, text: str):
    form = _get(chat_id)
    if not form:
        return None
    t = text.strip()
    if t.lower() in ("отмена", "отменить", "/cancel"):
        return cancel(chat_id)
    pend = _pending(form)
    if not pend:
        return _confirm_screen(form)
    key = pend[0]
    if key in ("ctype", "rest_term"):
        return [("Выберите вариант кнопкой 👇", None)] + _ask(form)
    value, err = _check(form, key, t)
    if err:
        return [("⚠️ " + err, None)] + _ask(form)
    return _store(chat_id, form, key, value)


def go_back(chat_id, form):
    if not form.get("hist"):
        return _ask(form)
    key = form["hist"].pop()
    form["data"].pop(key, None)
    if key == "ctype":
        for k in list(form["data"]):
            if k in STEPS and k not in ("event_date", "place", "time", "contact"):
                form["data"].pop(k, None)
    _save(chat_id, form)
    return _ask(form)


def handle_callback(chat_id, data: str, user: dict):
    """Кнопки ct_* (клиент) и ctm_* (менеджер)."""
    if data == "ct_start":
        return start(chat_id, user)
    if data.startswith("ct_ord_"):
        return start(chat_id, user, int(data[7:]))
    if data == "ctm_new":
        return start_manager(chat_id)
    if data.startswith("ctm_ord_"):
        return start_manager(chat_id, int(data[8:]))
    if data.startswith("ctm_terms_"):
        return start_terms(chat_id, int(data[10:]))
    if data.startswith("ctm_go_"):
        return send_to_client(chat_id, int(data[7:]))
    if data.startswith("ctm_doc_"):
        return resend_doc(chat_id, int(data[8:]))
    if data == "ct_restart":
        storage.delete_cform(chat_id)
        return start(chat_id, user)

    form = _get(chat_id)
    if data.endswith("_cancel"):
        return cancel(chat_id)
    if not form:
        if data.endswith("_send"):
            return [("Эти данные уже отправлены ✅", MENU_KB)]
        return [("Оформление договора уже закрыто. Начать заново — «☰ Ещё» → «📄 Договор».", MENU_KB)]
    if data == "ct_continue":
        return _ask(form, "📝 Продолжаем.\n\n")
    if data.endswith("_back"):
        return go_back(chat_id, form)
    if data.endswith("_send"):
        return _finish(chat_id, form)
    pend = _pending(form)
    if not pend:
        return _confirm_screen(form)
    key = pend[0]
    if "_opt_" in data:
        opts = _options(form, key)
        try:
            value = opts[int(data.rsplit("_", 1)[1])]
        except (ValueError, IndexError):
            return _ask(form)
        if key == "wait_rate":
            value = int(_digits(value))
        if key == "rest_term":
            value = REST_TERMS[opts.index(value)]
        return _store(chat_id, form, key, value)
    if data.endswith("_skip") and STEPS[key][3]:
        return _store(chat_id, form, key, "")
    if data.startswith("ct_day_") and key == "event_date":
        d = datetime.strptime(data[7:], "%Y-%m-%d").date()
        return _store(chat_id, form, key, d.strftime("%d.%m.%Y"))
    if data.startswith("ct_cal_"):
        y, m = data[7:].split("-")
        form["cal"] = (int(y), int(m))
        _save(chat_id, form)
        return _ask(form)
    return _ask(form)


def _person(chat_id, form):
    """Частному лицу договор готовит менеджер сам: передаём запрос."""
    storage.delete_cform(chat_id)
    u = form.get("user") or {}
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "Клиент"
    link = f'<a href="tg://user?id={chat_id}">{html.escape(name)}</a>'
    if u.get("username"):
        link += f" (@{html.escape(u['username'])})"
    note = f"\nЗаявка №{form['order_id']}" if form.get("order_id") else ""
    with tg.via("admin"):
        for admin_id in config.ADMIN_CHAT_IDS:
            tg.send_message(admin_id, f"📄 <b>Нужен договор для частного лица</b>\nКлиент: {link}{note}\n\n"
                                      "Свяжитесь с клиентом и подготовьте договор.")
    return [("Спасибо! Для частных заказчиков договор подготовит менеджер — мы уже передали ему запрос, "
             "он свяжется с вами здесь или по телефону.", MENU_KB)]


def _finish(chat_id, form):
    keys = _keys_for(form)
    if _pending(form):
        return _ask(form)
    d = {k: form["data"].get(k) for k in keys if k in form["data"]}
    if form.get("event"):
        d["event"] = form["event"]
    if form["mode"] == "client":
        if storage.too_many_submits(chat_id):
            return [("Вы уже отправили несколько запросов — менеджер с вами свяжется.", MENU_KB)]
        storage.log_event(chat_id, "contract")
        cid = storage.add_contract(chat_id, form.get("order_id"), d, "filled")
        storage.delete_cform(chat_id)
        sent = _notify_filled(cid)
        text = ("✅ <b>Данные для договора отправлены!</b>\n\nМенеджер впишет цену и условия и пришлёт "
                "готовый договор сюда, в чат.")
        if not sent:
            text += f"\n\nЕсли хотите ускорить — напишите менеджеру: @{config.MANAGER_USERNAME}"
        return [(text, MENU_KB)]
    if form["mode"] == "terms":
        c = storage.get_contract(form["cid"])
        if not c:
            storage.delete_cform(chat_id)
            return [("Договор не найден.", None)]
        merged = dict(c["data"])
        merged.update({k: form["data"].get(k) for k in TERMS})
        storage.update_contract(c["id"], data=merged, status="ready")
        storage.delete_cform(chat_id)
        return _deliver_to_manager(chat_id, c["id"])
    cid = storage.add_contract(None, form.get("order_id"), d, "ready")
    storage.delete_cform(chat_id)
    return _deliver_to_manager(chat_id, cid)


def _notify_filled(cid) -> bool:
    c = storage.get_contract(cid)
    if not c or not config.ADMIN_CHAT_IDS:
        return False
    d = c["data"]
    text = (f"📄 <b>Клиент заполнил данные для договора № {number(cid)}</b>"
            + (f" (заявка №{c['order_id']})" if c["order_id"] else "") + "\n\n"
            + summary(d, CLIENT_IP if d.get("ctype") == IP else CLIENT_ORG)
            + "\n\nНажмите «Подготовить договор», впишите цену и условия — бот соберёт файл.")
    rows = [[{"text": "📄 Подготовить договор", "callback_data": f"ctm_terms_{cid}"}]]
    if c["order_id"]:
        rows.append([{"text": "📂 Открыть заявку", "callback_data": f"adm_open_{c['order_id']}_work"}])
    ok = False
    with tg.via("admin"):
        for admin_id in config.ADMIN_CHAT_IDS:
            r = tg.send_message(admin_id, text, {"inline_keyboard": rows})
            ok = ok or bool(r and r.get("ok"))
    return ok


def _deliver_to_manager(chat_id, cid):
    c = storage.get_contract(cid)
    data = build_docx(cid, c["data"])
    tg.send_document(chat_id, filename(cid), data,
                     f"📄 Договор № {number(cid)} — проверьте перед отправкой.")
    rows = []
    if c["chat_id"]:
        rows.append([{"text": "✅ Отправить клиенту в бот", "callback_data": f"ctm_go_{cid}"}])
    rows.append([{"text": "✏️ Изменить условия", "callback_data": f"ctm_terms_{cid}"}])
    text = f"Готово! Договор № {number(cid)} — файлом выше."
    if not c["chat_id"]:
        text += " Перешлите его заказчику или отправьте по почте."
    return [(text, {"inline_keyboard": rows})]


def resend_doc(chat_id, cid):
    c = storage.get_contract(cid)
    if not c:
        return [("Договор не найден.", None)]
    tg.send_document(chat_id, filename(cid), build_docx(cid, c["data"]), f"📄 Договор № {number(cid)}")
    return None


def send_to_client(admin_id, cid):
    c = storage.get_contract(cid)
    if not c or not c["chat_id"]:
        return [("Договор не найден или клиент заполнял его не в боте.", None)]
    data = build_docx(cid, c["data"])
    with tg.via("client"):
        r = tg.send_document(c["chat_id"], filename(cid), data,
                             f"📄 Договор № {number(cid)} на выступление шоу-балета Oasis Dance")
        kb = None
        if c["order_id"]:
            kb = {"inline_keyboard": [[{"text": "↩️ Ответить менеджеру", "callback_data": f"cli_rep_{c['order_id']}"}]]}
        tg.send_message(c["chat_id"], "Проверьте договор, подпишите и пришлите скан или фото менеджеру. "
                                      "Если что-то нужно поправить — напишите менеджеру.", kb)
    if r and r.get("ok"):
        storage.update_contract(cid, status="sent")
        return [(f"✅ Договор № {number(cid)} отправлен клиенту.", None)]
    return [("⚠️ Не удалось отправить: клиент, возможно, остановил бота. Перешлите файл сами.", None)]


# ---------- сборка файла ----------

def number(cid) -> str:
    return f"{cid}/{date.today():%y}"


def filename(cid) -> str:
    return f"Договор_{cid}_Oasis_Dance.docx"


def date_words(d: date) -> str:
    return f"«{d.day:02d}» {MONTHS_GEN[d.month - 1]} {d.year} г."


_U = ["", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_UF = ["", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"]
_T = ["десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
      "семнадцать", "восемнадцать", "девятнадцать"]
_D = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто"]
_H = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот"]


def _triad(n, fem=False):
    w = [_H[n // 100]]
    r = n % 100
    if 10 <= r < 20:
        w.append(_T[r - 10])
    else:
        w += [_D[r // 10], (_UF if fem else _U)[r % 10]]
    return [x for x in w if x]


def _form(n, one, few, many):
    n = n % 100
    if 11 <= n <= 19:
        return many
    return {1: one, 2: few, 3: few, 4: few}.get(n % 10, many)


def num_words(n: int) -> str:
    if n == 0:
        return "ноль"
    words = []
    for value, fem, forms in ((n // 1_000_000 % 1000, False, ("миллион", "миллиона", "миллионов")),
                              (n // 1000 % 1000, True, ("тысяча", "тысячи", "тысяч"))):
        if value:
            words += _triad(value, fem) + [_form(value, *forms)]
    words += _triad(n % 1000)
    s = " ".join(words)
    return s[0].upper() + s[1:]


def money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + f" ({num_words(n)}) руб."


def _arrival(d):
    a = d.get("arrival") or ""
    t = d.get("time") or ""
    m = re.fullmatch(r"(\d{2}):(\d{2})", t)
    shift = {"За 30 минут до начала": 30, "За 1 час до начала": 60}.get(a)
    if m and shift:
        dt = datetime(2000, 1, 1, int(m.group(1)), int(m.group(2))) - timedelta(minutes=shift)
        return dt.strftime("%H:%M")
    return a or BLANK


def values(cid, d: dict) -> dict:
    ip = d.get("ctype") == IP
    bank = d.get("bank") if isinstance(d.get("bank"), dict) else {}
    name = d.get("name") or BLANK
    if ip:
        ogrn = f", ОГРНИП {d['ogrn']}" if d.get("ogrn") else ""
        preamble = f"Индивидуальный предприниматель {name}{ogrn} (далее – «Заказчик»)"
        cust_name, innkpp = f"ИП {name}", f"ИНН: {d.get('inn') or BLANK}"
        ogrn_line = f"ОГРНИП: {d.get('ogrn') or BLANK}"
    else:
        signer = d.get("signer") or BLANK
        fem = re.search(r"(вны|чны)\s*$", signer)
        preamble = (f"{name} (далее – «Заказчик»), в лице {signer}, "
                    f"{'действующей' if fem else 'действующего'} на основании {d.get('basis') or BLANK}")
        cust_name = name
        innkpp = f"ИНН / КПП: {d.get('inn') or BLANK} / {d.get('kpp') or BLANK}"
        ogrn_line = f"ОГРН: {d.get('ogrn') or BLANK}"
    contact = d.get("contact") or BLANK
    phone = re.search(r"\+?\d[\d\s()\-]{9,}\d", contact)
    try:
        ev = datetime.strptime(d.get("event_date") or "", "%d.%m.%Y").date()
        ev_text = date_words(ev)
    except ValueError:
        ev_text = d.get("event_date") or BLANK
    price = d.get("price")
    if isinstance(price, int):
        prepay = price // 2
        rest = price - prepay
        price_s, prepay_s, rest_s = money(price), money(prepay), money(rest)
    else:
        price_s = prepay_s = rest_s = BLANK + " руб."
    wr = d.get("wait_rate")
    e = config
    return {
        "NUM": number(cid), "DATE": date_words(date.today()),
        "CUST_PREAMBLE": preamble, "CUST_NAME": cust_name, "CUST_INNKPP": innkpp, "CUST_OGRN": ogrn_line,
        "CUST_ADDRESS": d.get("address") or BLANK, "CUST_ACCOUNT": bank.get("account") or BLANK,
        "CUST_BANK": bank.get("bank") or BLANK, "CUST_BIK": bank.get("bik") or BLANK, "CUST_KS": bank.get("ks") or BLANK,
        "CUST_PHONE": phone.group(0).strip() if phone else BLANK, "CUST_EMAIL": d.get("email") or BLANK,
        "CUST_CONTACT": contact,
        "EVENT": d.get("event") or "мероприятие Заказчика", "EVENT_DATE": ev_text,
        "PLACE": d.get("place") or BLANK, "TIME": d.get("time") or BLANK, "ARRIVAL": _arrival(d),
        "PROGRAM": d.get("program") or BLANK, "PRICE": price_s, "PREPAY": prepay_s, "REST": rest_s,
        "REST_TERM": d.get("rest_term") or REST_TERMS[0],
        "WAIT_RATE": (f"{wr:,}".replace(",", " ") + " руб.") if isinstance(wr, int) else BLANK + " руб.",
        "STAGE": d.get("stage") or DEFAULT_STAGE, "EXTRA": d.get("extra") or "—",
        "EXEC_NAME": e.EXEC_NAME or BLANK, "EXEC_SHORT": e.EXEC_SHORT or BLANK, "EXEC_INN": e.EXEC_INN or BLANK,
        "EXEC_ADDRESS": e.EXEC_ADDRESS or BLANK, "EXEC_ACCOUNT": e.EXEC_ACCOUNT or BLANK,
        "EXEC_BANK": e.EXEC_BANK or BLANK, "EXEC_BIK": e.EXEC_BIK or BLANK, "EXEC_KS": e.EXEC_KS or BLANK,
        "EXEC_PHONE": e.EXEC_PHONE or BLANK, "EXEC_EMAIL": e.EXEC_EMAIL or BLANK,
    }


def _xml(v: str) -> str:
    v = html.escape(str(v), quote=False)
    return v.replace("\n", '</w:t><w:br/><w:t xml:space="preserve">')


def build_docx(cid, d: dict) -> bytes:
    vals = values(cid, d)
    src = zipfile.ZipFile(TEMPLATE)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "word/document.xml":
                xml = data.decode("utf-8")
                xml = re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: _xml(vals.get(m.group(1), BLANK)), xml)
                data = xml.encode("utf-8")
            out.writestr(item, data)
    return buf.getvalue()
