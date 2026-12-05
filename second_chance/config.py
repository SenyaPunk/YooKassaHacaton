import json
import os
import re
from pathlib import Path

from second_chance.model import SHOP_KEY, Shop


ENV_NAME = re.compile(r"YOOKASSA_MCP_TOKEN_[A-Z0-9_]+")
BOT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,28}bot", re.IGNORECASE)
CREDENTIAL = re.compile(r"[!-~]{1,2048}")


def required_credential(name):
    value = os.environ.get(name, "")
    if not CREDENTIAL.fullmatch(value):
        raise ValueError(f"Укажите значение {name} в окружении.")
    return value


def bot_username():
    value = os.environ.get("TELEGRAM_BOT_USERNAME", "")
    if not BOT_NAME.fullmatch(value):
        raise ValueError("Укажите username тестового бота в TELEGRAM_BOT_USERNAME без @.")
    return value


def read_shops(path):
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Не удалось прочитать SECOND_CHANCE_SHOPS.") from None
    if not isinstance(config, dict) or not config:
        raise ValueError("В конфиге нужен хотя бы один тестовый магазин.")
    shops, names = {}, {}
    for key, item in config.items():
        if not SHOP_KEY.fullmatch(key) or not isinstance(item, dict):
            raise ValueError("Некорректная запись магазина в конфиге.")
        label, name = item.get("label"), item.get("mcp_token_env")
        age, delay = item.get("max_payment_age_seconds"), item.get("reminder_delay_seconds")
        if (not isinstance(label, str) or not 1 <= len(label) <= 64 or not label.isprintable()
                or not isinstance(name, str) or not ENV_NAME.fullmatch(name)
                or type(age) is not int or type(delay) is not int or not 0 <= delay < age <= 600):
            raise ValueError("Проверьте название, env токена, срок платежа и задержку магазина.")
        shops[key] = Shop(key, label, age, delay)
        names[key] = name
    if len(set(names.values())) != len(names):
        raise ValueError("Для каждого магазина нужна отдельная переменная с sandbox-токеном.")
    return shops, names


def config_paths():
    return (Path(os.environ.get("SECOND_CHANCE_DB", "state/second-chance.sqlite3")),
            Path(os.environ.get("SECOND_CHANCE_SHOPS", "shops.example.json")))


def live_tokens(names):
    if os.environ.get("SECOND_CHANCE_SANDBOX") != "yes":
        raise ValueError("Для сетевого запуска задайте SECOND_CHANCE_SANDBOX=yes с тестовыми доступами.")
    tokens = {shop: required_credential(name) for shop, name in names.items()}
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("Магазины должны использовать разные sandbox-токены.")
    return tokens
