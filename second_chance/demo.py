from dataclasses import replace

from second_chance.bot import Bot
from second_chance.model import CHECKOUT, Intent, Payment, Shop
from second_chance.policy import Service
from second_chance.store import Store


DEMO_TIME = 1_800_000_000
PAYMENT_A = "10000000-0000-4000-8000-000000000001"
PAYMENT_B = "10000000-0000-4000-8000-000000000002"
BUYER = 42


class DemoMCP:
    def __init__(self):
        self.calls = []
        self.pending = Payment(PAYMENT_A, "pending", DEMO_TIME - 20, CHECKOUT + PAYMENT_A)
        self.payments = {
            ("books", PAYMENT_A): self.pending,
            ("plants", PAYMENT_B): Payment(PAYMENT_B, "canceled", DEMO_TIME - 20),
        }

    def get_payment(self, shop, payment_id):
        self.calls.append((shop, payment_id))
        return self.payments[(shop, payment_id)]


class DemoDeepSeek:
    def __init__(self):
        self.calls = []

    def classify(self, phrase):
        self.calls.append(phrase)
        return {
            "давайте продолжим оплату": Intent.RESUME,
            "я уже оплатил": Intent.ALREADY_PAID,
            "больше не напоминайте": Intent.OPT_OUT,
        }.get(phrase, Intent.UNKNOWN)


class DemoTelegram:
    def __init__(self, verbose=False):
        self.messages = []
        self.verbose = verbose

    def send_message(self, owner, text, rows):
        self.messages.append((owner, text, rows))
        if self.verbose:
            print("  " + text.replace("\n", " / "))
            for row in rows or []:
                for button in row:
                    if "url" in button:
                        print("  Кнопка содержит исходный URL синтетического платежа")
        return len(self.messages)

    def answer_callback(self, callback_id):
        pass


def private_chat(owner):
    return {"id": owner, "type": "private"}


def message(text, owner=BUYER, reply_to=None):
    item = {"from": {"id": owner}, "chat": private_chat(owner), "text": text}
    if reply_to is not None:
        item["reply_to_message"] = {"message_id": reply_to}
    return {"message": item}


def callback(action, ref, message_id, owner=BUYER):
    return {"callback_query": {
        "id": "demo-callback", "from": {"id": owner}, "data": f"{action}:{ref}",
        "message": {"chat": private_chat(owner), "message_id": message_id},
    }}


def make_demo(clock=lambda: DEMO_TIME, verbose=False):
    store = Store(":memory:")
    shops = {"books": Shop("books", "Книжная", 600, 60), "plants": Shop("plants", "Рассада", 600, 60)}
    mcp, llm, telegram = DemoMCP(), DemoDeepSeek(), DemoTelegram(verbose)
    service = Service(store, shops, mcp, llm, clock)
    return store, mcp, llm, telegram, Bot(service, telegram)


def urls(messages):
    return [button["url"] for _, _, rows in messages
            for row in rows or [] for button in row if "url" in button]


def run_demo():
    print("Демо на моках Telegram, DeepSeek и ЮKassa MCP. Сеть не используется.")
    now = DEMO_TIME
    store, mcp, llm, telegram, bot = make_demo(lambda: now, verbose=True)
    try:
        ref, invite = store.register("books", "DEMO-1", PAYMENT_A, BUYER, now + 180)
        bot.handle(message(f"/start {invite}", owner=43))
        assert not mcp.calls and not urls(telegram.messages)
        bot.handle(message(f"/start {invite}"))
        bot.handle(callback("subscribe", ref, len(telegram.messages)))
        assert not mcp.calls and not urls(telegram.messages)
        now += 60
        bot.service.remind_due(bot.remind)
        bot.service.remind_due(bot.remind)
        assert not urls(telegram.messages)
        bot.handle(message("Давайте продолжим оплату", reply_to=len(telegram.messages)))
        assert urls(telegram.messages) == [mcp.pending.url]
        assert llm.calls == ["давайте продолжим оплату"]
        mcp.payments["books", PAYMENT_A] = replace(mcp.pending, status="succeeded")
        bot.handle(message("Я уже оплатил", reply_to=len(telegram.messages)))
        assert urls(telegram.messages) == [mcp.pending.url]

        ref_b, invite_b = store.register("plants", "DEMO-1", PAYMENT_B, BUYER, now + 180)
        bot.handle(message(f"/start {invite_b}"))
        bot.handle(callback("subscribe", ref_b, len(telegram.messages)))
        bot.handle(callback("resume", ref_b, len(telegram.messages)))
        assert urls(telegram.messages) == [mcp.pending.url]
        assert mcp.calls == [("books", PAYMENT_A)] * 3 + [("plants", PAYMENT_B)]
        print("Проверено: ровно одна выдача исходной ссылки, 4 вызова get_payment, 2 магазина.")
    finally:
        store.close()


if __name__ == "__main__":
    run_demo()
