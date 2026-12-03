"""Regression tests: gas sensors must report gas prices, never electricity.

Bug (v0.27.1, Essent): ``current_gas_price.hourly_prices`` contained today's
electricity curve, and the tomorrow gas sensors reported tomorrow's
electricity average/lowest/highest with a EUR/m3 unit.

The Essent fixture models a real gas day: one price per gas day, running from
06:00 to 06:00 the next day, so gas tariffs do not start at 00:00 local time.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.dynamic_energy_prices.const import ATTR_PRICE_BREAKDOWN
from custom_components.dynamic_energy_prices.providers.base import (
    BREAKDOWN_MARKET_PRICE,
    ProviderPrices,
    calculate_average_price,
    calculate_max_price,
    calculate_min_price,
)
from custom_components.dynamic_energy_prices.providers.essent import (
    EssentPriceProvider,
)
from custom_components.dynamic_energy_prices.sensor import (
    CHEAPEST_BLOCK_SENSORS,
    ELECTRICITY_SENSORS,
    GAS_SENSORS,
    TOMORROW_ELECTRICITY_SENSORS,
    TOMORROW_GAS_SENSORS,
    DynamicPriceSensor,
)

from .conftest import (
    ESSENT_GAS_DAY_PRICES,
    ESSENT_GAS_MARKET_PRICE,
    ESSENT_TODAY,
    ESSENT_TOMORROW,
    ESSENT_YESTERDAY,
    essent_electricity_day_prices,
    make_essent_multiday_response,
    mock_http_response,
)

MOCK_SESSION_PATCH = "homeassistant.helpers.aiohttp_client.async_get_clientsession"

# 2026-12-03 12:00 Europe/Amsterdam, inside today's gas day.
MIDDAY_UTC = "2026-12-03 11:00:00"
# 2026-12-03 03:00 Europe/Amsterdam: before 06:00, so the gas day in force is
# the one listed under yesterday's date.
NIGHT_UTC = "2026-12-03 02:00:00"

ALL_ELECTRICITY_PRICES = {
    price
    for day in (ESSENT_YESTERDAY, ESSENT_TODAY, ESSENT_TOMORROW)
    for price in essent_electricity_day_prices(day)
}
ALL_GAS_PRICES = set(ESSENT_GAS_DAY_PRICES.values())

GAS_TARIFF_SHAPES = pytest.mark.parametrize("gas_tariffs", ["hourly", "daily"])


def test_fixture_gas_and_electricity_prices_never_coincide() -> None:
    """Guard the fixture: equality checks below are only meaningful if so."""
    assert ALL_GAS_PRICES.isdisjoint(ALL_ELECTRICITY_PRICES)


def _description(key: str) -> Any:
    for group in (
        ELECTRICITY_SENSORS,
        CHEAPEST_BLOCK_SENSORS,
        GAS_SENSORS,
        TOMORROW_ELECTRICITY_SENSORS,
        TOMORROW_GAS_SENSORS,
    ):
        for description in group:
            if description.key == key:
                return description
    raise KeyError(key)


async def _fetch_essent_days(
    gas_tariffs: str,
) -> tuple[ProviderPrices, ProviderPrices, ProviderPrices]:
    """Parse the fixture through the real Essent provider."""
    session = MagicMock()
    session.get = MagicMock(
        return_value=mock_http_response(200, make_essent_multiday_response(gas_tariffs))
    )
    provider = EssentPriceProvider(session=session)
    today = await provider.async_fetch_prices()
    yesterday = await provider.async_fetch_prices_for_date(ESSENT_YESTERDAY)
    tomorrow = await provider.async_fetch_prices_for_date(ESSENT_TOMORROW)
    assert yesterday is not None and tomorrow is not None
    return today, yesterday, tomorrow


def _coordinator_stub(
    today: ProviderPrices, yesterday: ProviderPrices, tomorrow: ProviderPrices
) -> MagicMock:
    """A coordinator stand-in exposing what DynamicPriceCoordinator exposes."""
    days = (yesterday, today, tomorrow)
    coordinator = MagicMock()
    coordinator.data = today
    coordinator.tomorrow_data = tomorrow
    coordinator.last_update_success = True
    coordinator.entry.entry_id = "test_entry"
    coordinator.all_electricity_prices = sorted(
        (p for day in days for p in day.electricity.prices), key=lambda p: p.start
    )
    coordinator.all_gas_prices = sorted(
        (p for day in days if day.gas for p in day.gas.prices), key=lambda p: p.start
    )
    return coordinator


def _sensor(coordinator: Any, key: str) -> DynamicPriceSensor:
    return DynamicPriceSensor(coordinator, _description(key), "essent", "Essent")


# --- Tomorrow gas sensors ----------------------------------------------------


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(MIDDAY_UTC)
@pytest.mark.asyncio
async def test_tomorrow_gas_sensors_report_gas_prices(gas_tariffs: str) -> None:
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)
    tomorrow_gas = ESSENT_GAS_DAY_PRICES[ESSENT_TOMORROW]

    for stat in ("average", "lowest", "highest"):
        gas = _sensor(coordinator, f"tomorrow_{stat}_gas_price")
        electricity = _sensor(coordinator, f"tomorrow_{stat}_electricity_price")

        assert gas.native_value == pytest.approx(tomorrow_gas), stat
        assert gas.native_value != electricity.native_value, stat
        assert gas.native_unit_of_measurement == "EUR/m³"


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(MIDDAY_UTC)
@pytest.mark.asyncio
async def test_tomorrow_electricity_sensors_unchanged(gas_tariffs: str) -> None:
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)
    expected = essent_electricity_day_prices(ESSENT_TOMORROW)

    assert _sensor(
        coordinator, "tomorrow_average_electricity_price"
    ).native_value == pytest.approx(sum(expected) / len(expected))
    assert _sensor(
        coordinator, "tomorrow_lowest_electricity_price"
    ).native_value == pytest.approx(min(expected))
    assert _sensor(
        coordinator, "tomorrow_highest_electricity_price"
    ).native_value == pytest.approx(max(expected))


def test_tomorrow_gas_sensors_use_gas_series_for_any_provider(
    mock_provider_prices: ProviderPrices,
) -> None:
    """The bug lives in shared sensor code: EnergyZero/Eneco/Frank too."""
    coordinator = MagicMock()
    coordinator.data = mock_provider_prices
    coordinator.tomorrow_data = mock_provider_prices
    coordinator.last_update_success = True
    coordinator.entry.entry_id = "test_entry"
    gas = mock_provider_prices.gas.prices  # type: ignore[union-attr]

    expected = {
        "average": calculate_average_price(gas),
        "lowest": calculate_min_price(gas),
        "highest": calculate_max_price(gas),
    }
    for stat, value in expected.items():
        sensor = _sensor(coordinator, f"tomorrow_{stat}_gas_price")
        assert sensor.native_value == pytest.approx(value), stat


# --- current_gas_price hourly_prices -----------------------------------------


@GAS_TARIFF_SHAPES
@pytest.mark.parametrize("frozen_utc", [MIDDAY_UTC, NIGHT_UTC])
@pytest.mark.asyncio
async def test_current_gas_hourly_prices_are_gas_prices(
    gas_tariffs: str, frozen_utc: str, freezer: Any
) -> None:
    freezer.move_to(frozen_utc)
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)

    attrs = _sensor(coordinator, "current_gas_price").extra_state_attributes
    assert attrs is not None
    hourly = attrs["hourly_prices"]

    # Every entry is a gas price, and none is an electricity price.
    assert {entry["price"] for entry in hourly} <= ALL_GAS_PRICES
    assert not {entry["price"] for entry in hourly} & ALL_ELECTRICITY_PRICES

    # It is the multi-day gas curve: yesterday's gas day (06:00) through
    # tomorrow's, placed on the right dates.
    expected = coordinator.all_gas_prices
    assert [entry["start_iso"] for entry in hourly] == [
        p.start.isoformat() for p in expected
    ]
    assert hourly[0]["start_iso"] == f"{ESSENT_YESTERDAY}T06:00:00+01:00"
    assert hourly[-1]["end_iso"] == "2026-12-05T06:00:00+01:00"
    assert len(hourly) == (72 if gas_tariffs == "hourly" else 3)


@GAS_TARIFF_SHAPES
@pytest.mark.parametrize(
    ("frozen_utc", "gas_day"),
    [(MIDDAY_UTC, ESSENT_TODAY), (NIGHT_UTC, ESSENT_YESTERDAY)],
)
@pytest.mark.asyncio
async def test_current_gas_breakdown_is_from_gas_day_in_force(
    gas_tariffs: str, frozen_utc: str, gas_day: str, freezer: Any
) -> None:
    freezer.move_to(frozen_utc)
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)

    attrs = _sensor(coordinator, "current_gas_price").extra_state_attributes
    assert attrs is not None
    assert attrs[ATTR_PRICE_BREAKDOWN][BREAKDOWN_MARKET_PRICE] == pytest.approx(
        ESSENT_GAS_MARKET_PRICE[gas_day]
    )


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(MIDDAY_UTC)
@pytest.mark.asyncio
async def test_current_and_next_gas_state_unchanged(gas_tariffs: str) -> None:
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)

    assert _sensor(coordinator, "current_gas_price").native_value == pytest.approx(
        ESSENT_GAS_DAY_PRICES[ESSENT_TODAY]
    )
    # Hourly tariffs: the next slot is still today's gas day. One tariff per
    # gas day: the next slot is tomorrow's gas day (06:00 on 2026-12-04).
    next_day = ESSENT_TODAY if gas_tariffs == "hourly" else ESSENT_TOMORROW
    assert _sensor(coordinator, "next_gas_price").native_value == pytest.approx(
        ESSENT_GAS_DAY_PRICES[next_day]
    )


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(NIGHT_UTC)
@pytest.mark.asyncio
async def test_current_gas_state_before_gas_day_starts(gas_tariffs: str) -> None:
    """At 03:00 the gas day in force started yesterday at 06:00."""
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)

    current = _sensor(coordinator, "current_gas_price")
    assert current.native_value == pytest.approx(
        ESSENT_GAS_DAY_PRICES[ESSENT_YESTERDAY]
    )
    assert current.native_unit_of_measurement == "EUR/m³"

    # Hourly: 04:00 is still yesterday's gas day. Daily: next slot is today's
    # gas day starting at 06:00.
    next_day = ESSENT_YESTERDAY if gas_tariffs == "hourly" else ESSENT_TODAY
    next_sensor = _sensor(coordinator, "next_gas_price")
    assert next_sensor.native_value == pytest.approx(ESSENT_GAS_DAY_PRICES[next_day])
    assert next_sensor.native_unit_of_measurement == "EUR/m³"


# --- Electricity guarantees are preserved ------------------------------------


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(MIDDAY_UTC)
@pytest.mark.asyncio
async def test_current_electricity_hourly_prices_still_multi_day(
    gas_tariffs: str,
) -> None:
    """v0.22.0: the electricity curve spans yesterday + today + tomorrow."""
    today, yesterday, tomorrow = await _fetch_essent_days(gas_tariffs)
    coordinator = _coordinator_stub(today, yesterday, tomorrow)

    attrs = _sensor(coordinator, "current_electricity_price").extra_state_attributes
    assert attrs is not None
    hourly = attrs["hourly_prices"]
    assert len(hourly) == 72
    assert [entry["price"] for entry in hourly] == [
        price
        for day in (ESSENT_YESTERDAY, ESSENT_TODAY, ESSENT_TOMORROW)
        for price in essent_electricity_day_prices(day)
    ]
    assert hourly[0]["start_iso"] == f"{ESSENT_YESTERDAY}T00:00:00+01:00"


# --- Coordinator end to end --------------------------------------------------


@GAS_TARIFF_SHAPES
@pytest.mark.freeze_time(MIDDAY_UTC)
@pytest.mark.asyncio
async def test_coordinator_builds_separate_gas_and_electricity_curves(
    hass: Any, gas_tariffs: str
) -> None:
    with patch(MOCK_SESSION_PATCH) as mock_gs:
        from custom_components.dynamic_energy_prices.coordinator import (
            DynamicPriceCoordinator,
        )

        session = MagicMock()
        session.get = MagicMock(
            side_effect=lambda *a, **kw: mock_http_response(
                200, make_essent_multiday_response(gas_tariffs)
            )
        )
        session.close = AsyncMock()
        mock_gs.return_value = session

        entry = type(
            "ConfigEntry", (), {"entry_id": "test", "data": {"provider": "essent"}}
        )()
        coordinator = DynamicPriceCoordinator(hass, entry)
        try:
            await coordinator._async_update_data()
        finally:
            # Cancel the hourly sync timer (HA's test harness fails on lingering timers).
            await coordinator.async_shutdown()

    gas = coordinator.all_gas_prices
    electricity = coordinator.all_electricity_prices

    assert {p.total_price for p in gas} == ALL_GAS_PRICES
    assert len(gas) == (72 if gas_tariffs == "hourly" else 3)
    assert gas[0].start.isoformat() == f"{ESSENT_YESTERDAY}T06:00:00+01:00"
    assert [p.start for p in gas] == sorted(p.start for p in gas)

    assert len(electricity) == 72
    assert {p.total_price for p in electricity} == ALL_ELECTRICITY_PRICES

    assert coordinator.tomorrow_data is not None
    assert coordinator.tomorrow_data.gas is not None
    assert {p.total_price for p in coordinator.tomorrow_data.gas.prices} == {
        ESSENT_GAS_DAY_PRICES[ESSENT_TOMORROW]
    }
