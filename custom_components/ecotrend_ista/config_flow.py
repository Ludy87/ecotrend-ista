"""Config flow for ista EcoTrend Version 3."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import logging
from typing import Any

import probatio
from pyecotrend_ista.exception_classes import LoginError, ServerError
from pyecotrend_ista.pyecotrend_ista import PyEcotrendIsta
import requests

from homeassistant import config_entries, core
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import CONF_MFA, CONF_UPDATE_INTERVAL, CONF_URL, DOMAIN, MANUFACTURER
from .const_schema import DATA_SCHEMA_EMAIL, URL_SELECTOR, URL_SELECTORS
from .czech_client import CzechPyEcotrendIsta

_LOGGER = logging.getLogger(__name__)


def login_account(
    hass: core.HomeAssistant, data: Mapping[str, Any], demo: bool = False
) -> PyEcotrendIsta:
    """Log into an Ecotrend-Ista account and return an account instance."""
    del hass, demo
    account_class = (
        CzechPyEcotrendIsta if data.get(CONF_URL) == "cz_url" else PyEcotrendIsta
    )
    return account_class(
        email=data.get(CONF_EMAIL, None),
        password=data.get(CONF_PASSWORD, None),
        totp=data.get(CONF_MFA, "").replace(" ", ""),
        session=requests.Session(),
    )


async def validate_input(
    hass: core.HomeAssistant, data: dict[str, Any]
) -> dict[str, str]:
    """Validate the user input allows us to connect.
    Data has the keys from DATA_SCHEMA_EMAIL with values provided by the user.
    """  # noqa: D205
    if CONF_URL not in data or data[CONF_URL] not in URL_SELECTORS:
        raise NotSupportedURL

    if data[CONF_URL] == "de_url":
        # pylint: disable=no-value-for-parameter
        try:
            probatio.Email()(data.get(CONF_EMAIL))
        except probatio.Invalid as error:
            raise probatio.Invalid(error) from error
    elif not str(data.get(CONF_EMAIL, "")).strip():
        raise probatio.Invalid("Username is required")

    account = login_account(hass, data)

    login_info = None
    try:
        login_info = await hass.async_add_executor_job(account.login)
    except LoginError as error:
        raise LoginError(error) from error
    except requests.ConnectionError as error:
        raise requests.ConnectionError from error
    except requests.ReadTimeout as error:
        raise requests.ReadTimeout from error
    except requests.Timeout as error:
        raise requests.Timeout from error

    return {
        "title": f"{MANUFACTURER} {account.get_support_code()} {'' if not login_info or login_info != 'Demo' else login_info}"
    }


class NotSupportedURL(Exception):
    """Custom error class for not supported URL."""


class IstaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for ista EcoTrend Version 3."""

    VERSION = 1

    @staticmethod
    @core.callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return IstaOptionsFlowHandler(config_entry)

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        return await self.async_step_german(user_input=user_input)

    async def async_step_german(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            unique_id = f"{user_input[CONF_EMAIL]}"
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()

            info = None

            try:
                info = await validate_input(self.hass, user_input)
            except LoginError:
                errors["base"] = "auth_inval"
            except NotSupportedURL:
                errors["base"] = "not_allowed"
            except probatio.Invalid:
                errors["base"] = "no_email"
            except requests.ConnectionError:
                errors["base"] = "cannot_connect"
            except (requests.ReadTimeout, requests.Timeout) as _error:
                errors["base"] = "timeout_connect"
            except Exception:  # noqa: BLE001
                errors["base"] = "unknown"

            if info:
                return self.async_create_entry(
                    title=info["title"],
                    data={
                        CONF_EMAIL: user_input[CONF_EMAIL],
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_MFA: user_input.get(CONF_MFA, "").replace(" ", ""),
                    },
                    options={
                        CONF_URL: user_input[CONF_URL],
                        CONF_UPDATE_INTERVAL: user_input[CONF_UPDATE_INTERVAL],
                        # "dev_demo": user_input["dev_demo"],
                    },
                )

        return self.async_show_form(
            step_id="german",
            data_schema=probatio.Schema(DATA_SCHEMA_EMAIL),
            errors=errors,
            last_step=True,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Start reauthentication for an existing account."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Validate replacement credentials for the existing account."""
        return await self._async_account_update(
            self._get_reauth_entry(), user_input, reconfigure=False
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Update the login portal for the existing account."""
        return await self._async_account_update(
            self._get_reconfigure_entry(), user_input, reconfigure=True
        )

    async def _async_account_update(
        self,
        entry: config_entries.ConfigEntry,
        user_input: dict[str, Any] | None,
        *,
        reconfigure: bool,
    ) -> FlowResult:
        """Validate changes without changing the account identifier."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = dict(entry.data)
            data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
            data[CONF_MFA] = user_input.get(CONF_MFA, "").replace(" ", "")
            data[CONF_URL] = user_input.get(
                CONF_URL, entry.options.get(CONF_URL, "de_url")
            )
            try:
                await validate_input(self.hass, data)
            except LoginError:
                errors["base"] = "auth_inval"
            except (requests.ConnectionError, requests.Timeout, ServerError) as _error:
                errors["base"] = "cannot_connect"
            except (NotSupportedURL, probatio.Invalid) as _error:
                errors["base"] = "not_allowed"
            else:
                options = {**entry.options, CONF_URL: data.pop(CONF_URL)}
                return self.async_update_reload_and_abort(
                    entry, data_updates=data, options=options
                )

        schema: dict[Any, Any] = {
            probatio.Required(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            probatio.Optional(CONF_MFA, default=""): TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT)
            ),
        }
        if reconfigure:
            schema[
                probatio.Required(
                    CONF_URL, default=entry.options.get(CONF_URL, "de_url")
                )
            ] = URL_SELECTOR
        return self.async_show_form(
            step_id="reconfigure" if reconfigure else "reauth_confirm",
            data_schema=probatio.Schema(schema),
            errors=errors,
        )

    async def async_step_import(self, import_data: dict[str, Any]):
        """Import ista EcoTrend Version 3 config from configuration.yaml."""

        _import_data = copy.deepcopy(import_data)
        _import_data[CONF_PASSWORD] = "*****"
        if import_data is None:
            _LOGGER.error(import_data)
            return self.async_abort(reason="No configuration to import.")
        self._async_abort_entries_match({CONF_EMAIL: import_data[CONF_EMAIL]})
        # Verarbeite die importierten Konfigurationsdaten weiter
        import_data[CONF_URL] = "de_url"
        import_data[CONF_UPDATE_INTERVAL] = 24
        import_data[CONF_MFA] = ""
        _LOGGER.debug(
            "Starting import of sensor from configuration.yaml - %s", _import_data
        )
        return await self.async_step_german(import_data)


def validate_options_input(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate the user input allows us to connect. Data has the keys from DATA_SCHEMA with values provided by the user."""

    errors = {}
    if CONF_URL not in user_input or user_input[CONF_URL] not in URL_SELECTORS:
        errors["base"] = "not_allowed"
    return errors


class IstaOptionsFlowHandler(config_entries.OptionsFlowWithConfigEntry):
    """Handle a option flow."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle options flow."""
        options = self.options
        errors: dict[str, str] = {}
        current_url = options.get(CONF_URL, "de_url")
        data_schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_UPDATE_INTERVAL, default=options.get(CONF_UPDATE_INTERVAL, 24)
                ): NumberSelector(
                    NumberSelectorConfig(mode=NumberSelectorMode.SLIDER, min=1, max=24)
                ),
                # probatio.Optional("dev_demo", default=options.get("dev_demo", False)): BooleanSelector(),
            }
        )
        if user_input is not None:
            updated_options = {CONF_URL: current_url, **user_input}
            errors = validate_options_input(updated_options)

            if not errors:
                return self.async_create_entry(title="", data=updated_options)

        return self.async_show_form(
            step_id="init", data_schema=data_schema, errors=errors, last_step=True
        )
