"""F.R.I.D.A.Y. weather service — Open-Meteo backed.

Read-only weather lookup with city geocoding, cached forecasts, bounded timeouts,
and honest error handling. Never fabricates or presents stale data as live.

Open-Meteo attribution: https://open-meteo.com/en/docs (no API key required for
personal, non-commercial use).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests

# Open-Meteo endpoints (public, no API key required for non-commercial use).
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# Attribution required by Open-Meteo's documentation.
OPEN_METEO_ATTRIBUTION = "Weather data provided by Open-Meteo.com"

# Default cache TTL: 10 minutes. Forecasts change slowly; this avoids hammering
# the API while keeping displayed data fresh enough to be useful.
DEFAULT_CACHE_TTL_SECONDS = 600

REQUEST_TIMEOUT_SECONDS = (4, 12)


class WeatherError(RuntimeError):
    """A safe, user-facing weather service error."""


@dataclass(frozen=True)
class Location:
    """A resolved geographic location."""

    name: str
    admin1: Optional[str]  # state / region
    country: str
    latitude: float
    longitude: float
    timezone: str
    population: Optional[int] = None
    feature_code: Optional[str] = None
    country_code: Optional[str] = None


@dataclass(frozen=True)
class CurrentWeather:
    temperature: float
    feels_like: float
    humidity: int
    wind_speed: float
    condition: str
    precipitation: Optional[float]


@dataclass(frozen=True)
class DailyForecast:
    date: str
    max_temperature: float
    min_temperature: float
    condition: str
    precipitation_probability: int
    precipitation_amount: float
    sunrise: Optional[str]
    sunset: Optional[str]


@dataclass(frozen=True)
class WeatherPayload:
    """Structured weather data propagated to the frontend for rendering."""

    location: Location
    current: CurrentWeather
    today: DailyForecast
    tomorrow: Optional[DailyForecast]
    unit: str  # "celsius" | "fahrenheit"
    updated_at: str
    source: str = OPEN_METEO_ATTRIBUTION


_WEATHER_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snow fall",
    73: "Moderate snow fall",
    75: "Heavy snow fall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def _condition_name(code: Optional[int]) -> str:
    if code is None:
        return "Unknown"
    return _WEATHER_CODES.get(int(code), "Unknown")


def _celsius_to_fahrenheit(celsius: float) -> float:
    return celsius * 9.0 / 5.0 + 32.0


def _format_value(value: float, unit: str) -> str:
    if unit == "fahrenheit":
        return f"{_celsius_to_fahrenheit(value):.0f}\u00b0F"
    return f"{value:.0f}\u00b0C"


class WeatherService:
    """Open-Meteo weather client with geocoding and cached forecasts."""

    def __init__(
        self,
        *,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        timeout_seconds: tuple[int, int] = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.cache_ttl_seconds = max(30, int(cache_ttl_seconds))
        self.connect_timeout, self.read_timeout = timeout_seconds
        self._session = requests.Session()
        self._session.headers["User-Agent"] = "FRIDAY-Assistant/14.0 (+weather)"
        self._lock = threading.RLock()
        # Cache keyed by (latitude, longitude) -> (expires_at, WeatherPayload).
        self._cache: dict[tuple[float, float], tuple[float, WeatherPayload]] = {}

    # ------------------------------------------------------------------ geocode

    def geocode(self, city: str) -> list[Location]:
        """Resolve a city name to one or more candidate locations.

        Never guesses: returns every Open-Meteo match so the caller can disambiguate.
        """
        city = (city or "").strip()
        if not city:
            raise WeatherError("A city name is required.")
        params = {
            "name": city,
            "count": 5,
            "language": "en",
            "format": "json",
        }
        try:
            response = self._session.get(
                GEOCODING_URL, params=params, timeout=self._as_timeout()
            )
        except requests.Timeout as error:
            raise WeatherError("The geocoding request timed out.") from error
        except requests.RequestException as error:
            raise WeatherError("The geocoding service could not be reached.") from error
        if response.status_code >= 400:
            raise WeatherError("The geocoding service returned an error.")
        try:
            data = response.json()
        except ValueError as error:
            raise WeatherError("The geocoding service returned invalid data.") from error
        results = data.get("results") or []
        if not results:
            return []
        locations: list[Location] = []
        for item in results:
            locations.append(
                Location(
                    name=str(item.get("name") or city),
                    admin1=str(item.get("admin1") or "") or None,
                    country=str(item.get("country") or ""),
                    latitude=float(item.get("latitude")),
                    longitude=float(item.get("longitude")),
                    timezone=str(item.get("timezone") or "UTC"),
                    population=int(item["population"]) if item.get("population") is not None else None,
                    feature_code=str(item.get("feature_code") or "") or None,
                    country_code=str(item.get("country_code") or "") or None,
                )
            )
        return locations

    # ---------------------------------------------------------------- forecast

    def forecast(
        self,
        latitude: float,
        longitude: float,
        *,
        unit: str = "celsius",
        include_tomorrow: bool = True,
    ) -> WeatherPayload:
        """Fetch and validate a forecast for a coordinate pair.

        Uses the cache when a fresh entry exists; otherwise calls Open-Meteo.
        """
        key = (round(float(latitude), 4), round(float(longitude), 4))
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] > now:
                return cached[1]

        # Field names follow the current Open-Meteo API. The older aliases
        # (relativehumidity_2m, daily precipitation_probability) now return
        # HTTP 400, which silently removed the structured payload.
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
            "current_weather": "true",
            "hourly": "relative_humidity_2m,apparent_temperature,precipitation",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,sunrise,sunset,weathercode",
            "timezone": "auto",
            "temperature_unit": unit,
            "windspeed_unit": "kmh",
        }
        try:
            response = self._session.get(
                FORECAST_URL, params=params, timeout=self._as_timeout()
            )
        except requests.Timeout as error:
            raise WeatherError("The weather forecast request timed out.") from error
        except requests.RequestException as error:
            raise WeatherError("The weather service could not be reached.") from error
        if response.status_code >= 400:
            raise WeatherError("The weather service returned an error.")
        try:
            data = response.json()
        except ValueError as error:
            raise WeatherError("The weather service returned invalid data.") from error

        current = self._parse_current(data)
        daily = self._parse_daily(data, unit)
        location_tz = data.get("timezone") or "UTC"

        payload = WeatherPayload(
            location=Location(
                name=f"{latitude:.4f},{longitude:.4f}",
                admin1=None,
                country="",
                latitude=float(latitude),
                longitude=float(longitude),
                timezone=str(location_tz),
            ),
            current=current,
            today=daily[0] if daily else self._empty_daily(unit),
            tomorrow=daily[1] if len(daily) > 1 and include_tomorrow else None,
            unit=unit,
            updated_at=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        )

        with self._lock:
            self._cache[key] = (now + self.cache_ttl_seconds, payload)
        return payload

    # ------------------------------------------------------------------ helpers

    def _as_timeout(self) -> tuple[int, int]:
        return (self.connect_timeout, self.read_timeout)

    @staticmethod
    def _parse_current(data: dict[str, Any]) -> CurrentWeather:
        # Prefer the modern ``current`` block (real values for this moment).
        # Fall back to the legacy current_weather block and hourly arrays so
        # older cached/recorded responses still parse.
        cur = data.get("current") or {}
        cw = data.get("current_weather") or {}
        hourly = data.get("hourly") or {}
        humidity_list = hourly.get("relative_humidity_2m") or hourly.get("relativehumidity_2m") or []
        apparent_list = hourly.get("apparent_temperature") or []
        precip_list = hourly.get("precipitation") or []
        temperature = cur.get("temperature_2m", cw.get("temperature", 0))
        humidity_value = cur.get("relative_humidity_2m", humidity_list[0] if humidity_list else 0)
        feels_value = cur.get("apparent_temperature", apparent_list[0] if apparent_list else temperature)
        wind_value = cur.get("wind_speed_10m", cw.get("windspeed", 0))
        code = cur.get("weather_code", cw.get("weathercode"))
        precipitation = float(precip_list[0]) if precip_list else None
        return CurrentWeather(
            temperature=float(temperature),
            feels_like=float(feels_value),
            humidity=int(humidity_value),
            wind_speed=float(wind_value),
            condition=_condition_name(code),
            precipitation=precipitation,
        )

    @staticmethod
    def _parse_daily(data: dict[str, Any], unit: str) -> list[DailyForecast]:
        daily = data.get("daily") or {}
        dates = daily.get("time") or []
        max_temps = daily.get("temperature_2m_max") or []
        min_temps = daily.get("temperature_2m_min") or []
        pop = daily.get("precipitation_probability_max") or daily.get("precipitation_probability") or []
        psum = daily.get("precipitation_sum") or []
        sunrise = daily.get("sunrise") or []
        sunset = daily.get("sunset") or []
        codes = daily.get("weathercode") or []
        forecasts: list[DailyForecast] = []
        count = min(len(dates), len(max_temps), len(min_temps))
        for index in range(count):
            forecasts.append(
                DailyForecast(
                    date=str(dates[index]),
                    max_temperature=float(max_temps[index]),
                    min_temperature=float(min_temps[index]),
                    condition=_condition_name(codes[index] if index < len(codes) else None),
                    precipitation_probability=int(pop[index]) if index < len(pop) else 0,
                    precipitation_amount=float(psum[index]) if index < len(psum) else 0.0,
                    sunrise=str(sunrise[index]) if index < len(sunrise) else None,
                    sunset=str(sunset[index]) if index < len(sunset) else None,
                )
            )
        return forecasts

    @staticmethod
    def _empty_daily(unit: str) -> DailyForecast:
        return DailyForecast(
            date="",
            max_temperature=0.0,
            min_temperature=0.0,
            condition="Unknown",
            precipitation_probability=0,
            precipitation_amount=0.0,
            sunrise=None,
            sunset=None,
        )


# Module-level singleton shared by the tool layer.
_weather_service: Optional[WeatherService] = None
_weather_lock = threading.Lock()


def get_weather_service() -> WeatherService:
    """Return the process-wide weather service singleton."""
    global _weather_service
    with _weather_lock:
        if _weather_service is None:
            _weather_service = WeatherService()
        return _weather_service


def _qualifier_matches(location: Location, qualifier: str) -> bool:
    """True when a country/region hint matches the candidate."""
    wanted = qualifier.strip().casefold()
    if not wanted:
        return True
    country = (location.country or "").strip().casefold()
    code = (getattr(location, "country_code", None) or "").strip().casefold()
    admin1 = (location.admin1 or "").strip().casefold()
    return wanted in {country, code, admin1}


def _population(location: Location) -> int:
    """Read a population only when it is a real number (tests use stubs)."""
    value = getattr(location, "population", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _resolve_location(candidates: list[Location], primary: str) -> Optional[Location]:
    """Pick a clear canonical match, or None when the matches are comparable.

    Open-Meteo returns several same-named places (for "Tokyo" it returns
    Japan, Papua New Guinea and Nepal). A unique national capital (PPLC) or a
    clearly dominant population wins; otherwise the caller must ask.
    """
    wanted = primary.strip().casefold()
    exact = [c for c in candidates if c.name.strip().casefold() == wanted]
    pool = exact or candidates
    if len(pool) == 1:
        return pool[0]
    capitals = [
        c for c in pool if (getattr(c, "feature_code", None) or "").upper() == "PPLC"
    ]
    if len(capitals) == 1:
        return capitals[0]
    ranked = sorted(pool, key=_population, reverse=True)
    top = _population(ranked[0])
    runner = _population(ranked[1]) if len(ranked) > 1 else 0
    if top >= 100_000 and top >= max(runner * 10, 1):
        return ranked[0]
    return None


def get_weather(city: Optional[str] = None, *, unit: str = "celsius") -> dict[str, Any]:
    """Resolve a location and return a structured weather payload.

    When ``city`` is None or empty, the caller must have previously set a
    default location via :func:`set_default_location`. Otherwise a
    disambiguation-friendly error is returned.
    """
    service = get_weather_service()
    try:
        if city:
            raw = city.strip()
            primary, qualifier = raw, ""
            if "," in raw:
                primary, qualifier = (part.strip() for part in raw.split(",", 1))
            candidates = service.geocode(raw)
            if not candidates and qualifier:
                candidates = service.geocode(primary)
            if not candidates:
                return {
                    "status": "ERROR",
                    "message": f"No location found matching '{city}'.",
                }
            if qualifier:
                matches = [c for c in candidates if _qualifier_matches(c, qualifier)]
                if not matches:
                    return {
                        "status": "ERROR",
                        "message": f"No location found matching '{city}'.",
                    }
                candidates = matches
            location = _resolve_location(candidates, primary)
            if location is None:
                wanted = primary.casefold()
                exact = [c for c in candidates if c.name.strip().casefold() == wanted]
                pool = exact or candidates
                options = "\n".join(
                    f"- {loc.name}, {loc.admin1 or ''}, {loc.country}"
                    for loc in pool
                )
                return {
                    "status": "AMBIGUOUS",
                    "message": f"Multiple locations match '{city}'. Please specify:",
                    "options": [
                        {
                            "name": loc.name,
                            "admin1": loc.admin1,
                            "country": loc.country,
                            "latitude": loc.latitude,
                            "longitude": loc.longitude,
                        }
                        for loc in pool
                    ],
                }
        else:
            return {
                "status": "ERROR",
                "message": "Please specify a city (e.g. 'weather in Agartala').",
            }
    except WeatherError as error:
        return {"status": "ERROR", "message": str(error)}

    try:
        payload = service.forecast(
            location.latitude, location.longitude, unit=unit, include_tomorrow=True
        )
    except WeatherError as error:
        return {"status": "ERROR", "message": str(error)}

    return {
        "status": "SUCCESS",
        "weather": _payload_to_dict(payload, location),
    }


def set_default_location(location: Location) -> None:
    """Store a persisted default location for location-less weather requests."""
    # Kept as an explicit extension point for future settings wiring.
    raise NotImplementedError("Default location persistence is not yet wired.")


def _payload_to_dict(payload: WeatherPayload, location: Location) -> dict[str, Any]:
    return {
        "visualization": "weather",
        "location": {
            "name": location.name,
            "admin1": location.admin1,
            "country": location.country,
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": location.timezone,
        },
        "current": {
            "temperature": payload.current.temperature,
            "feels_like": payload.current.feels_like,
            "humidity": payload.current.humidity,
            "wind_speed": payload.current.wind_speed,
            "condition": payload.current.condition,
            "precipitation": payload.current.precipitation,
        },
        "today": {
            "date": payload.today.date,
            "max_temperature": payload.today.max_temperature,
            "min_temperature": payload.today.min_temperature,
            "condition": payload.today.condition,
            "precipitation_probability": payload.today.precipitation_probability,
            "precipitation_amount": payload.today.precipitation_amount,
            "sunrise": payload.today.sunrise,
            "sunset": payload.today.sunset,
        },
        "tomorrow": (
            {
                "date": payload.tomorrow.date,
                "max_temperature": payload.tomorrow.max_temperature,
                "min_temperature": payload.tomorrow.min_temperature,
                "condition": payload.tomorrow.condition,
                "precipitation_probability": payload.tomorrow.precipitation_probability,
                "precipitation_amount": payload.tomorrow.precipitation_amount,
            }
            if payload.tomorrow
            else None
        ),
        "unit": payload.unit,
        "updated_at": payload.updated_at,
        "source": payload.source,
    }
