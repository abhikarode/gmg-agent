import hashlib
import hmac
import json
import os
import unittest
from time import time
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import azure.functions as func
from azure.core.exceptions import ServiceRequestError
from azure.data.tables import TableServiceClient

from test_desk import ENVIRONMENT, ORIGIN, flex
from whatsapp_pilot import MAX_WEBHOOK_BYTES

ROUTE = "/api/whatsapp"
APP_SECRET = "synthetic-app-secret"
VERIFY_TOKEN = "synthetic-verify-token"
PHONE_NUMBER_ID = "12345"
SENDER = "16505550100"
DESK = "https://gmg.example.test/"
SETTINGS = {
    "GMG_WHATSAPP_ENABLED": "1",
    "GMG_WHATSAPP_APP_SECRET": APP_SECRET,
    "GMG_WHATSAPP_VERIFY_TOKEN": VERIFY_TOKEN,
    "GMG_WHATSAPP_ACCESS_TOKEN": "synthetic-send-token",
    "GMG_WHATSAPP_PHONE_NUMBER_ID": PHONE_NUMBER_ID,
    "GMG_WHATSAPP_TESTERS": SENDER,
    "GMG_WHATSAPP_DESK_URL": DESK,
    "GMG_WHATSAPP_GRAPH_VERSION": "v27.0",
    "GMG_WHATSAPP_MONTHLY_LIMIT": "2",
}
CHALLENGE = {"hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "0123456789"}


def event(message_id="fixture", text="How do I sign in?", *, sender=SENDER, age=0, **value):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": PHONE_NUMBER_ID},
        "messages": [{"from": sender, "timestamp": str(int(time()) - age),
                      "id": f"wamid.{message_id}", "type": "text", "text": {"body": text}}],
        **value,
    }}]}]}


def sign(body):
    return "sha256=" + hmac.digest(APP_SECRET.encode(), body, "sha256").hex()


class FlexWhatsAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.invoke = staticmethod(flex.app.get_functions()[0].get_user_function())

    def setUp(self):
        env = patch.dict(os.environ, SETTINGS)
        env.start()
        self.addCleanup(env.stop)

    def get(self, **values):
        req = func.HttpRequest("GET", ORIGIN + ROUTE + "?" + urlencode({**CHALLENGE, **values}),
                               headers={}, body=b"")
        return self.invoke(req, None)

    def post(self, payload=None, *, raw=None, signature=None, route=ROUTE, extra_headers=None):
        body = json.dumps(payload).encode() if raw is None else raw
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": signature or sign(body)}
        req = func.HttpRequest("POST", ORIGIN + route, headers={**headers, **(extra_headers or {})}, body=body)
        return self.invoke(req, None)

    def test_disabled_and_incomplete_settings_fail_closed(self):
        with patch.object(flex, "handle_inbound") as inbound:
            for flag in ("", "0", "true"):
                with patch.dict(os.environ, {"GMG_WHATSAPP_ENABLED": flag}):
                    self.assertEqual(self.get().status_code, 404)
                    self.assertEqual(self.post(event()).status_code, 404)
            with patch.dict(os.environ, {"GMG_WHATSAPP_APP_SECRET": ""}):
                self.assertEqual(self.get().status_code, 503)
                self.assertEqual(self.post(event()).status_code, 503)
            inbound.assert_not_called()

    def test_challenge_requires_the_configured_token_and_preserves_text(self):
        challenge = self.get()
        self.assertEqual((challenge.status_code, challenge.get_body()), (200, b"0123456789"))
        self.assertEqual(challenge.headers["Cache-Control"], "no-store")
        self.assertTrue(challenge.headers["Content-Type"].startswith("text/plain"))
        for values in ({"hub.mode": "other"}, {"hub.verify_token": "wrong"},
                       {"hub.verify_token": "é"}, {"hub.challenge": "<script>"}):
            self.assertEqual(self.get(**values).status_code, 403)

    def test_signature_and_route_specific_body_limit(self):
        payload = event(text="How do I sign in? " + "a" * 1500)
        raw = json.dumps(payload).encode()
        sign_original = sign(raw)
        with patch.object(flex, "handle_inbound") as inbound:
            self.assertEqual(self.post(raw=raw + b" ", signature=sign_original).status_code, 401)
            self.assertEqual(self.post(raw=b"\xff").status_code, 400)
            self.assertEqual(self.post(raw=b"[" * 16000 + b"]" * 16000).status_code, 400)
            self.assertEqual(self.post(raw=b" " * (MAX_WEBHOOK_BYTES + 1)).status_code, 413)
            self.assertEqual(self.post(raw=raw, route="/api/membership", extra_headers={
                "Authorization": "Bearer " + ENVIRONMENT["GMG_FLEX_BROKER_SECRET"],
            }).status_code, 413)
            inbound.assert_not_called()
            self.assertEqual(self.post(raw=raw, signature=sign_original).status_code, 200)
            inbound.assert_called_once()
            self.assertEqual(inbound.call_args.args[0], payload)

    def test_ledger_failure_returns_503_without_contacting_meta(self):
        with patch("whatsapp_pilot.reply_table", side_effect=ServiceRequestError("unavailable")), \
                patch("whatsapp_pilot.requests.post") as provider, self.assertLogs(flex.web.logger, "WARNING"):
            self.assertEqual(self.post(event()).status_code, 503)
            provider.assert_not_called()

    @unittest.skipUnless(os.getenv("GMG_TEST_TABLE_CONNECTION_STRING"), "Azurite Table endpoint not configured")
    def test_synthetic_delivery_filters_deduplication_and_cap(self):
        name = "whatsappflex" + uuid4().hex
        with TableServiceClient.from_connection_string(os.environ["GMG_TEST_TABLE_CONNECTION_STRING"]) as store:
            table = store.create_table(name)
            try:
                with patch("whatsapp_pilot.reply_table", return_value=table), \
                        patch("whatsapp_pilot.requests.post") as provider:
                    provider.return_value.status_code = 200
                    for payload in (
                        event("group", group_id="synthetic-group"),
                        event("foreign-sender", sender="16505550101"),
                        event("stale", age=901),
                        event("other-number", metadata={"phone_number_id": "67890"}),
                    ):
                        self.assertEqual(self.post(payload).status_code, 200)
                    provider.assert_not_called()
                    for payload in (event("english"), event("english"), event("marathi", "लॉगिन"), event("cap")):
                        self.assertEqual(self.post(payload).status_code, 200)
                    self.assertEqual(provider.call_count, 2)
                    english, marathi = (call.kwargs["json"] for call in provider.call_args_list)
                    self.assertIn("verified primary LinkedIn email", english["text"]["body"])
                    self.assertIn("सत्यापित", marathi["text"]["body"])
                    for reply in (english, marathi):
                        self.assertEqual((reply["to"], reply["recipient_type"]), (SENDER, "individual"))
                        self.assertTrue(reply["text"]["body"].endswith(DESK))
                    stored = table.get_entity("gmg-whatsapp", "reply-ledger")
                    self.assertEqual(json.loads(stored["Current"]), [
                        hashlib.sha256(f"wamid.{name}".encode()).hexdigest() for name in ("english", "marathi")
                    ])
            finally:
                store.delete_table(name)
