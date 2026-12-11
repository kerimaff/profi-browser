"""Monitor the authorized Profi.ru feed and optionally submit eligible responses."""
import argparse 
import json
import os
from getpass import getpass
from contextlib import ExitStack
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import TimeoutError, sync_playwright

from order_rules import EXCLUDED, parse_hourly_budget, quote
from browser import FOLLOWUP_INTERVAL, available_slots, check_chats, database, reserve_response_attempt
from dialogue import Dialogue


FEED = "https://profi.ru/backoffice/n.php"
ORDER_PATH = "/backoffice/n.php"


def card_budget(card_text):
    labels = re.findall(
        r"(?<![\d:])((?:(?:до|от)[ \t]+)?\d+(?:[ \u00a0\u202f]\d{3})*"
        r"(?:[ \t]*[–—-][ \t]*\d+(?:[ \u00a0\u202f]\d{3})*)?[ \t\u00a0\u202f]*₽)",
        card_text, re.I,
    )
    budgets = {parse_hourly_budget(label) for label in labels}
    return budgets.pop() if len(budgets) == 1 else None


def feed_rejection(subject, card_text, budget):
    description = f"{subject} {card_text}"
    if EXCLUDED.search(description):
        return "исключение по условиям заказа"
    grades = {int(value) for value in re.findall(r"\b(\d{1,2})\s*(?:-?й\s*)?класс", description, re.I)}
    if grades and not grades.intersection(range(5, 10)):
        return "класс вне диапазона 5–9"
    if not re.search(r"\b(?:дистанционно|онлайн)\b", card_text, re.I):
        return "в ленте не указан дистанционный формат"
    if budget and budget[0] is not None:
        minimum = 1400 if grades == {9} or re.search(r"\bогэ\b", description, re.I) else 1200
        if budget[0] < minimum:
            return "бюджет ниже минимальной ставки"
    return None


def candidates(page, limit):
    from browser import SUBJECT
    links = page.locator('[href*="?o="], [href*="&o="]')
    result = {}
    for link in links.all():
        href = link.get_attribute("href") or ""
        target = urlsplit(href)
        if target.netloc not in ("", "profi.ru") or target.path not in (ORDER_PATH, "n.php", ""):
            continue
        order_id = parse_qs(target.query).get("o", [""])[0]
        if not order_id.isascii() or not order_id.isdigit():
            continue
        card_text = link.evaluate("""node => {
            let card = node;
            for (let i = 0; i < 4 && card.parentElement; i++) {
                if (/₽/.test(card.innerText) && /дистанционно|онлайн|очно/i.test(card.innerText)) break;
                const parent = card.parentElement;
                if (parent.querySelectorAll('[href*="?o="], [href*="&o="]').length !== 1) break;
                card = parent;
            }
            return card.innerText;
        }""")
        title = " ".join(filter(None, (
            link.get_attribute("aria-label"), link.get_attribute("title"), card_text,
        ))).strip()
        if not SUBJECT.search(title):
            match = re.search(r'^- link "([^"]+)"', link.aria_snapshot(), re.M)
            title = match[1] if match else ""
        if order_id in result or not link.is_visible():
            continue
        result[order_id] = (title, card_budget(card_text), card_text)
        if len(result) == limit:
            break
    print(f"Ссылок на карточки в ленте: {links.count()}.", flush=True)
    return {order_id: item for order_id, item in result.items() if SUBJECT.search(item[0])}


def inspect_order(page, order_id, inspect_form=False, subject="", submission=None, *, feed_budget=None):
    response = page.goto(f"{FEED}?o={order_id}", wait_until="domcontentloaded")
    check_page(page, response)
    if parse_qs(urlsplit(page.url).query).get("o") != [order_id]:
        return "пропуск: открылась другая карточка"
    page.get_by_text(
        re.compile(r"Вам подходит этот заказ|Заказ скрыт|Выберите тариф|Заказ закрыт")
    ).first.wait_for(state="visible")
    body = " ".join(page.locator("body").inner_text().split())
    if re.search(r"Заказ скрыт|Заказ закрыт|на него нельзя откликнуться", body, re.I):
        return "недоступен"
    if re.search(r"\bтолько\s+очно\b", f"{subject} {body}", re.I):
        return "пропуск: только очно"
    if not page.get_by_text(re.compile(r"^Дистанционно(?:\s*[•·].*)?$", re.I)).first.is_visible():
        return "дистанционный формат не подтверждён"
    commission = page.get_by_text(re.compile(r"^Комиссия\s*•\s*[\d\s]+₽$"))
    free = page.get_by_text(re.compile(r"Вы\s+платите потом, если получите заказ\.\s+Откликнуться можно бесплатно\."))
    if commission.count() == 1 and commission.is_visible() and free.count() == 1 and free.is_visible():
        amount = int(re.sub(r"\D", "", commission.inner_text()))
        if amount > 6000:
            return f"пропуск: комиссия {amount} ₽ выше лимита"
        if inspect_form:
            page.get_by_text("Продолжить", exact=True).click()
            form = page.get_by_role("button", name="Отправить сообщение", exact=True)
            form.wait_for(state="visible")
            if page.get_by_role("textbox", name="Уточните детали задачи или предложите свои условия", exact=True).or_(page.get_by_placeholder("Уточните детали задачи или предложите свои условия")).count() != 1:
                return "онлайн, форма открылась, поле сообщения требует проверки"
            rate = page.get_by_role("textbox", name="Цена", exact=True)
            if rate.count() != 1 or not rate.is_editable():
                return "онлайн, форма открылась, поле ставки требует проверки"
            return "онлайн, форма комиссии открылась, поля сообщения и ставки найдены"
        grades = set(re.findall(r"\b(\d{1,2})\s*(?:-?й\s*)?класс", body, re.I))
        if len(grades) > 1:
            return "ручная проверка: несколько классов"
        grade = int(next(iter(grades))) if grades else None
        if quote(subject, body, grade, True, amount) is None:
            return "пропуск: предмет или уровень не подтверждён"
        labels = page.get_by_text(re.compile(r"^(?:до |от |[0-9]|Бюджет не указан|По договор[ёе]нности).*(?:₽|указан|договор[ёе]нности)", re.I))
        budgets = set()
        for label in labels.all():
            if not label.is_visible():
                continue
            try:
                budgets.add(parse_hourly_budget(label.inner_text()))
            except ValueError:
                continue
        if feed_budget is not None:
            # A price in the card preview belongs to this exact order ID.
            # The full page can contain other prices in recommendations.
            same_ceiling = {item for item in budgets if item[0] == feed_budget[0]}
            if budgets and not same_ceiling:
                return "пропуск: цены в ленте и карточке различаются"
            budget, minutes, lower = feed_budget
            if lower is None and len(same_ceiling) == 1:
                lower = same_ceiling.pop()[2]
        elif len(budgets) == 1:
            budget, minutes, lower = budgets.pop()
        else:
            return "пропуск: потолок бюджета не подтверждён"
        rate = quote(subject, body, grade, True, amount, budget, minutes, lower)
        if rate is None:
            return "пропуск: бюджет ниже минимальной ставки"
        if submission:
            return submit_order(page, order_id, subject, rate, amount, *submission)
        return f"подходит: ставка {rate} ₽/ч, комиссия {amount} ₽"
    return "онлайн, условия отклика не подтверждены"


def first_response(subject, hourly):
    normalized = subject.casefold()
    topics = (
        ("информатик", "информатикой"),
        ("физик", "физикой"),
        ("геометри", "геометрией"),
        ("алгебр", "алгеброй"),
    )
    topic = next((form for key, form in topics if key in normalized), "математикой")
    return (
        f"Здравствуйте! Помогу с {topic} онлайн. "
        "Разберём темы, которые пока вызывают трудности, и потренируемся "
        "решать похожие задачи самостоятельно."
    )


def contacts_hidden(page):
    label = page.get_by_text("Сразу отправить клиенту мои контакты", exact=True)
    if label.count() != 1:
        return False
    toggle = label.locator("..").locator(".backoffice-common-toggle")
    return (toggle.count() == 1 and toggle.is_visible()
            and toggle.get_attribute("class") == "backoffice-common-toggle")


def submit_order(page, order_id, subject, hourly, commission, db, config):
    slots = available_slots(db, config)[:3]
    if not slots:
        return "пропуск: нет свободных окон"
    page.get_by_text("Продолжить", exact=True).click()
    button = page.get_by_role("button", name="Отправить сообщение", exact=True)
    button.wait_for(state="visible")
    editor = page.get_by_placeholder("Уточните детали задачи или предложите свои условия").or_(
        page.get_by_role("textbox", name="Уточните детали задачи или предложите свои условия", exact=True)
    )
    price = page.get_by_role("textbox", name="Цена", exact=True)
    unit = page.get_by_text("час", exact=True)
    total = page.get_by_text("Комиссия:", exact=True).locator("..").get_by_text(
        re.compile(r"^[0-9\s]+₽$")
    )
    if (total.count() != 1 or not total.is_visible()
            or int(re.sub(r"\D", "", total.inner_text())) != commission
            or unit.count() != 1 or not unit.is_visible()
            or editor.count() != 1 or price.count() != 1):
        return "пропуск: сумма комиссии или почасовое поле в форме не подтверждены"
    if not contacts_hidden(page):
        return "пропуск: не подтверждено, что контакты скрыты"
    price.fill(str(hourly))
    message = first_response(subject, hourly)
    editor.fill(message)
    if re.sub(r"\s", "", price.input_value()) != str(hourly):
        return "пропуск: форма изменила ставку"
    if total.count() != 1 or int(re.sub(r"\D", "", total.inner_text())) != commission:
        return "пропуск: комиссия изменилась после ввода ставки"
    if not contacts_hidden(page):
        return "пропуск: состояние переключателя контактов изменилось"
    if not reserve_response_attempt(db, order_id, f"{FEED}?o={order_id}", subject, [], 20):
        return "пропуск: дневной лимит или повтор"
    try:
        button.click()
        try:
            chat_id = confirm_response(page, order_id, message)
        except TimeoutError:
            # Profi.ru sometimes opens the chat separately or only redirects
            # from the order page after it has recorded the response.
            page.goto(f"{FEED}?o={order_id}", wait_until="domcontentloaded", timeout=12000)
            chat_id = confirm_response(page, order_id, message)
    except TimeoutError:
        return "результат отправки пока неизвестен; повтор заблокирован"
    with db:
        db.execute("UPDATE orders SET state='ждём клиента' WHERE id=?", (order_id,))
        if config.get("trial_sequence"):
            db.execute("UPDATE orders SET offered='[]' WHERE id=?", (order_id,))
            db.execute("INSERT INTO trial_followups VALUES (?, 0, ?)",
                       (order_id, time.time() + FOLLOWUP_INTERVAL))
    if chat_id:
        with db:
            db.execute("INSERT OR REPLACE INTO order_chats VALUES (?, ?)", (order_id, chat_id))
    return f"отклик отправлен: {hourly} ₽/ч, комиссия {commission} ₽"


def confirm_response(page, order_id, message):
    expected = f"https://profi.ru/backoffice/r.php?id={order_id}"
    toast = page.get_by_text(re.compile(r"^(?:Сообщение отправлено|Отклик отправлен)[.!]?$"))
    outgoing = page.locator(".cw_ChTEid .cw_BFgZYK")
    normalized = " ".join(message.split())
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if page.url == expected:
            matches = sum(" ".join(value.split()) == normalized for value in outgoing.all_inner_texts())
            if matches == 1:
                return order_id
        target = urlsplit(page.url)
        if (target.scheme, target.netloc, target.path) == ("https", "profi.ru", ORDER_PATH) and toast.first.is_visible():
            return None
        page.wait_for_timeout(100)
    raise TimeoutError("Подтверждение отправки не найдено.")


def verified_chat_url(page, order_id, mappings):
    chat_id = mappings.get(order_id, "")
    if not re.fullmatch(r"[0-9]+", str(chat_id)):
        return None
    url = f"https://profi.ru/backoffice/r.php?id={chat_id}"
    page.goto(url, wait_until="domcontentloaded")
    details = page.get_by_role("button", name="Детали заказа", exact=True)
    details.wait_for(state="visible")
    if page.url != url:
        return None
    opened = []
    on_popup = opened.append
    page.on("popup", on_popup)
    try:
        details.click()
        direct = re.compile(r"^https://profi\.ru/backoffice/n\.php\?")
        panel = page.get_by_role("dialog")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            for candidate in [page, *opened]:
                if direct.match(candidate.url):
                    actual_id = parse_qs(urlsplit(candidate.url).query).get("o", [""])[0]
                    return url if actual_id == order_id else None
            if panel.is_visible():
                # Some versions show only the description in the dialog. Only
                # an explicit order link can establish the identity here.
                links = panel.locator('a[href*="n.php?o="]')
                if links.count() == 1:
                    target = urlsplit(links.get_attribute("href") or "")
                    if target.netloc in ("", "profi.ru") and target.path in (ORDER_PATH, "n.php"):
                        actual_id = parse_qs(target.query).get("o", [""])[0]
                        return url if actual_id == order_id else None
            page.wait_for_timeout(100)
        return None
    finally:
        page.remove_listener("popup", on_popup)
        for card in opened:
            if not card.is_closed():
                card.close()


def check_page(page, response):
    url = urlsplit(page.url)
    if url.scheme != "https" or url.netloc != "profi.ru" or url.path != ORDER_PATH:
        raise SystemExit("Остановка: браузер ушёл со страницы заказов.")
    if page.title().casefold().startswith("вход"):
        raise SystemExit("Сессия Профи.ру истекла. Войдите в Chromium с тем же профилем.")
    if response and response.status >= 400:
        raise SystemExit(f"Остановка: HTTP {response.status}.")
    if page.get_by_text(re.compile(r"подтвердите, что вы не робот|проверка безопасности", re.I)).first.is_visible():
        raise SystemExit("Остановка: сайт запросил проверку.")


def claim_inspection(db, order_id):
    with db:
        return db.execute(
            "INSERT OR IGNORE INTO inspected_orders VALUES (?)", (order_id,)
        ).rowcount == 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--limit", type=int, choices=(1, 2), default=2)
    parser.add_argument("--inspect-form", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--headless", action="store_true", help="Работать без видимого окна Chromium")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--chat", action="store_true", help="Обрабатывать ответы клиентов через Luna")
    args = parser.parse_args()
    if args.chat and not args.send:
        parser.error("--chat требует --send")
    submission = None
    if args.send:
        if not args.config or not args.db or args.inspect_form:
            parser.error("--send требует --config и --db и несовместим с --inspect-form")
        config = json.loads(args.config.read_text())
    db = database(args.db or (Path(args.profile) / "profi-inspected.sqlite"))
    db.execute("CREATE TABLE IF NOT EXISTS inspected_orders (id TEXT PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS order_chats (order_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL)")
    if args.send:
        submission = (db, config)
    chat_cfg = None
    if args.chat:
        chat_cfg = config.get("profi_chat")
        required = ("detail_ready", "incoming_message", "chat_editor",
                    "chat_button", "chat_success", "stop_selector")
        if not isinstance(chat_cfg, dict) or not all(chat_cfg.get(key) for key in required):
            parser.error("Сначала задайте проверенные поля реального чата в profi_chat.")
        mappings = chat_cfg.get("order_to_chat", {})
        if not isinstance(mappings, dict):
            parser.error("Нужна проверенная таблица соответствия номеров заказов и чатов.")
        cutoff = chat_cfg.get("after_order_rowid")
        if type(cutoff) is not int or cutoff < 0:
            parser.error("Задайте границу старых заказов в profi_chat.after_order_rowid.")
        config["trial_sequence"] = True
        chat_cfg = {**config, **chat_cfg, "feed_url": FEED}
        if not os.environ.get("OPENAI_API_KEY"):
            os.environ["OPENAI_API_KEY"] = getpass("Ключ OpenAI: ").strip()
        if not os.environ["OPENAI_API_KEY"].startswith("sk-"):
            parser.error("Нужен полный секретный ключ OpenAI.")
    with ExitStack() as resources:
        dialogue = Dialogue("gpt-6-luna") if chat_cfg else None
        if dialogue:
            resources.callback(dialogue.close)
        playwright = resources.enter_context(sync_playwright())
        with playwright.chromium.launch_persistent_context(
            args.profile, headless=args.headless,
            channel="chromium" if args.headless else None,
            ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
        ) as browser:
            browser.set_default_timeout(7000)
            page = browser.pages[0]
            check_page(page, page.goto(FEED, wait_until="domcontentloaded"))
            page.get_by_text("Какой заказ ищете?", exact=True).wait_for(state="visible")
            print("Мониторинг активен. Автоотправка включена." if submission else "Мониторинг активен.", flush=True)
            previous = {}
            chat_destinations = {}

            def chat_destination(chat_page, order_id):
                if not db.execute(
                    "SELECT 1 FROM orders WHERE id=? AND rowid>?", (order_id, cutoff)
                ).fetchone():
                    return None
                if order_id not in chat_destinations:
                    try:
                        saved = db.execute("SELECT chat_id FROM order_chats WHERE order_id=?", (order_id,)).fetchone()
                        mapping = {order_id: saved[0]} if saved else mappings
                        # Saved mappings come from an exact outgoing-text match after submission.
                        if saved and re.fullmatch(r"[0-9]+", saved[0]):
                            url = f"https://profi.ru/backoffice/r.php?id={saved[0]}"
                        else:
                            url = verified_chat_url(chat_page, order_id, mapping)
                    except TimeoutError:
                        return None
                    if url:
                        chat_destinations[order_id] = url
                return chat_destinations.get(order_id)
            while True:
                started = time.monotonic()
                try:
                    page.locator('[href*="?o="], [href*="&o="]').first.wait_for(
                        state="attached", timeout=5000
                    )
                except TimeoutError:
                    pass
                orders = candidates(page, args.limit)
                print(f"В ленте найдено карточек по предметам: {len(orders)}.", flush=True)
                details = browser.new_page()
                try:
                    for order_id in orders:
                        try:
                            if submission and submission[0].execute(
                                "SELECT 1 FROM orders WHERE id=?", (order_id,)
                            ).fetchone():
                                continue
                            if not claim_inspection(db, order_id):
                                continue
                            subject, feed_budget, card_text = orders[order_id]
                            reason = feed_rejection(subject, card_text, feed_budget)
                            if reason:
                                print(f"{order_id}: пропуск в ленте — {reason}", flush=True)
                                continue
                            result = inspect_order(
                                details, order_id, args.inspect_form, subject, submission,
                                feed_budget=feed_budget,
                            )
                        except TimeoutError:
                            result = "карточка не загрузилась"
                        if previous.get(order_id) != result:
                            print(f"{order_id}: {result}", flush=True)
                            previous[order_id] = result
                    if dialogue:
                        check_chats(
                            details, db, chat_cfg, dialogue,
                            chat_url=lambda order_id: chat_destination(details, order_id),
                        )
                finally:
                    details.close()
                if not args.watch:
                    break
                deadline = started + 15
                while dialogue and time.monotonic() < deadline:
                    time.sleep(min(1, max(0, deadline - time.monotonic())))
                    if time.monotonic() >= deadline:
                        break
                    chat_page = browser.new_page()
                    try:
                        check_chats(
                            chat_page, db, chat_cfg, dialogue,
                            chat_url=lambda order_id: chat_destination(chat_page, order_id),
                        )
                    finally:
                        chat_page.close()
                time.sleep(max(0, deadline - time.monotonic()))
                check_page(page, page.reload(wait_until="domcontentloaded"))
                page.get_by_text("Какой заказ ищете?", exact=True).wait_for(state="visible")


if __name__ == "__main__":
    main()
