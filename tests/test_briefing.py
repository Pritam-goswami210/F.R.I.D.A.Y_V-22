"""Tests for the visual briefing pipeline (panel data + Friday cursor).

Covers payload sanitising at the trust boundary, the bundled offline demo,
the brain tool-result propagation, the HTTP demo route and the frontend
wiring assertions. No network or model calls.
"""

import unittest
from pathlib import Path

import app as app_module
from core.briefing import MAX_TEXT, demo_briefing, normalize_briefing, resolve_image
from core.brain import FridayBrain
from core.tools import available_tools, present_briefing


ROOT = Path(__file__).resolve().parent.parent


class StubMemory:
    def __init__(self):
        self.turns = []

    def context(self, query=""):
        return ""

    def record_turn(self, *a, **k):
        self.turns.append((a, k))

    def log_activity(self, event):
        pass

    def append_lesson(self, lesson):
        pass

    def clear_working(self):
        pass

    def memory_summary(self):
        return "stub"


class StubObserver:
    enabled = False

    def latest_image(self):
        return None

    def status(self):
        return {"running": False, "enabled": False}


def make_brain(provider):
    brain = FridayBrain(
        client=object(),
        memory=StubMemory(),
        observer=StubObserver(),
        provider=provider,
    )
    brain.self_awareness.describe = lambda: "stub"
    return brain


class BriefingPayloadTests(unittest.TestCase):
    def test_rejects_empty_shapes(self):
        self.assertIsNone(normalize_briefing(None))
        self.assertIsNone(normalize_briefing("text"))
        self.assertIsNone(normalize_briefing({}))
        self.assertIsNone(normalize_briefing({"title": "Only a title"}))
        self.assertIsNone(normalize_briefing({"tabs": [{"name": "Empty", "cards": []}]}))

    def test_keeps_valid_cards_and_drops_empty_ones(self):
        result = normalize_briefing({
            "title": "  RTX   5080 ",
            "line": "Specs",
            "tabs": [{
                "name": "Specs",
                "cards": [
                    {"label": "Memory", "text": "16 GB GDDR7"},
                    {"label": "  ", "text": ""},
                    "not a card",
                ],
            }],
        })
        self.assertEqual(result["visualization"], "briefing")
        self.assertEqual(result["title"], "RTX 5080")
        self.assertEqual(len(result["tabs"]), 1)
        self.assertEqual(result["tabs"][0]["cards"], [{"label": "Memory", "text": "16 GB GDDR7"}])

    def test_clamps_lengths_and_counts(self):
        long_text = "x" * (MAX_TEXT + 500)
        raw = {
            "title": "T" * 500,
            "line": "L" * 900,
            "tabs": [
                {"name": "N" * 300, "cards": [{"label": "l" * 300, "text": long_text} for _ in range(20)]}
                for _ in range(20)
            ],
        }
        result = normalize_briefing(raw)
        self.assertLessEqual(len(result["title"]), 90)
        self.assertLessEqual(len(result["line"]), 200)
        self.assertLessEqual(len(result["tabs"]), 6)
        self.assertLessEqual(len(result["tabs"][0]["cards"]), 8)
        self.assertLessEqual(len(result["tabs"][0]["cards"][0]["text"]), MAX_TEXT)
        self.assertLessEqual(len(result["tabs"][0]["name"]), 60)

    def test_images_must_be_local_existing_files(self):
        self.assertEqual(resolve_image("/static/img/briefing/rtx5080.svg"), "/static/img/briefing/rtx5080.svg")
        self.assertEqual(resolve_image("rtx5080.svg"), "/static/img/briefing/rtx5080.svg")
        # Traversal, remote, protocol-relative and missing files are refused.
        for bad in ("../core/briefing.py", "/static/../config.py", "https://example.com/a.png",
                    "//example.com/a.png", "/etc/passwd", "missing.svg", "/static/js/app.js", "", None):
            with self.subTest(bad=bad):
                self.assertEqual(resolve_image(bad), "")
        result = normalize_briefing({
            "title": "X",
            "images": [{"src": "https://example.com/a.png", "caption": "remote"},
                       {"src": "rtx5080.svg", "caption": "local", "credit": "c"}],
            "tabs": [{"name": "A", "cards": [{"label": "a", "text": "b"}]}],
        })
        self.assertEqual([i["src"] for i in result["images"]], ["/static/img/briefing/rtx5080.svg"])

    def test_demo_topics_are_complete_and_use_real_files(self):
        for topic in ("rtx5080", "chaplin", "apollo11"):
            with self.subTest(topic=topic):
                demo = demo_briefing(topic)
                self.assertGreaterEqual(len(demo["tabs"]), 2)
                cards = sum(len(tab["cards"]) for tab in demo["tabs"])
                self.assertGreaterEqual(cards, 5)
                self.assertTrue(demo["images"])
                for image in demo["images"]:
                    path = ROOT / image["src"].lstrip("/")
                    self.assertTrue(path.is_file(), path)
                # Unknown topics fall back to the first bundled demo.
                self.assertEqual(demo_briefing("nope"), demo_briefing("rtx5080"))

    def test_tool_is_registered_and_validates(self):
        self.assertIn("present_briefing", available_tools())
        ok = present_briefing({"title": "X", "tabs": [{"name": "A", "cards": [{"label": "a", "text": "b"}]}]})
        self.assertEqual(ok["status"], "SUCCESS")
        self.assertEqual(ok["briefing"]["title"], "X")
        bad = present_briefing({"title": ""})
        self.assertEqual(bad["status"], "ERROR")


class FakeCall:
    def __init__(self, name, args):
        self.name = name
        self.args = args


class BriefingProvider:
    provider_id = "gemini"

    def __init__(self):
        self.sent = 0

    def create_chat(self, *, system_instruction, tools, history):
        return {"tools": tools}

    async def send_message(self, chat, message):
        self.sent += 1
        if self.sent == 1:
            doc = demo_briefing("rtx5080")
            return type("Response", (), {
                "text": "", "function_calls": [FakeCall("present_briefing", {"briefing": doc})],
            })()
        return type("Response", (), {
            "text": "The RTX 5080 pairs 16 GB of GDDR7 with 10,752 CUDA cores.",
            "function_calls": [],
        })()


class BriefingBrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_result_attaches_briefing_to_reply(self):
        provider = BriefingProvider()
        brain = make_brain(provider)
        result = await brain.think("explain the RTX 5080 visually")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("briefing", result)
        self.assertEqual(result["briefing"]["title"], "NVIDIA RTX 5080")
        self.assertEqual(result["briefing"]["visualization"], "briefing")
        self.assertEqual(provider.sent, 2)

    async def test_plain_reply_has_no_briefing(self):
        class PlainProvider(BriefingProvider):
            async def send_message(self, chat, message):
                self.sent += 1
                return type("Response", (), {"text": "Hello.", "function_calls": []})()

        result = await make_brain(PlainProvider()).think("hi")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertNotIn("briefing", result)


class BriefingRouteTests(unittest.TestCase):
    def test_demo_route_returns_payload(self):
        client = app_module.create_app().test_client()
        res = client.get("/api/briefing/demo?topic=chaplin")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "SUCCESS")
        self.assertEqual(data["briefing"]["title"], "Charlie Chaplin")
        self.assertEqual(data["briefing"]["visualization"], "briefing")
        self.assertIn("/api/briefing/demo", app_module.__file__ and Path(app_module.__file__).read_text(encoding="utf-8"))

    def test_demo_route_defaults_to_rtx(self):
        client = app_module.create_app().test_client()
        data = client.get("/api/briefing/demo").get_json()
        self.assertEqual(data["briefing"]["title"], "NVIDIA RTX 5080")

    def test_image_assets_are_served(self):
        client = app_module.create_app().test_client()
        for name in ("rtx5080.svg", "chaplin.svg"):
            res = client.get("/static/img/briefing/" + name)
            self.assertEqual(res.status_code, 200, name)
            res.close()


class BriefingFrontendWiringTests(unittest.TestCase):
    def setUp(self):
        self.app_js = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.brief_js = (ROOT / "static" / "js" / "briefing.js").read_text(encoding="utf-8")
        self.html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.css = (ROOT / "static" / "css" / "friday.css").read_text(encoding="utf-8")

    def test_script_and_panel_present(self):
        self.assertIn('/static/js/briefing.js', self.html)
        self.assertIn('id="briefing-panel"', self.html)
        self.assertIn('id="briefing-btn"', self.html)
        self.assertIn("data.briefing", self.app_js)
        self.assertIn("BriefingSystem.render(data.briefing)", self.app_js)

    def test_cursor_is_independent_of_the_system_pointer(self):
        # The cursor must be drawn in-panel, never via OS pointer APIs or
        # window-level automation, and must not use innerHTML for model text.
        for forbidden in ("move_mouse", "/api/mouse", "setCursor", "jQuery", "innerHTML"):
            self.assertNotIn(forbidden, self.brief_js)
        self.assertIn("translate3d", self.brief_js)
        self.assertIn("requestAnimationFrame", self.brief_js)
        # Reduced-motion and DPI/resize handling are mandatory.
        self.assertIn("prefers-reduced-motion", self.brief_js)
        self.assertIn("ResizeObserver", self.brief_js)
        self.assertIn("prefers-reduced-motion: reduce", self.css)


if __name__ == "__main__":
    unittest.main()
