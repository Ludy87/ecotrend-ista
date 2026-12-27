"""Tests for account update flows."""

import asyncio
from types import SimpleNamespace

from custom_components.ecotrend_ista import config_flow


def test_reauth_updates_credentials_without_changing_account(monkeypatch):
    """Verify the expected behavior."""
    entry = SimpleNamespace(
        data={"email": "account", "password": "old", "mfa_code": ""},
        options={"URL": "cz_url", "update_interval": 12},
    )
    flow = config_flow.IstaConfigFlow()
    flow.hass = object()
    seen = {}

    async def validate(_hass, data):
        seen.update(data)
        return {"title": "account"}

    def finish(target, **kwargs):
        assert target is entry
        return kwargs

    monkeypatch.setattr(flow, "_get_reauth_entry", lambda: entry, raising=False)
    monkeypatch.setattr(flow, "async_update_reload_and_abort", finish, raising=False)
    monkeypatch.setattr(config_flow, "validate_input", validate)
    result = asyncio.run(
        flow.async_step_reauth_confirm({"password": "new", "mfa_code": "12 34"})
    )
    assert seen["URL"] == "cz_url"
    assert result["data_updates"] == {
        "email": "account",
        "password": "new",
        "mfa_code": "1234",
    }
    assert result["options"] == entry.options


def test_reconfigure_preserves_account_and_interval(monkeypatch):
    """Verify the expected behavior."""
    entry = SimpleNamespace(
        data={"email": "account", "password": "old", "mfa_code": ""},
        options={"URL": "de_url", "update_interval": 12},
    )
    flow = config_flow.IstaConfigFlow()
    flow.hass = object()

    async def validate(_hass, data):
        assert data["URL"] == "cz_url"
        assert data["email"] == "account"
        return {"title": "account"}

    monkeypatch.setattr(flow, "_get_reconfigure_entry", lambda: entry, raising=False)
    monkeypatch.setattr(
        flow,
        "async_update_reload_and_abort",
        lambda _entry, **kwargs: kwargs,
        raising=False,
    )
    monkeypatch.setattr(config_flow, "validate_input", validate)
    result = asyncio.run(
        flow.async_step_reconfigure({"URL": "cz_url", "password": "new"})
    )
    assert result["options"] == {"URL": "cz_url", "update_interval": 12}
    assert result["data_updates"]["email"] == "account"
