"""Client adapter for the Czech/Nordic ista EcoTrend service."""

from __future__ import annotations

from collections import defaultdict
import copy
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import logging
import re
from typing import Any
from urllib.parse import quote

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from pyecotrend_ista.exception_classes import LoginError
from pyecotrend_ista.pyecotrend_ista import PyEcotrendIsta
import requests

_LOGGER = logging.getLogger(__name__)

CZECH_API_BASE_URL = "https://prod.istaonlinebeta.dk/"
CZECH_TOKEN_URL = f"{CZECH_API_BASE_URL}token"
CZECH_METERS_URL = f"{CZECH_API_BASE_URL}api/Meters"
CZECH_READING_URL = f"{CZECH_API_BASE_URL}api/GetReadingData"
CZECH_APP_VERSION = "3.2.1"

_REQUEST_TIMEOUT = 30
_PERIOD_MONTHLY_HISTORY = 2
_PERIOD_DAILY_HISTORY = 4
_MAX_METER_TYPES = 16
_MAX_READINGS_PER_RESPONSE = 5_000
_MAX_DECIMAL_DIGITS = 32
_MAX_DECIMAL_ADJUSTED_EXPONENT = 18
_MAX_RENDERED_DECIMAL_DIGITS = 40
_MAX_RENDERED_DECIMAL_ADJUSTED_EXPONENT = 24
_MIN_DECIMAL_EXPONENT = -12
_DOTNET_DATE = re.compile(r"^/Date\((?P<milliseconds>-?\d+)")
# Public protocol input copied from the provider's Unity client. It is not an
# account credential, and every byte is required for a compatible login proof.
_LOGIN_KDF_INPUT = "P@%5w0r]>3mll04##22"  # NOSONAR
_LOGIN_KDF_SALT = "(&(HBB%J&Y*B1-3mll04##22"
_CUBIC_METRE_UNITS = {"cbm", "cubicmeter", "cubicmetre", "m3", "m³"}
_HEATING_UNIT_ALIASES = {
    "díl",
    "dílků",
    "jednotka",
    "jednotky",
    "jednotek",
    "unit",
    "units",
}
_HEATING_UNIT = "jednotek"


def _value_case_insensitive(data: dict[str, Any], key: str, default: Any = None) -> Any:
    """Return a dictionary value without relying on server-side key casing."""
    wanted = key.casefold()
    for current_key, value in data.items():
        if current_key.casefold() == wanted:
            return value
    return default


def _unwrap_value(payload: Any, key: str) -> Any:
    """Unwrap the ``Type<T>.Value`` structure used by the Nordic API."""
    if not isinstance(payload, dict):
        return payload

    value = _value_case_insensitive(payload, key, payload)
    if isinstance(value, dict):
        for wrapper_key in ("Value", "_value"):
            unwrapped = _value_case_insensitive(value, wrapper_key)
            if unwrapped is not None:
                return unwrapped
    return value


def _add_months(value: date, months: int) -> date:
    """Add whole months while keeping the date valid."""
    month_index = value.year * 12 + value.month - 1 + months
    year, month_index = divmod(month_index, 12)
    month = month_index + 1
    month_lengths = (
        31,
        29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    )
    return date(year, month, min(value.day, month_lengths[month - 1]))


def _dotnet_timestamp(value: datetime) -> str:
    """Match the invariant-style ``DateTime.Now.ToString()`` used by the WebGL build."""
    hour = value.hour % 12 or 12
    suffix = "AM" if value.hour < 12 else "PM"
    return f"{value.month}/{value.day}/{value.year} {hour}:{value.minute:02}:{value.second:02} {suffix}"


def _login_proofs(
    username: str, password: str, now: datetime | None = None
) -> tuple[str, str]:
    """Build the two encrypted form values required by the current Czech login endpoint."""
    # SHA-1 is part of the provider's legacy PBKDF2 wire protocol here. This
    # derivation does not store passwords or provide transport security (TLS does).
    key_material = PBKDF2HMAC(
        algorithm=hashes.SHA1(),  # NOSONAR
        length=96,
        salt=_LOGIN_KDF_SALT.encode("ascii"),
        iterations=1000,
    ).derive(_LOGIN_KDF_INPUT.encode("ascii"))

    # The Unity client first consumes one Rijndael key/IV pair, then uses the
    # second pair for AesCryptoServiceProvider and the transmitted values.
    key = key_material[48:80]
    initialization_vector = key_material[80:96]
    timestamp = _dotnet_timestamp(now or datetime.now())

    def encrypt(value: str) -> str:
        padder = padding.PKCS7(128).padder()
        padded = padder.update(f"{value}_{timestamp}".encode()) + padder.finalize()
        # The fixed CBC framing is likewise mandated by the provider's request
        # format; changing its mode or IV would make the login proof invalid.
        encryptor = Cipher(
            algorithms.AES(key),
            modes.CBC(initialization_vector),  # NOSONAR - required by ista protocol
        ).encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
        return "".join(f"_{byte}" for byte in encrypted)

    return encrypt(username), encrypt(password)


def _parse_reading_date(value: Any) -> datetime | None:
    """Parse date formats emitted by the ASP.NET/Unity API."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None

    raw = value.strip()
    dotnet_match = _DOTNET_DATE.match(raw)
    if dotnet_match:
        return datetime.fromtimestamp(
            int(dotnet_match.group("milliseconds")) / 1000, tz=UTC
        )

    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        pass

    for date_format in ("%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%m-%Y", "%m/%Y"):
        try:
            return datetime.strptime(raw, date_format)
        except ValueError:
            continue
    return None


def _is_supported_decimal(
    value: Decimal,
    *,
    max_digits: int = _MAX_DECIMAL_DIGITS,
    max_adjusted_exponent: int = _MAX_DECIMAL_ADJUSTED_EXPONENT,
) -> bool:
    """Return whether a provider number is finite and safe to render."""
    if not value.is_finite():
        return False

    _sign, digits, exponent = value.as_tuple()
    return (
        isinstance(exponent, int)
        and len(digits) <= max_digits
        and exponent >= _MIN_DECIMAL_EXPONENT
        and value.adjusted() <= max_adjusted_exponent
    )


def _as_decimal(value: Any) -> Decimal | None:
    """Convert a bounded API number, including comma-decimal strings, to Decimal."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, (int, float)):
        decimal_value = Decimal(str(value))
    elif isinstance(value, str):
        normalized = value.strip().replace("\u00a0", "").replace(" ", "")
        if not normalized:
            return None
        if "," in normalized and "." in normalized:
            normalized = normalized.replace(".", "").replace(",", ".")
        else:
            normalized = normalized.replace(",", ".")
        try:
            decimal_value = Decimal(normalized)
        except InvalidOperation:
            return None
    else:
        return None

    return decimal_value if _is_supported_decimal(decimal_value) else None


def _decimal_string(value: Decimal) -> str | None:
    """Return a bounded representation compatible with the German parser."""
    if not _is_supported_decimal(
        value,
        max_digits=_MAX_RENDERED_DECIMAL_DIGITS,
        max_adjusted_exponent=_MAX_RENDERED_DECIMAL_ADJUSTED_EXPONENT,
    ):
        return None

    try:
        result = format(value, "f")
    except (InvalidOperation, ValueError) as _error:
        return None
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return result or "0"


def _identifier_string(value: Any) -> str:
    """Return stable text for string and numeric meter identifiers."""
    if isinstance(value, str):
        return value.strip()
    decimal_value = _as_decimal(value)
    if (
        decimal_value is not None
        and (decimal_text := _decimal_string(decimal_value)) is not None
    ):
        return decimal_text
    return str(value)


def _account_identifier(username: str, instance_id: Any) -> str:
    """Return a stable account identifier without exposing the login name."""
    login_hash = hashlib.sha256(username.strip().casefold().encode()).hexdigest()[:12]
    instance_part = re.sub(
        r"[^a-z0-9]+", "-", _identifier_string(instance_id).casefold()
    ).strip("-")
    return f"cz-{instance_part}-{login_hash}" if instance_part else f"cz-{login_hash}"


def _normalize_unit(value: Any, sensor_type: str) -> str:
    """Normalize API unit aliases to stable Home Assistant units."""
    unit = str(value or "").strip()
    compact = re.sub(r"[\s._()/-]+", "", unit.casefold())
    if sensor_type in {"warmwater", "water"} and compact in _CUBIC_METRE_UNITS:
        return "m³"
    if sensor_type == "heating" and compact in _HEATING_UNIT_ALIASES:
        return _HEATING_UNIT
    return unit


def _classify_meter(meter: dict[str, Any], meter_type: str) -> str | None:
    """Map Nordic meter labels to the three sensor types supported by this integration."""
    labels = [
        meter_type,
        str(_value_case_insensitive(meter, "METTYPE_CODE", "")),
        str(_value_case_insensitive(meter, "METCAT_LABEL", "")),
        str(_value_case_insensitive(meter, "Headline", "")),
    ]
    normalized = " ".join(labels).casefold()
    compact_type = re.sub(r"[^a-z0-9]", "", meter_type.casefold())

    if compact_type in {"hw", "hotwater", "warmwater"} or (
        ("tepl" in normalized or "hot water" in normalized) and "vod" in normalized
    ):
        return "warmwater"
    if (
        compact_type in {"cw", "coldwater", "water"}
        or "studen" in normalized
        or "cold water" in normalized
    ):
        return "water"
    if compact_type in {"heat", "heating", "hca", "energy"} or any(
        label in normalized for label in ("teplo", "topen", "heat", "radiator")
    ):
        return "heating"
    return None


def _meter_descriptor(meter: dict[str, Any]) -> tuple[str, str] | None:
    """Return the provider and normalized types for a supported meter."""
    meter_type = str(_value_case_insensitive(meter, "MeterType", "")).strip().lower()
    sensor_type = _classify_meter(meter, meter_type)
    if not meter_type or not sensor_type:
        return None
    return meter_type, sensor_type


def _meter_identifier(meter: dict[str, Any], meter_type: str, index: int) -> str:
    """Return the provider meter ID, with a stable fallback for incomplete records."""
    meter_id = _value_case_insensitive(meter, "METER_ID")
    if meter_id:
        return _identifier_string(meter_id)

    fallback_parts = [
        _identifier_string(part)
        for part in (
            _value_case_insensitive(meter, "METER_NO"),
            _value_case_insensitive(meter, "INST_NO"),
        )
        if part not in (None, "")
    ]
    return "-".join(fallback_parts) or f"{meter_type}-{index}"


def _normalized_meter(
    meter: dict[str, Any],
    index: int,
    meter_type: str,
    sensor_type: str,
) -> dict[str, Any]:
    """Normalize one physical meter to the Home Assistant payload shape."""
    reading_date = _parse_reading_date(_value_case_insensitive(meter, "Reading_date"))
    last_reading = _as_decimal(_value_case_insensitive(meter, "Last_Meter_Reading"))
    last_consumption = _as_decimal(
        _value_case_insensitive(meter, "Last_Meter_Consumption")
    )
    return {
        "id": _meter_identifier(meter, meter_type, index),
        "type": sensor_type,
        "meter_type": meter_type,
        "meter_number": str(_value_case_insensitive(meter, "METER_NO", "") or ""),
        "installation_number": _identifier_string(
            _value_case_insensitive(meter, "INST_NO", "") or ""
        ),
        "room": str(_value_case_insensitive(meter, "ROOM_DESCR", "") or ""),
        "label": str(
            _value_case_insensitive(
                meter,
                "Headline",
                _value_case_insensitive(meter, "MeterText", ""),
            )
            or ""
        ),
        "category": str(_value_case_insensitive(meter, "METCAT_LABEL", "") or ""),
        "unit": _normalize_unit(
            _value_case_insensitive(meter, "Unit", ""), sensor_type
        ),
        "value": _decimal_string(last_reading) if last_reading is not None else None,
        "last_consumption": _decimal_string(last_consumption)
        if last_consumption is not None
        else None,
        "reading_date": reading_date.isoformat() if reading_date is not None else None,
        "activation_date": _value_case_insensitive(meter, "Activation_date"),
        "deactivation_date": _value_case_insensitive(meter, "Deactivation_date"),
    }


def _normalized_meters(meters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize every supported physical meter."""
    normalized: list[dict[str, Any]] = []
    for index, meter in enumerate(meters, start=1):
        descriptor = _meter_descriptor(meter)
        if descriptor is None:
            continue
        normalized.append(_normalized_meter(meter, index, *descriptor))
    return normalized


def _supported_meter_types(
    meters: list[dict[str, Any]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return the first bounded set of unique supported provider meter types."""
    meter_types: dict[str, tuple[str, dict[str, Any]]] = {}
    for meter in meters:
        descriptor = _meter_descriptor(meter)
        if descriptor is None:
            continue
        meter_type, sensor_type = descriptor
        meter_type_key = meter_type.casefold()
        if meter_type_key in meter_types:
            continue
        if len(meter_types) >= _MAX_METER_TYPES:
            break
        meter_types[meter_type_key] = (sensor_type, meter)
    return meter_types


def _reading_series(
    readings_list: dict[str, Any] | None,
    meter: dict[str, Any],
    sensor_type: str,
    meter_type: str,
    period_name: str,
) -> tuple[str, list[Any]] | None:
    """Return a normalized, bounded reading series from a provider response."""
    if not readings_list:
        return None
    unit = _normalize_unit(
        _value_case_insensitive(
            readings_list,
            "Unit",
            _value_case_insensitive(meter, "Unit", ""),
        ),
        sensor_type,
    )
    readings = _value_case_insensitive(readings_list, "Readings", [])
    if not isinstance(readings, list):
        return None
    if len(readings) > _MAX_READINGS_PER_RESPONSE:
        _LOGGER.warning(
            "Ignoring %s excess Czech ista %s readings for meter type %s",
            len(readings) - _MAX_READINGS_PER_RESPONSE,
            period_name,
            meter_type,
        )
    return unit, readings[:_MAX_READINGS_PER_RESPONSE]


def _daily_reading(
    reading: Any,
    start: date,
    end: date,
) -> tuple[date, Decimal, Decimal | None] | None:
    """Parse one in-range daily provider reading."""
    if not isinstance(reading, dict):
        return None
    reading_date = _parse_reading_date(_value_case_insensitive(reading, "Date"))
    value = _as_decimal(_value_case_insensitive(reading, "Value"))
    if reading_date is None or value is None:
        return None
    day = reading_date.date()
    if not start <= day <= end:
        return None
    cumulative_value = _as_decimal(_value_case_insensitive(reading, "AkkumulativValue"))
    return day, value, cumulative_value


def _merge_daily_reading(
    grouped: dict[str, dict[date, dict[str, Any]]],
    sensor_type: str,
    day: date,
    value: Decimal,
    cumulative_value: Decimal | None,
    unit: str,
) -> None:
    """Merge one daily reading, rejecting incompatible units."""
    current = grouped[sensor_type].get(day)
    if current is None:
        grouped[sensor_type][day] = {
            "value": value,
            "cumulative_value": cumulative_value,
            "unit": unit,
        }
        return
    if current["unit"] != unit:
        _LOGGER.debug(
            "Skipping Czech ista %s daily value with incompatible units %s/%s",
            sensor_type,
            current["unit"],
            unit,
        )
        return

    current["value"] += value
    if cumulative_value is not None:
        current["cumulative_value"] = (
            current["cumulative_value"] or Decimal(0)
        ) + cumulative_value


def _daily_history(
    values_by_day: dict[date, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple[int, int], Decimal], str]:
    """Serialize daily readings and calculate their monthly totals."""
    daily: list[dict[str, Any]] = []
    monthly_values: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    unit = ""
    for day, values in sorted(values_by_day.items()):
        unit = str(values["unit"])
        value = values["value"]
        cumulative_value = values["cumulative_value"]
        daily.append(
            {
                "date": day.isoformat(),
                "value": _decimal_string(value),
                "cumulative_value": _decimal_string(cumulative_value)
                if cumulative_value is not None
                else None,
            }
        )
        monthly_values[(day.year, day.month)] += value
    return daily, monthly_values, unit


def _aggregate_summary(
    unit: str,
    daily: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return the latest values alongside the complete bounded histories."""
    latest_daily = daily[-1] if daily else {}
    latest_monthly = monthly[-1] if monthly else {}
    return {
        "unit": unit,
        "daily": daily,
        "monthly": monthly,
        "daily_value": latest_daily.get("value"),
        "daily_date": latest_daily.get("date"),
        "monthly_value": latest_monthly.get("value"),
        "monthly_year": latest_monthly.get("year"),
        "monthly_month": latest_monthly.get("month"),
        "cumulative_value": latest_daily.get("cumulative_value"),
    }


def _build_aggregates(
    grouped_daily: dict[str, dict[date, dict[str, Any]]],
) -> tuple[
    dict[str, dict[str, Any]], dict[tuple[int, int], dict[str, tuple[Decimal, str]]]
]:
    """Build sensor aggregates and the reusable consumption history."""
    aggregates: dict[str, dict[str, Any]] = {}
    monthly_consumptions: dict[tuple[int, int], dict[str, tuple[Decimal, str]]] = (
        defaultdict(dict)
    )
    for sensor_type, values_by_day in grouped_daily.items():
        daily, monthly_values, unit = _daily_history(values_by_day)
        monthly = [
            {
                "year": year,
                "month": month,
                "value": _decimal_string(value),
            }
            for (year, month), value in sorted(monthly_values.items())
        ]
        for (year, month), value in monthly_values.items():
            monthly_consumptions[(year, month)][sensor_type] = (value, unit)
        aggregates[sensor_type] = _aggregate_summary(unit, daily, monthly)
    return aggregates, monthly_consumptions


def _consumption_reading(sensor_type: str, value: Decimal, unit: str) -> dict[str, Any]:
    """Return one reading in the German API shape reused by the integration."""
    return {
        "type": sensor_type,
        "value": _decimal_string(value),
        "unit": unit,
        "additionalValue": None,
        "additionalUnit": unit,
        "estimated": False,
        "comparedConsumption": None,
        "comparedCost": None,
        "averageConsumption": None,
    }


def _consumption_history(
    grouped: dict[tuple[int, int], dict[str, tuple[Decimal, str]]],
) -> list[dict[str, Any]]:
    """Serialize grouped monthly readings in reverse chronological order."""
    return [
        {
            "date": {"month": month, "year": year},
            "readings": [
                _consumption_reading(sensor_type, value, unit)
                for sensor_type, (value, unit) in values.items()
            ],
        }
        for (year, month), values in sorted(grouped.items(), reverse=True)
    ]


def _monthly_reading(
    reading: Any,
    start: date,
    end: date,
) -> tuple[tuple[int, int], Decimal] | None:
    """Parse one in-range monthly provider reading."""
    if not isinstance(reading, dict):
        return None
    reading_date = _parse_reading_date(
        _value_case_insensitive(
            reading, "Date", _value_case_insensitive(reading, "Name")
        )
    )
    value = _as_decimal(_value_case_insensitive(reading, "Value"))
    if reading_date is None or value is None:
        return None
    month = (reading_date.year, reading_date.month)
    if not (start.year, start.month) <= month <= (end.year, end.month):
        return None
    return month, value


def _merge_monthly_reading(
    grouped: dict[tuple[int, int], dict[str, tuple[Decimal, str]]],
    month: tuple[int, int],
    sensor_type: str,
    value: Decimal,
    unit: str,
) -> None:
    """Merge one monthly reading, rejecting incompatible units."""
    values_for_month = grouped[month]
    current = values_for_month.get(sensor_type)
    if current is None:
        values_for_month[sensor_type] = (value, unit)
        return
    if current[1] != unit:
        _LOGGER.debug(
            "Skipping duplicate Czech ista %s value with incompatible units %s/%s",
            sensor_type,
            current[1],
            unit,
        )
        return
    values_for_month[sensor_type] = (current[0] + value, unit)


class CzechPyEcotrendIsta(PyEcotrendIsta):
    """Expose the Czech/Nordic service through the interface used by the integration."""

    def __init__(
        self,
        email: str,
        password: str,
        totp: str | None = None,
        session: requests.Session | None = None,
    ) -> None:
        """Initialize the Czech client; TOTP is currently not used by this service."""
        del totp
        self._email = email.strip()
        self._password = password
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
                ),
            }
        )
        self._access_token: str | None = None
        self._account: dict[str, Any] = {}
        self._meters: list[dict[str, Any]] = []
        self._consumption_cache: dict[str, Any] | None = None
        self._uuid = ""
        self._support_code = ""

    @property
    def access_token(self) -> str | None:
        """Return the current bearer token."""
        return self._access_token

    def login(self, **kwargs: Any) -> None:
        """Authenticate and load the meters available to the Czech account."""
        del kwargs
        self._consumption_cache = None
        value1, value2 = _login_proofs(self._email, self._password)
        response = self.session.post(
            CZECH_TOKEN_URL,
            data={
                "grant_type": "password",
                "username": self._email,
                "password": self._password,
                "value1": value1,
                "value2": value2,
            },
            timeout=_REQUEST_TIMEOUT,
        )
        if response.status_code in (400, 401):
            try:
                error = response.json().get(
                    "error_description", "Invalid username or password"
                )
            except (ValueError, AttributeError) as _error:
                error = "Invalid username or password"
            raise LoginError(error)
        response.raise_for_status()

        token_data = response.json()
        access_token = _value_case_insensitive(token_data, "access_token")
        if not access_token:
            raise LoginError("The Czech ista service did not return an access token")
        self._access_token = str(access_token)

        instance_id = _value_case_insensitive(token_data, "InstanceId")
        self._uuid = _account_identifier(
            self._email,
            "" if instance_id in (None, "", 0, "0") else instance_id,
        )
        self._support_code = self._uuid
        self._account = {
            "firstName": _value_case_insensitive(token_data, "FirstName", ""),
            "email": _value_case_insensitive(token_data, "Email", self._email),
            "country": "CZ",
            "locale": _value_case_insensitive(token_data, "Language", "cz"),
            "tosUpdated": None,
            "supportCode": self._support_code,
            "consumptionUnitUuids": [self._uuid],
            "residentAndConsumptionUuidsMap": {self._uuid: self._uuid},
        }
        self._meters = self._get_meters()

    def logout(self) -> None:
        """Discard the local token; the Nordic service exposes no logout call."""
        self._access_token = None

    def get_uuids(self) -> list[str]:
        """Return one account-scoped consumption unit."""
        return [self._uuid] if self._uuid else []

    def get_support_code(self) -> str:
        """Return a stable identifier for filenames and the device title."""
        return self._support_code

    def get_version(self) -> str:
        """Return the Czech web application version used to derive this adapter."""
        return f"CZ Nordic {CZECH_APP_VERSION}"

    def get_account(self) -> dict[str, Any]:
        """Return normalized account metadata expected by the entity code."""
        return self._account

    def _authorization_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise LoginError("The Czech ista account is not authenticated")
        return {"Authorization": f"bearer {self._access_token}"}

    def _get_meters(self) -> list[dict[str, Any]]:
        response = self.session.get(
            CZECH_METERS_URL,
            headers=self._authorization_headers(),
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        meters = _unwrap_value(response.json(), "Meters")
        if meters is None:
            return []
        if isinstance(meters, dict):
            meters = _value_case_insensitive(meters, "meters", [])
        if not isinstance(meters, list):
            _LOGGER.warning(
                "Unexpected Czech ista meter response: %s", type(meters).__name__
            )
            return []
        return [meter for meter in meters if isinstance(meter, dict)]

    def _get_readings(
        self,
        meter_type: str,
        start: date,
        end: date,
        period: int = _PERIOD_MONTHLY_HISTORY,
    ) -> dict[str, Any] | None:
        url = f"{CZECH_READING_URL}/{start:%d-%m-%Y}/{end:%d-%m-%Y}/{period}/{quote(meter_type, safe='')}"
        response = self.session.get(
            url,
            headers=self._authorization_headers(),
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        readings = _unwrap_value(response.json(), "readingsList")
        return readings if isinstance(readings, dict) else None

    def _daily_groups(
        self,
        meter_types: dict[str, tuple[str, dict[str, Any]]],
        start: date,
        end: date,
    ) -> dict[str, dict[date, dict[str, Any]]]:
        """Load, validate and group daily readings for supported meter types."""
        grouped: dict[str, dict[date, dict[str, Any]]] = defaultdict(dict)
        for meter_type, (sensor_type, meter) in meter_types.items():
            series = _reading_series(
                self._get_readings(meter_type, start, end, _PERIOD_DAILY_HISTORY),
                meter,
                sensor_type,
                meter_type,
                "daily",
            )
            if series is None:
                continue
            unit, readings = series
            for reading in readings:
                parsed = _daily_reading(reading, start, end)
                if parsed is None:
                    continue
                day, value, cumulative_value = parsed
                _merge_daily_reading(
                    grouped, sensor_type, day, value, cumulative_value, unit
                )
        return grouped

    def _monthly_groups(
        self,
        meter_types: dict[str, tuple[str, dict[str, Any]]],
        start: date,
        end: date,
    ) -> dict[tuple[int, int], dict[str, tuple[Decimal, str]]]:
        """Load, validate and group monthly readings for supported meter types."""
        grouped: dict[tuple[int, int], dict[str, tuple[Decimal, str]]] = defaultdict(
            dict
        )
        for meter_type, (sensor_type, meter) in meter_types.items():
            series = _reading_series(
                self._get_readings(meter_type, start, end),
                meter,
                sensor_type,
                meter_type,
                "monthly",
            )
            if series is None:
                continue
            unit, readings = series
            for reading in readings:
                parsed = _monthly_reading(reading, start, end)
                if parsed is None:
                    continue
                month, value = parsed
                _merge_monthly_reading(grouped, month, sensor_type, value, unit)
        return grouped

    def get_home_assistant_data(self) -> dict[str, Any]:
        """Return physical meters and daily/monthly aggregate histories for Home Assistant."""
        if not self._meters:
            self._meters = self._get_meters()

        today = datetime.now(UTC).astimezone().date()
        start = _add_months(today, -12)
        meter_types = _supported_meter_types(self._meters)
        grouped_daily = self._daily_groups(meter_types, start, today)
        aggregates, monthly_consumptions = _build_aggregates(grouped_daily)
        self._consumption_cache = {
            "consumptions": _consumption_history(monthly_consumptions),
            "costs": [],
        }

        return {
            "meters": _normalized_meters(self._meters),
            "aggregates": aggregates,
        }

    def get_consumption_data(self, obj_uuid: str | None = None) -> dict[str, Any]:
        """Normalize Czech chart readings to the German API shape reused by ``consum_raw``."""
        del obj_uuid
        if self._consumption_cache is not None:
            return copy.deepcopy(self._consumption_cache)
        if not self._meters:
            self._meters = self._get_meters()

        today = datetime.now(UTC).astimezone().date()
        start = _add_months(today, -12)
        meter_types = _supported_meter_types(self._meters)
        grouped = self._monthly_groups(meter_types, start, today)
        result = {
            "consumptions": _consumption_history(grouped),
            "costs": [],
        }
        self._consumption_cache = result
        return copy.deepcopy(result)
