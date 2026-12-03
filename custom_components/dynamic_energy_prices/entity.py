"""Base entity for Dynamic Energy Prices."""

from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import DynamicPriceCoordinator


class DynamicPriceEntity(CoordinatorEntity[DynamicPriceCoordinator]):
    """Base entity for dynamic energy prices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DynamicPriceCoordinator,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._attr_unique_id = (
            f"{DOMAIN}_{coordinator.entry.entry_id}_{self.entity_description.key}"
        )

    @property
    def available(self) -> bool:
        """Available while today's prices are cached, even if a fetch failed.

        CoordinatorEntity ties availability to the last fetch succeeding; the
        coordinator keeps the prices of today and tomorrow, so a provider
        outage only shows up in the Data status sensor and ``data_stale``.
        """
        return self.coordinator.data is not None

    def _stale_attrs(self) -> dict[str, object]:
        """Attributes flagging that the shown prices come from the cache."""
        stale = bool(self.coordinator.is_stale)
        attrs: dict[str, object] = {"data_stale": stale}
        last_update = self.coordinator.last_update_time
        if stale and last_update is not None:
            # Only while stale, so fresh attributes don't change every hour.
            attrs["last_successful_update"] = last_update.isoformat()
        return attrs
