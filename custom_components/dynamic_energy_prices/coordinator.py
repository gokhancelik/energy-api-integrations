"""Coordinator for fetching and caching energy price data."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import aiohttp_client, storage
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_PROVIDER,
    CONSECUTIVE_FAILURE_LIMIT,
    DATA_STATUS_NO_DATA,
    DATA_STATUS_OK,
    DATA_STATUS_STALE,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    ISSUE_ID_PROVIDER_UNREACHABLE,
    RETRY_INTERVAL_MINUTES,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .providers import (
    PROVIDER_REGISTRY,
    EnergyPriceSeries,
    PricePoint,
    PriceProvider,
    ProviderConnectionError,
    ProviderPrices,
    ProviderResponseError,
    MARKET_TZ,
    market_date,
)

_LOGGER = logging.getLogger(__name__)

NORMAL_INTERVAL = timedelta(minutes=DEFAULT_SCAN_INTERVAL_MINUTES)
RETRY_INTERVAL = timedelta(minutes=RETRY_INTERVAL_MINUTES)


def storage_key(entry_id: str) -> str:
    """Return the storage key of a config entry's price cache."""
    return f"{STORAGE_KEY_PREFIX}.{entry_id}"


class DynamicPriceCoordinator(DataUpdateCoordinator[ProviderPrices]):
    """Coordinator for dynamic energy price data.

    Prices are cached per market day (Europe/Amsterdam calendar date). A
    failed fetch keeps the cache, so sensors keep showing prices for as long
    as the cache holds the day they need; ``data`` always points at today's
    cached prices, also after midnight while the provider is down.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        provider_id = entry.data[CONF_PROVIDER]
        provider_cls = PROVIDER_REGISTRY.get(provider_id)

        if provider_cls is None:
            raise ValueError(f"Unknown provider: {provider_id}")

        session: aiohttp.ClientSession = aiohttp_client.async_get_clientsession(hass)
        self.provider: PriceProvider = provider_cls(entry.data, session=session)
        self._store = storage.Store(hass, STORAGE_VERSION, storage_key(entry.entry_id))
        self._days: dict[str, ProviderPrices] = {}
        self._last_successful_data: ProviderPrices | None = None
        self._last_update_time: datetime | None = None
        self._last_attempt_time: datetime | None = None
        self._failing_since: datetime | None = None
        self._last_error: str | None = None
        self._consecutive_failures = 0
        self._hourly_sync_unsub: Callable[[], None] | None = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=NORMAL_INTERVAL,
            update_method=self._async_update_data,
        )

        self._schedule_next_hourly_sync()

    # --- Fetching ----------------------------------------------------------

    async def _async_update_data(self) -> ProviderPrices | None:
        """Fetch prices; on failure keep the cached days and retry sooner."""
        self._last_attempt_time = datetime.now(timezone.utc)
        today = market_date(0)
        try:
            async with asyncio.timeout(15):
                data = await self.provider.async_fetch_prices()
        except ProviderConnectionError as err:
            await self._handle_failure(err)
            raise UpdateFailed(f"Connection error: {err}") from err
        except TimeoutError as err:
            await self._handle_failure(
                ProviderConnectionError(f"{self.provider.display_name} timed out")
            )
            raise UpdateFailed("Connection error: timed out") from err
        except ProviderResponseError as err:
            await self._handle_failure(err)
            raise UpdateFailed(f"Response error: {err}") from err
        except Exception as err:  # noqa: BLE001 - e.g. a parser bug in a provider
            if self._consecutive_failures == 0:  # traceback once per outage
                _LOGGER.exception(
                    "Unexpected error fetching %s prices", self.provider.display_name
                )
            await self._handle_failure(err)
            raise UpdateFailed(f"Unexpected error: {err}") from err

        # Ask for the days around the day the provider actually returned, fixed
        # now: the refresh can cross midnight before or between these awaits.
        base = date.fromisoformat(_content_day(data) or today)
        tomorrow = (base + timedelta(days=1)).isoformat()
        yesterday = (base - timedelta(days=1)).isoformat()

        results: list[tuple[str, ProviderPrices]] = [(today, data)]
        tomorrow_prices = await self._async_fetch_day(tomorrow)
        if tomorrow_prices is not None:
            results.append((tomorrow, tomorrow_prices))
        if self.provider.provides_yesterday_data:
            yesterday_prices = await self._async_fetch_day(yesterday)
            if yesterday_prices is not None:
                results.append((yesterday, yesterday_prices))

        # Store each result under the day its prices are for. A provider that
        # works out "today" itself (Essent) can return the next day when its
        # response arrives just after midnight.
        fetched: dict[str, ProviderPrices] = {}
        for requested, prices in results:
            day = _content_day(prices) or requested
            if day != requested:
                _LOGGER.debug("Asked %s for %s, got prices for %s",
                              self.provider.display_name, requested, day)
            fetched[day] = prices

        # Published prices don't change, so days not returned this time (e.g.
        # tomorrow during a partial failure) keep their cached copy.
        self._days.update(fetched)

        self._consecutive_failures = 0
        self._failing_since = None
        self._last_error = None
        self.update_interval = NORMAL_INTERVAL
        await self._clear_issue()
        self._last_successful_data = data
        self._last_update_time = datetime.now(timezone.utc)

        self._sync_today()
        await self._async_save_cache()
        # HA stores this as ``data``: today's cached day, which is not ``data``
        # when midnight passed during the fetch.
        return self.data

    async def _async_fetch_day(self, day: str) -> ProviderPrices | None:
        """Fetch one extra day; a failure here is not a failed update."""
        try:
            async with asyncio.timeout(15):
                return await self.provider.async_fetch_prices_for_date(day)
        except (ProviderConnectionError, ProviderResponseError, TimeoutError) as err:
            _LOGGER.debug("Could not fetch %s prices for %s: %s",
                          self.provider.display_name, day, err)
            return None
        except Exception as err:  # noqa: BLE001 - must not discard the fetched today
            _LOGGER.debug("Unexpected error fetching %s prices for %s: %r",
                          self.provider.display_name, day, err)
            return None

    async def _handle_failure(self, err: Exception) -> None:
        """Record a failed fetch, retry sooner, raise a repair issue if needed."""
        self._consecutive_failures += 1
        if self._failing_since is None:
            self._failing_since = self._last_attempt_time
        self._last_error = str(err)
        self.update_interval = RETRY_INTERVAL

        if self._consecutive_failures >= CONSECUTIVE_FAILURE_LIMIT:
            issues = getattr(self.hass, "issues", None)
            if issues is not None:
                translation_placeholders = {
                    "provider": self.provider.display_name,
                    "error": str(err),
                    "retry_minutes": str(RETRY_INTERVAL_MINUTES),
                }
                issues.async_create_issue(
                    DOMAIN,
                    ISSUE_ID_PROVIDER_UNREACHABLE,
                    is_fixable=False,
                    severity="error",
                    translation_key="provider_unreachable",
                    translation_placeholders=translation_placeholders,
                )

        # Keep showing the cached day that is today (also after midnight).
        self._sync_today()
        # Home Assistant only notifies listeners on the first failure of a
        # streak; keep the status (failure count, next attempt) current.
        self.async_update_listeners()

    async def _clear_issue(self) -> None:
        """Clear the repair issue if one was raised."""
        issues = getattr(self.hass, "issues", None)
        if issues is not None:
            issues.async_delete_issue(DOMAIN, ISSUE_ID_PROVIDER_UNREACHABLE)

    # --- Cache -------------------------------------------------------------

    def _prune_days(self) -> None:
        """Drop cached days before yesterday."""
        oldest = market_date(-1)
        self._days = {day: prices for day, prices in self._days.items() if day >= oldest}

    @callback
    def _sync_today(self) -> None:
        """Point ``data`` at today's cached prices (moves on at midnight)."""
        self._prune_days()
        self.data = self._days.get(market_date(0))

    async def _async_save_cache(self) -> None:
        """Persist the cache so a restart during an outage still has prices."""
        payload = {
            "last_update": (
                self._last_update_time.isoformat() if self._last_update_time else None
            ),
            "days": {day: _prices_to_dict(prices) for day, prices in self._days.items()},
        }
        try:
            await self._store.async_save(payload)
        except Exception as err:  # noqa: BLE001 - a cache write must never fail an update
            _LOGGER.warning("Could not save the price cache: %s", err)

    async def async_load_cache(self) -> None:
        """Load the persisted cache; invalid or outdated content is ignored."""
        try:
            raw = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - a broken cache must not block setup
            _LOGGER.warning("Could not load the price cache: %s", err)
            return
        if not isinstance(raw, dict):
            return

        raw_days = raw.get("days")
        if not isinstance(raw_days, dict):
            raw_days = {}
        days: dict[str, ProviderPrices] = {}
        for day, value in raw_days.items():
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError("not a YYYY-MM-DD date")
                days[day] = _prices_from_dict(value)
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                _LOGGER.debug("Ignoring cached prices for %s: %s", day, err)
        self._days = days

        last_update = raw.get("last_update")
        if isinstance(last_update, str):
            try:
                self._last_update_time = datetime.fromisoformat(last_update)
            except ValueError:
                self._last_update_time = None

        self._sync_today()
        self._last_successful_data = self.data

    @staticmethod
    async def async_remove_cache(hass: HomeAssistant, entry_id: str) -> None:
        """Delete a config entry's persisted cache."""
        await storage.Store(hass, STORAGE_VERSION, storage_key(entry_id)).async_remove()

    # --- Read API ------------------------------------------------------------

    @property
    def today_data(self) -> ProviderPrices | None:
        """Return today's cached prices."""
        return self._days.get(market_date(0))

    @property
    def tomorrow_data(self) -> ProviderPrices | None:
        """Return tomorrow's cached prices, if published and fetched."""
        return self._days.get(market_date(1))

    @property
    def yesterday_data(self) -> ProviderPrices | None:
        """Return yesterday's prices (only for providers that publish them)."""
        if not self.provider.provides_yesterday_data:
            return None
        return self._days.get(market_date(-1))

    @property
    def last_successful_data(self) -> ProviderPrices | None:
        """Return the last successfully fetched data."""
        return self._last_successful_data

    @property
    def last_update_time(self) -> datetime | None:
        """Return the timestamp of the last successful update."""
        return self._last_update_time

    @property
    def next_refresh_time(self) -> datetime | None:
        """Return when the next fetch is due (sooner while failing)."""
        if self._last_attempt_time is None or self.update_interval is None:
            return None
        return self._last_attempt_time + self.update_interval

    @property
    def data_status(self) -> str:
        """Return ok, stale (showing cached prices) or no_data."""
        if self.today_data is None:
            return DATA_STATUS_NO_DATA
        if self._consecutive_failures > 0:
            return DATA_STATUS_STALE
        return DATA_STATUS_OK

    @property
    def is_stale(self) -> bool:
        """Return True while cached prices are shown after failed fetches."""
        return self.data_status == DATA_STATUS_STALE

    @property
    def consecutive_failures(self) -> int:
        """Return the number of failed fetches in a row."""
        return self._consecutive_failures

    @property
    def failing_since(self) -> datetime | None:
        """Return when the current failure streak started."""
        return self._failing_since

    @property
    def last_error(self) -> str | None:
        """Return the error of the last failed fetch in the current streak."""
        return self._last_error

    @property
    def cached_dates(self) -> list[str]:
        """Return the market dates held in the cache."""
        return sorted(self._days)

    @staticmethod
    def _merge_all_prices(
        energy_type: str,
        today: ProviderPrices | None,
        yesterday: ProviderPrices | None,
        tomorrow: ProviderPrices | None,
    ) -> list:
        """Merge one energy type's prices from all available days, by start.

        Includes yesterday + today + tomorrow (when available) so automations
        can schedule across midnight. ``energy_type`` is the ``ProviderPrices``
        field to read (``"electricity"`` or ``"gas"``); the series are never
        mixed. Value sensors keep using today's data separately.
        """
        merged: list = []
        for source in (yesterday, today, tomorrow):
            series = getattr(source, energy_type, None) if source else None
            if series is None:
                continue
            merged.extend(series.prices)
        merged.sort(key=lambda point: point.start)
        return merged

    @property
    def all_electricity_prices(self) -> list:
        """Return merged electricity prices across all available days."""
        return self._merge_all_prices(
            "electricity", self.today_data, self.yesterday_data, self.tomorrow_data
        )

    @property
    def all_gas_prices(self) -> list:
        """Return merged gas prices across all available days.

        Essent gas days run 06:00 -> 06:00, so before 06:00 the gas price in
        force comes from the gas day listed under yesterday's date.
        """
        return self._merge_all_prices(
            "gas", self.today_data, self.yesterday_data, self.tomorrow_data
        )

    # --- Hourly sync ---------------------------------------------------------

    @callback
    def _schedule_next_hourly_sync(self) -> None:
        """Schedule a listener update at the next local hour boundary."""
        now = datetime.now(timezone.utc)
        next_hour = (now + timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        self._hourly_sync_unsub = async_track_point_in_time(
            self.hass, self._on_hourly_sync, next_hour
        )

    @callback
    def _on_hourly_sync(self, _: datetime) -> None:
        """Move to the new day if needed and update listeners on the hour."""
        if self._hourly_sync_unsub is not None:
            # Normally the timer that called us; cancel in case of a direct call.
            self._hourly_sync_unsub()
            self._hourly_sync_unsub = None
        self._sync_today()
        self.async_update_listeners()
        if self.data is None:
            # The new day isn't cached (tomorrow wasn't fetched before
            # midnight): fetch now instead of at the next scheduled refresh.
            self.hass.async_create_task(self.async_request_refresh())
        self._schedule_next_hourly_sync()

    async def async_shutdown(self) -> None:
        """Shutdown the coordinator and cancel hourly sync."""
        if self._hourly_sync_unsub is not None:
            self._hourly_sync_unsub()
            self._hourly_sync_unsub = None
        await super().async_shutdown()


def _content_day(prices: ProviderPrices) -> str | None:
    """Return the market date (Amsterdam) the electricity prices start on."""
    if not prices.electricity.prices:
        return None
    first = min(p.start for p in prices.electricity.prices)
    return first.astimezone(MARKET_TZ).date().isoformat()


def _series_to_dict(series: EnergyPriceSeries) -> dict[str, Any]:
    return {
        "unit": series.unit,
        "prices": [
            {
                "start": p.start.isoformat(),
                "end": p.end.isoformat(),
                "total_price": p.total_price,
                "currency": p.currency,
                "breakdown": dict(p.breakdown),
            }
            for p in series.prices
        ],
    }


def _series_from_dict(raw: dict[str, Any]) -> EnergyPriceSeries:
    return EnergyPriceSeries(
        unit=str(raw["unit"]),
        prices=[
            PricePoint(
                start=_aware(point["start"]),
                end=_aware(point["end"]),
                total_price=float(point["total_price"]),
                currency=str(point.get("currency", "EUR")),
                breakdown={str(k): float(v) for k, v in point.get("breakdown", {}).items()},
            )
            for point in raw["prices"]
        ],
    )


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"naive timestamp in cache: {value}")
    return parsed


def _prices_to_dict(prices: ProviderPrices) -> dict[str, Any]:
    return {
        "electricity": _series_to_dict(prices.electricity),
        "gas": _series_to_dict(prices.gas) if prices.gas else None,
    }


def _prices_from_dict(raw: dict[str, Any]) -> ProviderPrices:
    gas = raw.get("gas")
    return ProviderPrices(
        electricity=_series_from_dict(raw["electricity"]),
        gas=_series_from_dict(gas) if gas else None,
    )
