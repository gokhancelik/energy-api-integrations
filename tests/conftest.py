"""Pytest configuration and shared fixtures."""

from __future__ import annotations

import sys
from collections.abc import Generator
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _mock_homeassistant() -> None:
    """Mock the homeassistant module to allow imports without full HA installation.

    Only mocks when pytest-homeassistant-custom-component is not installed,
    so CI with real HA fixtures works properly.
    """
    try:
        import pytest_homeassistant_custom_component  # noqa: F401
        return  # real HA fixtures available, skip mocking
    except ImportError:
        pass

    if "homeassistant" not in sys.modules:
        from dataclasses import dataclass

        ha_mock = MagicMock()
        ha_mock.config_entries = MagicMock()
        ha_mock.const = MagicMock()
        ha_mock.core = MagicMock()
        # @callback must keep the decorated function (a MagicMock would replace it).
        ha_mock.core.callback = lambda func: func
        ha_mock.helpers = MagicMock()
        ha_mock.helpers.update_coordinator = MagicMock()
        ha_mock.helpers.entity_platform = MagicMock()
        ha_mock.helpers.event = MagicMock()
        ha_mock.data_entry_flow = MagicMock()
        sys.modules["homeassistant"] = ha_mock
        sys.modules["homeassistant.config_entries"] = ha_mock.config_entries
        sys.modules["homeassistant.const"] = ha_mock.const
        sys.modules["homeassistant.core"] = ha_mock.core
        sys.modules["homeassistant.helpers"] = ha_mock.helpers
        sys.modules["homeassistant.helpers.update_coordinator"] = (
            ha_mock.helpers.update_coordinator
        )
        sys.modules["homeassistant.helpers.entity_platform"] = (
            ha_mock.helpers.entity_platform
        )
        sys.modules["homeassistant.data_entry_flow"] = ha_mock.data_entry_flow
        sys.modules["homeassistant.helpers.event"] = ha_mock.helpers.event
        sys.modules["homeassistant.components"] = MagicMock()

        # Provide real dataclass bases so DynamicEnergySensorDescription can inherit
        class SensorDeviceClass:
            ENUM = "enum"
            MONETARY = "monetary"
            TIMESTAMP = "timestamp"

        class SensorStateClass:
            MEASUREMENT = "measurement"

        @dataclass(frozen=True, kw_only=True)
        class SensorEntityDescription:
            key: str = ""
            name: str = ""
            translation_key: str | None = None
            device_class: str | None = None
            state_class: str | None = None
            entity_registry_enabled_default: bool = True
            entity_category: Any = None
            options: list[str] | None = None

        class SensorEntity:
            pass

        sensor_module = MagicMock()
        sensor_module.SensorDeviceClass = SensorDeviceClass
        sensor_module.SensorStateClass = SensorStateClass
        sensor_module.SensorEntityDescription = SensorEntityDescription
        sensor_module.SensorEntity = SensorEntity
        sys.modules["homeassistant.components.sensor"] = sensor_module

        class BinarySensorEntity:
            pass

        class BinarySensorEntityDescription:
            def __init__(self, **kwargs: Any) -> None:
                for k, v in kwargs.items():
                    setattr(self, k, v)

        binary_sensor_module = MagicMock()
        binary_sensor_module.BinarySensorEntity = BinarySensorEntity
        binary_sensor_module.BinarySensorEntityDescription = BinarySensorEntityDescription
        sys.modules["homeassistant.components.binary_sensor"] = binary_sensor_module

        # Provide real base classes for entity hierarchy (no metaclass conflicts)
        class CoordinatorEntity:
            def __init__(self, coordinator=None):
                self.coordinator = coordinator
                self._attr_unique_id = ""
                self._attr_has_entity_name = True

            def __class_getitem__(cls, item):  # type: ignore[misc]
                return cls

            @property
            def available(self) -> bool:
                return True

        class UpdateFailed(Exception):
            pass

        class MockDataUpdateCoordinator:
            """Mimics the parts of HA's DataUpdateCoordinator the code uses."""

            def __init__(self, hass, logger, **kwargs: Any):
                self.hass = hass
                self.logger = logger
                self.data = None
                self.update_interval = kwargs.get("update_interval")
                self.update_method = kwargs.get("update_method")
                self.last_update_success = True
                self.last_exception = None

            def __class_getitem__(cls, item):  # type: ignore[misc]
                return cls

            @property
            def available(self) -> bool:
                return True

            async def async_refresh(self) -> None:
                # Like HA: keep the previous data when the update fails.
                try:
                    self.data = await self._async_update_data()
                except UpdateFailed as err:
                    self.last_update_success = False
                    self.last_exception = err
                else:
                    self.last_update_success = True
                    self.last_exception = None
                self.async_update_listeners()

            async def async_config_entry_first_refresh(self) -> None:
                await self.async_refresh()

            async def async_request_refresh(self) -> None:
                await self.async_refresh()

            def async_update_listeners(self) -> None:
                pass

            async def async_shutdown(self) -> None:
                pass

        ha_mock.helpers.update_coordinator.UpdateFailed = UpdateFailed

        class ConfigEntry:
            entry_id: str = "test_entry"

        ha_mock.helpers.update_coordinator.CoordinatorEntity = CoordinatorEntity
        ha_mock.helpers.update_coordinator.DataUpdateCoordinator = MockDataUpdateCoordinator
        ha_mock.config_entries.ConfigEntry = ConfigEntry
        class MemoryStore:
            """In-memory stand-in for homeassistant.helpers.storage.Store."""

            def __init__(self, hass: Any, version: int, key: str, **kwargs: Any):
                self.key = key

            async def async_load(self) -> Any:
                import copy
                return copy.deepcopy(MEMORY_STORAGE.get(self.key))

            async def async_save(self, data: Any) -> None:
                import copy
                MEMORY_STORAGE[self.key] = copy.deepcopy(data)

            async def async_remove(self) -> None:
                MEMORY_STORAGE.pop(self.key, None)

        ha_mock.helpers.storage = MagicMock()
        ha_mock.helpers.storage.Store = MemoryStore
        sys.modules["homeassistant.helpers.storage"] = ha_mock.helpers.storage
        sys.modules["homeassistant.helpers.device_registry"] = MagicMock()
        sys.modules["homeassistant.helpers.typing"] = MagicMock()
        sys.modules["homeassistant.loader"] = MagicMock()


# Backing dict for the mocked Store (only used when HA is mocked).
MEMORY_STORAGE: dict[str, Any] = {}

_mock_homeassistant()


@pytest.fixture(autouse=True)
def _clear_memory_storage() -> Generator[None, None, None]:
    """Isolate the mocked Store between tests."""
    MEMORY_STORAGE.clear()
    yield
    MEMORY_STORAGE.clear()

_HAS_HA_FIXTURES: bool
try:
    import pytest_homeassistant_custom_component  # noqa: F401
    _HAS_HA_FIXTURES = True
except ImportError:
    _HAS_HA_FIXTURES = False


if _HAS_HA_FIXTURES:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(  # type: ignore[misc]
        enable_custom_integrations,  # type: ignore[name-defined]
    ) -> None:
        """Enable custom component discovery for HA test fixtures."""
else:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations() -> None:
        """No-op when pytest-homeassistant-custom-component is not installed."""

    @pytest.fixture
    def hass() -> MagicMock:
        """Provide a mock hass when pytest-homeassistant-custom-component is not available."""
        return MagicMock()


MOCK_ESSENT_RESPONSE: dict[str, Any] = {
    "prices": [
        {
            "date": "2026-06-17",
            "electricity": {
                "energyType": "electricity",
                "unitOfMeasurement": "kWh",
                "vatPercentage": 21,
                "tariffs": [
                    {
                        "startDateTime": "2026-06-17T00:00:00",
                        "endDateTime": "2026-06-17T01:00:00",
                        "totalAmount": 0.254,
                        "totalAmountEx": 0.20992,
                        "totalAmountVat": 0.04408,
                        "groups": [
                            {
                                "description": "Beursprijs",
                                "type": "MARKET_PRICE",
                                "amount": 0.185,
                                "amountEx": 0.15289,
                            },
                            {
                                "description": "Inkoopvergoeding",
                                "type": "PURCHASING_FEE",
                                "amount": 0.010,
                                "amountEx": 0.00826,
                            },
                            {
                                "description": "Energiebelasting",
                                "type": "TAX",
                                "amount": 0.059,
                                "amountEx": 0.04876,
                            },
                        ],
                    },
                    {
                        "startDateTime": "2026-06-17T01:00:00",
                        "endDateTime": "2026-06-17T02:00:00",
                        "totalAmount": 0.231,
                        "totalAmountEx": 0.19091,
                        "totalAmountVat": 0.04009,
                        "groups": [
                            {
                                "description": "Beursprijs",
                                "type": "MARKET_PRICE",
                                "amount": 0.162,
                                "amountEx": 0.13388,
                            },
                            {
                                "description": "Inkoopvergoeding",
                                "type": "PURCHASING_FEE",
                                "amount": 0.010,
                                "amountEx": 0.00826,
                            },
                            {
                                "description": "Energiebelasting",
                                "type": "TAX",
                                "amount": 0.059,
                                "amountEx": 0.04876,
                            },
                        ],
                    },
                ],
            },
            "gas": {
                "energyType": "gas",
                "unitOfMeasurement": "m\u00b3",
                "vatPercentage": 21,
                "tariffs": [
                    {
                        "startDateTime": "2026-06-17T07:00:00",
                        "endDateTime": "2026-06-17T08:00:00",
                        "totalAmount": 0.789,
                        "totalAmountEx": 0.65207,
                        "totalAmountVat": 0.13693,
                        "groups": [
                            {
                                "description": "Beursprijs",
                                "type": "MARKET_PRICE",
                                "amount": 0.720,
                                "amountEx": 0.59504,
                            },
                            {
                                "description": "Inkoopvergoeding",
                                "type": "PURCHASING_FEE",
                                "amount": 0.07872,
                                "amountEx": 0.06506,
                            },
                            {
                                "description": "Energiebelasting",
                                "type": "TAX",
                                "amount": 0.7268,
                                "amountEx": 0.60066,
                            },
                        ],
                    },
                ],
            },
        },
    ],
    "currency": "EUR",
}


from custom_components.dynamic_energy_prices.providers import (  # noqa: E402
    EnergyPriceSeries,
    PricePoint,
    ProviderPrices,
)


# --- Realistic multi-day Essent response (yesterday + today + tomorrow) -------
#
# Modelled on a live Essent response from 2026-12-03 (Europe/Amsterdam).
# Electricity has 24 hourly tariffs per calendar day. Gas has ONE price per
# gas day, and a gas day runs 06:00 -> 06:00 the next day, so the gas tariffs
# listed under a date do not start at 00:00 local time.

ESSENT_TODAY = "2026-12-03"
ESSENT_YESTERDAY = "2026-12-02"
ESSENT_TOMORROW = "2026-12-04"
ESSENT_GAS_DAY_START_HOUR = 6

# Hour-of-day shape of the electricity curve (morning/evening peaks).
_ESSENT_ELECTRICITY_SHAPE = [
    0.000, -0.012, -0.020, -0.031, -0.028, -0.010, 0.045, 0.160,
    0.240, 0.190, 0.120, 0.060, 0.030, 0.020, 0.050, 0.110,
    0.230, 0.420, 0.510, 0.380, 0.210, 0.120, 0.070, 0.030,
]
# First hour of each day; today's 00:00 price is the observed 0.42895.
ESSENT_ELECTRICITY_BASE = {
    ESSENT_YESTERDAY: 0.40133,
    ESSENT_TODAY: 0.42895,
    ESSENT_TOMORROW: 0.48271,
}
# One gas price per gas day; today's is the observed 1.82776 EUR/m3.
ESSENT_GAS_DAY_PRICES = {
    ESSENT_YESTERDAY: 1.80911,
    ESSENT_TODAY: 1.82776,
    ESSENT_TOMORROW: 1.79342,
}
ESSENT_GAS_MARKET_PRICE = {
    ESSENT_YESTERDAY: 0.41203,
    ESSENT_TODAY: 0.43068,
    ESSENT_TOMORROW: 0.39634,
}


def essent_electricity_day_prices(date_str: str) -> list[float]:
    """Return the 24 hourly electricity totals the fixture uses for a date."""
    base = ESSENT_ELECTRICITY_BASE[date_str]
    return [round(base + delta, 5) for delta in _ESSENT_ELECTRICITY_SHAPE]


def _essent_tariff(
    start: datetime, end: datetime, total: float, market: float, tax: float
) -> dict[str, Any]:
    fee = round(total - market - tax, 5)
    return {
        "startDateTime": start.strftime("%Y-%m-%dT%H:%M:%S"),
        "endDateTime": end.strftime("%Y-%m-%dT%H:%M:%S"),
        "totalAmount": total,
        "totalAmountEx": round(total / 1.21, 5),
        "totalAmountVat": round(total - total / 1.21, 5),
        "groups": [
            {"description": "Beursprijs", "type": "MARKET_PRICE", "amount": market},
            {"description": "Inkoopvergoeding", "type": "PURCHASING_FEE", "amount": fee},
            {"description": "Energiebelasting", "type": "TAX", "amount": tax},
        ],
    }


def make_essent_multiday_response(gas_tariffs: str = "hourly") -> dict[str, Any]:
    """Build an Essent API response for yesterday, today and tomorrow.

    ``gas_tariffs`` selects how the single gas-day price is listed:
    ``"hourly"`` gives 24 hourly tariffs from 06:00 to 06:00 next day, all at
    the same price; ``"daily"`` gives one tariff spanning the whole gas day.
    """
    from datetime import timedelta

    if gas_tariffs not in ("hourly", "daily"):
        raise ValueError(gas_tariffs)

    days = []
    for date_str in (ESSENT_YESTERDAY, ESSENT_TODAY, ESSENT_TOMORROW):
        midnight = datetime.fromisoformat(date_str)
        electricity = [
            _essent_tariff(
                midnight + timedelta(hours=h),
                midnight + timedelta(hours=h + 1),
                total,
                market=round(total - 0.13145, 5),
                tax=0.11085,
            )
            for h, total in enumerate(essent_electricity_day_prices(date_str))
        ]

        gas_start = midnight + timedelta(hours=ESSENT_GAS_DAY_START_HOUR)
        gas_total = ESSENT_GAS_DAY_PRICES[date_str]
        gas_market = ESSENT_GAS_MARKET_PRICE[date_str]
        if gas_tariffs == "hourly":
            slots = [
                (gas_start + timedelta(hours=h), gas_start + timedelta(hours=h + 1))
                for h in range(24)
            ]
        else:
            slots = [(gas_start, gas_start + timedelta(hours=24))]
        gas = [
            _essent_tariff(start, end, gas_total, market=gas_market, tax=0.7268)
            for start, end in slots
        ]

        days.append(
            {
                "date": date_str,
                "electricity": {
                    "energyType": "electricity",
                    "unitOfMeasurement": "kWh",
                    "vatPercentage": 21,
                    "tariffs": electricity,
                },
                "gas": {
                    "energyType": "gas",
                    "unitOfMeasurement": "m³",
                    "vatPercentage": 21,
                    "tariffs": gas,
                },
            }
        )

    return {"prices": days, "currency": "EUR"}


def _make_pricepoint(
    hour: int,
    total_price: float,
    energy_type: str = "ELECTRICITY",
) -> Any:
    """Create a mock PricePoint with the given parameters."""
    from datetime import timedelta
    today = datetime.now().astimezone()
    start = today.replace(hour=hour, minute=0, second=0, microsecond=0)
    end = today.replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return PricePoint(
        start=start,
        end=end,
        total_price=total_price,
        currency="EUR",
        breakdown={
            "market_price": total_price - 0.069,
            "purchasing_fee": 0.010,
            "tax": 0.059,
        },
    )


MOCK_ELECTRICITY_PRICES = [
    _make_pricepoint(h, p)
    for h, p in enumerate([0.250, 0.231, 0.220, 0.210, 0.200, 0.198, 0.205, 0.215,
                           0.230, 0.250, 0.280, 0.320, 0.350, 0.370, 0.380, 0.390,
                           0.400, 0.390, 0.370, 0.340, 0.310, 0.290, 0.270, 0.255])
]

MOCK_GAS_PRICES = [
    _make_pricepoint(h, p, energy_type="GAS")
    for h, p in enumerate([0.720, 0.710, 0.700, 0.690, 0.680, 0.670, 0.660, 0.650,
                           0.640, 0.630, 0.620, 0.610, 0.600, 0.590, 0.580, 0.570,
                           0.560, 0.550, 0.540, 0.530, 0.520, 0.510, 0.500, 0.490])
]

@pytest.fixture
def mock_provider_prices() -> ProviderPrices:
    return ProviderPrices(
        electricity=EnergyPriceSeries(unit="EUR/kWh", prices=MOCK_ELECTRICITY_PRICES),
        gas=EnergyPriceSeries(unit="EUR/m³", prices=MOCK_GAS_PRICES),
    )


@pytest.fixture
def mock_provider_prices_electricity_only() -> ProviderPrices:
    return ProviderPrices(
        electricity=EnergyPriceSeries(unit="EUR/kWh", prices=MOCK_ELECTRICITY_PRICES),
        gas=None,
    )


@pytest.fixture
def mock_aiohttp_session() -> Generator[MagicMock, None, None]:
    """Mock aiohttp.ClientSession entirely to prevent cleanup thread creation.

    Patches the whole class, so the constructor never runs and no daemon
    thread is spawned. Works for both ``.get`` and ``.post`` calls, and
    supports both ``async with ClientSession() as session`` and direct
    ``session = ClientSession()`` patterns.
    """
    mock_session = MagicMock()
    mock_session.get = MagicMock()
    mock_session.post = MagicMock()
    mock_session.close = AsyncMock()

    with patch("aiohttp.ClientSession") as mock_cls:
        mock_cls.return_value = mock_session
        mock_cls.return_value.__aenter__.return_value = mock_session
        yield mock_session


def mock_http_response(
    status: int = 200,
    json_data: dict | None = None,
) -> AsyncMock:
    """Create a mock aiohttp response with ``__aenter__`` support."""
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_data or {})
    resp.__aenter__.return_value = resp
    resp.__aexit__.return_value = None
    return resp
