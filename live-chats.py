"""Continue conversations for confirmed prior responses."""
import argparse
import json
import os
import re
import time
from getpass import getpass
from pathlib import Path

from playwright.sync_api import Error, sync_playwright

from browser import check_chats, database
from dialogue import Dialogue
from profi_check import FEED, candidates, check_page

ROOT = Path(__file__).resolve().parent
BASE = "https://profi.ru"
CHAT_CONFIG = {
    "feed_url": BASE + "/backoffice/n.php",
    "detail_ready": ".cw_ChTEid .cw_BFgZYK",
    "incoming_message": ".cw_mYPjXm:not(.cw_ChTEid) .cw_BFgZYK",
    "chat_editor": 'textarea[placeholder="Сообщение"]',
    "chat_button": '.cw_Kq7t1l button.cw_VEnDrW:not([aria-label])',
    "chat_success": ".cw_ChTEid .cw_BFgZYK",
    "stop_selector": ':text("Подтвердите, что вы не робот"), :text("Вход и регистрация для профи")',
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    cfg = json.loads((ROOT / "config.example.json").read_text())
    cfg.update(CHAT_CONFIG)
    db = database(args.db)
    pairs = dict(db.execute("""
        SELECT orders.id, chat_id FROM order_chats
        JOIN orders ON orders.id = order_chats.order_id
        WHERE state IN ('ждём клиента', 'урок назначен')
    """))
    # This queue contains independently verified pairs from the bot's sends.
    destinations = {
        oid: f"{BASE}/backoffice/r.php?id={cid}"
        for oid, cid in pairs.items() if oid == cid and re.fullmatch(r"[0-9]+", cid)
    }
    if not destinations:
        raise SystemExit("Нет подтверждённых чатов.")
    if not args.check:
        key = os.getenv("OPENAI_API_KEY", "").strip()
        while not key.startswith("sk-") or len(key) < 30 or "…" in key or "..." in key:
            key = getpass("Ключ OpenAI (Enter без ключа — выход): ").strip()
            if not key:
                raise SystemExit("Запуск отменён.")
            if not key.startswith("sk-") or len(key) < 30 or "…" in key or "..." in key:
                print("Вставь полный секретный ключ, начинающийся с sk-.", flush=True)
        os.environ["OPENAI_API_KEY"] = key
    dialogue = None if args.check else Dialogue("gpt-6-luna")
    try:
        with sync_playwright() as playwright, playwright.chromium.launch_persistent_context(
            args.profile, headless=False,
            ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
        ) as browser:
            page = browser.pages[0]
            page.set_default_timeout(5000)
            print(f"Очередь: {len(destinations)} подтверждённых чатов.", flush=True)
            if args.check:
                for oid, url in destinations.items():
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=10000)
                        page.locator(cfg["detail_ready"]).first.wait_for(state="visible")
                        if page.url != url:
                            continue
                        print(oid, "входящих:", page.locator(cfg["incoming_message"]).count(), flush=True)
                    except Error:
                        print(oid, "чат недоступен", flush=True)
                return
            feed = browser.new_page()
            next_scan = 0
            print("Luna включена для подтверждённых чатов.", flush=True)
            while True:
                if time.monotonic() >= next_scan:
                    try:
                        check_page(feed, feed.goto(FEED, wait_until="domcontentloaded", timeout=10000))
                        feed.get_by_text("Какой заказ ищете?", exact=True).wait_for(timeout=5000)
                        print(f"Мониторинг ленты: {len(candidates(feed, 2))} карточек по предметам среди двух верхних.", flush=True)
                    except Error:
                        print("Лента временно недоступна, повторю проверку.", flush=True)
                    next_scan = time.monotonic() + 15
                for oid, url in destinations.items():
                    try:
                        check_chats(page, db, cfg, dialogue,
                                    chat_url=lambda order_id: url if order_id == oid else None)
                    except (Error, RuntimeError):
                        print(f"{oid}: чат или подтверждение недоступны, проверю остальные.", flush=True)
                time.sleep(5)
    finally:
        if dialogue:
            dialogue.close()
        db.close()


if __name__ == "__main__":
    main()
