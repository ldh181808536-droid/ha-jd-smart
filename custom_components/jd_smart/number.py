"""Number platform for JD Smart."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DEVICE_TYPE_HEATER, resolve_stream_id
from .coordinator import JdSmartConfigEntry
from .entity import JdSmartEntity


@dataclass(frozen=True, kw_only=True)
class JdSmartNumberDescription(NumberEntityDescription):
    """JD Smart number description."""

    stream_id: str


HEATER_NUMBERS: tuple[JdSmartNumberDescription, ...] = (
    JdSmartNumberDescription(
        key="heater_timer_hours",
        stream_id="TimingSetHour",
        translation_key="heater_timer_hours",
        native_min_value=0,
        native_max_value=24,
        native_step=1,
        native_unit_of_measurement=UnitOfTime.HOURS,
        mode=NumberMode.BOX,
        icon="mdi:timer-outline",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JdSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up JD Smart number entities."""
    entities: list[JdSmartNumber] = []
    for coordinator in entry.runtime_data.coordinators.values():
        if coordinator.device_type != DEVICE_TYPE_HEATER:
            continue
        streams = coordinator.data.streams if coordinator.data else None
        entities.extend(
            JdSmartNumber(coordinator, description)
            for description in HEATER_NUMBERS
            if streams is None
            or resolve_stream_id(streams, description.stream_id) is not None
        )
    async_add_entities(entities)


class JdSmartNumber(JdSmartEntity, NumberEntity):
    """JD Smart stream number."""

    entity_description: JdSmartNumberDescription

    def __init__(
        self,
        coordinator,
        description: JdSmartNumberDescription,
    ) -> None:
        """Initialize number entity."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._attr_translation_key = description.translation_key

    @property
    def _stream_id(self) -> str:
        """Return the snapshot stream id, matching case-insensitively."""
        return (
            resolve_stream_id(self.streams, self.entity_description.stream_id)
            or self.entity_description.stream_id
        )

    @property
    def native_value(self) -> float | None:
        """Return the configured timer hours (0 disables the timer)."""
        value = self.streams.get(self._stream_id)
        if value is None or value == "":
            return None
        try:
            return float(int(float(value)))
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Set timer hours on the heater."""
        hours = int(round(float(value)))
        if hours < 0 or hours > 24:
            raise HomeAssistantError("Timer hours must be between 0 and 24")
        try:
            await self.coordinator.async_control_streams({self._stream_id: hours})
        except Exception as err:
            raise HomeAssistantError("Unable to control JD Smart") from err
