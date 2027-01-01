"""Manual refresh button for JD Smart devices."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import JdSmartConfigEntry, JdSmartCoordinator
from .entity import JdSmartEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JdSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up one manual refresh button per JD Smart device."""
    async_add_entities(
        JdSmartRefreshButton(coordinator)
        for coordinator in entry.runtime_data.coordinators.values()
    )


class JdSmartRefreshButton(JdSmartEntity, ButtonEntity):
    """Trigger an immediate cloud query for this device."""

    _attr_name = "立即刷新"
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: JdSmartCoordinator) -> None:
        super().__init__(coordinator, "manual_refresh")

    async def async_press(self) -> None:
        await self.coordinator.async_manual_refresh()
