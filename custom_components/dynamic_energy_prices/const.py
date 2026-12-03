"""Constants for the Dynamic Energy Prices integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry

if TYPE_CHECKING:
    from .coordinator import DynamicPriceCoordinator

if TYPE_CHECKING:
    DynamicEnergyPricesConfigEntry = ConfigEntry[DynamicPriceCoordinator]
else:
    DynamicEnergyPricesConfigEntry = ConfigEntry

DOMAIN = "dynamic_energy_prices"

CONF_PROVIDER = "provider"
CONF_COUNTRY = "country"
CONF_THRESHOLD = "threshold"
CONF_INCLUDE_PRICE_CURVE = "include_price_curve"
CONF_INSTALL_DASHBOARD = "install_dashboard"
CONF_UNINSTALL_DASHBOARD = "uninstall_dashboard"

DEFAULT_SCAN_INTERVAL_MINUTES = 60
# While the provider is failing, retry sooner than the normal interval.
RETRY_INTERVAL_MINUTES = 10
DEFAULT_CURRENCY = "EUR"
DEFAULT_UNIT_ELECTRICITY = "EUR/kWh"
DEFAULT_UNIT_GAS = "EUR/m³"

SERVICE_FORCE_UPDATE = "force_update"
SERVICE_INSTALL_DASHBOARD = "install_dashboard"
SERVICE_UNINSTALL_DASHBOARD = "uninstall_dashboard"

ATTR_CURRENT_PRICE = "current_price"
ATTR_NEXT_PRICE = "next_price"
ATTR_AVERAGE_PRICE = "average_price"
ATTR_LOWEST_PRICE = "lowest_price"
ATTR_HIGHEST_PRICE = "highest_price"
ATTR_PRICE_BREAKDOWN = "price_breakdown"
ATTR_PROVIDER = "provider"
ATTR_THRESHOLD = "threshold"
ATTR_LAST_UPDATED = "last_updated"
ATTR_NEXT_UPDATE = "next_update"

CONSECUTIVE_FAILURE_LIMIT = 3
ISSUE_ID_PROVIDER_UNREACHABLE = "provider_unreachable"

# Data status sensor states. "no_data" rather than "unavailable", which is a
# reserved Home Assistant state.
DATA_STATUS_OK = "ok"
DATA_STATUS_STALE = "stale"
DATA_STATUS_NO_DATA = "no_data"
DATA_STATUS_OPTIONS = [DATA_STATUS_OK, DATA_STATUS_STALE, DATA_STATUS_NO_DATA]

# Persisted price cache (one store per config entry).
STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.prices"


