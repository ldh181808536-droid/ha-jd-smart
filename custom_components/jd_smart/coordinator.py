"""Coordinator for the JD Smart integration."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, TypeVar

import homeassistant.util.dt as dt_util
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    JdSmartAuthError,
    JdSmartCannotConnectError,
    JdSmartClient,
    JdSmartError,
    JdSmartLoginExpiredError,
    JdSmartSnapshot,
    JdSmartTimedTask,
    JdSmartTokenRefreshError,
)
from .const import (
    AUTH_REFRESH_RETRY_DELAYS,
    CONF_COOKIE,
    CONF_TGT,
    DEFAULT_SCAN_INTERVAL,
    DEVICE_TYPE_HEATER,
    DOMAIN,
    FAST_POLL_DURATION,
    FAST_POLL_INTERVAL,
    LOGGER,
    UPDATE_AUTH_FAILURE_THRESHOLD,
    auth_refresh_notification_ids,
)
from .poll_guard import PollGuard, is_poll_blocked

type JdSmartConfigEntry = ConfigEntry[JdSmartRuntimeData]
_T = TypeVar("_T")


@dataclass
class JdSmartRuntimeData:
    """Runtime data for JD Smart."""

    client: JdSmartClient
    coordinators: dict[str, JdSmartCoordinator]
    auth_retry_manager: JdSmartAuthRetryManager
    version_refresh_cancel: Callable[[], None] | None = None


def _random_scan_interval() -> timedelta:
    """在 30 分钟基准的 70%~140% 之间随机取值（21~42 分钟）。"""
    base = DEFAULT_SCAN_INTERVAL.total_seconds()
    return timedelta(seconds=random.randint(int(base * 0.7), int(base * 1.4)))


class JdSmartAuthRetryManager:
    """Coordinate authentication refresh retries for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: JdSmartConfigEntry,
        client: JdSmartClient,
    ) -> None:
        """Initialize the authentication retry manager."""
        self.hass = hass
        self.config_entry = entry
        self.client = client
        self._coordinators: list[JdSmartCoordinator] = []
        self._refresh_lock = asyncio.Lock()
        self._retry_cancel: Callable[[], None] | None = None
        self._failure_count = 0
        self._validating_refresh = False
        self._shutdown = False

    def register_coordinator(self, coordinator: JdSmartCoordinator) -> None:
        """Register a coordinator for post-refresh validation."""
        self._coordinators.append(coordinator)

    async def async_handle_auth_failure(
        self,
        failed_tgt: str,
        auth_error: Exception | None = None,
    ) -> bool:
        """Refresh credentials immediately when no retry is already pending."""
        async with self._refresh_lock:
            if failed_tgt != self.client.credentials.tgt:
                return True
            if self._retry_cancel is not None:
                return False
            if self._validating_refresh:
                if auth_error is not None:
                    self.async_schedule_failure(auth_error)
                return False
            return await self._async_refresh_locked()

    async def _async_refresh_locked(self) -> bool:
        """Refresh and persist credentials while holding the refresh lock."""
        try:
            new_tgt, new_cookie = await self.client.async_refresh_token()
        except JdSmartTokenRefreshError as err:
            LOGGER.warning("JD Smart token refresh failed: %s", err)
            self.async_schedule_failure(err)
            return False
        if self._shutdown:
            LOGGER.info("Discarding JD Smart refresh result after shutdown")
            return False

        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_TGT: new_tgt,
                CONF_COOKIE: new_cookie,
            },
        )
        self._validating_refresh = True
        return True

    @callback
    def async_schedule_failure(self, err: Exception) -> None:
        """Schedule the next authentication refresh attempt."""
        self._validating_refresh = False
        if self._retry_cancel is not None or self._shutdown:
            return
        self._failure_count += 1
        delay = AUTH_REFRESH_RETRY_DELAYS[
            min(self._failure_count - 1, len(AUTH_REFRESH_RETRY_DELAYS) - 1)
        ]
        retry_at = dt_util.utcnow() + delay
        self._retry_cancel = async_track_point_in_utc_time(
            self.hass,
            self._async_retry_callback,
            retry_at,
        )
        self._async_update_notification(err, retry_at)

    @callback
    def _async_retry_callback(self, _now: datetime) -> None:
        """Start a scheduled authentication refresh attempt."""
        self._retry_cancel = None
        self.hass.async_create_task(self._async_retry())

    async def _async_retry(self) -> None:
        """Refresh credentials and validate them with a device snapshot."""
        async with self._refresh_lock:
            if self._shutdown:
                return
            refreshed = await self._async_refresh_locked()
        if not refreshed or not self._coordinators:
            return
        try:
            await self._coordinators[0].async_request_refresh()
        except Exception as err:  # noqa: BLE001
            LOGGER.exception("JD Smart post-refresh validation failed")
            self.async_schedule_failure(err)

    @callback
    def async_mark_recovered(self) -> None:
        """Reset retry state and remove the authentication notification."""
        self._failure_count = 0
        self._validating_refresh = False
        if self._retry_cancel:
            self._retry_cancel()
            self._retry_cancel = None
        self._async_dismiss_notifications()

    @callback
    def _async_dismiss_notifications(self) -> None:
        """Dismiss current and legacy authentication notifications."""
        feed_ids = tuple(coordinator.feed_id for coordinator in self._coordinators)
        for notification_id in auth_refresh_notification_ids(
            self.config_entry.entry_id, feed_ids
        ):
            persistent_notification.async_dismiss(self.hass, notification_id)

    @callback
    def _async_update_notification(
        self,
        err: Exception,
        retry_at: datetime,
    ) -> None:
        """Create or update the single authentication retry notification."""
        reason = str(err) or err.__class__.__name__
        local_retry_at = dt_util.as_local(retry_at).strftime("%Y-%m-%d %H:%M:%S %Z")
        feed_ids = tuple(coordinator.feed_id for coordinator in self._coordinators)
        notification_ids = auth_refresh_notification_ids(
            self.config_entry.entry_id, feed_ids
        )
        for legacy_id in notification_ids[1:]:
            persistent_notification.async_dismiss(self.hass, legacy_id)
        persistent_notification.async_create(
            self.hass,
            (
                "JD Smart authentication refresh failed. "
                f"Attempt: {self._failure_count}. "
                f"Reason: {reason}. "
                f"Next automatic refresh: {local_retry_at}. "
                "You can also open Settings > Devices & services and use "
                "Refresh authentication or enter new authentication data."
            ),
            title="JD Smart authentication refresh retrying",
            notification_id=notification_ids[0],
        )

    @callback
    def async_shutdown(self) -> None:
        """Cancel the pending authentication retry."""
        self._shutdown = True
        if self._retry_cancel:
            self._retry_cancel()
            self._retry_cancel = None


# 控制受理后设备回报可能滞后：这段窗口内压住迟到快照，避免卡片闪回旧状态。
SETTLE_HOLD_SECONDS = 8.0
SETTLE_TTL_SECONDS = 60.0
SETTLE_MISMATCHES = 2


@dataclass
class _StreamSettle:
    """One accepted command value waiting for the device to report it."""

    value: str
    expiry: float
    hold_until: float
    mismatches: int = 0


class JdSmartCoordinator(DataUpdateCoordinator[JdSmartSnapshot]):
    """Data coordinator for JD Smart."""

    config_entry: JdSmartConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: JdSmartConfigEntry,
        client: JdSmartClient,
        feed_id: str,
        device_name: str | None,
        device_type: str,
        auth_retry_manager: JdSmartAuthRetryManager,
    ) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=_random_scan_interval(),
        )
        self.client = client
        self.feed_id = feed_id
        self.device_name = device_name
        self.device_type = device_type
        self.auth_retry_manager = auth_retry_manager
        self.timed_tasks: list[JdSmartTimedTask] = []
        self._fast_poll_cancel: Callable[[], None] | None = None
        self._consecutive_update_failures = 0
        self.auth_retry_pending = False
        # stream -> 已受理但设备尚未回报的目标值（hold 窗口内压住迟到快照）
        self._settle: dict[str, _StreamSettle] = {}
        self._poll_guard = PollGuard(
            hass,
            f"{DOMAIN}_{feed_id}",
            device_name or f"京东小家设备 {feed_id}",
        )
        auth_retry_manager.register_coordinator(self)

    async def _async_pause_poll(self, reason: Any) -> None:
        """拒绝/黑名单时停止自动轮询并推送告警。"""
        if self._fast_poll_cancel:
            self._fast_poll_cancel()
            self._fast_poll_cancel = None
        self.update_interval = None
        await self._poll_guard.async_pause(reason)

    async def async_manual_refresh(self) -> None:
        """手动刷新：恢复轮询后再拉取一次。"""
        if self._fast_poll_cancel:
            self._fast_poll_cancel()
            self._fast_poll_cancel = None
        self._poll_guard.reset()
        self.update_interval = _random_scan_interval()
        await self.async_request_refresh()

    async def _async_update_data(self) -> JdSmartSnapshot:
        """Fetch latest snapshot."""
        if self._fast_poll_cancel is None:
            self.update_interval = _random_scan_interval()
        self.auth_retry_pending = False
        digest = self.data.digest if self.data else ""
        failed_tgt = self.client.credentials.tgt
        try:
            snapshot = await self._async_fetch_snapshot(digest)
            self._consecutive_update_failures = 0
            self.auth_retry_manager.async_mark_recovered()
            await self._async_refresh_timed_tasks()
            if self._poll_guard.paused:
                self._poll_guard.reset()
            return self._apply_settle(snapshot)
        except JdSmartAuthError as err:
            LOGGER.info("JD Smart snapshot authentication failed; refreshing token")
            if not await self.auth_retry_manager.async_handle_auth_failure(
                failed_tgt, err
            ):
                if isinstance(err, JdSmartLoginExpiredError):
                    self.auth_retry_manager.async_mark_recovered()
                    raise ConfigEntryAuthFailed("JD Smart login expired") from err
                self.auth_retry_pending = True
                raise UpdateFailed(
                    "JD Smart authentication refresh is scheduled"
                ) from err
            try:
                snapshot = await self._async_fetch_snapshot(digest)
            except JdSmartError as retry_err:
                if is_poll_blocked(retry_err):
                    await self._async_pause_poll(retry_err)
                    raise UpdateFailed(
                        f"京东小家轮询已暂停: {retry_err}"
                    ) from retry_err
                if isinstance(retry_err, JdSmartLoginExpiredError):
                    self.auth_retry_manager.async_mark_recovered()
                    raise ConfigEntryAuthFailed("JD Smart login expired") from retry_err
                self.auth_retry_manager.async_schedule_failure(retry_err)
                self.auth_retry_pending = True
                raise UpdateFailed(
                    "JD Smart authentication validation failed"
                ) from retry_err
            self._consecutive_update_failures = 0
            self.auth_retry_manager.async_mark_recovered()
            await self._async_refresh_timed_tasks()
            if self._poll_guard.paused:
                self._poll_guard.reset()
            return self._apply_settle(snapshot)
        except JdSmartCannotConnectError as err:
            if self.data is None:
                raise ConfigEntryNotReady from err
            # Never escalate a connectivity failure to ConfigEntryAuthFailed:
            # Home Assistant stops scheduling refreshes for a coordinator that
            # raises it, so a transient DNS or network outage would leave the
            # integration permanently stale until the entry is reloaded.
            self._consecutive_update_failures = 0
            LOGGER.warning(
                "JD Smart could not reach the cloud; retrying: feed_id=%s, error=%s",
                self.feed_id,
                err,
            )
            raise UpdateFailed(f"Unable to reach JD Smart: {err}") from err
        except JdSmartError as err:
            if is_poll_blocked(err):
                await self._async_pause_poll(err)
                raise UpdateFailed(f"京东小家轮询已暂停: {err}") from err
            await self._async_handle_update_failure(err)
        raise UpdateFailed("Unable to update JD Smart")

    async def _async_fetch_snapshot(self, digest: str) -> JdSmartSnapshot:
        """Fetch a snapshot without discarding state on "unchanged" replies.

        JD Smart treats ``digest`` as a state fingerprint: when it matches the
        device's current state the reply carries ``digest: null`` and an empty
        ``streams`` list meaning "nothing changed" - it is NOT a snapshot with
        no values. Replacing the coordinator data with that empty reply made
        every switch and sensor flip to unknown right after a control command,
        because the first follow-up poll always used the digest returned by the
        control response. Keep the previous values and digest in that case.
        """
        previous = self.data
        snapshot = await self.client.async_get_snapshot(self.feed_id, digest)

        if not snapshot.streams:
            if previous is not None and previous.streams:
                LOGGER.debug(
                    "JD Smart reported no stream changes; keeping last snapshot: "
                    "feed_id=%s",
                    self.feed_id,
                )
                return previous
            # Nothing cached yet, so re-request the full state without a digest.
            if digest:
                snapshot = await self.client.async_get_snapshot(self.feed_id, "")

        if not snapshot.digest:
            # Keep a usable fingerprint so the next poll can stay incremental.
            carried = (previous.digest if previous else "") or digest
            if carried and carried != snapshot.digest:
                snapshot = JdSmartSnapshot(
                    digest=carried,
                    status=snapshot.status,
                    from_device_success=snapshot.from_device_success,
                    streams=snapshot.streams,
                )
        return snapshot

    def _remember_settle(self, commands: dict[str, object]) -> None:
        """Remember accepted values so late snapshots cannot undo them."""
        now = time.monotonic()
        for key, value in commands.items():
            self._settle[str(key)] = _StreamSettle(
                value=str(value),
                expiry=now + SETTLE_TTL_SECONDS,
                hold_until=now + SETTLE_HOLD_SECONDS,
            )

    def _rollback_control(
        self,
        commands: dict[str, object],
        previous: JdSmartSnapshot | None,
    ) -> None:
        """Remove a pending optimistic value after a definite command failure."""
        for key in commands:
            self._settle.pop(str(key), None)
        if previous is not None:
            self.async_set_updated_data(previous)

    def _apply_settle(self, snapshot: JdSmartSnapshot) -> JdSmartSnapshot:
        """Keep accepted values on screen until the device reports them.

        控制后马上刷新时，云端常常还返回命令前的快照；直接写进协调器
        会让卡片先跳新值、再闪回旧值、再跳一次。窗口内改为沿用已受理值，
        持续相反才认定设备未执行。
        """
        if not self._settle or not snapshot.streams:
            return snapshot
        now = time.monotonic()
        streams = dict(snapshot.streams)
        for key, settle in list(self._settle.items()):
            if now >= settle.expiry:
                self._settle.pop(key, None)
                continue
            current = streams.get(key)
            if current is not None and str(current) == settle.value:
                self._settle.pop(key, None)
                continue
            if now < settle.hold_until:
                streams[key] = settle.value
                continue
            settle.mismatches += 1
            if settle.mismatches < SETTLE_MISMATCHES:
                streams[key] = settle.value
            else:
                self._settle.pop(key, None)
        if streams == snapshot.streams:
            return snapshot
        return JdSmartSnapshot(
            digest=snapshot.digest,
            status=snapshot.status,
            from_device_success=snapshot.from_device_success,
            streams=streams,
        )

    async def async_control_streams(self, commands: dict[str, object]) -> None:
        """Control streams with immediate optimistic state, like the app."""
        failed_tgt = self.client.credentials.tgt
        previous = self.data
        # 点击后先把目标值写进卡片，再发网络请求；失败时回滚，
        # 成功后的旧快照由 settle 窗口挡住，不用等控制接口返回才刷新。
        self._remember_settle(commands)
        if previous is not None:
            optimistic_streams = dict(previous.streams)
            optimistic_streams.update(
                {str(key): str(value) for key, value in commands.items()}
            )
            self.async_set_updated_data(
                JdSmartSnapshot(
                    digest=previous.digest,
                    status=previous.status,
                    from_device_success=previous.from_device_success,
                    streams=optimistic_streams,
                )
            )
        try:
            try:
                snapshot = await self.client.async_control_streams(
                    self.feed_id, commands
                )
            except JdSmartAuthError as err:
                LOGGER.warning(
                    "JD Smart control authentication failed: "
                    "feed_id=%s, commands=%s, error=%s",
                    self.feed_id,
                    commands,
                    err,
                )
                try:
                    if not await self.auth_retry_manager.async_handle_auth_failure(
                        failed_tgt, err
                    ):
                        raise UpdateFailed(
                            "JD Smart authentication refresh is scheduled"
                        )
                    snapshot = await self.client.async_control_streams(
                        self.feed_id,
                        commands,
                    )
                except JdSmartError as refresh_err:
                    self.auth_retry_manager.async_schedule_failure(refresh_err)
                    LOGGER.warning(
                        "JD Smart control failed after token refresh: "
                        "feed_id=%s, commands=%s, error=%s",
                        self.feed_id,
                        commands,
                        refresh_err,
                    )
                    raise UpdateFailed("Unable to control JD Smart") from refresh_err
                self.auth_retry_manager.async_mark_recovered()
            except JdSmartError as err:
                LOGGER.warning(
                    "JD Smart control failed: feed_id=%s, commands=%s, error=%s",
                    self.feed_id,
                    commands,
                    err,
                )
                raise UpdateFailed("Unable to control JD Smart") from err
        except Exception:
            self._rollback_control(commands, previous)
            raise
        if snapshot is not None:
            if snapshot.streams:
                if not snapshot.digest and self.data is not None:
                    snapshot = JdSmartSnapshot(
                        digest=self.data.digest,
                        status=snapshot.status,
                        from_device_success=snapshot.from_device_success,
                        streams=snapshot.streams,
                    )
                self.async_set_updated_data(self._apply_settle(snapshot))
            elif self.data is None:
                self.async_set_updated_data(self._apply_settle(snapshot))
            else:
                # The command was accepted but the response did not carry the
                # new stream values. Merge the requested values into the last
                # known snapshot so the card does not briefly revert to old state.
                merged_streams = dict(self.data.streams)
                merged_streams.update(
                    {key: str(value) for key, value in commands.items()}
                )
                self.async_set_updated_data(
                    self._apply_settle(
                        JdSmartSnapshot(
                            digest=self.data.digest,
                            status=snapshot.status or self.data.status,
                            from_device_success=snapshot.from_device_success,
                            streams=merged_streams,
                        )
                    )
                )
        # 快轮会主动在 2 秒后刷新，不阻塞服务调用等待远端回读。
        self.trigger_fast_polling()

    async def _async_refresh_timed_tasks(self) -> None:
        """Fetch cloud timed tasks for heaters without failing state updates."""
        if self.device_type != DEVICE_TYPE_HEATER:
            return
        try:
            self.timed_tasks = await self.client.async_get_timed_tasks(
                [self.feed_id]
            )
        except JdSmartError as err:
            LOGGER.warning(
                "JD Smart timed task refresh failed: feed_id=%s, error=%s",
                self.feed_id,
                err,
            )

    async def async_refresh_timed_tasks(self) -> None:
        """Refresh timed tasks and notify listeners."""
        await self._async_refresh_timed_tasks()
        self.async_update_listeners()

    async def _async_run_timed_task_call(
        self,
        operation: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Run a timed-task write with one authentication refresh retry."""
        failed_tgt = self.client.credentials.tgt
        try:
            result = await operation()
        except JdSmartAuthError as err:
            if not await self.auth_retry_manager.async_handle_auth_failure(
                failed_tgt, err
            ):
                raise UpdateFailed(
                    "JD Smart authentication refresh is scheduled"
                ) from err
            result = await operation()
            self.auth_retry_manager.async_mark_recovered()
        await self._async_refresh_timed_tasks()
        self.async_update_listeners()
        return result

    async def async_add_timed_task(self, timed_task: dict[str, Any]) -> Any:
        """Add a cloud timed task."""
        result = await self._async_run_timed_task_call(
            lambda: self.client.async_add_timed_task(timed_task)
        )
        LOGGER.info(
            "JD Smart timed task added: feed_id=%s, result=%s",
            self.feed_id,
            result,
        )
        return result

    async def async_modify_timed_task(self, timed_task: dict[str, Any]) -> Any:
        """Modify a cloud timed task."""
        result = await self._async_run_timed_task_call(
            lambda: self.client.async_modify_timed_task(timed_task)
        )
        LOGGER.info(
            "JD Smart timed task modified: feed_id=%s, task_id=%s",
            self.feed_id,
            timed_task.get("task_id"),
        )
        return result

    async def async_remove_timed_task(self, task_id: str) -> Any:
        """Remove a cloud timed task."""
        result = await self._async_run_timed_task_call(
            lambda: self.client.async_remove_timed_task(task_id)
        )
        LOGGER.info(
            "JD Smart timed task removed: feed_id=%s, task_id=%s",
            self.feed_id,
            task_id,
        )
        return result

    async def async_control_timed_task(self, task_id: str, enabled: bool) -> Any:
        """Enable or disable a cloud timed task."""
        result = await self._async_run_timed_task_call(
            lambda: self.client.async_control_timed_task(task_id, enabled)
        )
        LOGGER.info(
            "JD Smart timed task controlled: feed_id=%s, task_id=%s, enabled=%s",
            self.feed_id,
            task_id,
            enabled,
        )
        return result

    async def _async_handle_update_failure(self, err: JdSmartError) -> None:
        """Handle repeated update failures."""
        self._consecutive_update_failures += 1
        if self._consecutive_update_failures >= UPDATE_AUTH_FAILURE_THRESHOLD:
            LOGGER.warning(
                "JD Smart update failed repeatedly; requesting reauthentication: "
                "feed_id=%s, failures=%s",
                self.feed_id,
                self._consecutive_update_failures,
            )
            self._async_create_reauth_notification()
            raise ConfigEntryAuthFailed from err
        raise UpdateFailed("Unable to update JD Smart") from err

    @callback
    def _async_create_reauth_notification(self) -> None:
        """Create a persistent reauth notification."""
        persistent_notification.async_create(
            self.hass,
            (
                "JD Smart could not update the device data several times. "
                "Open Settings > Devices & services and reauthenticate JD Smart."
            ),
            title="JD Smart authentication required",
            notification_id=f"{DOMAIN}_{self.feed_id}_reauth",
        )

    async def async_shutdown(self) -> None:
        """Cancel pending coordinator callbacks."""
        if self._fast_poll_cancel:
            self._fast_poll_cancel()
            self._fast_poll_cancel = None
        # The base class cancels the scheduled refresh and shuts the debouncer
        # down; overriding it without awaiting leaves those running.
        await super().async_shutdown()

    @callback
    def trigger_fast_polling(self) -> None:
        """Temporarily poll faster after a control command."""
        if self._poll_guard.paused:
            return
        self.update_interval = FAST_POLL_INTERVAL
        if self._fast_poll_cancel:
            self._fast_poll_cancel()
        end = dt_util.utcnow() + FAST_POLL_DURATION
        self._fast_poll_cancel = async_track_point_in_utc_time(
            self.hass, self._reset_polling, end
        )
        # update_interval 的 setter 不会重排已经注册的定时器，
        # 必须显式重排，否则快轮要等旧的长轮询定时器到期才生效。
        self._schedule_refresh()

    @callback
    def _reset_polling(self, _now: datetime) -> None:
        """Reset polling interval."""
        self.update_interval = _random_scan_interval()
        self._fast_poll_cancel = None
