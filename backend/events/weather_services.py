"""Open-Meteo weather integration for eligible outdoor events.

Successful parsed provider forecasts are cached briefly through Django's
configured cache. Only successful forecasts are cached; failures are not.

Note: Django's default LocMemCache is per-process. It avoids repeated
requests within a worker, but it is not shared between production worker
processes, so each process may fetch its own copy after a miss or expiry.
"""

import json
import math
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.cache import cache
from django.utils import timezone

from .models import Event


OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_TIMEOUT_SECONDS = 5
OPEN_METEO_FORECAST_DAYS = 16
OPEN_METEO_CACHE_TTL_SECONDS = 30 * 60
OPEN_METEO_CACHE_KEY_PREFIX = "weather:v1:forecast"
MAX_RESPONSE_BYTES = 64 * 1024
EVENT_FORECAST_WINDOW_DAYS = 7
EVENT_FORECAST_DISPLAY_DAYS = 7

ATTRIBUTION = {
    "text": "Weather data by Open-Meteo.com",
    "url": "https://open-meteo.com/",
}

DAILY_FIELDS = (
    ("weather_code", "weather_code"),
    ("temperature_2m_max", "temperature_max_c"),
    ("temperature_2m_min", "temperature_min_c"),
    ("precipitation_probability_max", "precipitation_probability_max_percent"),
    ("precipitation_sum", "precipitation_sum_mm"),
    ("wind_speed_10m_max", "wind_speed_max_kmh"),
    ("wind_gusts_10m_max", "wind_gusts_max_kmh"),
    ("uv_index_max", "uv_index_max"),
)
_REQUESTED_VARIABLES = tuple(
    provider_name for provider_name, _ in DAILY_FIELDS
)
_EXPECTED_DAY_KEYS = frozenset(
    ["date"] + [normalized_name for _, normalized_name in DAILY_FIELDS]
)
_LATITUDE_MIN = Decimal("-90")
_LATITUDE_MAX = Decimal("90")
_LONGITUDE_MIN = Decimal("-180")
_LONGITUDE_MAX = Decimal("180")


class _ProviderResponseError(Exception):
    """Raised when an Open-Meteo response fails validation."""


def _unavailable(reason):
    return {"available": False, "reason": reason}


def _coordinate_decimal(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        coordinate = value
    else:
        try:
            coordinate = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
    if not coordinate.is_finite():
        return None
    return coordinate


def _format_coordinate(coordinate):
    text = format(coordinate.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-0"):
        return "0"
    return text


def _validate_timezone(timezone_name):
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise _ProviderResponseError
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise _ProviderResponseError from None
    return timezone_name


def _parse_number(raw_value, *, integer=False):
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise _ProviderResponseError
    try:
        numeric_value = float(raw_value)
    except (OverflowError, TypeError, ValueError):
        raise _ProviderResponseError from None
    if not math.isfinite(numeric_value):
        raise _ProviderResponseError
    if integer:
        if not numeric_value.is_integer():
            raise _ProviderResponseError
        return int(numeric_value)
    return numeric_value


def _parse_provider_forecast(payload):
    if not isinstance(payload, dict):
        raise _ProviderResponseError

    timezone_name = _validate_timezone(payload.get("timezone"))

    daily = payload.get("daily")
    if not isinstance(daily, dict):
        raise _ProviderResponseError

    raw_dates = daily.get("time")
    if not isinstance(raw_dates, list) or not raw_dates:
        raise _ProviderResponseError

    parsed_dates = []
    previous_date = None
    for raw_date in raw_dates:
        if not isinstance(raw_date, str):
            raise _ProviderResponseError
        try:
            parsed_date = date.fromisoformat(raw_date)
        except (TypeError, ValueError):
            raise _ProviderResponseError from None
        if parsed_date.isoformat() != raw_date:
            raise _ProviderResponseError
        if previous_date is not None and parsed_date <= previous_date:
            raise _ProviderResponseError
        parsed_dates.append(parsed_date)
        previous_date = parsed_date

    daily_values = {}
    for provider_name, _ in DAILY_FIELDS:
        values = daily.get(provider_name)
        if not isinstance(values, list) or len(values) != len(parsed_dates):
            raise _ProviderResponseError
        daily_values[provider_name] = values

    days = []
    for index, parsed_date in enumerate(parsed_dates):
        day = {"date": parsed_date.isoformat()}
        for provider_name, normalized_name in DAILY_FIELDS:
            day[normalized_name] = _parse_number(
                daily_values[provider_name][index],
                integer=provider_name == "weather_code",
            )
        days.append(day)

    return {
        "timezone": timezone_name,
        "days": days,
    }


def _is_valid_cached_forecast(value):
    if not isinstance(value, dict):
        return False
    if set(value.keys()) != {"timezone", "days"}:
        return False
    try:
        _validate_timezone(value.get("timezone"))
    except _ProviderResponseError:
        return False

    days = value.get("days")
    if not isinstance(days, list) or not days:
        return False

    previous_date = None
    for day in days:
        if not isinstance(day, dict) or set(day.keys()) != _EXPECTED_DAY_KEYS:
            return False
        raw_date = day.get("date")
        if not isinstance(raw_date, str):
            return False
        try:
            parsed_date = date.fromisoformat(raw_date)
        except (TypeError, ValueError):
            return False
        if parsed_date.isoformat() != raw_date:
            return False
        if previous_date is not None and parsed_date <= previous_date:
            return False
        previous_date = parsed_date

        for provider_name, normalized_name in DAILY_FIELDS:
            try:
                _parse_number(
                    day.get(normalized_name),
                    integer=provider_name == "weather_code",
                )
            except _ProviderResponseError:
                return False
    return True


def _get_cached_forecast(cache_key):
    try:
        cached = cache.get(cache_key)
    except Exception:
        # Cache outages must not break weather responses or leak details.
        return None
    if not _is_valid_cached_forecast(cached):
        return None
    return cached


def _store_cached_forecast(cache_key, forecast):
    try:
        cache.set(
            cache_key,
            forecast,
            timeout=OPEN_METEO_CACHE_TTL_SECONDS,
        )
    except Exception:
        # A failed cache write must not turn a valid forecast into an error.
        return


def _fetch_provider_forecast(latitude, longitude):
    query = urllib.parse.urlencode(
        {
            "latitude": latitude,
            "longitude": longitude,
            "daily": ",".join(_REQUESTED_VARIABLES),
            "timezone": "auto",
            "forecast_days": OPEN_METEO_FORECAST_DAYS,
        }
    )
    url = f"{OPEN_METEO_FORECAST_URL}?{query}"
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(
            request,
            timeout=OPEN_METEO_TIMEOUT_SECONDS,
        ) as response:
            status_code = getattr(response, "status", None)
            if status_code is None:
                getcode = getattr(response, "getcode", None)
                if callable(getcode):
                    status_code = getcode()
            if (
                isinstance(status_code, int)
                and not isinstance(status_code, bool)
                and status_code != 200
            ):
                return None
            raw_body = response.read(MAX_RESPONSE_BYTES + 1)
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        socket.timeout,
        OSError,
    ):
        return None

    if not isinstance(raw_body, (bytes, bytearray)):
        return None
    if len(raw_body) > MAX_RESPONSE_BYTES:
        return None

    try:
        decoded_body = bytes(raw_body).decode("utf-8")
        payload = json.loads(decoded_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    try:
        return _parse_provider_forecast(payload)
    except _ProviderResponseError:
        return None


def _select_event_forecast(event, parsed_forecast, now):
    try:
        tzinfo = ZoneInfo(parsed_forecast["timezone"])
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return None

    local_start_date = event.start_date.astimezone(tzinfo).date()
    local_end_date = event.end_date.astimezone(tzinfo).date()
    current_local_date = now.astimezone(tzinfo).date()

    # Display today plus the next six local calendar dates inclusive.
    display_start = max(local_start_date, current_local_date)
    display_end = min(
        local_end_date,
        current_local_date + timedelta(days=EVENT_FORECAST_DISPLAY_DAYS - 1),
    )
    if display_start > display_end:
        return None

    forecast = []
    for day in parsed_forecast["days"]:
        day_date = date.fromisoformat(day["date"])
        if display_start <= day_date <= display_end:
            forecast.append(dict(day))

    if not forecast:
        return None

    return {
        "available": True,
        "timezone": parsed_forecast["timezone"],
        "forecast": forecast,
        "attribution": dict(ATTRIBUTION),
    }


def get_event_weather(event):
    """Return normalized weather availability for an event.

    Expected ineligible and provider-failure outcomes return an unavailable
    dictionary rather than raising. Unexpected programming errors propagate.
    """
    if not event.is_outdoor:
        return _unavailable("INDOOR_EVENT")

    if event.latitude is None or event.longitude is None:
        return _unavailable("MISSING_COORDINATES")

    latitude = _coordinate_decimal(event.latitude)
    longitude = _coordinate_decimal(event.longitude)
    if (
        latitude is None
        or longitude is None
        or not _LATITUDE_MIN <= latitude <= _LATITUDE_MAX
        or not _LONGITUDE_MIN <= longitude <= _LONGITUDE_MAX
    ):
        return _unavailable("INVALID_COORDINATES")

    if event.status in (Event.Status.CANCELLED, Event.Status.COMPLETED):
        return _unavailable("EVENT_NOT_ACTIVE")

    now = timezone.now()
    if (
        event.start_date > now + timedelta(days=EVENT_FORECAST_WINDOW_DAYS)
        or event.end_date < now
    ):
        return _unavailable("OUTSIDE_FORECAST_WINDOW")

    latitude_text = _format_coordinate(latitude)
    longitude_text = _format_coordinate(longitude)
    cache_key = (
        f"{OPEN_METEO_CACHE_KEY_PREFIX}:{latitude_text}:{longitude_text}"
    )

    parsed_forecast = _get_cached_forecast(cache_key)
    if parsed_forecast is None:
        parsed_forecast = _fetch_provider_forecast(
            latitude_text,
            longitude_text,
        )
        if parsed_forecast is None:
            return _unavailable("WEATHER_UNAVAILABLE")
        _store_cached_forecast(cache_key, parsed_forecast)

    result = _select_event_forecast(event, parsed_forecast, now)
    if result is None:
        return _unavailable("WEATHER_UNAVAILABLE")
    return result
