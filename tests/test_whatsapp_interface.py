"""Webhook and routing tests that do not require Meta credentials."""

import asyncio
import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import patch

from whatsapp_interface import WhatsAppService, verify_signature


class _Api:
    phone_number_id = "phone-1"
    _access_token = "token"

    def __init__(self):
        self.sent = []

    @property
    def configured(self):
        return True

    def send_text(self, recipient, text):
        self.sent.append((recipient, text))

    def test_connection(self):
        return {"status": "SUCCESS", "message": "ok"}


class _Brain:
    async def think(self, prompt):
        return {"status": "SUCCESS", "response": "reply:" + prompt}


class WhatsAppTests(unittest.TestCase):
    def setUp(self):
        self.api = _Api()
        self.service = WhatsAppService(asyncio.run, lambda _conversation: _Brain(), api=self.api)
        self.env = patch.dict(os.environ, {
            "WHATSAPP_APP_SECRET": "secret",
            "WHATSAPP_WEBHOOK_VERIFY_TOKEN": "verify",
            "WHATSAPP_ALLOWED_PHONE_NUMBERS": "15550001111",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def payload(message_id="wamid-1", sender="15550001111", body="hello"):
        return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {"messages": [{"id": message_id, "from": sender, "type": "text", "text": {"body": body}}]}}]}]}

    def test_signature_and_challenge(self):
        raw = b'{"hello":"world"}'
        digest = "sha256=" + hmac.new(b"secret", raw, hashlib.sha256).hexdigest()
        self.assertTrue(verify_signature(raw, digest, "secret"))
        self.assertFalse(verify_signature(raw, "sha256=bad", "secret"))
        self.assertEqual(self.service.verify_challenge("subscribe", "verify", "123"), ("123", 200))

    def test_authorized_message_is_replied_once(self):
        payload = self.payload()
        raw = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"secret", raw, hashlib.sha256).hexdigest()
        result = self.service.handle_webhook(payload, raw, signature)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(self.api.sent, [("15550001111", "reply:hello")])
        duplicate = self.service.handle_webhook(payload, raw, signature)
        self.assertEqual(duplicate["processed"], 0)
        self.assertEqual(len(self.api.sent), 1)

    def test_unauthorized_sender_is_ignored(self):
        payload = self.payload(sender="15559999999")
        raw = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(b"secret", raw, hashlib.sha256).hexdigest()
        result = self.service.handle_webhook(payload, raw, signature)
        self.assertEqual(result["processed"], 0)
        self.assertEqual(self.api.sent, [])

    def test_invalid_signature_is_rejected(self):
        result = self.service.handle_webhook(self.payload(), b"{}", "sha256=bad")
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("signature", result["message"].lower())


if __name__ == "__main__":
    unittest.main()
