import asyncio
import os
import unittest
from unittest.mock import Mock, patch

from telegram_interface import TelegramApi, TelegramApiError, TelegramPollingReceiver, TelegramService, allowed_user_ids, split_telegram_message


class StubBrain:
    def __init__(self):
        self.reset_calls = 0
        self.prompts = []

    async def think(self, prompt):
        self.prompts.append(prompt)
        return {"status": "SUCCESS", "response": "brain:" + prompt}

    def reset_conversation(self):
        self.reset_calls += 1


def update(text, user=42, chat=900, update_id=1):
    return {"update_id": update_id, "message": {"text": text, "from": {"id": user}, "chat": {"id": chat}}}


class TelegramServiceTests(unittest.TestCase):
    def setUp(self):
        self.env = {"TELEGRAM_ALLOWED_USER_IDS": "42", "TELEGRAM_BOT_TOKEN": "test-token"}
        self.patch = patch.dict(os.environ, self.env, clear=False)
        self.patch.start()
        self.brains = []
        self.service = TelegramService(lambda coro: asyncio.run(coro), self.factory, token="test-token")

    def tearDown(self):
        self.patch.stop()

    def factory(self, chat):
        brain = StubBrain()
        self.brains.append(brain)
        return brain

    def test_id_is_available_without_authorization(self):
        _, replies = self.service.process_update(update("/id", user=7))
        self.assertIn("7", replies[0])

    def test_unauthorized_user_cannot_reach_brain(self):
        _, replies = self.service.process_update(update("hello", user=7))
        self.assertIn("private", replies[0].lower())
        self.assertEqual(self.brains, [])

    def test_normal_text_uses_one_isolated_session(self):
        _, replies = self.service.process_update(update("hello"))
        self.assertEqual(replies, ["brain:hello"])
        self.service.process_update(update("again", update_id=2))
        self.assertEqual(len(self.brains), 1)
        self.assertEqual(self.brains[0].prompts, ["hello", "again"])
        self.service.process_update(update("other chat", chat=901, update_id=3))
        self.assertEqual(len(self.brains), 2)

    def test_reset_only_resets_the_telegram_session(self):
        self.service.process_update(update("hello"))
        _, replies = self.service.process_update(update("/reset", update_id=2))
        self.assertIn("Persistent memory was not deleted", replies[0])
        self.assertEqual(self.brains[0].reset_calls, 1)

    def test_duplicate_update_is_not_sent_twice(self):
        self.service.api.send_text = Mock()
        self.assertTrue(self.service.handle_update(update("hello", update_id=50)))
        self.assertFalse(self.service.handle_update(update("hello", update_id=50)))
        self.service.api.send_text.assert_called_once()

    def test_split_long_replies(self):
        self.assertEqual([len(part) for part in split_telegram_message("x" * 9000)], [4096, 4096, 808])

    def test_invalid_allowlist_fails_closed(self):
        self.assertEqual(allowed_user_ids("42, nope"), frozenset())

    def test_receiver_starts_setup_only_without_allowlist(self):
        with patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_IDS": ""}, clear=False):
            receiver = TelegramPollingReceiver(self.service)
            with patch.object(receiver, "_run"):
                self.assertTrue(receiver.start())
            receiver.stop()


class TelegramApiTests(unittest.TestCase):
    def test_missing_token_is_distinguished(self):
        with self.assertRaisesRegex(TelegramApiError, "not configured"):
            TelegramApi("").get_me()

    def test_api_error_does_not_expose_token(self):
        session = Mock()
        session.post.side_effect = OSError("network down secret-token")
        with self.assertRaises(TelegramApiError) as caught:
            TelegramApi("secret-token", session=session).get_me()
        self.assertNotIn("secret-token", str(caught.exception))


class RemoteBrainIsolationTests(unittest.TestCase):
    def test_telegram_brain_has_no_observer_or_desktop_tools(self):
        from core.brain import FridayBrain, _Turn

        class Memory:
            def context(self, query=""):
                return ""

            def append_lesson(self, lesson):
                pass

        brain = FridayBrain(client=object(), memory=Memory(), source="telegram", session_id="telegram:1", allowed_tool_names=set(), allow_memory_learning=False)
        self.assertIsNone(brain.observer)
        self.assertFalse(brain.allow_memory_learning)
        denied = brain._execute_tool(_Turn("x"), "type_text", {"text": "should not run"})
        self.assertIn("not permitted", denied["error"])


if __name__ == "__main__":
    unittest.main()
