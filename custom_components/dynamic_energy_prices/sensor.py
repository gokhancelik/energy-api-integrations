"""Sensors for Dynamic Energy Prices."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import (
    ATTR_PRICE_BREAKDOWN,
    ATTR_PROVIDER,
    DATA_STATUS_OPTIONS,
    DynamicEnergyPricesConfigEntry,
    SERVICE_FORCE_UPDATE,
)
from .coordinator import DynamicPriceCoordinator
from .entity import DynamicPriceEntity
_LOGGER = logging.getLogger(__name__)

from .providers import (
    BREAKDOWN_ENERGY_TAX,
    BREAKDOWN_MARKET_PRICE,
    BREAKDOWN_SUPPLIER_MARKUP,
    PROVIDER_REGISTRY,
    CheapestBlock,
    EnergyPriceSeries,
    PriceProvider,
    ProviderPrices,
    calculate_average_price,
    calculate_max_price,
    calculate_min_price,
    find_cheapest_block,
    find_current_price,
    find_next_price,
)


@dataclass(frozen=True, kw_only=True)
class DynamicEnergySensorDescription(SensorEntityDescription):
    """Description for dynamic energy price sensors."""

    value_fn: Callable[[ProviderPrices], StateType | None]
    coordinator_value_fn: Callable[[DynamicPriceCoordinator], StateType | None] | None = None
    # A price state read from the coordinator (e.g. its merged multi-day
    # curve). Unlike coordinator_value_fn it keeps the price unit.
    coordinator_price_fn: Callable[[DynamicPriceCoordinator], StateType | None] | None = None
    extra_attrs_fn: Callable[[ProviderPrices, str], dict[str, Any] | None] | None = None
    coordinator_extra_attrs_fn: Callable[[DynamicPriceCoordinator, str], dict[str, Any] | None] | None = None
    available_fn: Callable[[ProviderPrices], bool] | None = None
    energy_type: str = "electricity"
    use_tomorrow_data: bool = False


def _electricity_series(prices: ProviderPrices | None) -> EnergyPriceSeries | None:
    if prices is None:
        return None
    return prices.electricity


def _gas_series(prices: ProviderPrices | None) -> EnergyPriceSeries | None:
    if prices is None:
        return None
    return prices.gas


def _current_price_value(prices: ProviderPrices) -> float | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    current = find_current_price(series.prices)
    return current.total_price if current else None


def _next_price_value(prices: ProviderPrices) -> float | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    next_price = find_next_price(series.prices)
    return next_price.total_price if next_price else None


def _average_price_value(prices: ProviderPrices) -> float | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    return calculate_average_price(series.prices)


def _lowest_price_value(prices: ProviderPrices) -> float | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    return calculate_min_price(series.prices)


def _highest_price_value(prices: ProviderPrices) -> float | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    return calculate_max_price(series.prices)


def _current_gas_price_value(prices: ProviderPrices) -> float | None:
    series = _gas_series(prices)
    if series is None:
        return None
    current = find_current_price(series.prices)
    return current.total_price if current else None


def _next_gas_price_value(prices: ProviderPrices) -> float | None:
    series = _gas_series(prices)
    if series is None:
        return None
    next_price = find_next_price(series.prices)
    return next_price.total_price if next_price else None


def _current_gas_price_coord_value(
    coordinator: DynamicPriceCoordinator,
) -> float | None:
    """Current gas price from the merged multi-day gas curve.

    An Essent gas day runs 06:00 -> 06:00, so before 06:00 the price in force
    belongs to the gas day listed under yesterday's date, which today's
    series alone does not contain.
    """
    current = find_current_price(coordinator.all_gas_prices)
    return current.total_price if current else None


def _next_gas_price_coord_value(
    coordinator: DynamicPriceCoordinator,
) -> float | None:
    """Next gas price from the merged multi-day gas curve."""
    next_price = find_next_price(coordinator.all_gas_prices)
    return next_price.total_price if next_price else None


def _average_gas_price_value(prices: ProviderPrices) -> float | None:
    series = _gas_series(prices)
    if series is None:
        return None
    return calculate_average_price(series.prices)


def _lowest_gas_price_value(prices: ProviderPrices) -> float | None:
    series = _gas_series(prices)
    if series is None:
        return None
    return calculate_min_price(series.prices)


def _highest_gas_price_value(prices: ProviderPrices) -> float | None:
    series = _gas_series(prices)
    if series is None:
        return None
    return calculate_max_price(series.prices)


def _current_breakdown_value(
    prices: ProviderPrices, key: str
) -> float | None:
    """Extract a breakdown value from the current hour's price point."""
    series = _electricity_series(prices)
    if series is None:
        return None
    current = find_current_price(series.prices)
    if current is None:
        return None
    return current.breakdown.get(key)


def _current_market_price_value(prices: ProviderPrices) -> float | None:
    return _current_breakdown_value(prices, BREAKDOWN_MARKET_PRICE)


def _current_supplier_markup_value(prices: ProviderPrices) -> float | None:
    return _current_breakdown_value(prices, BREAKDOWN_SUPPLIER_MARKUP)


def _current_energy_tax_value(prices: ProviderPrices) -> float | None:
    return _current_breakdown_value(prices, BREAKDOWN_ENERGY_TAX)


def _future_prices(prices: list[PricePoint]) -> list[PricePoint]:
    """Filter to only price points that are still in the future."""
    now = datetime.now(timezone.utc)
    return [p for p in prices if p.end > now]


def _price_points_attr(points: list[PricePoint]) -> list[dict[str, Any]]:
    """Serialize price points for the dashboard chart and automations.

    ``start``/``end`` keep the historical ``HH:MM`` format for existing
    templates, while ``start_iso``/``end_iso`` preserve the date so the chart
    can place multi-day prices (yesterday, today, tomorrow) correctly.
    """
    return [
        {
            "start": p.start.strftime("%H:%M"),
            "end": p.end.strftime("%H:%M"),
            "start_iso": p.start.isoformat(),
            "end_iso": p.end.isoformat(),
            "price": p.total_price,
        }
        for p in points
    ]


def _hourly_prices_extra(prices: ProviderPrices) -> list[dict[str, Any]] | None:
    """Extract hourly electricity prices as a list of {time, price} dicts."""
    series = _electricity_series(prices)
    if series is None:
        return None
    return _price_points_attr(series.prices)


def _cheapest_block_value(prices: ProviderPrices) -> datetime | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    block = find_cheapest_block(series.prices)
    if block is None:
        return None
    return block.start


def _cheapest_block_extra_attrs(
    prices: ProviderPrices, provider_id: str
) -> dict[str, Any] | None:
    series = _electricity_series(prices)
    if series is None:
        return None
    block = find_cheapest_block(series.prices)
    if block is None:
        return None
    return {
        ATTR_PROVIDER: provider_id,
        "start_time": block.start.strftime("%H:%M"),
        "end_time": block.end.strftime("%H:%M"),
        "average_price": block.average_price,
        "total_price": block.total_price,
        "prices": block.prices,
    }


def _last_update_value(coordinator: DynamicPriceCoordinator) -> str | None:
    """Return the last update time as an ISO datetime string."""
    if coordinator.last_update_time is None:
        return None
    return coordinator.last_update_time.isoformat()


def _next_update_value(coordinator: DynamicPriceCoordinator) -> str | None:
    """Return when the next fetch is due (sooner while the provider fails)."""
    next_time = coordinator.next_refresh_time
    return next_time.isoformat() if next_time is not None else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _data_status_value(coordinator: DynamicPriceCoordinator) -> str:
    """Return ok, stale (cached prices shown) or no_data."""
    return coordinator.data_status


def _data_status_attrs(
    coordinator: DynamicPriceCoordinator, provider_id: str
) -> dict[str, Any]:
    """Explain the data status: when prices were fetched, why, what's next."""
    return {
        ATTR_PROVIDER: provider_id,
        "last_successful_update": _iso(coordinator.last_update_time),
        "failing_since": _iso(coordinator.failing_since),
        "consecutive_failures": coordinator.consecutive_failures,
        "last_error": coordinator.last_error,
        "next_attempt": _iso(coordinator.next_refresh_time),
    }


def _price_extra_attrs(
    prices: ProviderPrices, provider_id: str
) -> dict[str, Any] | None:
    data: dict[str, Any] = {
        ATTR_PROVIDER: provider_id,
    }
    return data


def _current_price_coord_extra_attrs(
    coordinator: DynamicPriceCoordinator, provider_id: str
) -> dict[str, Any] | None:
    """Return current electricity price attrs with the full multi-day curve.

    The ``hourly_prices`` attribute spans all available days (yesterday +
    today + tomorrow where the provider provides them) so automations can
    schedule across midnight, while the price value itself stays today-based.
    """
    prices = coordinator.data
    series = _electricity_series(prices)
    if series is None:
        return None
    current = find_current_price(series.prices)
    if current is None:
        return None
    data: dict[str, Any] = {
        ATTR_PROVIDER: provider_id,
        ATTR_PRICE_BREAKDOWN: current.breakdown,
        "hourly_prices": _price_points_attr(coordinator.all_electricity_prices),
    }
    return data


def _current_gas_price_coord_extra_attrs(
    coordinator: DynamicPriceCoordinator, provider_id: str
) -> dict[str, Any] | None:
    """Return current gas price attrs with the full multi-day gas curve.

    Built only from the gas series. The breakdown comes from the gas slot in
    force now, looked up in the merged curve: an Essent gas day runs
    06:00 -> 06:00, so before 06:00 that slot belongs to yesterday's gas day.
    """
    if _gas_series(coordinator.data) is None:
        return None
    all_gas = coordinator.all_gas_prices
    current = find_current_price(all_gas)
    if current is None:
        return None
    data: dict[str, Any] = {
        ATTR_PROVIDER: provider_id,
        ATTR_PRICE_BREAKDOWN: current.breakdown,
        "hourly_prices": _price_points_attr(all_gas),
    }
    return data


def _gas_available(prices: ProviderPrices) -> bool:
    return prices.gas is not None and len(prices.gas.prices) > 0


ELECTRICITY_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="current_electricity_price",
        translation_key="current_electricity_price",
        name="Current electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_current_price_value,
        coordinator_extra_attrs_fn=_current_price_coord_extra_attrs,
    ),
    DynamicEnergySensorDescription(
        key="next_electricity_price",
        translation_key="next_electricity_price",
        name="Next electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_next_price_value,
        extra_attrs_fn=_price_extra_attrs,
    ),
    DynamicEnergySensorDescription(
        key="average_electricity_price",
        translation_key="average_electricity_price",
        name="Average electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_average_price_value,
        extra_attrs_fn=_price_extra_attrs,
    ),
    DynamicEnergySensorDescription(
        key="lowest_electricity_price",
        translation_key="lowest_electricity_price",
        name="Lowest electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_lowest_price_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
    ),
    DynamicEnergySensorDescription(
        key="highest_electricity_price",
        translation_key="highest_electricity_price",
        name="Highest electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_highest_price_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
    ),
)

CHEAPEST_BLOCK_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="cheapest_3h_block_electricity",
        translation_key="cheapest_3h_block_electricity",
        name="Cheapest 3h block electricity",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_cheapest_block_value,
        extra_attrs_fn=_cheapest_block_extra_attrs,
        entity_registry_enabled_default=False,
    ),
)

DIAGNOSTIC_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="last_updated",
        translation_key="last_updated",
        name="Last updated",
        value_fn=lambda _: None,
        coordinator_value_fn=_last_update_value,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    DynamicEnergySensorDescription(
        key="next_update",
        translation_key="next_update",
        name="Next update",
        value_fn=lambda _: None,
        coordinator_value_fn=_next_update_value,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
)

STATUS_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="data_status",
        translation_key="data_status",
        name="Data status",
        device_class=SensorDeviceClass.ENUM,
        options=DATA_STATUS_OPTIONS,
        value_fn=lambda _: None,
        coordinator_value_fn=_data_status_value,
        coordinator_extra_attrs_fn=_data_status_attrs,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

BREAKDOWN_ELECTRICITY_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="current_electricity_market_price",
        translation_key="current_electricity_market_price",
        name="Current electricity market price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_current_market_price_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
    ),
    DynamicEnergySensorDescription(
        key="current_electricity_supplier_markup",
        translation_key="current_electricity_supplier_markup",
        name="Current electricity supplier markup",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_current_supplier_markup_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
    ),
    DynamicEnergySensorDescription(
        key="current_electricity_energy_tax",
        translation_key="current_electricity_energy_tax",
        name="Current electricity energy tax",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_current_energy_tax_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
    ),
)

TOMORROW_ELECTRICITY_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="tomorrow_average_electricity_price",
        translation_key="tomorrow_average_electricity_price",
        name="Tomorrow average electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_average_price_value,
        extra_attrs_fn=_price_extra_attrs,
        use_tomorrow_data=True,
    ),
    DynamicEnergySensorDescription(
        key="tomorrow_lowest_electricity_price",
        translation_key="tomorrow_lowest_electricity_price",
        name="Tomorrow lowest electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_lowest_price_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
        use_tomorrow_data=True,
    ),
    DynamicEnergySensorDescription(
        key="tomorrow_highest_electricity_price",
        translation_key="tomorrow_highest_electricity_price",
        name="Tomorrow highest electricity price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_highest_price_value,
        extra_attrs_fn=_price_extra_attrs,
        entity_registry_enabled_default=False,
        use_tomorrow_data=True,
    ),
)

TOMORROW_GAS_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="tomorrow_average_gas_price",
        translation_key="tomorrow_average_gas_price",
        name="Tomorrow average gas price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_average_gas_price_value,
        extra_attrs_fn=_price_extra_attrs,
        available_fn=_gas_available,
        energy_type="gas",
        use_tomorrow_data=True,
    ),
    DynamicEnergySensorDescription(
        key="tomorrow_lowest_gas_price",
        translation_key="tomorrow_lowest_gas_price",
        name="Tomorrow lowest gas price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_lowest_gas_price_value,
        extra_attrs_fn=_price_extra_attrs,
        available_fn=_gas_available,
        entity_registry_enabled_default=False,
        energy_type="gas",
        use_tomorrow_data=True,
    ),
    DynamicEnergySensorDescription(
        key="tomorrow_highest_gas_price",
        translation_key="tomorrow_highest_gas_price",
        name="Tomorrow highest gas price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_highest_gas_price_value,
        extra_attrs_fn=_price_extra_attrs,
        available_fn=_gas_available,
        entity_registry_enabled_default=False,
        energy_type="gas",
        use_tomorrow_data=True,
    ),
)

GAS_SENSORS: tuple[DynamicEnergySensorDescription, ...] = (
    DynamicEnergySensorDescription(
        key="current_gas_price",
        translation_key="current_gas_price",
        name="Current gas price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_current_gas_price_value,
        coordinator_price_fn=_current_gas_price_coord_value,
        coordinator_extra_attrs_fn=_current_gas_price_coord_extra_attrs,
        available_fn=_gas_available,
        energy_type="gas",
    ),
    DynamicEnergySensorDescription(
        key="next_gas_price",
        translation_key="next_gas_price",
        name="Next gas price",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_next_gas_price_value,
        coordinator_price_fn=_next_gas_price_coord_value,
        extra_attrs_fn=_price_extra_attrs,
        available_fn=_gas_available,
        energy_type="gas",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DynamicEnergyPricesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensor platform."""
    coordinator: DynamicPriceCoordinator = entry.runtime_data
    provider_id = entry.data.get("provider", "")
    provider_cls = PROVIDER_REGISTRY.get(provider_id)
    provider_display_name = provider_cls.display_name if provider_cls else provider_id

    entities: list[DynamicPriceSensor] = []

    for description in ELECTRICITY_SENSORS:
        entities.append(
            DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
        )

    for description in CHEAPEST_BLOCK_SENSORS:
        entities.append(
            DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
        )

    for description in (*DIAGNOSTIC_SENSORS, *STATUS_SENSORS):
        entities.append(
            DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
        )

    for description in GAS_SENSORS:
        entities.append(
            DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
        )

    for description in BREAKDOWN_ELECTRICITY_SENSORS:
        entities.append(
            DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
        )

    supports_tomorrow = (
        provider_cls is not None
        and provider_cls.async_fetch_prices_for_date
        is not PriceProvider.async_fetch_prices_for_date
    )

    if supports_tomorrow:
        for description in TOMORROW_ELECTRICITY_SENSORS:
            entities.append(
                DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
            )

        for description in TOMORROW_GAS_SENSORS:
            entities.append(
                DynamicPriceSensor(coordinator, description, provider_id, provider_display_name)
            )

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_FORCE_UPDATE,
        {},
        "async_force_update",
    )

    async_add_entities(entities)


class DynamicPriceSensor(DynamicPriceEntity, SensorEntity):
    """Representation of a dynamic energy price sensor."""

    entity_description: DynamicEnergySensorDescription

    def __init__(
        self,
        coordinator: DynamicPriceCoordinator,
        description: DynamicEnergySensorDescription,
        provider_id: str,
        provider_display_name: str = "",
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._provider_id = provider_id
        self._attr_name = f"{provider_display_name} {description.name}"
        super().__init__(coordinator)

    def _get_prices(self) -> ProviderPrices | None:
        """Return the appropriate price data source."""
        if self.entity_description.use_tomorrow_data:
            return self.coordinator.tomorrow_data
        return self.coordinator.data

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit of measurement."""
        if self.entity_description.coordinator_value_fn:
            return None
        if self.entity_description.device_class == SensorDeviceClass.TIMESTAMP:
            return None
        prices = self._get_prices()
        if prices is None:
            return None
        if self.entity_description.energy_type == "gas" and prices.gas:
            return prices.gas.unit
        return prices.electricity.unit

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        if self.entity_description.coordinator_value_fn:
            return self.entity_description.coordinator_value_fn(self.coordinator)
        prices = self._get_prices()
        if prices is None:
            return None
        if self.entity_description.coordinator_price_fn:
            return self.entity_description.coordinator_price_fn(self.coordinator)
        return self.entity_description.value_fn(prices)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the state attributes."""
        attrs = self._base_attributes()
        if attrs is None or self.entity_description.coordinator_value_fn:
            return attrs
        # Price sensors say whether they show cached prices.
        return {**attrs, **self._stale_attrs()}

    def _base_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.coordinator_extra_attrs_fn:
            return self.entity_description.coordinator_extra_attrs_fn(
                self.coordinator, self._provider_id
            )
        prices = self._get_prices()
        if prices is None:
            return None
        if self.entity_description.extra_attrs_fn:
            return self.entity_description.extra_attrs_fn(prices, self._provider_id)
        return None

    @property
    def available(self) -> bool:
        """Available while the day this sensor needs is cached.

        A failed fetch alone doesn't make a sensor unavailable: the Data
        status sensor reports it. Status/diagnostic sensors are always
        available. Nothing is logged here (this runs on every state write);
        the coordinator logs the outage and the recovery once.
        """
        if self.entity_description.coordinator_value_fn:
            return True
        prices = self._get_prices()
        if prices is None:
            return False
        if self.entity_description.available_fn:
            return self.entity_description.available_fn(prices)
        return True

    async def async_force_update(self) -> None:
        """Force refresh price data from the provider."""
        await self.coordinator.async_request_refresh()
