import re

from second_chance.model import Intent, Reply, Status, UpstreamError


CALLBACK = re.compile(r"(subscribe|resume|paid|stop):([A-Za-z0-9_-]{22})")
START = re.compile(r"/start(?:@[A-Za-z0-9_]+)? ([A-Za-z0-9_-]{32})")
ACTIONS = {"resume": Intent.RESUME, "paid": Intent.ALREADY_PAID, "stop": Intent.OPT_OUT}
TEXTS = {
    Status.DENIED: "Это действие недоступно для вашего аккаунта или заказа.",
    Status.OPTED_OUT: "Больше не буду напоминать об оплате этого заказа.",
    Status.SUCCEEDED: "ЮKassa подтвердила оплату.",
    Status.CANCELED: "ЮKassa отменила этот платёж.",
    Status.EXPIRED: "Срок оплаты по этой ссылке истёк.",
    Status.MISSING_LINK: "У этого платежа сейчас нет доступной ссылки.",
    Status.UNAVAILABLE: "Не удалось проверить платёж. Попробуйте чуть позже.",
    Status.UNCONFIRMED: "ЮKassa пока не подтвердила оплату по этому платежу.",
    Status.UNKNOWN: "Выберите действие для этого заказа.",
}


def button(label, action, order):
    return {"text": label, "callback_data": f"{action}:{order.ref}"}


def actions(order):
    return [
        [button("Продолжить оплату", "resume", order), button("Уже оплатил", "paid", order)],
        [button("Отключить напоминание", "stop", order)],
    ]


def private_owner(message, actor):
    if not isinstance(message, dict) or not isinstance(actor, dict):
        return None
    chat = message.get("chat")
    owner = actor.get("id")
    if (isinstance(chat, dict) and chat.get("type") == "private"
            and type(owner) is int and owner > 0 and chat.get("id") == owner
            and not actor.get("is_bot")):
        return owner
    return None


class Bot:
    def __init__(self, service, telegram):
        self.service = service
        self.telegram = telegram

    def send(self, owner, text, rows=None, order=None):
        message_id = self.telegram.send_message(owner, text, rows)
        if order:
            self.service.store.remember_message(owner, message_id, order.ref)

    def label(self, order):
        shop = self.service.shops[order.shop_key]
        return f"{shop.label} · заказ {order.order_id}"

    def reply(self, owner, reply):
        status, order = reply.status, reply.order
        if status == Status.CONSENT:
            self.send(owner, f"{self.label(order)}\nПолучить одно напоминание об оплате в этом чате?",
                      [[button("Разрешить напоминание", "subscribe", order)]], order)
        elif status == Status.SUBSCRIBED:
            self.send(owner, f"{self.label(order)}\nНапоминание включено. "
                      "Выберите действие или ответьте на это сообщение.", actions(order), order)
        elif status == Status.PENDING:
            if self.service.can_deliver(reply):
                self.send(owner, f"{self.label(order)}\nЭтот платёж ещё можно завершить.",
                          [[{"text": "Перейти к оплате", "url": reply.url}],
                           [button("Отключить напоминание", "stop", order)]], order)
            else:
                self.reply(owner, Reply(Status.DENIED))
        elif status in (Status.UNKNOWN, Status.UNAVAILABLE, Status.UNCONFIRMED):
            self.send(owner, f"{self.label(order)}\n{TEXTS[status]}", actions(order), order)
        else:
            text = TEXTS[status]
            if order:
                text = f"{self.label(order)}\n{text}"
            self.send(owner, text)

    def remind(self, order):
        self.send(order.owner, f"{self.label(order)}\nОплата ещё не завершена. "
                  "Выберите действие или ответьте на это сообщение.", actions(order), order)

    def message(self, message):
        owner = private_owner(message, message.get("from"))
        text = message.get("text")
        if not owner or not isinstance(text, str):
            return
        start = START.fullmatch(text)
        if start:
            self.reply(owner, self.service.start(start[1], owner))
            return
        original = message.get("reply_to_message")
        if isinstance(original, dict):
            ref = self.service.store.message_order(owner, original.get("message_id"))
            if ref:
                self.reply(owner, self.service.free_text(ref, owner, text))
                return
        self.send(owner, "Откройте приглашение из заказа или ответьте на сообщение об этом заказе.")

    def callback(self, query):
        callback_id = query.get("id")
        if not isinstance(callback_id, str):
            return
        try:
            self.telegram.answer_callback(callback_id)
        except UpstreamError:
            pass
        message, data = query.get("message"), query.get("data")
        owner = private_owner(message, query.get("from"))
        if not owner or not isinstance(data, str):
            return
        callback = CALLBACK.fullmatch(data)
        if not callback:
            return
        action, ref = callback.groups()
        if self.service.store.message_order(owner, message.get("message_id")) != ref:
            self.reply(owner, Reply(Status.DENIED))
        elif action == "subscribe":
            self.reply(owner, self.service.subscribe(ref, owner))
        else:
            self.reply(owner, self.service.act(ref, owner, ACTIONS[action]))

    def handle(self, update):
        if isinstance(update.get("callback_query"), dict):
            self.callback(update["callback_query"])
        elif isinstance(update.get("message"), dict):
            self.message(update["message"])
