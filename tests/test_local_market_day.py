"""Regression tests: "today"/"tomorrow"/"yesterday" follow the local market day.

Dutch/Belgian prices are published per Europe/Amsterdam calendar day. Before
v0.27.2 the coordinator (and Frank Energie's "today" fetch) used the UTC date,
so between 00:00 and 01:00 local time (02:00 in summer) "tomorrow" was really
today and the tomorrow sensors showed today's prices.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.dynamic_energy_prices.providers.frank_energie import (
    FrankEnergiePriceProvider,
)

from .conftest import (
    ESSENT_GAS_DAY_PRICES,
    ESSENT_TODAY,
    ESSENT_TOMORROW,
    ESSENT_YESTERDAY,
    essent_electricity_day_prices,
    make_essent_multiday_response,
    mock_http_response,
)
from .test_frank_energie_provider import MOCK_MARKET_PRICES_RESPONSE

MOCK_SESSION_PATCH = "homeassistant.helpers.aiohttp_client.async_get_clientsession"

# 2026-12-03 00:30 Europe/Amsterdam (CET), still 2026-12-02 in UTC.
JUST_AFTER_LOCAL_MIDNIGHT_UTC = "2026-12-02 23:30:00"


@pytest.mark.freeze_time(JUST_AFTER_LOCAL_MIDNIGHT_UTC)
@pytest.mark.asyncio
async def test_coordinator_tomorrow_is_local_tomorrow_after_midnight(
    hass: Any,
) -> None:
    with patch(MOCK_SESSION_PATCH) as mock_gs:
        from custom_components.dynamic_energy_prices.coordinator import (
            DynamicPriceCoordinator,
        )

        session = MagicMock()
        session.get = MagicMock(
            side_effect=lambda *a, **kw: mock_http_response(
                200, make_essent_multiday_response()
            )
        )
        session.close = AsyncMock()
        mock_gs.return_value = session

        entry = type(
            "ConfigEntry", (), {"entry_id": "test", "data": {"provider": "essent"}}
        )()
        coordinator = DynamicPriceCoordinator(hass, entry)
        try:
            today = await coordinator._async_update_data()
        finally:
            # Cancel the hourly sync timer (HA's test harness fails on lingering timers).
            await coordinator.async_shutdown()

    tomorrow = coordinator.tomorrow_data
    assert tomorrow is not None
    assert tomorrow.electricity.prices[0].start.date().isoformat() == ESSENT_TOMORROW
    assert [p.total_price for p in tomorrow.electricity.prices] == (
        essent_electricity_day_prices(ESSENT_TOMORROW)
    )
    assert tomorrow.gas is not None
    assert tomorrow.gas.prices[0].total_price == ESSENT_GAS_DAY_PRICES[ESSENT_TOMORROW]

    # Yesterday is the local yesterday, so the curve still spans three days.
    electricity = coordinator.all_electricity_prices
    assert len(electricity) == 72
    assert electricity[0].start.date().isoformat() == ESSENT_YESTERDAY
    assert today.electricity.prices[0].start.date().isoformat() == ESSENT_TODAY


@pytest.mark.parametrize(
    ("frozen_utc", "local_date"),
    [
        # 00:30 CET on 2026-12-03.
        ("2026-12-02 23:30:00", "2026-12-03"),
        # 00:30 CEST on 2026-06-17.
        ("2026-06-16 22:30:00", "2026-06-17"),
        # Midday: UTC and local date agree.
        ("2026-12-03 11:00:00", "2026-12-03"),
    ],
)
@pytest.mark.asyncio
async def test_frank_energie_today_is_local_date(
    mock_aiohttp_session: Any, freezer: Any, frozen_utc: str, local_date: str
) -> None:
    freezer.move_to(frozen_utc)
    resp = mock_http_response(json_data=MOCK_MARKET_PRICES_RESPONSE)
    mock_aiohttp_session.post.return_value.__aenter__.return_value = resp

    await FrankEnergiePriceProvider({}).async_fetch_prices()

    payload = mock_aiohttp_session.post.call_args.kwargs["json"]
    assert payload["variables"]["date"] == local_date
