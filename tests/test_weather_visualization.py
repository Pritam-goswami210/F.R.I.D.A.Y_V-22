"""Tests for the weather visualisation pipeline.

Covers the deterministic weather pre-fetch (so the visual payload is present
even when the model answers without calling its tool) and the payload contract
consumed by static/js/weather_visual.js. All network calls are mocked.
"""

import unittest
from unittest.mock import patch

from core.brain import FridayBrain, weather_city


WEATHER_PAYLOAD = {
    "visualization": "weather",
    "location": {
        "name": "Agartala",
        "admin1": "Tripura",
        "country": "India",
        "latitude": 23.8361,
        "longitude": 91.2794,
        "timezone": "Asia/Kolkata",
    },
    "current": {
        "temperature": 28.5,
        "feels_like": 31.0,
        "humidity": 74,
        "wind_speed": 9.4,
        "condition": "Partly cloudy",
        "precipitation": 0.0,
    },
    "today": {
        "date": "2026-12-14",
        "max_temperature": 32.0,
        "min_temperature": 22.0,
        "condition": "Mainly clear",
        "precipitation_probability": 10,
        "precipitation_amount": 0.0,
        "sunrise": "2026-12-14T06:10",
        "sunset": "2026-12-14T16:45",
    },
    "tomorrow": None,
    "unit": "celsius",
    "updated_at": "2026-12-14 13:00:00",
    "source": "Weather data provided by Open-Meteo.com",
}


class StubMemory:
    def context(self, query=""):
        return ""

    def append_lesson(self, lesson):
        pass

    def log_activity(self, event):
        pass

    def record_turn(self, *a, **k):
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


class FakeProvider:
    provider_id = "gemini"
    provider_name = "Fake Gemini"

    def __init__(self):
        self.messages = []

    def create_chat(self, *, system_instruction, tools, history):
        return {"system": system_instruction, "tools": tools, "history": history}

    async def send_message(self, chat, message):
        self.messages.append(message)
        return type("Response", (), {"text": "It is 28C and partly cloudy in Agartala.", "function_calls": []})()


def make_brain(provider=None):
    brain = FridayBrain(
        client=object(),
        memory=StubMemory(),
        observer=StubObserver(),
        provider=provider or FakeProvider(),
    )
    brain.self_awareness.describe = lambda: "stub"
    return brain


class WeatherCityTests(unittest.TestCase):
    def test_possessive_without_apostrophe(self):
        self.assertEqual(weather_city("what is agartalas weather"), "agartala")

    def test_weather_in_city(self):
        self.assertEqual(weather_city("weather in Agartala"), "Agartala")

    def test_filler_words_removed(self):
        self.assertEqual(weather_city("what is the weather like in new delhi today?"), "new delhi")

    def test_forecast_for_city(self):
        self.assertEqual(weather_city("forecast for London"), "London")

    def test_non_weather_prompt_returns_none(self):
        self.assertIsNone(weather_city("tell me a joke"))

    def test_idiom_returns_none(self):
        self.assertIsNone(weather_city("we will weather the storm"))

    def test_natural_phrasings_all_resolve_city(self):
        phrasings = (
            "Tokyo weather",
            "What is the weather in Tokyo?",
            "What is Tokyo's weather today?",
            "How's the weather in Tokyo?",
            "How is the weather in Tokyo?",
            "Tell me the current weather of Tokyo.",
            "What is the weather of Tokyo?",
            "Give me the forecast for Tokyo.",
            "Tell me the forecast for Tokyo.",
            "What's the weather like over there in Tokyo?",
            "Weather conditions in Tokyo today.",
            "What are current weather conditions in Tokyo?",
            "What is Tokyo weather?",
            "Tell me today's weather in Tokyo.",
            "How is the weather currently in Tokyo?",
            "Is it raining in Tokyo?",
            "Can you check the weather in Tokyo?",
            "Give me today's forecast for Tokyo.",
        )
        for phrase in phrasings:
            with self.subTest(phrase=phrase):
                self.assertEqual(weather_city(phrase), "Tokyo")

    def test_non_weather_request_mentioning_city_returns_none(self):
        self.assertIsNone(weather_city("Tell me a joke about Tokyo"))
        self.assertIsNone(weather_city("Book a flight to Tokyo"))

    def test_weather_question_without_city_returns_none(self):
        for phrase in ("What is the weather?", "What is the weather like?", "weather", "forecast"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(weather_city(phrase))

    def test_temperature_question_resolves_city(self):
        self.assertEqual(weather_city("What's the temperature in Agartala?"), "Agartala")
        self.assertIsNone(weather_city("What's the temperature?"))

    def test_check_weather_new_york(self):
        self.assertEqual(weather_city("Can you check the weather in New York?"), "New York")


class WeatherPrimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_payload_attached_when_model_does_not_call_tool(self):
        payload = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        with patch("core.weather.get_weather", return_value=payload) as lookup:
            brain = make_brain()
            result = await brain.think("what is agartalas weather")
        lookup.assert_called_once_with("agartala")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("weather", result)
        self.assertEqual(result["weather"]["location"]["name"], "Agartala")
        self.assertEqual(result["weather"]["current"]["temperature"], 28.5)
        self.assertEqual(result["weather"]["visualization"], "weather")
        self.assertIn("weather: live data fetched", result["steps"])

    async def test_non_weather_prompt_does_not_fetch_weather(self):
        with patch("core.weather.get_weather") as lookup:
            brain = make_brain()
            result = await brain.think("tell me a joke")
        lookup.assert_not_called()
        self.assertNotIn("weather", result)

    async def test_failed_weather_lookup_leaves_no_payload(self):
        payload = {"status": "ERROR", "message": "No location found matching 'nowhere'."}
        with patch("core.weather.get_weather", return_value=payload):
            brain = make_brain()
            result = await brain.think("weather in nowhere")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertNotIn("weather", result)

    async def test_ambiguous_weather_leaves_no_payload(self):
        payload = {"status": "AMBIGUOUS", "message": "Multiple locations match."}
        with patch("core.weather.get_weather", return_value=payload):
            brain = make_brain()
            result = await brain.think("weather in Springfield")
        self.assertNotIn("weather", result)

    async def test_model_receives_live_weather_context(self):
        payload = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        provider = FakeProvider()
        with patch("core.weather.get_weather", return_value=payload):
            brain = make_brain(provider)
            await brain.think("weather in agartala")
        self.assertIn("Live weather data", provider.messages[0])
        self.assertIn("28.5", provider.messages[0])

    async def test_flexible_phrasings_attach_payload(self):
        payload = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        phrasings = (
            "Tokyo weather",
            "What is the weather in Tokyo?",
            "What is Tokyo's weather today?",
            "How's the weather in Tokyo?",
            "Tell me the current weather of Tokyo.",
            "Give me the forecast for Tokyo.",
            "What's the weather like over there in Tokyo?",
            "Weather conditions in Tokyo today.",
        )
        for phrase in phrasings:
            with self.subTest(phrase=phrase):
                with patch("core.weather.get_weather", return_value=payload) as lookup:
                    brain = make_brain()
                    result = await brain.think(phrase)
                lookup.assert_called_once_with("Tokyo")
                self.assertIn("weather", result)
                self.assertEqual(result["weather"]["visualization"], "weather")

    async def test_non_weather_request_mentioning_city_does_not_fetch(self):
        with patch("core.weather.get_weather") as lookup:
            brain = make_brain()
            result = await brain.think("Tell me a joke about Tokyo")
        lookup.assert_not_called()
        self.assertNotIn("weather", result)

    async def test_groq_provider_path_attaches_weather_payload(self):
        payload = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        provider = FakeProvider()
        provider.provider_id = "groq"
        provider.provider_name = "Fake Groq"
        with patch("core.weather.get_weather", return_value=payload):
            brain = make_brain(provider)
            result = await brain.think("What is the weather of Agartala?")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["weather"]["location"]["name"], "Agartala")

    async def test_ambiguous_location_does_not_attach_payload(self):
        payload = {
            "status": "AMBIGUOUS",
            "message": "Multiple locations match 'Springfield'.",
            "options": [
                {"name": "Springfield", "admin1": "Illinois", "country": "USA"},
                {"name": "Springfield", "admin1": "Massachusetts", "country": "USA"},
            ],
        }
        with patch("core.weather.get_weather", return_value=payload):
            brain = make_brain()
            result = await brain.think("What is the weather in Springfield?")
        self.assertNotIn("weather", result)

    async def test_ambiguous_location_asks_and_then_renders_selection(self):
        ambiguous = {
            "status": "AMBIGUOUS",
            "message": "Multiple locations match 'Springfield'.",
            "options": [
                {"name": "Springfield", "admin1": "Illinois", "country": "USA"},
                {"name": "Springfield", "admin1": "Massachusetts", "country": "USA"},
            ],
        }
        provider = FakeProvider()
        with patch("core.weather.get_weather", return_value=ambiguous):
            brain = make_brain(provider)
            first = await brain.think("What is the weather in Springfield?")
        self.assertIn("Please choose one", first["response"])
        self.assertEqual(len(first["weather_options"]), 2)
        self.assertNotIn("weather", first)
        # The clarification is deterministic: the model is not called.
        self.assertEqual(len(provider.messages), 0)

        success = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        with patch("core.weather.get_weather", return_value=success) as lookup:
            second = await brain.think("Springfield, Illinois")
        lookup.assert_called_once_with("Springfield, Illinois")
        self.assertIn("weather", second)
        self.assertEqual(second["weather"]["visualization"], "weather")

    async def test_weather_failure_returns_explicit_error_state(self):
        failure = {
            "status": "ERROR",
            "message": "The weather service could not be reached.",
        }
        provider = FakeProvider()
        with patch("core.weather.get_weather", return_value=failure):
            brain = make_brain(provider)
            result = await brain.think("What's the weather in Tokyo?")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["weather_error"], "The weather service could not be reached.")
        self.assertNotIn("weather", result)
        # Failure is deterministic: the model is not asked to answer weather.
        self.assertEqual(len(provider.messages), 0)

    async def test_weather_exception_returns_explicit_error_state(self):
        with patch("core.weather.get_weather", side_effect=RuntimeError("boom")):
            brain = make_brain()
            result = await brain.think("weather in Tokyo")
        self.assertIn("weather_error", result)
        self.assertNotIn("weather", result)

    async def test_weather_tool_execution_gemini_and_groq(self):
        class Call:
            def __init__(self, name, args):
                self.name = name
                self.args = args

        class ToolProvider:
            def __init__(self, provider_id):
                self.provider_id = provider_id
                self.provider_name = provider_id
                self.send_calls = 0

            def create_chat(self, *, system_instruction, tools, history):
                return {}

            async def send_message(self, chat, message):
                self.send_calls += 1
                if self.send_calls == 1:
                    return type(
                        "Resp",
                        (),
                        {"text": "", "function_calls": [Call("get_weather", {"city": "Tokyo"})]},
                    )()
                return type("Resp", (), {"text": "It is warm in Tokyo.", "function_calls": []})()

        tool_result = {"status": "SUCCESS", "weather": WEATHER_PAYLOAD}
        for provider_id in ("gemini", "groq"):
            with self.subTest(provider=provider_id):
                provider = ToolProvider(provider_id)
                brain = make_brain(provider)
                with patch("core.brain.available_tools", return_value={"get_weather": lambda **kwargs: tool_result}):
                    result = await brain.think("Should I take an umbrella to Tokyo?")
                self.assertEqual(provider.send_calls, 2)
                self.assertIn("weather", result)
                self.assertEqual(result["weather"]["location"]["name"], "Agartala")

    async def test_partial_payload_is_passed_through(self):
        partial = {
            "visualization": "weather",
            "location": {"name": "Agartala", "latitude": 23.8, "longitude": 91.2},
            "current": {"temperature": 28.0, "condition": "Clear sky"},
            "today": {},
            "unit": "celsius",
        }
        with patch("core.weather.get_weather", return_value={"status": "SUCCESS", "weather": partial}):
            brain = make_brain()
            result = await brain.think("weather in agartala")
        self.assertIn("weather", result)
        self.assertNotIn("feels_like", result["weather"]["current"])


if __name__ == "__main__":
    unittest.main()
