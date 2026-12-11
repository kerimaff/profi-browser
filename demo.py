"""Run the workflow in Chromium with all network requests intercepted."""
import json
import os
import sys
from datetime import datetime, timedelta
from html import escape
from time import sleep
from unittest.mock import patch
from dialogue import Dialogue, classify
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright
from browser import ROOT, database, scan

cfg = json.loads((ROOT / "config.example.json").read_text())
use_ollama = "--ollama" in sys.argv
start = (datetime.now(ZoneInfo("Europe/Moscow")) + timedelta(days=2)).replace(hour=16, minute=0, second=0, microsecond=0)
evening = start + timedelta(hours=3)
cfg["slots"] = [
    {"id": "A1", "start": start.isoformat(), "label": start.strftime("%d.%m в %H:%M МСК")},
    {"id": "B1", "start": evening.isoformat(), "label": evening.strftime("%d.%m в %H:%M МСК")},
]
cards = {
    "101": ("Математика", "Онлайн", "Отклик бесплатно"),
    "102": ("Физика", "Очно", "Отклик бесплатно"),
    "103": ("Информатика", "Онлайн", "199 ₽"),
    "104": ("Химия", "Онлайн", "Отклик бесплатно"),
    "105": ("Физика", "Онлайн", "Отклик бесплатно"),
}
applied = set()
outbound = []
client_messages = {"101": "A1", "105": "Можно вечером?"}


def route_order(route):
    order_id = route.request.url.split("/")[-1]
    if order_id == "orders":
        body = '<main id="orders">' + "".join(
            f'<article data-order-id="{key}"><a class="order" href="/{key}">Заказ</a>'
            f'<span class="subject">{item[0]}</span><span class="format">{item[1]}</span></article>'
            for key, item in cards.items()
        ) + '</main>'
    elif order_id in cards and "/log/" not in route.request.url:
        subject, mode, price = cards[order_id]
        message = client_messages.get(order_id, "")
        body = f'''<main id="details">
        <span id="order-id">{order_id}</span>
        <span class="subject">{subject}</span><span class="format">{mode}</span>
        <span id="tariff">Комиссия</span><span id="price">{price}</span>
        <textarea id="response"></textarea><button id="respond" onclick="mark('responded')">Отклик</button>
        <textarea id="message"></textarea><button id="send" onclick="mark('sent-confirmation')">Отправить</button>
        {f'<p class="client-message">{escape(message)}</p>' if order_id in applied else ''}
        </main><script>
        async function mark(kind) {{
          const response = await fetch('/log/' + kind + '/{order_id}', {{method: 'POST', body: document.querySelector(kind === 'responded' ? '#response' : '#message').value}});
          if (response.ok) {{
            const marker = document.createElement('p');
            marker.className = kind;
            marker.textContent = 'Отправлено';
            document.body.append(marker);
          }}
        }}
        </script>'''
    elif route.request.url.startswith("https://example.invalid/log/"):
        if "/responded/" in route.request.url:
            assert order_id not in applied
            applied.add(order_id)
        outbound.append((order_id, route.request.post_data))
        body = ""
    else:
        route.abort()
        return
    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)


with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=os.environ.get("PROFI_TEST_CHROMIUM"))
    context = browser.new_context()
    context.route("**/*", route_order)
    feed, detail = context.new_page(), context.new_page()
    db = database(":memory:")
    scan(feed, detail, db, cfg, False, False)
    assert not applied
    model_options = {"wraps": classify} if use_ollama else {"return_value": {"action": "offer", "slots": ["B1"]}}
    with patch("dialogue.classify", **model_options) as model:
        dialogue = Dialogue("qwen2.5:7b")
        scan(feed, detail, db, cfg, True, True, dialogue)
        for _ in range(45 if use_ollama else 5):
            sleep(0.5 if use_ollama else 0.05)
            scan(feed, detail, db, cfg, True, True, dialogue)
            if any(order == "105" and "Вот свободные" in value for order, value in outbound):
                break
        assert model.call_count == 1
        assert any(order == "105" and "Вот свободные" in value and evening.strftime("%d.%m в %H:%M МСК") in value for order, value in outbound)
        client_messages["105"] = "Да, подходит B1"
        scan(feed, detail, db, cfg, True, True, dialogue)
        dialogue.close()
    assert applied == {"101", "105"}
    assert db.execute("SELECT COUNT(*) FROM orders WHERE state='урок назначен'").fetchone() == (2,)
    assert any(order == "105" and "Вы записаны" in value for order, value in outbound)
    report = db.execute("SELECT id, subject, state, slot FROM orders ORDER BY id").fetchall()
    browser.close()
for order, message in outbound:
    if order == "105":
        print(f"Бот → {message}")
        if message.startswith("Здравствуйте"):
            print("Клиент → Можно вечером?")
        elif "Вот свободные" in message:
            print("Клиент → Да, подходит B1")
print("\nОтчёт о записях")
for order_id, subject, state, slot in report:
    when = datetime.fromisoformat(slot).astimezone(ZoneInfo("Europe/Moscow"))
    print(f"Заказ {order_id} · {subject} · {state} · {when:%d.%m в %H:%M} МСК")
print("Модель: локальная Qwen." if use_ollama else "Модель: тестовый ответ.")
print("OK: повторный подбор времени и запись без двойного бронирования.")
