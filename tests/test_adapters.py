import io
import json
import os
import subprocess
import sys
import unittest
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.response import addinfourl
from unittest.mock import patch

from second_chance.adapters import MAX_RESPONSE, DeepSeek, Http, Telegram, YooKassaMCP
from second_chance.config import live_tokens, read_shops
from second_chance.demo import PAYMENT_A, PAYMENT_B
from second_chance.model import CHECKOUT, Intent, UpstreamError
from second_chance.store import Store


DATA = {
    "id": PAYMENT_A,
    "status": "pending",
    "created_at": "2026-12-05T12:00:00Z",
    "confirmation_url": CHECKOUT + PAYMENT_A,
}


class FakeHttp:
    def __init__(self, respond):
        self.respond = respond
        self.requests = []

    def post(self, url, payload, headers=None, **options):
        self.requests.append((url, payload, headers, options))
        return self.respond(payload)


def rpc(req, result):
    return {"jsonrpc": "2.0", "id": req["id"], "result": result}


def completion(content, reason="stop", **extra):
    return {"choices": [{"finish_reason": reason, "message": {"content": content, **extra}}]}


def http_response(raw, kind):
    response = io.BytesIO(raw)
    response.headers = Message()
    response.headers["Content-Type"] = kind
    return response


class AdapterTests(unittest.TestCase):
    def test_mcp_only_uses_get_payment_and_routes_shop_credentials(self):
        http = FakeHttp(lambda req: rpc(req, {"structuredContent": {**DATA, "id": req["params"]["arguments"]["id"]}}))
        client = YooKassaMCP(http, {"books": "fixture-alpha", "plants": "fixture-beta"})
        self.assertEqual(client.get_payment("books", PAYMENT_A).url, DATA["confirmation_url"])
        self.assertEqual(client.get_payment("plants", PAYMENT_B).id, PAYMENT_B)
        for request, uuid, token in zip(http.requests, (PAYMENT_A, PAYMENT_B),
                                        ("fixture-alpha", "fixture-beta"), strict=True):
            endpoint, body, headers, options = request
            self.assertEqual(endpoint, "https://mcp.yookassa.ru/hackathon")
            self.assertEqual(body["method"], "tools/call")
            self.assertEqual(body["params"], {"name": "get_payment", "arguments": {"id": uuid}})
            self.assertEqual(options["rpc_id"], body["id"])
            self.assertEqual(headers["Authorization"], f"Bearer {token}")
            self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")
        with self.assertRaises(UpstreamError):
            client.get_payment("unknown", PAYMENT_A)
        self.assertEqual(len(http.requests), 2)

    def test_mcp_accepts_single_json_text_fallback(self):
        content = [{"type": "text", "text": json.dumps({**DATA, "status": "succeeded"})}]
        http = FakeHttp(lambda req: rpc(req, {"content": content}))
        self.assertEqual(YooKassaMCP(http, {"books": "fixture"}).get_payment("books", PAYMENT_A).status,
                         "succeeded")

    def test_mcp_excludes_rpc_tool_shape_and_timestamp_failures(self):
        for respond in (
            lambda req: {**rpc(req, {"structuredContent": DATA}), "id": "other"},
            lambda req: {**rpc(req, {"structuredContent": DATA}), "error": {}},
            lambda req: rpc(req, {"structuredContent": DATA, "isError": True}),
            lambda req: rpc(req, {"structuredContent": {**DATA, "created_at": "2026-12-05T12:00:00"}}),
            lambda req: rpc(req, {"structuredContent": {**DATA, "expires_at": "invalid"}}),
            lambda req: rpc(req, {"structuredContent": {**DATA, "confirmation_url": []}}),
            lambda req: rpc(req, {"structuredContent": {"url": DATA["confirmation_url"]}}),
            lambda req: rpc(req, {"content": [{"type": "text", "text": "broken"}]}),
            lambda req: rpc(req, None),
        ):
            with self.subTest(respond=respond):
                with self.assertRaises(UpstreamError):
                    YooKassaMCP(FakeHttp(respond), {"books": "fixture"}).get_payment("books", PAYMENT_A)

    def test_http_reads_json_and_sse_and_stops_at_matching_response(self):
        http = Http()
        raw = b': ping\n\ndata: {"id":"another"}\n\ndata: {"id":"yes",\ndata: "result":42}\n\nunused'
        for response, rpc_id in (
            (http_response(b'{"id":"yes","result":42}', "application/json"), None),
            (http_response(raw, "text/event-stream; charset=utf-8"), "yes"),
        ):
            with patch.object(http.opener, "open", return_value=response):
                self.assertEqual(http.post("https://example.invalid", {}, rpc_id=rpc_id),
                                 {"id": "yes", "result": 42})

    def test_http_rejects_bad_json_oversize_and_incomplete_body(self):
        http = Http()
        for raw in (b'{invalid', b' ' * (MAX_RESPONSE + 1)):
            with patch.object(http.opener, "open", return_value=http_response(raw, "application/json")):
                with self.assertRaises(UpstreamError):
                    http.post("https://example.invalid", {})
        with patch.object(http.opener, "open", side_effect=IncompleteRead(b"partial")):
            with self.assertRaises(UpstreamError) as caught:
                http.post("https://example.invalid", {})
        self.assertEqual(str(caught.exception), "")

    def test_http_does_not_follow_redirects(self):
        http = Http()
        with patch("urllib.request.HTTPSHandler.https_open") as open_https:
            response = http_response(b"", "text/html")
            response.headers["Location"] = "https://other.invalid/"
            redirected = addinfourl(response, response.headers, "https://example.invalid/", 302)
            redirected.msg = "Found"
            open_https.return_value = redirected
            with self.assertRaises(UpstreamError):
                http.post("https://example.invalid", {})
        open_https.assert_called_once()

    def test_deepseek_payload_has_only_safe_phrase_and_no_tools(self):
        http = FakeHttp(lambda _: completion('{"intent":"resume"}'))
        llm = DeepSeek(http, "fixture", "deepseek-flash")
        self.assertEqual(llm.classify("Пришлите ссылку!"), Intent.RESUME)
        self.assertEqual(llm.classify("пришлите ссылку, я Иван"), Intent.UNKNOWN)
        self.assertEqual(len(http.requests), 1)
        url, request, headers, _ = http.requests[0]
        self.assertEqual(url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer fixture")
        self.assertEqual(request["messages"][1], {"role": "user", "content": "пришлите ссылку"})
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertNotIn("tools", request)

    def test_deepseek_accepts_only_one_enum_field(self):
        for response in (
            completion('{"intent":"resume","url":"https://example.invalid"}'),
            completion('{"intent":"resume","intent":"resume"}'),
            completion('{"intent":"create_payment"}'),
            completion('{"intent":"resume"}', reason="length"),
            completion('{"intent":"resume"}', tool_calls=[{}]),
            completion('["intent","resume"]'),
            completion(" "),
            completion(None),
        ):
            with self.subTest(response=response):
                llm = DeepSeek(FakeHttp(lambda _: response), "fixture", "deepseek-flash")
                self.assertEqual(llm.classify("Хочу оплатить"), Intent.UNKNOWN)

    def test_telegram_long_poll_uses_message_and_callback_and_orders_updates(self):
        http = FakeHttp(lambda _: {"ok": True, "result": [{"update_id": 3}, {"update_id": 2}]})
        telegram = Telegram(http, "1234:fixture")
        self.assertEqual([item["update_id"] for item in telegram.updates(2)], [2, 3])
        url, body, _, options = http.requests[0]
        self.assertTrue(url.endswith("/getUpdates"))
        self.assertEqual(body["offset"], 2)
        self.assertEqual(body["allowed_updates"], ["message", "callback_query"])
        self.assertGreater(options["timeout"], body["timeout"])

    def test_telegram_button_and_no_preview(self):
        http = FakeHttp(lambda _: {"ok": True, "result": {"message_id": 123}})
        telegram = Telegram(http, "1234:fixture")
        rows = [[{"text": "Перейти к оплате", "url": DATA["confirmation_url"]}]]
        self.assertEqual(telegram.send_message(42, "Платёж", rows), 123)
        endpoint, body, _, _ = http.requests[0]
        self.assertTrue(endpoint.endswith("/sendMessage"))
        self.assertEqual(body["chat_id"], 42)
        self.assertEqual(body["reply_markup"], {"inline_keyboard": rows})
        self.assertTrue(body["link_preview_options"]["is_disabled"])

    def test_telegram_errors_contain_no_upstream_details(self):
        http = FakeHttp(lambda _: {"ok": False, "description": "sensitive details"})
        with self.assertRaises(UpstreamError) as caught:
            Telegram(http, "1234:fixture").send_message(42, "Платёж", None)
        self.assertEqual(str(caught.exception), "")


class ConfigurationTests(unittest.TestCase):
    def test_second_shop_comes_from_sample_config_and_needs_distinct_token(self):
        shops, names = read_shops(Path("shops.example.json"))
        self.assertEqual(set(shops), {"books", "plants"})
        with patch.dict(os.environ, {"SECOND_CHANCE_SANDBOX": "yes",
                                     names["books"]: "same", names["plants"]: "same"}, clear=True):
            with self.assertRaises(ValueError):
                live_tokens(names)
            os.environ[names["plants"]] = "distinct"
            self.assertEqual(live_tokens(names), {"books": "same", "plants": "distinct"})

    def test_sandbox_ack_is_required_before_network(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                live_tokens({"books": "YOOKASSA_MCP_TOKEN_BOOKS"})

    def test_cli_register_uses_config_without_credentials_or_network(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "orders.sqlite3"
            result = subprocess.run(
                [sys.executable, "-m", "second_chance", "register", "--shop", "plants",
                 "--order", "TEST-CLI", "--payment", PAYMENT_B, "--owner", "42",
                 "--expires-at", "2099-12-05T12:00:00Z"],
                env={"SECOND_CHANCE_DB": str(db_path), "TELEGRAM_BOT_USERNAME": "fixture_bot"},
                text=True, capture_output=True, check=True,
            )
            link = result.stdout.strip()
            self.assertTrue(link.startswith("https://t.me/fixture_bot?start="))
            store = Store(db_path)
            try:
                order = store.by_invite(link.split("start=")[1], 42, 0)
                self.assertEqual(order.shop_key, "plants")
                self.assertEqual(order.payment_id, PAYMENT_B)
                self.assertEqual(order.consent, "waiting")
            finally:
                store.close()
