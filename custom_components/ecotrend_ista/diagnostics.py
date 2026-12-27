"""Diagnostics support for ista EcoTrend."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_URL
from .coordinator import IstaDataUpdateCoordinator


def _meter_types(meter_items: list[Any]) -> list[str]:
    """Return the distinct public meter types."""
    return sorted(
        {
            str(meter["type"])
            for meter in meter_items
            if isinstance(meter, dict) and meter.get("type") is not None
        }
    )


def _summarize_aggregate(aggregate: dict[str, Any]) -> dict[str, Any]:
    """Return non-sensitive metadata for one aggregate."""
    daily = aggregate.get("daily")
    monthly = aggregate.get("monthly")
    return {
        "unit": aggregate.get("unit"),
        "daily_reading_count": len(daily) if isinstance(daily, list) else 0,
        "monthly_reading_count": len(monthly) if isinstance(monthly, list) else 0,
        "has_latest_daily_value": aggregate.get("daily_value") is not None,
        "has_latest_monthly_value": aggregate.get("monthly_value") is not None,
    }


def _summarize_aggregates(aggregates: Any) -> dict[str, dict[str, Any]]:
    """Return non-sensitive metadata for all valid aggregates."""
    if not isinstance(aggregates, dict):
        return {}

    summary: dict[str, dict[str, Any]] = {}
    for consumption_type, aggregate in aggregates.items():
        if not isinstance(consumption_type, str) or not isinstance(aggregate, dict):
            continue
        summary[consumption_type] = _summarize_aggregate(aggregate)
    return summary


def _czech_diagnostics(data: Any) -> dict[str, Any]:
    """Return a privacy-safe summary of Czech account data."""
    if not isinstance(data, dict):
        return {"meter_count": 0, "meter_types": [], "aggregates": {}}

    meters = data.get("meters")
    meter_items = meters if isinstance(meters, list) else []

    return {
        "meter_count": len(meter_items),
        "meter_types": _meter_types(meter_items),
        "aggregates": _summarize_aggregates(data.get("aggregates")),
    }


# Home Assistant requires an async diagnostics callback.
async def async_get_config_entry_diagnostics(  # NOSONAR
    _hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: IstaDataUpdateCoordinator = entry.runtime_data
    if entry.options.get(CONF_URL) == "cz_url":
        return _czech_diagnostics(coordinator.data)
    data = coordinator.data if isinstance(coordinator.data, dict) else {}
    summaries = []
    for raw in data.values():
        if not hasattr(raw, "to_dict"):
            continue
        payload = raw.to_dict()
        if not isinstance(payload, dict):
            continue
        summaries.append(
            {
                "has_last_value": bool(payload.get("last_value")),
                "has_custom_value": bool(payload.get("last_custom_value")),
                "has_costs": bool(payload.get("last_costs")),
            }
        )
    return {"unit_count": len(data), "units": summaries}
