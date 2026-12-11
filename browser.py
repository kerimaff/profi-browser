import argparse
import csv
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from dialogue import Dialogue
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
SUBJECT = re.compile(r"\b(?:математик\w*|алгебр\w*|геометр\w*|физик\w*|информатик\w*)\b", re.I)
TRIAL_MINUTES = 60
LESSON = timedelta(minutes=TRIAL_MINUTES)
FOLLOWUP_INTERVAL = 10
MAX_REPLIES = 6  # Includes the first response and the booking confirmation.
ONLINE = {"онлайн", "дистанционно", "удалённо", "удаленно"}


def database(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY, url TEXT NOT NULL, subject TEXT NOT NULL, state TEXT NOT NULL,
        offered TEXT NOT NULL, slot TEXT UNIQUE, client_message TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS chat_reply_counts (
        order_id TEXT PRIMARY KEY, count INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS trial_followups (
        order_id TEXT PRIMARY KEY, step INTEGER NOT NULL, next_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS trial_series_text (
        order_id TEXT PRIMARY KEY, messages TEXT NOT NULL
    )""")
    return db


def text(scope, selector):
    node = scope.locator(selector)
    return " ".join(node.inner_text().split()) if node.count() == 1 and node.is_visible() else ""


def origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.netloc


def inspect_page(page, response, cfg):
    if origin(page.url) != origin(cfg["feed_url"]):
        raise SystemExit("Остановка: переход на другой домен или вход в аккаунт.")
    if response and response.status >= 400:
        raise SystemExit(f"Остановка: сервер вернул HTTP {response.status}.")
    if any(node.is_visible() for node in page.locator(cfg["stop_selector"]).all()):
        raise SystemExit("Остановка: обнаружен вход, CAPTCHA или предупреждение.")


def navigate(page, url, cfg, reload=False):
    response = (
        page.reload(wait_until="domcontentloaded") if reload
        else page.goto(url, wait_until="domcontentloaded")
    )
    inspect_page(page, response, cfg)


def slot_key(slot):
    return datetime.fromisoformat(slot["start"]).astimezone(timezone.utc).isoformat()


def available_slots(db, cfg):
    now = datetime.now().astimezone()
    used = [datetime.fromisoformat(row[0]) for row in db.execute("SELECT slot FROM orders WHERE slot IS NOT NULL")]
    free = []
    for slot in cfg["slots"]:
        start = datetime.fromisoformat(slot["start"])
        if start > now and all(abs(start - booked) >= LESSON for booked in used):
            free.append(slot)
    return free


def offer_text(slots, cfg, first=False):
    choices = "\n".join(slot["label"] for slot in slots)
    sender = cfg.get("sender_name", "").strip()
    price = cfg.get("trial_price", "").strip()
    introduction = "Здравствуйте! "
    if sender:
        introduction += f"Меня зовут {sender}. "
    introduction += f"Можем провести пробный урок в Яндекс Телемосте на {TRIAL_MINUTES} минут. "
    if price:
        introduction += f"{price} "
    return (
        (introduction if first else "")
        + f"Вот свободные окна:\n{choices}\n"
        "Какой день и время вам подходят?"
    )


class DraftNotSent(RuntimeError):
    pass


def send(page, editor_selector, button_selector, success_selector, message):
    editor, button = page.locator(editor_selector), page.locator(button_selector)
    try:
        if not editor.is_editable():
            raise DraftNotSent("Поле сообщения недоступно.")
        editor.fill(message)
        success = page.locator(success_selector)
        before = success.count()
        button.click(trial=True)
    except PlaywrightTimeout as exc:
        raise DraftNotSent("Кнопка или поле недоступны до отправки.") from exc
    button.click()
    new = success.nth(before)
    new.wait_for(state="visible")
    if success_selector == ".cw_ChTEid .cw_BFgZYK" and " ".join(new.inner_text().split()) != " ".join(message.split()):
        raise RuntimeError("Текст исходящего сообщения не подтверждён.")


def reserve_response_attempt(db, order_id, url, subject, slots, limit):
    # Reserve before clicking so an ambiguous submission still counts after restart.
    day = datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat()
    db.execute("BEGIN IMMEDIATE")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS response_attempts (id TEXT PRIMARY KEY, day TEXT NOT NULL)")
        used = db.execute("SELECT COUNT(*) FROM response_attempts WHERE day=?", (day,)).fetchone()[0]
        if used >= limit or db.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone():
            return False
        db.execute("INSERT INTO response_attempts VALUES (?, ?)", (order_id, day))
        db.execute("INSERT INTO orders VALUES (?, ?, ?, 'отклик проверяется', ?, NULL, NULL)",
                   (order_id, url, subject, json.dumps(slots, ensure_ascii=False)))
    return True


def respond(page, db, cfg, order, live):
    order_id, url, subject = order
    navigate(page, url, cfg)
    page.locator(cfg["detail_ready"]).wait_for(state="visible")
    inspect_page(page, None, cfg)
    if text(page, cfg["detail_id"]) != order_id:
        print(f"{order_id}: не удалось подтвердить номер в карточке.", flush=True)
        return
    if text(page, cfg["subject"]).casefold() != subject.casefold() or text(page, cfg["format"]).casefold() not in ONLINE:
        return
    if text(page, cfg["tariff"]) != cfg["commission_text"] or text(page, cfg["price"]) != cfg["zero_price_text"]:
        print(f"{order_id}: нет явной комиссии без платы за отклик.", flush=True)
        return
    slots = available_slots(db, cfg)[:3]
    if not slots:
        print(f"{order_id}: нет свободных окон.", flush=True)
        return
    if not live:
        print(f"{order_id}: проверен тариф, в рабочем режиме будут предложены {len(slots)} окна.", flush=True)
        return
    if not reserve_response_attempt(db, order_id, url, subject, slots, 20):
        print(f"{order_id}: достигнут дневной лимит или заказ уже обработан.", flush=True)
        return
    send(page, cfg["response_editor"], cfg["response_button"], cfg["response_success"], offer_text(slots, cfg, first=True))
    with db:
        db.execute("UPDATE orders SET state='ждём клиента' WHERE id=?", (order_id,))
    print(f"{order_id}: отклик отправлен.", flush=True)


def check_chats(page, db, cfg, dialogue=None, *, chat_url=None):
    states = ("ждём клиента", "урок назначен") if dialogue else ("ждём клиента",)
    waiting = db.execute(
        "SELECT id, url, offered, client_message, state, subject FROM orders WHERE state IN (?, ?, ?) ",
        (states[0], states[-1], "серия · сообщение проверяется"),
    ).fetchall()
    for order_id, url, offered, previous, state, subject in waiting:
        destination = chat_url(order_id) if chat_url else url
        if not destination:
            continue
        try:
            navigate(page, destination, cfg)
            page.locator(cfg["detail_ready"]).first.wait_for(state="visible")
        except PlaywrightTimeout:
            if not chat_url:
                raise
            print(f"{order_id}: чат не загрузился, продолжаю мониторинг.", flush=True)
            continue
        inspect_page(page, None, cfg)
        if chat_url:
            if page.url != destination:
                continue
        elif text(page, cfg["detail_id"]) != order_id:
            continue
        messages = page.locator(cfg["incoming_message"])
        if chat_url and not page.locator(".cw_ChTEid .cw_BFgZYK").count():
            continue
        if not messages.count():
            try:
                send_trial_followup(page, db, cfg, order_id, state, dialogue, subject)
            except (PlaywrightTimeout, RuntimeError):
                print(f"{order_id}: не удалось подтвердить сообщение, лента продолжает работать.", flush=True)
            continue
        if dialogue and dialogue.model == "gpt-6-luna":
            dialogue.cancel_trial_series(order_id)
        with db:
            db.execute("DELETE FROM trial_followups WHERE order_id=?", (order_id,))
            if state == "серия · сообщение проверяется":
                state = "ждём клиента"
                db.execute("UPDATE orders SET state=? WHERE id=?", (state, order_id))
        if not messages.last.is_visible():
            continue
        message = " ".join(messages.last.inner_text().split())
        if not message or message[:900] == previous:
            continue
        slots = {slot["id"]: slot for slot in json.loads(offered)}
        code = re.fullmatch(
            r"(?:да[,!]?\s+)?(?:(?:мне подходит|подходит|выбираю|запишите на)\s+)?([A-Z][0-9]{1,4})[.!]?",
            message, re.I,
        )
        slot = slots.get(code[1].upper()) if code else next(
            (item for item in slots.values() if message.casefold() == item["label"].casefold()), None
        )
        if state == "урок назначен":
            slot = None
        free = available_slots(db, cfg)
        if not slot or slot_key(slot) not in {slot_key(entry) for entry in free}:
            decision = dialogue.poll(order_id, message, free, state == "урок назначен", subject) if dialogue else None
            if dialogue and not decision and not slot:
                continue
            if slot:
                decision = {"action": "offer", "slots": [entry["id"] for entry in free[:3]]}
            try:
                reply_to_chat(page, db, cfg, order_id, state, message, free, decision, subject)
            except (PlaywrightTimeout, RuntimeError):
                print(f"{order_id}: не удалось подтвердить сообщение, лента продолжает работать.", flush=True)
            continue
        with db:
            if not reserve_chat_reply(db, order_id, MAX_REPLIES):
                continue
            db.execute("UPDATE orders SET slot=?, state='урок назначен, сообщение проверяется', client_message=? WHERE id=?",
                       (slot_key(slot), message[:900], order_id))
        try:
            send(page, cfg["chat_editor"], cfg["chat_button"], cfg["chat_success"],
                 f'Вы записаны на пробный урок в Яндекс Телемосте: {slot["label"]}, на {TRIAL_MINUTES} минут.')
        except (PlaywrightTimeout, RuntimeError):
            print(f"{order_id}: подтверждение записи не получено, лента продолжает работать.", flush=True)
            continue
        with db:
            db.execute("UPDATE orders SET state='урок назначен' WHERE id=?", (order_id,))
        print(f"{order_id}: урок назначен на {slot['label']}.", flush=True)



def send_trial_followup(page, db, cfg, order_id, state, dialogue=None, subject=""):
    if state != "ждём клиента":
        return
    pending = db.execute(
        "SELECT step, next_at FROM trial_followups WHERE order_id=?", (order_id,)
    ).fetchone()
    if not pending or time.time() < pending[1]:
        return
    step = pending[0]
    if not dialogue or dialogue.model != "gpt-6-luna":
        return
    saved = db.execute("SELECT messages FROM trial_series_text WHERE order_id=?", (order_id,)).fetchone()
    if saved:
        messages = json.loads(saved[0])
    else:
        # Pass only the recognized subject, never the raw card or the client's details.
        match = SUBJECT.search(subject)
        messages = dialogue.trial_series(order_id, match[0] if match else "школьный предмет")
        if messages is None:
            return
        with db:
            db.execute("INSERT INTO trial_series_text VALUES (?, ?)", (order_id, json.dumps(messages, ensure_ascii=False)))
    message = messages[step]
    if page.locator(cfg["incoming_message"]).count():
        return
    with db:
        if not reserve_chat_reply(db, order_id, MAX_REPLIES - 1):
            return
        db.execute("UPDATE orders SET state='серия · сообщение проверяется' WHERE id=?", (order_id,))
    try:
        send(page, cfg["chat_editor"], cfg["chat_button"], cfg["chat_success"], message)
    except DraftNotSent:
        with db:
            db.execute("UPDATE orders SET state=? WHERE id=?", (state, order_id))
            db.execute("UPDATE chat_reply_counts SET count=count-1 WHERE order_id=?", (order_id,))
            db.execute("UPDATE trial_followups SET next_at=? WHERE order_id=?",
                       (time.time() + 30, order_id))
        raise
    with db:
        if step + 1 == len(messages):
            db.execute("DELETE FROM trial_followups WHERE order_id=?", (order_id,))
        else:
            db.execute("UPDATE trial_followups SET step=?, next_at=? WHERE order_id=?",
                       (step + 1, time.time() + FOLLOWUP_INTERVAL, order_id))
        db.execute("UPDATE orders SET state=? WHERE id=?", (state, order_id))


def reserve_chat_reply(db, order_id, limit):
    result = db.execute("""
        INSERT INTO chat_reply_counts VALUES (?, 2)
        ON CONFLICT(order_id) DO UPDATE SET count=count+1 WHERE count < ?
    """, (order_id, limit))
    return result.rowcount == 1


def diagnostic_question(subject):
    subject = subject.casefold()
    questions = (
        ("огэ", "Подскажите, какие задания ОГЭ сейчас чаще всего вызывают трудности?"),
        ("геометри", "Что сейчас сложнее: увидеть нужное свойство на чертеже или объяснить ход решения?"),
        ("алгебр", "Что сейчас даётся сложнее: разобраться в новой теме по алгебре или самостоятельно решить задачи?"),
        ("физик", "Подскажите, что сложнее: понять тему или выбрать формулу и применить её в задаче?"),
        ("информатик", "Подскажите, что сейчас сложнее: понять условие задачи или составить алгоритм?"),
    )
    return next(
        (question for key, question in questions if key in subject),
        "Подскажите, есть ли тема или контрольная, с которой лучше начать?",
    )


def reply_to_chat(page, db, cfg, order_id, state, message, free, decision, subject):
    action = decision["action"] if decision else "handoff"
    text_to_send = ""
    choices = []
    if action == "platform":
        text_to_send = "Пробный урок пройдёт в Яндекс Телемосте."
    elif action == "price":
        text_to_send = cfg.get("trial_price", "").strip()
    elif action == "duration":
        text_to_send = f"Пробный урок в Яндекс Телемосте длится {TRIAL_MINUTES} минут."
    elif action == "diagnose" and state == "ждём клиента":
        text_to_send = decision.get("question") or diagnostic_question(subject)
    elif action == "clarify" and state == "ждём клиента":
        text_to_send = "Подскажите, пожалуйста, удобный день и время по Москве."
    elif action == "offer" and state == "ждём клиента":
        codes = set(decision["slots"])
        choices = [slot for slot in free if slot["id"] in codes][:3]
        if not choices:
            text_to_send = "Подскажите, пожалуйста, удобный день и время по Москве."
        if choices:
            text_to_send = offer_text(choices, cfg)
    with db:
        db.execute("UPDATE orders SET client_message=? WHERE id=?", (message[:900], order_id))
        if text_to_send and not reserve_chat_reply(db, order_id, MAX_REPLIES - (state == "ждём клиента")):
            text_to_send = ""
        if text_to_send:
            db.execute("UPDATE orders SET state=? WHERE id=?", (state + " · сообщение проверяется", order_id))
    if not text_to_send:
        print(f"{order_id}: вопрос клиента сохранён в отчёте.", flush=True)
        return
    send(page, cfg["chat_editor"], cfg["chat_button"], cfg["chat_success"], text_to_send)
    with db:
        if choices:
            db.execute("UPDATE orders SET offered=? WHERE id=?", (json.dumps(choices, ensure_ascii=False), order_id))
        db.execute("UPDATE orders SET state=? WHERE id=?", (state, order_id))
    print(f"{order_id}: клиенту отправлен ответ ({action}).", flush=True)

def scan(page, detail, db, cfg, live, reload, dialogue=None):
    navigate(page, cfg["feed_url"], cfg, reload=reload)
    page.locator(cfg["feed_ready"]).wait_for(state="visible")
    inspect_page(page, None, cfg)
    for card in page.locator(cfg["card"]).all():
        order_id = card.get_attribute(cfg["card_id_attribute"]) or ""
        subject = text(card, cfg["subject"])
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", order_id) or not SUBJECT.search(subject):
            continue
        if text(card, cfg["format"]).casefold() not in ONLINE:
            continue
        if db.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone():
            continue
        link = card.locator(cfg["card_link"])
        if link.count() != 1:
            continue
        href = link.get_attribute("href")
        if not href:
            continue
        url = urljoin(page.url, href)
        if origin(url) == origin(cfg["feed_url"]):
            respond(detail, db, cfg, (order_id, url, subject), live)
    if live:
        check_chats(detail, db, cfg, dialogue)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("login", "check", "run", "report"))
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--profile", type=Path, default=ROOT / ".profile")
    parser.add_argument("--db", type=Path, default=ROOT / "orders.sqlite")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()
    db = database(args.db)
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    slots = {slot["id"]: slot for slot in cfg["slots"]}
    if args.command == "report":
        writer = csv.writer(sys.stdout)
        writer.writerow(("Заказ", "Предмет", "Статус", "Начало урока", "Запрос клиента", "Ссылка"))
        for order_id, url, subject, state, slot, message in db.execute(
            "SELECT id, url, subject, state, slot, client_message FROM orders ORDER BY rowid DESC"
        ):
            if message and message.lstrip().startswith(("=", "+", "-", "@")):
                message = "'" + message
            writer.writerow((order_id, subject, state, slot, message, url))
        return
    live = args.command == "run"
    if live and (
        not cfg.get("approved_live") or urlsplit(cfg["feed_url"]).scheme != "https"
        or not cfg["commission_text"] or not cfg["zero_price_text"]
        or not slots
    ):
        parser.error("Для рабочего режима проверьте настройки ленты, тарифа, цены и окон.")
    starts = [datetime.fromisoformat(slot["start"]) for slot in slots.values()]
    if (len(slots) != len(cfg["slots"]) or any(not re.fullmatch(r"[A-Z][0-9]{1,4}", code) for code in slots)
            or any(start.tzinfo is None for start in starts) or len(set(starts)) != len(starts)):
        parser.error("Укажите уникальные коды окон вида A1 и уникальное время с часовым поясом.")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(args.profile, headless=args.headless and args.command != "login")
        context.set_default_timeout(4000)
        dialogue = Dialogue(cfg["ollama_model"]) if live and cfg.get("ollama_model") else None
        try:
            feed = context.pages[0]
            if args.command == "login":
                feed.goto(cfg["feed_url"])
                input("Войдите в открытом браузере, затем нажмите Enter. ")
                return
            detail = context.new_page()
            reload = False
            while True:
                scan(feed, detail, db, cfg, live, reload, dialogue)
                if args.once or not live:
                    break
                reload = True
                time.sleep(max(5, float(cfg["refresh_seconds"])))
        finally:
            if dialogue:
                dialogue.close()
            context.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
