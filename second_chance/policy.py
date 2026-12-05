import math
import re
import time

from second_chance.model import CHECKOUT, Intent, Reply, Status, UpstreamError


# Only these locally defined words can reach the classifier. Rejecting the
# entire phrase preserves negation and context when it contains unknown words.
VOCABULARY = frozenset("""
    а без больше буду бы в вернуться ведь все вчера вы да давайте дай дайте
    действительно деньги для до еще же завтра заказ заказу заплатил заплатила
    заплатить зачем здравствуйте и или к как какой когда конечно куда ли
    мне меня могу можно мой мы на надо назад намного нам напоминаний напоминай
    напоминайте напоминания напоминать напомни напомните наш не нет ничего
    но нужно о ок он она оплате оплатил оплатила оплатили оплатить оплата оплату
    оплачено оплатой от отмени отмените отписать отпиши отпишите отписка отписаться
    отправил отправила отправь отправьте отключи отключите передумал передумала
    перестань перестаньте платеж платежа платежу платила платил платить по пожалуйста
    позже пока понял поняла почему привет пришли пришлите продолжим продолжить продолжу
    прошел прошла прошло просто раз ранее с сейчас сначала совсем смогу спам
    спасибо ссылку ссылка ссылке ссылкой стоп так там тоже тогда только тут
    у уведомление уведомлений уведомления уже ушли хватит хочу чуть что чтобы это я
    already again and bought can cancel checkout continue could did do done
    dont don't for i it later link me no not now off on order out paid
    pay payment please reminder reminders resume send stop thanks the to unsubscribe
    want was will you
""".split())
TOKENS = re.compile(r"[а-яa-z]+(?:'[a-z]+)?")
SAFE_TEXT = re.compile(r"[а-яa-z' .,!?\-]+")


def classification_phrase(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 200:
        return None
    text = " ".join(text.lower().replace("ё", "е").replace("’", "'").split())
    if not SAFE_TEXT.fullmatch(text):
        return None
    words = TOKENS.findall(text)
    if words and all(word in VOCABULARY for word in words):
        return " ".join(words)
    return None


class Service:
    def __init__(self, store, shops, payments, classifier, clock=time.time):
        self.store = store
        self.shops = shops
        self.payments = payments
        self.classifier = classifier
        self.clock = clock

    def owned(self, ref, owner):
        order = self.store.by_ref(ref, owner)
        return order if order and order.shop_key in self.shops else None

    def start(self, invite, owner):
        order = self.store.by_invite(invite, owner, self.clock())
        if order and order.shop_key in self.shops:
            return Reply(Status.CONSENT, order)
        return Reply(Status.DENIED)

    def subscribe(self, ref, owner):
        order = self.owned(ref, owner)
        if order and self.store.subscribe(ref, owner, self.clock()):
            return Reply(Status.SUBSCRIBED, self.owned(ref, owner))
        return Reply(Status.DENIED)

    def act(self, ref, owner, intent):
        order = self.owned(ref, owner)
        if not order or order.consent != "granted":
            return Reply(Status.DENIED)
        if intent == Intent.OPT_OUT:
            self.store.opt_out(ref, owner)
            return Reply(Status.OPTED_OUT, order)
        if self.clock() >= order.expires_at:
            return Reply(Status.EXPIRED, order)
        if intent not in (Intent.RESUME, Intent.ALREADY_PAID):
            return Reply(Status.UNKNOWN, order)
        if intent == Intent.ALREADY_PAID:
            self.store.finish_reminder(order, self.clock())
        checked = self.check_payment(order)
        if intent == Intent.ALREADY_PAID and checked.status == Status.PENDING:
            return Reply(Status.UNCONFIRMED, order)
        if checked.status == Status.PENDING and not self.can_deliver(checked):
            return Reply(Status.DENIED)
        return checked

    def free_text(self, ref, owner, text):
        order = self.owned(ref, owner)
        if not order or order.consent != "granted":
            return Reply(Status.DENIED)
        phrase = classification_phrase(text)
        intent = Intent.UNKNOWN
        if phrase:
            try:
                intent = self.classifier.classify(phrase)
            except UpstreamError:
                pass
        return self.act(ref, owner, intent)

    def check_payment(self, order):
        try:
            payment = self.payments.get_payment(order.shop_key, order.payment_id)
        except UpstreamError:
            return Reply(Status.UNAVAILABLE, order)
        if payment.id != order.payment_id:
            return Reply(Status.UNAVAILABLE, order)
        if payment.status == Status.SUCCEEDED:
            return Reply(Status.SUCCEEDED, order)
        if payment.status == Status.CANCELED:
            return Reply(Status.CANCELED, order)
        if payment.status == Status.EXPIRED:
            return Reply(Status.EXPIRED, order)
        if payment.status != Status.PENDING:
            return Reply(Status.UNAVAILABLE, order)
        now = self.clock()
        max_age = self.shops[order.shop_key].max_age
        if not math.isfinite(payment.created_at) or payment.created_at > now:
            return Reply(Status.UNAVAILABLE, order)
        deadline = min(order.expires_at, payment.created_at + max_age)
        if payment.expires_at is not None:
            if not math.isfinite(payment.expires_at):
                return Reply(Status.UNAVAILABLE, order)
            deadline = min(deadline, payment.expires_at)
        if now >= deadline:
            return Reply(Status.EXPIRED, order)
        if payment.url != CHECKOUT + order.payment_id:
            return Reply(Status.MISSING_LINK, order)
        return Reply(Status.PENDING, order, payment.url, deadline)

    def can_deliver(self, reply):
        if reply.status != Status.PENDING or reply.valid_until is None:
            return False
        current = self.owned(reply.order.ref, reply.order.owner)
        return bool(current and current.consent == "granted"
                    and self.clock() < min(current.expires_at, reply.valid_until))

    def remind_due(self, notify):
        for shop in self.shops.values():
            now = self.clock()
            for order in self.store.due(shop.key, now - shop.reminder_delay, now):
                checked = self.check_payment(order)
                if checked.status == Status.UNAVAILABLE:
                    self.store.defer_reminder(order, self.clock() + 30)
                    continue
                if self.store.finish_reminder(order, self.clock()) and self.can_deliver(checked):
                    notify(order)
