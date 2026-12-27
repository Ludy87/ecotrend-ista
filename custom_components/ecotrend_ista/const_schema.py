"""Const schema for ista EcoTrend Version 3."""

from __future__ import annotations

import probatio

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, CONF_SCAN_INTERVAL
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_MFA,
    CONF_UNIT,
    CONF_UNIT_HEATING,
    CONF_UNIT_WARMWATER,
    CONF_UPDATE_INTERVAL,
    CONF_URL,
    CONF_YEAR,
    CONF_YEARMONTH,
)

URL_SELECTORS = {
    "de_url": "https://ecotrend.ista.de/",
    "cz_url": "https://ecotrend.ista.cz/",
    # "nl_url": "https://mijn.ista.nl/",
    # "fr_url": "https://ma-consommation.ista.lu/",
}

URL_SELECTOR: SelectSelector = SelectSelector(
    SelectSelectorConfig(
        options=[SelectOptionDict(value=k, label=v) for k, v in URL_SELECTORS.items()],
        multiple=False,
        mode=SelectSelectorMode.DROPDOWN,
    )
)

DATA_SCHEMA_EMAIL = {
    probatio.Required(CONF_EMAIL): TextSelector(
        TextSelectorConfig(type=TextSelectorType.TEXT, multiline=False)
    ),
    probatio.Required(CONF_PASSWORD): TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD, multiline=False)
    ),
    probatio.Required(CONF_URL, default="de_url"): URL_SELECTOR,
    probatio.Optional(CONF_MFA, default=""): TextSelector(
        TextSelectorConfig(type=TextSelectorType.TEXT, multiline=False)
    ),
    probatio.Required(CONF_UPDATE_INTERVAL, default=24): NumberSelector(
        NumberSelectorConfig(mode=NumberSelectorMode.SLIDER, min=1, max=24)
    ),
    # probatio.Optional("dev_demo", default=False): BooleanSelector()
}

# remove Deprecated config
DEFAULT_DATA_SCHEMA = {
    probatio.Remove(CONF_UNIT_HEATING): probatio.Any(str, None),
    probatio.Remove(CONF_UNIT_WARMWATER): probatio.Any(str, None),
    probatio.Remove(CONF_YEAR): probatio.Any(str, list, dict, None),
    probatio.Remove(CONF_YEARMONTH): probatio.Any(str, list, dict, None),
    probatio.Remove(CONF_SCAN_INTERVAL): probatio.Any(int, None),
    probatio.Remove(CONF_UNIT): probatio.Any(str, None),
}

DEFAULT_DATA_SCHEMA.update(DATA_SCHEMA_EMAIL)
