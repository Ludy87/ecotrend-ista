"""Tests for setup error handling and diagnostics."""

import asyncio
from types import SimpleNamespace

from custom_components.ecotrend_ista import coordinator, diagnostics
from pyecotrend_ista.exception_classes import LoginError, ServerError
import pytest

from homeassistant.config_entries import ConfigEntryAuthFailed, ConfigEntryNotReady


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(LoginError(), ConfigEntryAuthFailed), (ServerError(), ConfigEntryNotReady)],
)
def test_setup_login_maps_errors(monkeypatch, failure, expected):
    """Verify the expected behavior."""

    class Hass:
        async def async_add_executor_job(self, func):
            return func()

    class Client:
        def login(self):
            raise failure

    entry = SimpleNamespace(data={}, options={}, entry_id="test")
    instance = coordinator.IstaDataUpdateCoordinator(Hass(), entry)
    monkeypatch.setattr(coordinator, "login_account", lambda *args: Client())
    setup = instance.init()
    with pytest.raises(expected):
        asyncio.run(setup)


def test_german_diagnostics_never_returns_raw_data():
    """Verify the expected behavior."""
    raw = SimpleNamespace(
        to_dict=lambda: {
            "last_value": {"heating": 123},
            "email": "private@example.com",
        }
    )
    entry = SimpleNamespace(
        options={"URL": "de_url"},
        runtime_data=SimpleNamespace(data={"private-id": raw}),
    )
    result = asyncio.run(diagnostics.async_get_config_entry_diagnostics(None, entry))
    assert result == {
        "unit_count": 1,
        "units": [
            {"has_last_value": True, "has_custom_value": False, "has_costs": False}
        ],
    }
