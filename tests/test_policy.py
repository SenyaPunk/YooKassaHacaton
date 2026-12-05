import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from second_chance.demo import (
    BUYER, DEMO_TIME, PAYMENT_A, PAYMENT_B, callback, make_demo, message, urls,
)
from second_chance.model import CHECKOUT, Intent, Status, UpstreamError
from second_chance.store import Store


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = DEMO_TIME
        self.store, self.mcp, self.llm, self.tg, self.bot = make_demo(lambda: self.now)
        self.addCleanup(self.store.close)
        self.service = self.bot.service
        self.ref, self.invite = self.store.register(
            "books", "TEST-1", PAYMENT_A, BUYER, self.now + 180
        )

    def subscribe(self):
        self.bot.handle(message(f"/start {self.invite}"))
        self.bot.handle(callback("subscribe", self.ref, len(self.tg.messages)))

    def resume(self):
        return self.service.act(self.ref, BUYER, Intent.RESUME)

    def set_payment(self, **fields):
        self.mcp.payments["books", PAYMENT_A] = replace(self.mcp.pending, **fields)

    def test_explicit_opt_in_and_pending_reuse_original_id_and_url(self):
        self.bot.handle(message(f"/start {self.invite}"))
        self.bot.handle(callback("resume", self.ref, 1))
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(urls(self.tg.messages), [])
        self.bot.handle(callback("subscribe", self.ref, 1))
        consent_message = len(self.tg.messages)
        self.bot.handle(callback("resume", self.ref, consent_message))
        self.bot.handle(callback("resume", self.ref, consent_message))
        self.assertEqual(urls(self.tg.messages), [self.mcp.pending.url] * 2)
        self.assertEqual(self.mcp.calls, [("books", PAYMENT_A)] * 2)

    def test_wrong_owner_invite_and_guessed_callback(self):
        self.bot.handle(message(f"/start {self.invite}", owner=43))
        self.bot.handle(callback("subscribe", self.ref, 1, owner=43))
        self.subscribe()
        self.bot.handle(callback("resume", self.ref, len(self.tg.messages), owner=43))
        self.assertEqual(self.service.act(self.ref, 43, Intent.RESUME).status, Status.DENIED)
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(urls(self.tg.messages), [])

    def test_callbacks_require_stored_message_and_private_chat(self):
        self.bot.handle(message(f"/start {self.invite}"))
        self.bot.handle(callback("subscribe", self.ref, 177))
        group = callback("subscribe", self.ref, 1)
        group["callback_query"]["message"]["chat"]["type"] = "group"
        self.bot.handle(group)
        self.assertEqual(self.store.by_ref(self.ref, BUYER).consent, "waiting")
        self.assertEqual(self.mcp.calls, [])

    def test_opt_out_cannot_be_undone_by_replay(self):
        self.subscribe()
        active_message = len(self.tg.messages)
        self.bot.handle(message("Больше не напоминайте", reply_to=active_message))
        self.bot.handle(message(f"/start {self.invite}"))
        self.bot.handle(callback("subscribe", self.ref, 1))
        self.bot.handle(callback("resume", self.ref, active_message))
        self.now += 60
        self.service.remind_due(self.bot.remind)
        self.assertEqual(self.store.by_ref(self.ref, BUYER).consent, "revoked")
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(urls(self.tg.messages), [])

    def test_final_payment_statuses_drop_even_a_valid_looking_url(self):
        self.subscribe()
        for status in (Status.SUCCEEDED, Status.CANCELED, Status.EXPIRED):
            with self.subTest(status=status):
                self.set_payment(status=status)
                reply = self.resume()
                self.assertEqual(reply.status, status)
                self.assertIsNone(reply.url)

    def test_pending_expiration(self):
        self.subscribe()
        for fields in ({"expires_at": self.now}, {"created_at": self.now - 600}):
            with self.subTest(fields=fields):
                self.set_payment(**fields)
                reply = self.resume()
                self.assertEqual(reply.status, Status.EXPIRED)
                self.assertIsNone(reply.url)
        self.mcp.calls.clear()
        self.now += 180
        self.assertEqual(self.resume().status, Status.EXPIRED)
        self.assertEqual(self.mcp.calls, [])

    def test_expired_invite(self):
        self.now += 180
        self.assertEqual(self.service.start(self.invite, BUYER).status, Status.DENIED)
        self.assertEqual(self.service.subscribe(self.ref, BUYER).status, Status.DENIED)
        self.assertEqual(self.mcp.calls, [])

    def test_no_link_or_link_outside_expected_checkout(self):
        self.subscribe()
        for url in (
            None, "http://yoomoney.ru/checkout/payments/v2/contract?orderId=" + PAYMENT_A,
            self.mcp.pending.url.replace(".ru/", ".ru.example/"),
            self.mcp.pending.url.replace("/checkout/", "/other/"),
            CHECKOUT + PAYMENT_B, self.mcp.pending.url + "&extra=1",
            self.mcp.pending.url + "#anchor", " " + self.mcp.pending.url,
        ):
            with self.subTest(url=url):
                self.set_payment(url=url)
                reply = self.resume()
                self.assertEqual(reply.status, Status.MISSING_LINK)
                self.assertIsNone(reply.url)
        self.bot.handle(callback("resume", self.ref, 2))
        self.assertEqual(urls(self.tg.messages), [])

    def test_mcp_error_unknown_status_or_wrong_payment(self):
        self.subscribe()
        for fields in ({"id": PAYMENT_B}, {"status": "waiting_for_capture"},
                       {"created_at": self.now + 1}):
            with self.subTest(fields=fields):
                self.set_payment(**fields)
                self.assertEqual(self.resume().status, Status.UNAVAILABLE)
        with patch.object(self.mcp, "get_payment", side_effect=UpstreamError):
            self.bot.handle(callback("resume", self.ref, 2))
        self.assertEqual(urls(self.tg.messages), [])

    def test_removed_shop_cannot_access_order(self):
        del self.service.shops["books"]
        self.assertEqual(self.service.start(self.invite, BUYER).status, Status.DENIED)
        self.assertEqual(self.service.subscribe(self.ref, BUYER).status, Status.DENIED)
        self.assertEqual(self.resume().status, Status.DENIED)
        self.assertEqual(self.mcp.calls, [])

    def test_reply_context_and_second_shop_isolation(self):
        second_ref, second_invite = self.store.register(
            "plants", "TEST-1", PAYMENT_B, BUYER, self.now + 180
        )
        self.subscribe()
        self.bot.handle(message(f"/start {second_invite}"))
        self.bot.handle(callback("subscribe", second_ref, 3))
        self.bot.handle(callback("resume", second_ref, 2))
        self.bot.handle(message("Давайте продолжим оплату"))
        self.assertEqual(self.llm.calls, [])
        self.assertEqual(self.mcp.calls, [])
        self.bot.handle(message("Давайте продолжим оплату", reply_to=4))
        self.bot.handle(message("Давайте продолжим оплату", reply_to=2))
        self.assertEqual(self.mcp.calls, [("plants", PAYMENT_B), ("books", PAYMENT_A)])
        self.assertEqual(urls(self.tg.messages), [self.mcp.pending.url])

    def test_classifier_data_minimization(self):
        self.subscribe()
        for text in (
            "ссылку, я Иван", "payment " + PAYMENT_A,
            "оплатил buyer@example.invalid", "платеж " + self.mcp.pending.url,
            "оплатил 500 ₽", "пришлите ссылку @buyer",
            "да " * 201, "пришлите ссылку 🙂",
        ):
            self.bot.handle(message(text, reply_to=2))
        self.assertEqual(self.llm.calls, [])
        self.assertEqual(self.mcp.calls, [])
        self.bot.handle(message("Да, давайте продолжим оплату!", reply_to=2))
        self.assertEqual(self.llm.calls, ["да давайте продолжим оплату"])

    def test_llm_error_and_unknown_do_not_read_payment(self):
        self.subscribe()
        self.bot.handle(message("Спасибо", reply_to=2))
        with patch.object(self.llm, "classify", side_effect=UpstreamError):
            self.bot.handle(message("Давайте продолжим оплату", reply_to=2))
        self.assertEqual(self.mcp.calls, [])
        self.assertEqual(urls(self.tg.messages), [])

    def test_paid_intent_checks_status_without_sending_url(self):
        self.subscribe()
        self.bot.handle(message("Я уже оплатил", reply_to=2))
        self.assertIn("пока не подтвердила", self.tg.messages[-1][1])
        self.assertEqual(urls(self.tg.messages), [])
        self.set_payment(status="succeeded")
        self.bot.handle(callback("paid", self.ref, 2))
        self.assertIn("подтвердила оплату", self.tg.messages[-1][1])
        self.assertEqual(urls(self.tg.messages), [])
        self.assertEqual(self.mcp.calls, [("books", PAYMENT_A)] * 2)

    def test_one_linkless_reminder_after_delay_only(self):
        self.subscribe()
        self.service.remind_due(self.bot.remind)
        self.assertEqual(self.mcp.calls, [])
        self.now += 60
        self.service.remind_due(self.bot.remind)
        self.service.remind_due(self.bot.remind)
        self.assertEqual(self.mcp.calls, [("books", PAYMENT_A)])
        self.assertEqual(len(self.tg.messages), 3)
        self.assertEqual(urls(self.tg.messages), [])

    def test_terminal_payment_stops_reminder(self):
        self.subscribe()
        self.set_payment(status="canceled")
        self.now += 60
        self.service.remind_due(self.bot.remind)
        self.service.remind_due(self.bot.remind)
        self.assertEqual(len(self.tg.messages), 2)
        self.assertEqual(self.mcp.calls, [("books", PAYMENT_A)])

    def test_reminder_defers_mcp_failure_then_rechecks(self):
        self.subscribe()
        self.now += 60
        with patch.object(self.mcp, "get_payment", side_effect=UpstreamError) as get:
            self.service.remind_due(self.bot.remind)
            self.service.remind_due(self.bot.remind)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(len(self.tg.messages), 2)
        self.now += 30
        self.service.remind_due(self.bot.remind)
        self.assertEqual(len(self.tg.messages), 3)

    def test_reminder_send_with_unknown_outcome_is_not_replayed(self):
        self.subscribe()
        self.now += 60
        notify = Mock(side_effect=UpstreamError)
        with self.assertRaises(UpstreamError):
            self.service.remind_due(notify)
        self.service.remind_due(self.bot.remind)
        notify.assert_called_once()
        self.assertEqual(len(self.tg.messages), 2)
        self.assertEqual(self.mcp.calls, [("books", PAYMENT_A)])

    def test_opt_out_during_mcp_call_is_checked_before_link(self):
        self.subscribe()

        def payment_read(*_):
            self.store.opt_out(self.ref, BUYER)
            return self.mcp.pending

        with patch.object(self.mcp, "get_payment", side_effect=payment_read):
            self.bot.handle(callback("resume", self.ref, 2))
        self.assertEqual(urls(self.tg.messages), [])

    def test_duplicate_payment_or_order_does_not_replace_binding(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.register("plants", "TEST-2", PAYMENT_A, 43, self.now + 180)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.register("books", "TEST-1", PAYMENT_B, 43, self.now + 180)
        self.assertEqual(self.store.by_ref(self.ref, BUYER).payment_id, PAYMENT_A)

    def test_owner_consent_and_message_context_survive_reopen(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "orders.db"
            store = Store(path)
            ref, invite = store.register("books", "TEST-1", PAYMENT_A, BUYER, self.now + 180)
            self.assertTrue(store.subscribe(ref, BUYER, self.now))
            store.remember_message(BUYER, 17, ref)
            store.close()
            store = Store(path)
            try:
                self.assertIsNone(store.by_invite(invite, BUYER, self.now))
                self.assertEqual(store.by_ref(ref, BUYER).consent, "granted")
                self.assertEqual(store.message_order(BUYER, 17), ref)
                self.assertIsNone(store.message_order(43, 17))
            finally:
                store.close()
