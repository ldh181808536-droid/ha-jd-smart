"""Services for JD Smart cloud timed tasks."""

from __future__ import annotations

from datetime import timedelta
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
import homeassistant.util.dt as dt_util
import voluptuous as vol

from .api import JdSmartError
from .const import DEVICE_TYPE_HEATER, DOMAIN, LOGGER
from .coordinator import JdSmartCoordinator

SERVICE_ADD_TIMED_TASK = "add_timed_task"
SERVICE_MODIFY_TIMED_TASK = "modify_timed_task"
SERVICE_REMOVE_TIMED_TASK = "remove_timed_task"
SERVICE_CONTROL_TIMED_TASK = "control_timed_task"

TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*$")
WEEKDAY_ALIASES = {
    "mon": 1,
    "monday": 1,
    "tue": 2,
    "tues": 2,
    "tuesday": 2,
    "wed": 3,
    "wednesday": 3,
    "thu": 4,
    "thur": 4,
    "thurs": 4,
    "thursday": 4,
    "fri": 5,
    "friday": 5,
    "sat": 6,
    "saturday": 6,
    "sun": 7,
    "sunday": 7,
    "周一": 1,
    "周二": 2,
    "周三": 3,
    "周四": 4,
    "周五": 5,
    "周六": 6,
    "周日": 7,
    "周天": 7,
}
NOTIFY_VALUES = {
    "all": "1",
    "always": "1",
    "均通知": "1",
    "failure": "0",
    "error": "0",
    "仅失败通知": "0",
    "none": "-1",
    "off": "-1",
    "不通知": "-1",
}
KEEP_VALUES = {
    "",
    "keep",
    "unchanged",
    "不修改",
    "保持",
    "保持原样",
}
TRUE_VALUES = {
    "1",
    "true",
    "yes",
    "on",
    "开",
    "开机",
    "开启",
    "打开",
}
FALSE_VALUES = {
    "0",
    "false",
    "no",
    "off",
    "关",
    "关机",
    "关闭",
}
HEATER_STREAM_ORDER = ("Power", "SetTemperature", "HumidityPower")
ACTION_BOOL = vol.Any(cv.boolean, cv.string)
ACTION_TEMPERATURE = vol.Any(
    vol.All(vol.Coerce(float), vol.Range(min=18, max=35)), cv.string
)

BASE_SCHEMA = {
    vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
    vol.Optional("device_id"): cv.string,
    vol.Optional("feed_id"): cv.string,
}

ADD_SCHEMA = vol.Schema(
    {
        **BASE_SCHEMA,
        vol.Required("time"): cv.string,
        vol.Optional("weekdays"): vol.Any(
            cv.string, [vol.Any(vol.Coerce(int), cv.string)]
        ),
        vol.Optional("power"): ACTION_BOOL,
        vol.Optional("temperature"): ACTION_TEMPERATURE,
        vol.Optional("humidify"): ACTION_BOOL,
        vol.Optional("name"): cv.string,
        vol.Optional("notify"): cv.string,
        vol.Optional("enabled"): ACTION_BOOL,
    },
    extra=vol.ALLOW_EXTRA,
)

MODIFY_SCHEMA = vol.Schema(
    {
        **BASE_SCHEMA,
        vol.Required("task_id"): vol.Any(cv.string, vol.Coerce(int)),
        vol.Optional("time"): cv.string,
        vol.Optional("weekdays"): vol.Any(
            cv.string, [vol.Any(vol.Coerce(int), cv.string)]
        ),
        vol.Optional("power"): ACTION_BOOL,
        vol.Optional("temperature"): ACTION_TEMPERATURE,
        vol.Optional("humidify"): ACTION_BOOL,
        vol.Optional("name"): cv.string,
        vol.Optional("notify"): cv.string,
        vol.Optional("enabled"): ACTION_BOOL,
    },
    extra=vol.ALLOW_EXTRA,
)

REMOVE_SCHEMA = vol.Schema(
    {
        **BASE_SCHEMA,
        vol.Required("task_id"): vol.Any(cv.string, vol.Coerce(int)),
    },
    extra=vol.ALLOW_EXTRA,
)

CONTROL_SCHEMA = vol.Schema(
    {
        **BASE_SCHEMA,
        vol.Required("task_id"): vol.Any(cv.string, vol.Coerce(int)),
        vol.Required("enabled"): ACTION_BOOL,
    },
    extra=vol.ALLOW_EXTRA,
)


def async_setup_services(hass: HomeAssistant) -> None:
    """Register JD Smart timed-task services once."""
    if hass.services.has_service(DOMAIN, SERVICE_ADD_TIMED_TASK):
        return

    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_TIMED_TASK,
        _async_handle_add,
        schema=ADD_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_MODIFY_TIMED_TASK,
        _async_handle_modify,
        schema=MODIFY_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_TIMED_TASK,
        _async_handle_remove,
        schema=REMOVE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CONTROL_TIMED_TASK,
        _async_handle_control,
        schema=CONTROL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )


def _heaters(hass: HomeAssistant) -> list[JdSmartCoordinator]:
    """Return all loaded heater coordinators."""
    heaters: list[JdSmartCoordinator] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        if runtime is None:
            continue
        for coordinator in runtime.coordinators.values():
            if coordinator.device_type == DEVICE_TYPE_HEATER:
                heaters.append(coordinator)
    return heaters


def _by_feed_id(
    hass: HomeAssistant, feed_id: str
) -> JdSmartCoordinator | None:
    """Find a heater coordinator by feed id."""
    for coordinator in _heaters(hass):
        if coordinator.feed_id == str(feed_id):
            return coordinator
    return None


def _resolve_coordinator(
    hass: HomeAssistant, call: ServiceCall
) -> JdSmartCoordinator:
    """Resolve the target heater coordinator from service data/target."""
    data = call.data
    if feed_id := data.get("feed_id"):
        coordinator = _by_feed_id(hass, str(feed_id))
        if coordinator is None:
            raise ServiceValidationError(
                f"No JD Smart heater found for feed_id {feed_id}"
            )
        return coordinator

    registry = dr.async_get(hass)
    for device_id in _as_list(data.get("device_id")):
        device = registry.async_get(str(device_id))
        if device is not None:
            for domain, identifier in device.identifiers:
                if domain == DOMAIN:
                    coordinator = _by_feed_id(hass, identifier)
                    if coordinator is not None:
                        return coordinator

    entity_registry = er.async_get(hass)
    for entity_id in _as_list(data.get(ATTR_ENTITY_ID)):
        entity_id = str(entity_id)
        entity = entity_registry.async_get(entity_id)
        if entity is not None and entity.device_id:
            device = registry.async_get(entity.device_id)
            if device is not None:
                for domain, identifier in device.identifiers:
                    if domain == DOMAIN:
                        coordinator = _by_feed_id(hass, identifier)
                        if coordinator is not None:
                            return coordinator
        state = hass.states.get(entity_id)
        if state is not None:
            feed_id = state.attributes.get("feed_id")
            if feed_id:
                coordinator = _by_feed_id(hass, str(feed_id))
                if coordinator is not None:
                    return coordinator

    heaters = _heaters(hass)
    if len(heaters) == 1:
        return heaters[0]
    if not heaters:
        raise ServiceValidationError("No JD Smart heater is configured")
    raise ServiceValidationError(
        "Multiple JD Smart heaters found; target a heater entity or pass feed_id"
    )


def _as_list(value: Any) -> list[Any]:
    """Normalize a possibly scalar service value to a list."""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _parse_time(value: str) -> tuple[int, int]:
    """Parse HH:MM or HH:MM:SS into (hour, minute)."""
    match = TIME_RE.match(str(value))
    if not match:
        raise ServiceValidationError(
            f"Invalid time '{value}', expected HH:MM (for example 07:30)"
        )
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ServiceValidationError(f"Invalid time '{value}', expected HH:MM")
    return hour, minute


def _parse_weekdays(value: Any) -> list[int]:
    """Parse weekdays: once, daily, workdays, weekends or 1-7 list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        value = ",".join(str(item) for item in value)
    text = str(value).strip().lower()
    if text in ("", "once", "none", "一次", "仅一次"):
        return []
    if text in ("daily", "everyday", "all", "*", "每天"):
        return list(range(1, 8))
    if text in ("workdays", "weekdays", "工作日"):
        return [1, 2, 3, 4, 5]
    if text in ("weekends", "周末"):
        return [6, 7]

    days: set[int] = set()
    for token in re.split(r"[,，\s]+", text):
        token = token.strip()
        if not token:
            continue
        if token.isdigit() and 1 <= int(token) <= 7:
            days.add(int(token))
            continue
        alias = WEEKDAY_ALIASES.get(token)
        alias = alias or WEEKDAY_ALIASES.get(token.rstrip("."))
        if alias is None:
            raise ServiceValidationError(
                f"Invalid weekday '{token}'; use 1-7 (1=Monday), daily, workdays, weekends or once"
            )
        days.add(alias)
    if not days:
        raise ServiceValidationError("weekdays cannot be empty")
    return sorted(days)


def _build_time_express(time_value: str, weekdays: list[int]) -> str:
    """Build JD task_time_express (minute_hour_day_month_weekdays_year)."""
    hour, minute = _parse_time(time_value)
    if weekdays:
        if weekdays == list(range(1, 8)):
            days_part = "*"
        else:
            days_part = ",".join(str(day) for day in weekdays)
        return f"{minute:02d}_{hour:02d}_*_*_{days_part}_*"
    now = dt_util.now()
    target_minutes = hour * 60 + minute
    now_minutes = now.hour * 60 + now.minute
    offset = 0 if target_minutes > now_minutes else 1
    run_date = now + timedelta(days=offset)
    return f"{minute:02d}_{hour:02d}_{run_date.day}_{run_date.month}_*_{run_date.year}"


def _is_keep_value(value: Any) -> bool:
    """Return whether an optional form field means leave unchanged."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in KEEP_VALUES
    return False


def _parse_optional_bool(value: Any, field: str = "value") -> bool | None:
    """Parse an optional boolean allowing keep/on/off strings."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in KEEP_VALUES:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    raise ServiceValidationError(
        f"Invalid {field} '{value}'; use keep, on or off"
    )


def _parse_optional_temperature(value: Any) -> float | None:
    """Parse an optional temperature, treating keep/blank as unchanged."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        temperature = float(value)
    else:
        text = str(value).strip().lower()
        if text in KEEP_VALUES:
            return None
        try:
            temperature = float(text)
        except ValueError as err:
            raise ServiceValidationError(
                f"Invalid temperature '{value}'; use 18-35 or keep"
            ) from err
    if not 18 <= temperature <= 35:
        raise ServiceValidationError("temperature must be between 18 and 35")
    return temperature


def _parse_optional_text(value: Any) -> str | None:
    """Return a trimmed text value, or None when the field should be kept."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in KEEP_VALUES:
        return None
    return text


def _parse_notify(value: Any, default: str | None) -> str:
    """Map friendly notify setting to JD pmg_setting."""
    if value is None or _is_keep_value(value):
        if default is None:
            return "1"
        return str(default)
    key = str(value).strip().lower()
    if key in NOTIFY_VALUES:
        return NOTIFY_VALUES[key]
    if str(value).strip() in NOTIFY_VALUES:
        return NOTIFY_VALUES[str(value).strip()]
    raise ServiceValidationError(
        f"Invalid notify '{value}'; use all, failure or none"
    )


def _build_streams(
    power: bool | None,
    temperature: float | None,
    humidify: bool | None,
    existing: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Build task_express stream list, preserving existing values when merging."""
    actions = dict(existing or {})
    if power is not None:
        actions["Power"] = "1" if power else "0"
    if temperature is not None:
        actions["SetTemperature"] = f"{float(temperature):.1f}"
    if humidify is not None:
        actions["HumidityPower"] = "1" if humidify else "0"
    ordered = [key for key in HEATER_STREAM_ORDER if key in actions]
    ordered.extend(key for key in actions if key not in HEATER_STREAM_ORDER)
    if not ordered:
        raise ServiceValidationError(
            "At least one action is required: power, temperature or humidify"
        )
    return [
        {"stream_id": key, "stream_value": str(actions[key])}
        for key in ordered
    ]


def _task_id_value(task_id: str) -> int | str:
    """Return numeric task ids as ints, matching the JD app payload."""
    return int(task_id) if task_id.isdigit() else task_id


def _find_task(coordinator: JdSmartCoordinator, task_id: str):
    """Find a cached timed task by id."""
    for task in coordinator.timed_tasks:
        if task.task_id == task_id:
            return task
    return None


async def _async_handle_add(call: ServiceCall) -> dict[str, Any]:
    """Add a cloud timed task."""
    hass = call.hass
    coordinator = _resolve_coordinator(hass, call)
    time_value = call.data["time"]
    weekdays = _parse_weekdays(call.data.get("weekdays"))
    streams = _build_streams(
        _parse_optional_bool(call.data.get("power"), "power"),
        _parse_optional_temperature(call.data.get("temperature")),
        _parse_optional_bool(call.data.get("humidify"), "humidify"),
    )
    name = str(call.data.get("name") or "定时任务").strip() or "定时任务"
    task: dict[str, Any] = {
        "app_time": dt_util.now().strftime("%Y-%m-%d %H:%M"),
        "task_name": name,
        "task_time_express": _build_time_express(time_value, weekdays),
        "task_express": [{"feed_id": coordinator.feed_id, "stream": streams}],
        "task_type": 1,
        "pmg_setting": _parse_notify(call.data.get("notify"), "1"),
        "tags": "",
    }
    try:
        result = await coordinator.async_add_timed_task(task)
    except JdSmartError as err:
        raise HomeAssistantError(f"Unable to add JD Smart timed task: {err}") from err

    task_id = None
    if isinstance(result, dict) and result.get("task_id") is not None:
        task_id = str(result["task_id"])
    enabled_value = (
        _parse_optional_bool(call.data.get("enabled"), "enabled")
        if "enabled" in call.data
        else None
    )
    if task_id and enabled_value is False:
        try:
            await coordinator.async_control_timed_task(task_id, False)
        except JdSmartError as err:
            raise HomeAssistantError(
                f"Timed task {task_id} was added but could not be disabled: {err}"
            ) from err
    LOGGER.info(
        "JD Smart timed task added via service: feed_id=%s, task_id=%s, name=%s",
        coordinator.feed_id,
        task_id,
        name,
    )
    return {
        "feed_id": coordinator.feed_id,
        "task_id": task_id,
        "name": name,
        "time_express": task["task_time_express"],
    }


async def _async_handle_modify(call: ServiceCall) -> dict[str, Any]:
    """Modify a cloud timed task."""
    hass = call.hass
    coordinator = _resolve_coordinator(hass, call)
    task_id = str(call.data["task_id"])
    existing = _find_task(coordinator, task_id)
    if existing is None:
        await coordinator.async_refresh_timed_tasks()
        existing = _find_task(coordinator, task_id)
    if existing is None:
        raise ServiceValidationError(f"Timed task {task_id} was not found")

    time_value = (
        _parse_optional_text(call.data.get("time"))
        if "time" in call.data
        else None
    )
    weekday_value = call.data.get("weekdays") if "weekdays" in call.data else None
    weekdays_provided = "weekdays" in call.data and not _is_keep_value(
        weekday_value
    )
    if time_value is None and not weekdays_provided:
        time_express = existing.time_express
    elif time_value is not None:
        weekdays = (
            _parse_weekdays(weekday_value)
            if weekdays_provided
            else list(existing.weekdays)
        )
        time_express = _build_time_express(time_value, weekdays)
    else:
        if not existing.time:
            raise ServiceValidationError(
                "time is required when changing weekdays of this task"
            )
        time_express = _build_time_express(
            existing.time, _parse_weekdays(weekday_value)
        )

    streams = _build_streams(
        _parse_optional_bool(call.data.get("power"), "power"),
        _parse_optional_temperature(call.data.get("temperature")),
        _parse_optional_bool(call.data.get("humidify"), "humidify"),
        existing=existing.actions,
    )
    name_value = _parse_optional_text(call.data.get("name"))
    name = name_value or existing.name or "定时任务"
    task: dict[str, Any] = {
        "task_id": _task_id_value(task_id),
        "app_time": dt_util.now().strftime("%Y-%m-%d %H:%M"),
        "task_name": name,
        "task_time_express": time_express,
        "task_express": [{"feed_id": coordinator.feed_id, "stream": streams}],
        "task_type": 1,
        "pmg_setting": _parse_notify(
            call.data.get("notify"), existing.pmg_setting or "1"
        ),
        "tags": existing.tags,
    }
    enabled_value = (
        _parse_optional_bool(call.data.get("enabled"), "enabled")
        if "enabled" in call.data
        else None
    )
    try:
        await coordinator.async_modify_timed_task(task)
        if enabled_value is not None:
            await coordinator.async_control_timed_task(task_id, enabled_value)
    except JdSmartError as err:
        raise HomeAssistantError(f"Unable to modify JD Smart timed task: {err}") from err
    LOGGER.info(
        "JD Smart timed task modified via service: feed_id=%s, task_id=%s",
        coordinator.feed_id,
        task_id,
    )
    return {
        "feed_id": coordinator.feed_id,
        "task_id": task_id,
        "name": name,
        "time_express": time_express,
    }


async def _async_handle_remove(call: ServiceCall) -> dict[str, Any]:
    """Remove a cloud timed task."""
    hass = call.hass
    coordinator = _resolve_coordinator(hass, call)
    task_id = str(call.data["task_id"])
    try:
        await coordinator.async_remove_timed_task(task_id)
    except JdSmartError as err:
        raise HomeAssistantError(f"Unable to remove JD Smart timed task: {err}") from err
    return {
        "feed_id": coordinator.feed_id,
        "task_id": task_id,
        "removed": True,
    }


async def _async_handle_control(call: ServiceCall) -> dict[str, Any]:
    """Enable or disable a cloud timed task."""
    hass = call.hass
    coordinator = _resolve_coordinator(hass, call)
    task_id = str(call.data["task_id"])
    enabled = _parse_optional_bool(call.data["enabled"], "enabled")
    if enabled is None:
        raise ServiceValidationError("enabled must be on or off")
    try:
        await coordinator.async_control_timed_task(task_id, enabled)
    except JdSmartError as err:
        raise HomeAssistantError(
            f"Unable to control JD Smart timed task: {err}"
        ) from err
    return {
        "feed_id": coordinator.feed_id,
        "task_id": task_id,
        "enabled": enabled,
    }
