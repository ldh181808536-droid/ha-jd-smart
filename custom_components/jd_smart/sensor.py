"""Sensor platform for JD Smart."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import JdSmartConfigEntry
from .const import (
    DEVICE_TYPE_AIR_CONDITIONER,
    DEVICE_TYPE_HEATER,
    DEVICE_TYPE_SMART_PLUG,
    resolve_stream_id,
)
from .entity import JdSmartEntity


@dataclass(frozen=True, kw_only=True)
class JdSmartSensorDescription(SensorEntityDescription):
    """JD Smart sensor description."""

    stream_id: str
    value_map: dict[str, str] | None = None


SENSORS: tuple[JdSmartSensorDescription, ...] = (
    JdSmartSensorDescription(
        key="curtemp",
        stream_id="curtemp",
        translation_key="current_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    JdSmartSensorDescription(
        key="curhum",
        stream_id="curhum",
        translation_key="current_humidity",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    JdSmartSensorDescription(
        key="tvoc",
        stream_id="tvoc",
        translation_key="tvoc",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="time_sum",
        stream_id="time_sum",
        translation_key="runtime_total",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="time_clr",
        stream_id="time_clr",
        translation_key="clean_runtime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="speaker",
        stream_id="speaker",
        translation_key="speaker_raw",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="mdpmode",
        stream_id="mdpmode",
        translation_key="mdp_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="ptcheat",
        stream_id="ptcheat",
        translation_key="protection_state",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


# Smart plugs report instantaneous active power in watts. The stream is named
# ``CurrentPowerSum`` although it fluctuates with the load and is not a running
# total, so it is exposed as a power measurement rather than an energy counter.
# The entity key is ``current_power`` because ``power`` already belongs to the
# plug's switch entity; a duplicate key would collide on the unique id.
PLUG_SENSORS: tuple[JdSmartSensorDescription, ...] = (
    JdSmartSensorDescription(
        key="current_power",
        stream_id="CurrentPowerSum",
        translation_key="current_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
)

HEATER_SENSORS: tuple[JdSmartSensorDescription, ...] = (
    JdSmartSensorDescription(
        key="heater_error",
        stream_id="Error",
        translation_key="heater_error",
        # The App's "故障" row reads this same stream. Error=0 is confirmed as
        # "无报警" on the Airmate heater; the remaining labels follow the enum
        # order published in the device thing model (温探开路 / 温探短路 /
        # 缺水报警), while any other value stays raw.
        value_map={
            "0": "无报警",
            "1": "温探开路",
            "2": "温探短路",
            "3": "缺水报警",
        },
        # Fault state belongs on the device card next to the climate controls,
        # not hidden in the diagnostic group.
    ),
    JdSmartSensorDescription(
        key="heater_state",
        stream_id="State",
        translation_key="heater_state",
        # Observed on the Airmate convection heater: the cloud reports 0 while
        # the unit is switched off and 1 while it is switched on. The value does
        # not change between heating and holding temperature, so only the power
        # state is named here and any other value is shown raw.
        value_map={"0": "关机", "1": "开机"},
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    JdSmartSensorDescription(
        key="heater_timer",
        stream_id="TimingSetHour",
        translation_key="heater_timer",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: JdSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up JD Smart sensors."""
    entities: list[JdSmartSensor] = []
    for coordinator in entry.runtime_data.coordinators.values():
        if coordinator.device_type == DEVICE_TYPE_AIR_CONDITIONER:
            descriptions = SENSORS
        elif coordinator.device_type == DEVICE_TYPE_SMART_PLUG:
            descriptions = PLUG_SENSORS
        elif coordinator.device_type == DEVICE_TYPE_HEATER:
            descriptions = HEATER_SENSORS
        else:
            continue
        streams = coordinator.data.streams if coordinator.data else None
        entities.extend(
            JdSmartSensor(coordinator, description)
            for description in descriptions
            if streams is None
            or resolve_stream_id(streams, description.stream_id) is not None
        )
        if coordinator.device_type == DEVICE_TYPE_HEATER:
            entities.append(JdSmartTimedTaskSensor(coordinator))
    async_add_entities(entities)


class JdSmartTimedTaskSensor(JdSmartEntity, SensorEntity):
    """Expose JD Smart cloud timed tasks for heaters."""

    _attr_translation_key = "heater_timed_tasks"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator) -> None:
        """Initialize timed-task sensor."""
        super().__init__(coordinator, "heater_timed_tasks")

    @property
    def native_value(self) -> int:
        """Return number of cloud timed tasks."""
        return len(self.coordinator.timed_tasks)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return task list and the next enabled task."""
        tasks = [
            {
                "task_id": task.task_id,
                "name": task.name,
                "enabled": task.enabled,
                "time": task.time,
                "weekdays": list(task.weekdays),
                "repeat": _format_repeat(task.weekdays, task.one_time_date),
                "one_time_date": task.one_time_date,
                "time_express": task.time_express,
                "next_execute_time": task.next_execute_time,
                "next_left_minutes": task.next_left_minutes,
                "actions": task.actions,
                "action_summary": _format_actions(task.actions),
                "notify": task.pmg_setting,
                "last_execute_time": task.last_execute_time,
                "last_execute_result": task.last_execute_result,
            }
            for task in self.coordinator.timed_tasks
        ]
        enabled_tasks = [
            task for task in self.coordinator.timed_tasks if task.enabled
        ]
        upcoming: str | None = None
        if enabled_tasks:
            nearest = min(enabled_tasks, key=_task_left_minutes)
            upcoming = " ".join(
                part for part in (nearest.time, nearest.name) if part
            ).strip() or None
        return {
            "feed_id": self.coordinator.feed_id,
            "tasks": tasks,
            "upcoming": upcoming,
        }


def _task_left_minutes(task) -> float:
    """Sort helper for the next enabled task."""
    try:
        return float(task.next_left_minutes)
    except (TypeError, ValueError):
        return float("inf")


_WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}


def _format_repeat(weekdays: tuple[int, ...], one_time_date: str | None) -> str:
    """Return a human-readable repeat description."""
    if weekdays:
        if weekdays == (1, 2, 3, 4, 5, 6, 7):
            return "每天"
        return "、".join(_WEEKDAY_NAMES.get(day, str(day)) for day in weekdays)
    if one_time_date:
        return f"仅一次（{one_time_date}）"
    return "仅一次"


def _format_actions(actions: dict[str, str]) -> str:
    """Return a compact Chinese summary of task stream actions."""
    parts: list[str] = []
    power = actions.get("Power", actions.get("power"))
    if power is not None:
        parts.append("开机" if str(power) == "1" else "关机")
    temperature = actions.get("SetTemperature", actions.get("settemp"))
    if temperature not in (None, ""):
        try:
            parts.append(f"温度 {float(temperature):g}℃")
        except (TypeError, ValueError):
            parts.append(f"温度 {temperature}℃")
    humidity = actions.get("HumidityPower")
    if humidity is not None:
        parts.append("开启加湿" if str(humidity) == "1" else "关闭加湿")
    for key, value in actions.items():
        if key in ("Power", "power", "SetTemperature", "settemp", "HumidityPower"):
            continue
        parts.append(f"{key}={value}")
    return " / ".join(parts) if parts else "无动作"


class JdSmartSensor(JdSmartEntity, SensorEntity):
    """JD Smart stream sensor."""

    entity_description: JdSmartSensorDescription

    def __init__(
        self,
        coordinator,
        description: JdSmartSensorDescription,
    ) -> None:
        """Initialize sensor."""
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
    def native_value(self) -> str | float | None:
        """Return sensor value."""
        value = self.streams.get(self._stream_id)
        if value is None or value == "":
            return None
        if self.entity_description.state_class is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None
        value_map = self.entity_description.value_map
        if value_map:
            return value_map.get(str(value), str(value))
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the raw value for power sensors so scaling is auditable."""
        value = self.streams.get(self._stream_id)
        if self.entity_description.value_map is not None:
            if value is None:
                return None
            return {"raw_state": value, "stream_id": self._stream_id}
        if self.entity_description.device_class is not SensorDeviceClass.POWER:
            return None
        if value is None:
            return None
        return {"raw_value": value, "stream_id": self._stream_id}
