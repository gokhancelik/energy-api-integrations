"""Sensors keep showing cached prices while the provider is unreachable.

A failed fetch must not make the price sensors unavailable while the cache
still holds the day they need. A Data status sensor reports ok / stale /
no_data, with the last successful update, the error and the next attempt.
Retries happen every 10 minutes while failing. The cache is persisted, so a
Home Assistant restart during an outage still shows prices.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.dynamic_energy_prices.binary_sensor import (
    CheapElectricityBinarySensor,
)
from custom_components.dynamic_energy_prices.const import (
    DATA_STATUS_NO_DATA,
    DATA_STATUS_OK,
    DATA_STATUS_STALE,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    RETRY_INTERVAL_MINUTES,
)
from custom_components.dynamic_energy_prices.dashboard import build_provider_view
from custom_components.dynamic_energy_prices.providers.base import find_current_price
from custom_components.dynamic_energy_prices.sensor import (
    DIAGNOSTIC_SENSORS,
    ELECTRICITY_SENSORS,
    GAS_SENSORS,
    STATUS_SENSORS,
    TOMORROW_ELECTRICITY_SENSORS,
    TOMORROW_GAS_SENSORS,
    DynamicPriceSensor,
)

from .conftest import (
    ESSENT_GAS_DAY_PRICES,
    ESSENT_TODAY,
    ESSENT_TOMORROW,
    essent_electricity_day_prices,
    make_essent_multiday_response,
    mock_http_response,
)

MOCK_SESSION_PATCH = "homeassistant.helpers.aiohttp_client.async_get_clientsession"

# 2026-12-03 12:00 Europe/Amsterdam.
MIDDAY_UTC = "2026-12-03 11:00:00"
FIRST_FETCH = datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc)


class FakeEssentApi:
    """A switchable Essent API: online returns the fixture, offline fails."""

    def __init__(self) -> None:
        self.online = True
        self.session = MagicMock()
        self.session.get = MagicMock(side_effect=self._get)
        self.session.close = AsyncMock()

    def _get(self, *args: Any, **kwargs: Any) -> Any:
        if not self.online:
            raise aiohttp.ClientConnectionError("Essent is down")
        return mock_http_response(200, make_essent_multiday_response())


def _make_coordinator(hass: Any, api: FakeEssentApi, entry_id: str = "test") -> Any:
    from custom_components.dynamic_energy_prices.coordinator import (
        DynamicPriceCoordinator,
    )

    entry = type(
        "ConfigEntry",
        (),
        {"entry_id": entry_id, "data": {"provider": "essent"}, "options": {}},
    )()
    with patch(MOCK_SESSION_PATCH, return_value=api.session):
        return DynamicPriceCoordinator(hass, entry)


def _description(key: str) -> Any:
    for group in (
        ELECTRICITY_SENSORS,
        GAS_SENSORS,
        TOMORROW_ELECTRICITY_SENSORS,
        TOMORROW_GAS_SENSORS,
        DIAGNOSTIC_SENSORS,
        STATUS_SENSORS,
    ):
        for description in group:
            if description.key == key:
                return description
    raise KeyError(key)


def _sensor(coordinator: Any, key: str) -> DynamicPriceSensor:
    return DynamicPriceSensor(coordinator, _description(key), "essent", "Essent")


def _expected_current_electricity(coordinator: Any) -> float | None:
    current = find_current_price(coordinator.data.electricity.prices)
    return current.total_price if current else None


# --- A failed fetch keeps the cached prices ----------------------------------


@pytest.mark.asyncio
async def test_failed_fetch_keeps_sensors_available_with_cached_prices(
    hass: Any, freezer: Any
) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        assert coordinator.data_status == DATA_STATUS_OK

        api.online = False
        freezer.move_to("2026-12-03 12:05:00")
        await coordinator.async_refresh()

        assert coordinator.last_update_success is False
        assert coordinator.data_status == DATA_STATUS_STALE
        assert [p.total_price for p in coordinator.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TODAY)
        )

        current = _sensor(coordinator, "current_electricity_price")
        assert current.available is True
        assert current.native_value == _expected_current_electricity(coordinator)
        assert current.native_value is not None
        assert len(current.extra_state_attributes["hourly_prices"]) == 72

        average = _sensor(coordinator, "average_electricity_price")
        assert average.available is True
        assert average.native_value == pytest.approx(
            sum(essent_electricity_day_prices(ESSENT_TODAY)) / 24
        )

        tomorrow_gas = _sensor(coordinator, "tomorrow_average_gas_price")
        assert tomorrow_gas.available is True
        assert tomorrow_gas.native_value == pytest.approx(
            ESSENT_GAS_DAY_PRICES[ESSENT_TOMORROW]
        )

        gas = _sensor(coordinator, "current_gas_price")
        assert gas.available is True
        assert gas.native_value == pytest.approx(ESSENT_GAS_DAY_PRICES[ESSENT_TODAY])

        cheap = CheapElectricityBinarySensor(coordinator, "essent", "Essent")
        assert cheap.available is True
        assert cheap.is_on is not None
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_price_sensors_flag_stale_data(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        attrs = _sensor(coordinator, "average_electricity_price").extra_state_attributes
        assert attrs["data_stale"] is False
        # Only shown while stale, so fresh attributes don't change every hour.
        assert "last_successful_update" not in attrs

        api.online = False
        freezer.move_to("2026-12-03 12:05:00")
        await coordinator.async_refresh()

        for key in ("average_electricity_price", "current_electricity_price",
                    "current_gas_price", "tomorrow_average_electricity_price"):
            attrs = _sensor(coordinator, key).extra_state_attributes
            assert attrs["data_stale"] is True, key
            assert attrs["last_successful_update"] == FIRST_FETCH.isoformat(), key

        cheap = CheapElectricityBinarySensor(coordinator, "essent", "Essent")
        assert cheap.extra_state_attributes["data_stale"] is True
    finally:
        await coordinator.async_shutdown()


# --- Retry cadence -----------------------------------------------------------


@pytest.mark.asyncio
async def test_retries_every_10_minutes_while_failing(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_SCAN_INTERVAL_MINUTES
        )
        assert coordinator.next_refresh_time == FIRST_FETCH + timedelta(minutes=60)

        api.online = False
        freezer.move_to("2026-12-03 12:05:00")
        failed_at = datetime(2026, 12, 3, 12, 5, tzinfo=timezone.utc)
        await coordinator.async_refresh()
        assert coordinator.update_interval == timedelta(minutes=RETRY_INTERVAL_MINUTES)
        assert coordinator.next_refresh_time == failed_at + timedelta(minutes=10)

        next_update = _sensor(coordinator, "next_update")
        assert next_update.native_value == (failed_at + timedelta(minutes=10)).isoformat()

        api.online = True
        freezer.move_to("2026-12-03 12:15:00")
        await coordinator.async_refresh()
        assert coordinator.data_status == DATA_STATUS_OK
        assert coordinator.update_interval == timedelta(
            minutes=DEFAULT_SCAN_INTERVAL_MINUTES
        )
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_listeners_updated_on_every_failure(hass: Any, freezer: Any) -> None:
    """HA only notifies on the first failure; the status sensor must keep
    counting failures and moving its next-attempt time."""
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        api.online = False
        await coordinator.async_refresh()
        with patch.object(coordinator, "async_update_listeners") as update:
            await coordinator.async_refresh()
        update.assert_called()
    finally:
        await coordinator.async_shutdown()


# --- Data status sensor ------------------------------------------------------


@pytest.mark.asyncio
async def test_data_status_sensor(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        status = _sensor(coordinator, "data_status")
        assert status.entity_description.options == [
            DATA_STATUS_OK, DATA_STATUS_STALE, DATA_STATUS_NO_DATA,
        ]
        assert status.entity_description.entity_registry_enabled_default is True

        await coordinator.async_refresh()
        assert status.available is True
        assert status.native_value == DATA_STATUS_OK
        attrs = status.extra_state_attributes
        assert attrs["provider"] == "essent"
        assert attrs["last_successful_update"] == FIRST_FETCH.isoformat()
        assert attrs["consecutive_failures"] == 0
        assert attrs["last_error"] is None
        assert attrs["failing_since"] is None
        assert attrs["next_attempt"] == (FIRST_FETCH + timedelta(hours=1)).isoformat()

        api.online = False
        freezer.move_to("2026-12-03 12:05:00")
        await coordinator.async_refresh()
        freezer.move_to("2026-12-03 12:15:00")
        await coordinator.async_refresh()

        assert status.native_value == DATA_STATUS_STALE
        assert status.native_unit_of_measurement is None
        attrs = status.extra_state_attributes
        assert attrs["consecutive_failures"] == 2
        assert "Essent is down" in attrs["last_error"]
        assert attrs["failing_since"] == "2026-12-03T12:05:00+00:00"
        assert attrs["next_attempt"] == "2026-12-03T12:25:00+00:00"
        assert attrs["last_successful_update"] == FIRST_FETCH.isoformat()
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_no_data_status_before_first_success(hass: Any) -> None:
    api = FakeEssentApi()
    api.online = False
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        assert coordinator.data_status == DATA_STATUS_NO_DATA
        assert _sensor(coordinator, "data_status").available is True
        assert _sensor(coordinator, "data_status").native_value == DATA_STATUS_NO_DATA
        assert _sensor(coordinator, "current_electricity_price").available is False
    finally:
        await coordinator.async_shutdown()


# --- Day rollover during an outage -------------------------------------------


@pytest.mark.asyncio
async def test_rollover_at_midnight_uses_cached_tomorrow(
    hass: Any, freezer: Any
) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        api.online = False

        # 00:00 on 2026-12-04 in Amsterdam: the hour tick alone moves to the
        # cached new day (no fetch needed: today is cached).
        freezer.move_to("2026-12-03 23:00:05")
        coordinator._on_hourly_sync(datetime.now(timezone.utc))
        assert [p.total_price for p in coordinator.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TOMORROW)
        )

        # 00:30, the provider is still down.
        freezer.move_to("2026-12-03 23:30:00")
        await coordinator.async_refresh()

        assert coordinator.data is not None
        assert coordinator.data.electricity.prices[0].start.date().isoformat() == (
            ESSENT_TOMORROW
        )
        assert [p.total_price for p in coordinator.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TOMORROW)
        )
        assert coordinator.tomorrow_data is None
        assert coordinator.data_status == DATA_STATUS_STALE
        # Essent shows yesterday + today: the old today is now yesterday.
        assert len(coordinator.all_electricity_prices) == 48

        current = _sensor(coordinator, "current_electricity_price")
        assert current.available is True
        assert current.native_value == essent_electricity_day_prices(ESSENT_TOMORROW)[0]

        average = _sensor(coordinator, "average_electricity_price")
        assert average.native_value == pytest.approx(
            sum(essent_electricity_day_prices(ESSENT_TOMORROW)) / 24
        )
        # 2026-12-05 was never fetched.
        assert _sensor(coordinator, "tomorrow_average_electricity_price").available is False
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_sensors_unavailable_once_cache_runs_out(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        api.online = False

        # 00:30 on 2026-12-05: today was never fetched.
        freezer.move_to("2026-12-04 23:30:00")
        await coordinator.async_refresh()
        coordinator._on_hourly_sync(datetime.now(timezone.utc))

        assert coordinator.data is None
        assert coordinator.data_status == DATA_STATUS_NO_DATA
        assert _sensor(coordinator, "current_electricity_price").available is False
        assert _sensor(coordinator, "data_status").native_value == DATA_STATUS_NO_DATA
        assert CheapElectricityBinarySensor(coordinator, "essent", "Essent").available is False
    finally:
        await coordinator.async_shutdown()


# --- Persistence across restarts ---------------------------------------------


@pytest.mark.asyncio
async def test_cache_survives_restart(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    first = _make_coordinator(hass, api)
    try:
        await first.async_refresh()
    finally:
        await first.async_shutdown()

    api.online = False
    freezer.move_to("2026-12-03 12:30:00")
    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is not None
        assert [p.total_price for p in second.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TODAY)
        )
        assert [p.start for p in second.data.electricity.prices] == [
            p.start for p in first.data.electricity.prices
        ]
        assert second.data.electricity.prices[0].breakdown == (
            first.data.electricity.prices[0].breakdown
        )
        assert second.tomorrow_data is not None
        assert second.tomorrow_data.gas is not None
        assert second.tomorrow_data.gas.prices[0].total_price == (
            ESSENT_GAS_DAY_PRICES[ESSENT_TOMORROW]
        )
        assert second.tomorrow_data.gas.unit == "EUR/m³"
        assert second.last_update_time == FIRST_FETCH

        await second.async_refresh()
        assert second.data_status == DATA_STATUS_STALE
        assert _sensor(second, "current_electricity_price").available is True
    finally:
        await second.async_shutdown()


@pytest.mark.asyncio
async def test_cache_drops_days_before_yesterday(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    first = _make_coordinator(hass, api)
    try:
        await first.async_refresh()
    finally:
        await first.async_shutdown()

    freezer.move_to("2026-12-06 11:00:00")
    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is None
        assert second.tomorrow_data is None
        assert second.all_electricity_prices == []
    finally:
        await second.async_shutdown()


@pytest.mark.asyncio
async def test_corrupt_cache_is_ignored(hass: Any, freezer: Any) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    first = _make_coordinator(hass, api)
    try:
        await first._store.async_save(
            {"days": {ESSENT_TODAY: {"electricity": "garbage"}}, "last_update": 5}
        )
    finally:
        await first.async_shutdown()

    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is None
        await second.async_refresh()
        assert second.data_status == DATA_STATUS_OK
    finally:
        await second.async_shutdown()


@pytest.mark.asyncio
async def test_remove_entry_deletes_cache(hass: Any, freezer: Any) -> None:
    from custom_components.dynamic_energy_prices import async_remove_entry

    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    first = _make_coordinator(hass, api)
    try:
        await first.async_refresh()
    finally:
        await first.async_shutdown()

    await async_remove_entry(hass, first.entry)

    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is None
    finally:
        await second.async_shutdown()


# --- Setup -------------------------------------------------------------------


def _setup_mocks(has_cache: bool) -> tuple[MagicMock, MagicMock, MagicMock]:
    hass = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=True)
    coordinator = MagicMock()
    coordinator.async_load_cache = AsyncMock()
    coordinator.async_refresh = AsyncMock()
    coordinator.async_config_entry_first_refresh = AsyncMock()
    coordinator.data = MagicMock() if has_cache else None
    entry = MagicMock()
    entry.entry_id = "test"
    entry.data = {"provider": "essent"}
    return hass, coordinator, entry


@pytest.mark.parametrize("has_cache", [True, False])
@pytest.mark.asyncio
async def test_setup_does_not_need_the_provider_when_cache_exists(
    has_cache: bool,
) -> None:
    from custom_components.dynamic_energy_prices import async_setup_entry

    hass, coordinator, entry = _setup_mocks(has_cache)
    with (
        patch(
            "custom_components.dynamic_energy_prices.DynamicPriceCoordinator",
            return_value=coordinator,
        ),
        patch(
            "custom_components.dynamic_energy_prices.async_register_frontend",
            AsyncMock(),
        ),
        patch(
            "custom_components.dynamic_energy_prices.rebuild_installed_dashboard",
            AsyncMock(),
        ),
    ):
        assert await async_setup_entry(hass, entry) is True

    coordinator.async_load_cache.assert_awaited_once()
    if has_cache:
        # A failed refresh must not block setup: cached prices are shown.
        coordinator.async_refresh.assert_awaited_once()
        coordinator.async_config_entry_first_refresh.assert_not_awaited()
    else:
        coordinator.async_config_entry_first_refresh.assert_awaited_once()
        coordinator.async_refresh.assert_not_awaited()


# --- Quiet logs --------------------------------------------------------------


@pytest.mark.asyncio
async def test_availability_checks_do_not_log(
    hass: Any, caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeEssentApi()
    api.online = False
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                assert _sensor(coordinator, "current_electricity_price").available is False
                assert CheapElectricityBinarySensor(
                    coordinator, "essent", "Essent"
                ).available is False
        assert not [
            r for r in caplog.records if r.name.startswith("custom_components")
        ]
    finally:
        await coordinator.async_shutdown()


# --- Dashboard ----------------------------------------------------------------


def _entities(**extra: str) -> dict[str, str]:
    return {
        "current_electricity_price": "sensor.essent_current_electricity_price",
        "average_electricity_price": "sensor.essent_average_electricity_price",
        **extra,
    }


def test_dashboard_shows_warning_card_while_not_ok() -> None:
    view = build_provider_view(
        "Essent", _entities(data_status="sensor.essent_data_status")
    )
    assert view is not None
    warning = view["cards"][0]
    assert warning["type"] == "conditional"
    assert warning["conditions"] == [
        {"condition": "state", "entity": "sensor.essent_data_status", "state_not": "ok"}
    ]
    content = warning["card"]["content"]
    assert warning["card"]["type"] == "markdown"
    assert "sensor.essent_data_status" in content
    assert "Essent" in content
    assert "next_attempt" in content

    diagnostics = [c for c in view["cards"] if c.get("title") == "Diagnostics"][0]
    assert {"entity": "sensor.essent_data_status", "name": "Data status"} in (
        diagnostics["entities"]
    )


def test_dashboard_without_status_sensor_has_no_warning_card() -> None:
    view = build_provider_view("Essent", _entities())
    assert view is not None
    assert all(card["type"] != "conditional" for card in view["cards"])


# --- Translations --------------------------------------------------------------


def test_translations_cover_data_status_and_issue() -> None:
    strings = json.loads(
        (
            Path(__file__).parent.parent
            / "custom_components/dynamic_energy_prices/strings.json"
        ).read_text(encoding="utf-8")
    )
    status = strings["entity"]["sensor"]["data_status"]
    assert set(status["state"]) == {DATA_STATUS_OK, DATA_STATUS_STALE, DATA_STATUS_NO_DATA}
    issue = strings["issues"]["provider_unreachable"]["description"]
    assert "cached" in issue
    assert "{retry_minutes}" in issue


# --- Real Home Assistant only ------------------------------------------------

requires_ha = pytest.mark.skipif(
    __import__("importlib").util.find_spec("pytest_homeassistant_custom_component")
    is None,
    reason="requires pytest-homeassistant-custom-component",
)


@requires_ha
@pytest.mark.asyncio
async def test_hourly_timer_rolls_over_at_midnight(hass: Any, freezer: Any) -> None:
    """The real hour timer (not a direct call) moves to the cached new day."""
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    freezer.move_to("2026-12-03 22:30:00")  # 23:30 in Amsterdam
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        api.online = False
        assert coordinator.data.electricity.prices[0].start.date().isoformat() == (
            ESSENT_TODAY
        )

        midnight = datetime(2026, 12, 3, 23, 0, 5, tzinfo=timezone.utc)
        freezer.move_to(midnight)
        async_fire_time_changed(hass, midnight)
        await hass.async_block_till_done()

        assert coordinator.data.electricity.prices[0].start.date().isoformat() == (
            ESSENT_TOMORROW
        )
        # The next hourly timer is scheduled (and cancelled by shutdown).
        assert coordinator._hourly_sync_unsub is not None
    finally:
        await coordinator.async_shutdown()


@requires_ha
@pytest.mark.parametrize(
    ("state", "expected", "absent"),
    [
        ("stale", "Couldn't reach Essent since", "No price data"),
        ("no_data", "No price data from Essent", "Couldn't reach"),
    ],
)
@pytest.mark.asyncio
async def test_warning_card_template_renders(
    hass: Any, state: str, expected: str, absent: str
) -> None:
    from homeassistant.helpers.template import Template

    entity_id = "sensor.essent_data_status"
    hass.states.async_set(
        entity_id,
        state,
        {
            "failing_since": "2026-12-03T12:05:00+00:00",
            "last_successful_update": "2026-12-03T11:00:00+00:00",
            "next_attempt": "2026-12-03T12:25:00+00:00",
        },
    )
    view = build_provider_view("Essent", _entities(data_status=entity_id))
    content = view["cards"][0]["card"]["content"]

    rendered = Template(content, hass).async_render(parse_result=False)
    assert expected in rendered
    assert absent not in rendered
    assert "Trying again at" in rendered


# --- Review findings -----------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_crossing_midnight_keeps_day_keys(hass: Any, freezer: Any) -> None:
    """Dates are fixed when the refresh starts, not after each await."""
    freezer.move_to("2026-12-03 22:59:55")  # 23:59:55 in Amsterdam
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    original = coordinator.provider.async_fetch_prices_for_date

    async def slow_fetch(date: str) -> Any:
        freezer.move_to("2026-12-03 23:00:05")  # midnight passes meanwhile
        return await original(date)

    try:
        with patch.object(coordinator.provider, "async_fetch_prices_for_date", slow_fetch):
            await coordinator.async_refresh()

        # It is 2026-12-04 now, so 12-02 (day before yesterday) is pruned.
        assert coordinator.cached_dates == [ESSENT_TODAY, ESSENT_TOMORROW]
        # It is 2026-12-04 now: today is the cached 12-04, never a copy of it.
        assert [p.total_price for p in coordinator.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TOMORROW)
        )
        assert coordinator.tomorrow_data is None
        starts = [p.start for p in coordinator.all_electricity_prices]
        assert len(starts) == len(set(starts))
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_essent_without_today_is_a_failed_fetch(hass: Any, freezer: Any) -> None:
    """Essent must not return (and get cached as today) another day's prices."""
    freezer.move_to("2026-12-06 11:00:00")  # the fixture has 12-02..12-04 only
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert coordinator.data is None
        assert ESSENT_TODAY not in coordinator.cached_dates
        assert "2026-12-06" not in coordinator.cached_dates
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_hourly_sync_requests_refresh_when_today_missing(
    hass: Any, freezer: Any
) -> None:
    """Tomorrow wasn't fetched before midnight: fetch now, not in up to 59 min."""
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        freezer.move_to("2026-12-04 23:00:05")  # 2026-12-05 00:00, not cached
        with patch.object(coordinator.hass, "async_create_task") as create_task:
            coordinator._on_hourly_sync(datetime.now(timezone.utc))
        create_task.assert_called_once()
        create_task.call_args.args[0].close()

        # With today cached, the hour tick doesn't fetch.
        freezer.move_to("2026-12-03 13:00:05")
        await coordinator.async_refresh()
        with patch.object(coordinator.hass, "async_create_task") as create_task:
            coordinator._on_hourly_sync(datetime.now(timezone.utc))
        create_task.assert_not_called()
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_unexpected_error_in_main_fetch_counts_as_failure(
    hass: Any, freezer: Any
) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        await coordinator.async_refresh()
        with patch.object(
            coordinator.provider, "async_fetch_prices", side_effect=ValueError("bad float")
        ):
            await coordinator.async_refresh()
        assert coordinator.last_update_success is False
        assert coordinator.data_status == DATA_STATUS_STALE
        assert "bad float" in coordinator.last_error
        assert coordinator.update_interval == timedelta(minutes=RETRY_INTERVAL_MINUTES)
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_unexpected_error_in_extra_day_keeps_today(hass: Any, freezer: Any) -> None:
    """A broken tomorrow response must not throw away the fetched today."""
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)
    try:
        with patch.object(
            coordinator.provider,
            "async_fetch_prices_for_date",
            side_effect=AttributeError("'NoneType' object has no attribute 'get'"),
        ):
            await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        assert coordinator.data_status == DATA_STATUS_OK
        assert coordinator.cached_dates == [ESSENT_TODAY]
        assert coordinator.tomorrow_data is None
    finally:
        await coordinator.async_shutdown()

    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is not None  # today was saved
    finally:
        await second.async_shutdown()


@pytest.mark.parametrize(
    "payload",
    [
        {"days": ["2026-12-03"]},
        {"days": "garbage"},
        {"days": {"zzz": {}, "2026-13-45": {}}},
        ["not", "a", "dict"],
    ],
)
@pytest.mark.asyncio
async def test_wrong_shape_cache_is_ignored(
    hass: Any, freezer: Any, payload: Any
) -> None:
    freezer.move_to(MIDDAY_UTC)
    api = FakeEssentApi()
    first = _make_coordinator(hass, api)
    try:
        await first._store.async_save(payload)
    finally:
        await first.async_shutdown()

    second = _make_coordinator(hass, api)
    try:
        await second.async_load_cache()
        assert second.data is None
        assert second.cached_dates == []
    finally:
        await second.async_shutdown()


def test_runtime_translations_match_strings() -> None:
    """HA loads custom-integration translations from translations/en.json."""
    base = Path(__file__).parent.parent / "custom_components/dynamic_energy_prices"
    en = json.loads((base / "translations/en.json").read_text(encoding="utf-8"))
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    assert en == strings


@pytest.mark.asyncio
async def test_provider_dating_after_midnight_is_not_cached_wrongly(
    hass: Any, freezer: Any
) -> None:
    """Essent picks "today" after its HTTP call: a response that arrives after
    midnight holds the new day and must not be stored as the old one."""
    freezer.move_to("2026-12-03 22:59:58")  # 23:59:58 in Amsterdam
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)

    def get_after_midnight(*args: Any, **kwargs: Any) -> Any:
        freezer.move_to("2026-12-03 23:00:02")
        return mock_http_response(200, make_essent_multiday_response())

    api.session.get.side_effect = get_after_midnight
    try:
        await coordinator.async_refresh()
        for day in coordinator.cached_dates:
            first = coordinator._days[day].electricity.prices[0].start
            assert first.date().isoformat() == day
        starts = [p.start for p in coordinator.all_electricity_prices]
        assert len(starts) == len(set(starts))
    finally:
        await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_response_after_midnight_still_fetches_new_yesterday(
    hass: Any, freezer: Any
) -> None:
    """Extra days follow the day the provider returned: after midnight the old
    today (12-03) is yesterday, which Essent's pre-06:00 gas slot needs."""
    freezer.move_to("2026-12-03 22:59:58")  # 23:59:58 in Amsterdam
    api = FakeEssentApi()
    coordinator = _make_coordinator(hass, api)

    def get_after_midnight(*args: Any, **kwargs: Any) -> Any:
        freezer.move_to("2026-12-03 23:00:02")
        return mock_http_response(200, make_essent_multiday_response())

    api.session.get.side_effect = get_after_midnight
    try:
        await coordinator.async_refresh()
        assert coordinator.cached_dates == [ESSENT_TODAY, ESSENT_TOMORROW]
        assert [p.total_price for p in coordinator.yesterday_data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TODAY)
        )
        assert [p.total_price for p in coordinator.data.electricity.prices] == (
            essent_electricity_day_prices(ESSENT_TOMORROW)
        )
    finally:
        await coordinator.async_shutdown()
