import unittest
from unittest.mock import Mock, patch

from core.weather import (
    WeatherError,
    WeatherService,
    get_weather,
    get_weather_service,
    OPEN_METEO_ATTRIBUTION,
)


class WeatherServiceTests(unittest.TestCase):
    """Deterministic tests for the Open-Meteo weather service using mocks."""

    def _mock_response(self, json_data, status_code=200):
        response = Mock()
        response.status_code = status_code
        response.json.return_value = json_data
        return response

    @patch("core.weather.requests.Session.get")
    def test_geocode_returns_resolved_locations(self, get):
        get.return_value = self._mock_response({
            "results": [
                {
                    "name": "Agartala",
                    "admin1": "Tripura",
                    "country": "India",
                    "latitude": 23.8367,
                    "longitude": 91.2605,
                    "timezone": "Asia/Kolkata",
                }
            ]
        })
        service = WeatherService()
        locations = service.geocode("Agartala")
        self.assertEqual(len(locations), 1)
        loc = locations[0]
        self.assertEqual(loc.name, "Agartala")
        self.assertEqual(loc.admin1, "Tripura")
        self.assertEqual(loc.country, "India")
        self.assertAlmostEqual(loc.latitude, 23.8367)
        self.assertAlmostEqual(loc.longitude, 91.2605)
        self.assertEqual(loc.timezone, "Asia/Kolkata")

    @patch("core.weather.requests.Session.get")
    def test_geocode_no_match_returns_empty(self, get):
        get.return_value = self._mock_response({"results": []})
        service = WeatherService()
        self.assertEqual(service.geocode("Nowheresville"), [])

    @patch("core.weather.requests.Session.get")
    def test_geocode_timeout_is_sanitized(self, get):
        import requests
        get.side_effect = requests.Timeout()
        service = WeatherService()
        with self.assertRaises(WeatherError):
            service.geocode("Agartala")

    @patch("core.weather.requests.Session.get")
    def test_forecast_structured_payload(self, get):
        get.return_value = self._mock_response({
            "timezone": "Asia/Kolkata",
            "current_weather": {
                "temperature": 28.5,
                "windspeed": 12.0,
                "weathercode": 1,
            },
            "hourly": {
                "relativehumidity_2m": [70],
                "apparent_temperature": [31.0],
                "precipitation": [0.0],
            },
            "daily": {
                "time": ["2026-12-14", "2026-12-15"],
                "temperature_2m_max": [32.0, 30.0],
                "temperature_2m_min": [22.0, 20.0],
                "precipitation_probability": [10, 40],
                "precipitation_sum": [0.0, 5.0],
                "sunrise": ["05:30", "05:31"],
                "sunset": ["17:00", "17:01"],
                "weathercode": [1, 61],
            },
        })
        service = WeatherService()
        payload = service.forecast(23.8367, 91.2605, unit="celsius")
        self.assertEqual(payload.unit, "celsius")
        self.assertEqual(payload.current.temperature, 28.5)
        self.assertEqual(payload.current.feels_like, 31.0)
        self.assertEqual(payload.current.humidity, 70)
        self.assertEqual(payload.current.condition, "Mainly clear")
        self.assertEqual(payload.today.max_temperature, 32.0)
        self.assertEqual(payload.today.min_temperature, 22.0)
        self.assertEqual(payload.today.condition, "Mainly clear")
        self.assertEqual(payload.today.precipitation_probability, 10)
        self.assertEqual(payload.tomorrow.max_temperature, 30.0)
        self.assertEqual(payload.tomorrow.condition, "Slight rain")
        self.assertEqual(payload.source, OPEN_METEO_ATTRIBUTION)
        self.assertIsNotNone(payload.updated_at)

    @patch("core.weather.requests.Session.get")
    def test_forecast_connection_failure_is_sanitized(self, get):
        import requests
        get.side_effect = requests.ConnectionError("boom")
        service = WeatherService()
        with self.assertRaises(WeatherError):
            service.forecast(23.8367, 91.2605)

    @patch("core.weather.requests.Session.get")
    def test_forecast_error_status_is_sanitized(self, get):
        get.return_value = self._mock_response({}, status_code=500)
        service = WeatherService()
        with self.assertRaises(WeatherError):
            service.forecast(23.8367, 91.2605)

    @patch("core.weather.requests.Session.get")
    def test_forecast_invalid_json_is_sanitized(self, get):
        response = Mock()
        response.status_code = 200
        response.json.side_effect = ValueError("not json")
        get.return_value = response
        service = WeatherService()
        with self.assertRaises(WeatherError):
            service.forecast(23.8367, 91.2605)

    def test_weathercode_mapping(self):
        service = WeatherService()
        # Exercise via the condition mapping indirectly through forecast shape.
        self.assertEqual(service._parse_current({
            "current_weather": {"temperature": 0, "windspeed": 0, "weathercode": 0},
        }).condition, "Clear sky")
        self.assertEqual(service._parse_current({
            "current_weather": {"temperature": 0, "windspeed": 0, "weathercode": 95},
        }).condition, "Thunderstorm")

    def test_cache_avoids_repeat_requests(self):
        call_count = {"n": 0}

        def fake_get(*args, **kwargs):
            call_count["n"] += 1
            return self._mock_response({
                "timezone": "UTC",
                "current_weather": {"temperature": 20, "windspeed": 0, "weathercode": 0},
                "hourly": {"relativehumidity_2m": [50], "apparent_temperature": [20], "precipitation": [0]},
                "daily": {
                    "time": ["2026-12-14"],
                    "temperature_2m_max": [25],
                    "temperature_2m_min": [15],
                    "precipitation_probability": [0],
                    "precipitation_sum": [0],
                    "sunrise": ["06:00"],
                    "sunset": ["18:00"],
                    "weathercode": [0],
                },
            })

        with patch("core.weather.requests.Session.get", side_effect=fake_get):
            service = WeatherService(cache_ttl_seconds=600)
            payload1 = service.forecast(23.8367, 91.2605)
            payload2 = service.forecast(23.8367, 91.2605)
        self.assertEqual(call_count["n"], 1, "Second call should be served from cache")
        self.assertEqual(payload1.current.temperature, payload2.current.temperature)

    def test_empty_city_rejected(self):
        result = get_weather(city="")
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("city", result["message"].lower())

    def test_none_city_rejected(self):
        result = get_weather(city=None)
        self.assertEqual(result["status"], "ERROR")

    @patch("core.weather.get_weather_service")
    def test_get_weather_ambiguous_returns_options(self, mock_service):
        service = Mock()
        service.geocode.return_value = [
            Mock(name="Springfield", admin1="Illinois", country="USA", latitude=39.78, longitude=-89.64, timezone="America/Chicago"),
            Mock(name="Springfield", admin1="Massachusetts", country="USA", latitude=42.10, longitude=-72.58, timezone="America/New_York"),
        ]
        mock_service.return_value = service
        result = get_weather(city="Springfield")
        self.assertEqual(result["status"], "AMBIGUOUS")
        self.assertEqual(len(result["options"]), 2)

    @patch("core.weather.get_weather_service")
    def test_get_weather_exact_name_wins_over_airport(self, mock_service):
        """Open-Meteo also returns nearby places; one exact city name wins."""
        from types import SimpleNamespace

        service = Mock()
        service.geocode.return_value = [
            SimpleNamespace(name="Agartala", admin1="Tripura", country="India", latitude=23.83, longitude=91.27, timezone="Asia/Kolkata"),
            SimpleNamespace(name="Agartala Airport", admin1="Tripura", country="India", latitude=23.88, longitude=91.24, timezone="Asia/Kolkata"),
        ]
        service.forecast.return_value = type("P", (), {
            "current": type("C", (), {"temperature": 28.0, "feels_like": 30.0, "humidity": 70, "wind_speed": 9.0, "condition": "Clear sky", "precipitation": 0.0}),
            "today": type("D", (), {"date": "2026-12-14", "max_temperature": 32.0, "min_temperature": 22.0, "condition": "Clear sky", "precipitation_probability": 0, "precipitation_amount": 0.0, "sunrise": None, "sunset": None}),
            "tomorrow": None,
            "unit": "celsius",
            "updated_at": "2026-12-14 10:00:00",
            "source": OPEN_METEO_ATTRIBUTION,
        })()
        mock_service.return_value = service

        result = get_weather(city="Agartala")
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["weather"]["location"]["name"], "Agartala")

    @patch("core.weather.get_weather_service")
    def test_get_weather_success_structured_payload(self, mock_service):
        from types import SimpleNamespace
        service = Mock()
        service.geocode.return_value = [
            SimpleNamespace(name="Agartala", admin1="Tripura", country="India", latitude=23.8367, longitude=91.2605, timezone="Asia/Kolkata"),
        ]
        mock_service.return_value = service

        weather_payload = type("P", (), {
            "location": None,
            "current": type("C", (), {"temperature": 28.5, "feels_like": 31.0, "humidity": 70, "wind_speed": 12.0, "condition": "Mainly clear", "precipitation": 0.0}),
            "today": type("D", (), {"date": "2026-12-14", "max_temperature": 32.0, "min_temperature": 22.0, "condition": "Mainly clear", "precipitation_probability": 10, "precipitation_amount": 0.0, "sunrise": "05:30", "sunset": "17:00"}),
            "tomorrow": None,
            "unit": "celsius",
            "updated_at": "2026-12-14 10:00:00",
            "source": OPEN_METEO_ATTRIBUTION,
        })()
        service.forecast.return_value = weather_payload

        result = get_weather(city="Agartala")
        self.assertEqual(result["status"], "SUCCESS")
        weather = result["weather"]
        self.assertEqual(weather["visualization"], "weather")
        self.assertEqual(weather["location"]["name"], "Agartala")
        self.assertEqual(weather["current"]["temperature"], 28.5)
        self.assertEqual(weather["today"]["max_temperature"], 32.0)
        self.assertEqual(weather["today"]["min_temperature"], 22.0)
        self.assertEqual(weather["unit"], "celsius")


if __name__ == "__main__":
    unittest.main()
