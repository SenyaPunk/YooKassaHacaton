import argparse
import fcntl
import os
import sqlite3
import sys
import time
from contextlib import closing

from second_chance.adapters import DeepSeek, Http, Telegram, YooKassaMCP
from second_chance.bot import Bot
from second_chance.config import bot_username, config_paths, live_tokens, read_shops, required_credential
from second_chance.demo import run_demo
from second_chance.model import UpstreamError, parse_time
from second_chance.policy import Service
from second_chance.store import Store


def register(args, db_path, shops):
    if args.shop not in shops:
        raise ValueError("Магазин отсутствует в конфиге.")
    username = bot_username()
    try:
        deadline = parse_time(args.expires_at)
    except (ValueError, OverflowError):
        raise ValueError("Укажите --expires-at в ISO 8601 с часовым поясом.") from None
    if deadline <= time.time():
        raise ValueError("Срок оплаты уже истёк.")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(Store(db_path)) as store:
        _, invite = store.register(args.shop, args.order, args.payment, args.owner, deadline)
    print(f"https://t.me/{username}?start={invite}")


def poll(bot):
    offset = 0
    backoff = 1
    while True:
        try:
            updates = bot.telegram.updates(offset)
        except UpstreamError:
            print("Telegram getUpdates недоступен. Повторяем опрос.", file=sys.stderr)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
            continue
        backoff = 1
        for update in updates:
            offset = max(offset, update["update_id"] + 1)
            try:
                bot.handle(update)
            except UpstreamError:
                print("Ответ в Telegram не отправлен или его доставка неизвестна.", file=sys.stderr)
        if len(updates) < 20:
            try:
                bot.service.remind_due(bot.remind)
            except UpstreamError:
                print("Доставка напоминания в Telegram не подтверждена.", file=sys.stderr)


def run_bot(db_path, shops, names):
    tokens = live_tokens(names)
    username = bot_username()
    http = Http()
    telegram = Telegram(http, required_credential("TELEGRAM_BOT_TOKEN"))
    classifier = DeepSeek(http, required_credential("DEEPSEEK_API_KEY"),
                          os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.with_name(db_path.name + ".lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("С этой базой уже работает другой опросчик Telegram.") from None
        if telegram.username().lower() != username.lower():
            raise ValueError("Токен Telegram принадлежит другому боту.")
        with closing(Store(db_path)) as store:
            service = Service(store, shops, YooKassaMCP(http, tokens), classifier)
            print("Опрос Telegram запущен с настройками тестовых магазинов.", flush=True)
            poll(Bot(service, telegram))


def main():
    parser = argparse.ArgumentParser(description="«Второй шанс» для тестовых магазинов ЮKassa")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="сценарий с моками и без сети")
    sub.add_parser("bot", help="Telegram-опрос в sandbox-конфигурации")
    admin = sub.add_parser("register", help="сохранить существующий тестовый заказ и выдать приглашение")
    admin.add_argument("--shop", required=True)
    admin.add_argument("--order", required=True)
    admin.add_argument("--payment", required=True)
    admin.add_argument("--owner", required=True, type=int)
    admin.add_argument("--expires-at", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "demo":
            run_demo()
        else:
            db_path, shops_path = config_paths()
            shops, names = read_shops(shops_path)
            if args.command == "register":
                register(args, db_path, shops)
            else:
                run_bot(db_path, shops, names)
    except KeyboardInterrupt:
        return 0
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    except sqlite3.IntegrityError:
        print("Заказ или payment_id уже привязан.", file=sys.stderr)
        return 1
    except (UpstreamError, OSError, sqlite3.Error):
        print("Не удалось запустить сервис. Проверьте конфиг, доступы и путь к базе.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
