"""Config flow for JD Smart."""

from __future__ import annotations

from pathlib import Path
import secrets
import time
from typing import Any

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import get_url

from .api import (
    _build_cookie_from_tgt,
    async_login_with_password,
    async_login_with_sms,
    async_poll_login_qr,
    async_request_login_qr,
    async_send_login_sms,
    async_get_login_captcha_sid,
    parse_curl_command,
    JdSmartAuthError,
    JdSmartCannotConnectError,
    JdSmartCaptchaRequired,
    JdSmartClient,
    JdSmartCredentials,
    JdSmartDevice,
    JdSmartDeviceProfile,
    JdSmartError,
    JdSmartLoginError,
    JdSmartLoginQrPending,
    JdSmartLoginResult,
    JdSmartTokenRefreshError,
)
from .app_version import async_resolve_app_version, cached_app_version
from .const import (
    CONF_APP_VERSION,
    CONF_LAST_APP_VERSION,
    CONF_CATEGORY_ID,
    CONF_CATEGORY_NAME,
    CONF_CHANNEL,
    CONF_COOKIE,
    CONF_CONFIG_TYPE,
    CONF_CURL,
    CONF_DEVICE_ID,
    CONF_DEVICE_MODEL,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_DETAIL_TYPE,
    CONF_FEED_ID,
    CONF_PIN,
    CONF_PLATFORM,
    CONF_PLATFORM_VERSION,
    CONF_SGM_CONTEXT,
    CONF_TGT,
    CONF_USER_AGENT,
    DEFAULT_CHANNEL,
    DEFAULT_DEVICE_ID,
    DEFAULT_DEVICE_MODEL,
    DEFAULT_PLATFORM,
    DEFAULT_PLATFORM_VERSION,
    DEFAULT_USER_AGENT,
    DEVICE_TYPE_BY_CATEGORY,
    DOMAIN,
    LOGGER,
    PULL_REQUEST_URL,
    auth_refresh_notification_ids,
)

ACTION_ADD_DEVICE = "add_device"
ACTION_MANUAL_AUTH = "manual_auth"
ACTION_REFRESH_AUTH = "refresh_auth"
ACTION_ACCOUNT_LOGIN = "account_login"
LOGIN_METHOD_QR = "qr"
LOGIN_METHOD_SMS = "sms"
LOGIN_METHOD_PASSWORD = "password"
LOGIN_METHOD_CURL = "curl"
CONF_LOGIN_METHOD = "login_method"
CONF_ACCOUNT = "account"
CONF_PASSWORD = "password"
CONF_PHONE = "phone"
CONF_SMS_CODE = "sms_code"
QR_NOTIFICATION_ID = f"{DOMAIN}_login_qr"
QR_IMAGE_NAME = "jd_smart_login_qr.png"
AUTH_KEYS = (
    CONF_COOKIE,
    CONF_TGT,
    CONF_PIN,
    CONF_SGM_CONTEXT,
    CONF_DEVICE_ID,
    CONF_PLATFORM,
    CONF_DEVICE_MODEL,
    CONF_PLATFORM_VERSION,
    CONF_CHANNEL,
    CONF_USER_AGENT,
    CONF_LAST_APP_VERSION,
)
CONF_ACTION = "action"
CONF_SELECTED_DEVICES = "selected_devices"


def _action_schema() -> vol.Schema:
    """Return add-service action schema."""
    return vol.Schema(
        {
            vol.Required(CONF_ACTION): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        ACTION_ACCOUNT_LOGIN,
                        ACTION_MANUAL_AUTH,
                        ACTION_REFRESH_AUTH,
                        ACTION_ADD_DEVICE,
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_ACTION,
                )
            )
        }
    )


def _schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Return config schema."""
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_CURL, default=defaults.get(CONF_CURL, "")
            ): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            ),
            vol.Optional(CONF_COOKIE, default=defaults.get(CONF_COOKIE, "")): str,
            vol.Optional(CONF_TGT, default=defaults.get(CONF_TGT, "")): str,
            vol.Optional(CONF_PIN, default=defaults.get(CONF_PIN, "")): str,
            vol.Optional(
                CONF_SGM_CONTEXT, default=defaults.get(CONF_SGM_CONTEXT, "")
            ): str,
            vol.Optional(CONF_DEVICE_ID, default=defaults.get(CONF_DEVICE_ID, "")): str,
            vol.Optional(
                CONF_PLATFORM, default=defaults.get(CONF_PLATFORM, DEFAULT_PLATFORM)
            ): str,
            vol.Optional(
                CONF_DEVICE_MODEL,
                default=defaults.get(CONF_DEVICE_MODEL, DEFAULT_DEVICE_MODEL),
            ): str,
            vol.Optional(
                CONF_PLATFORM_VERSION,
                default=defaults.get(CONF_PLATFORM_VERSION, DEFAULT_PLATFORM_VERSION),
            ): str,
            vol.Optional(
                CONF_CHANNEL, default=defaults.get(CONF_CHANNEL, DEFAULT_CHANNEL)
            ): str,
            vol.Optional(
                CONF_USER_AGENT,
                default=defaults.get(CONF_USER_AGENT, DEFAULT_USER_AGENT),
            ): str,
        }
    )


CURL_ONLY_FIELDS = (
    CONF_CURL,
)


def _apply_curl(user_input: dict[str, Any]) -> dict[str, Any]:
    """Merge fields parsed from a pasted curl command into the form input.

    Explicitly filled form fields win over values parsed from the curl command
    so a user can paste a capture and then correct a single value. Raises
    ValueError when the pasted text is unusable.
    """
    curl_text = str(user_input.get(CONF_CURL) or "").strip()
    data = {
        key: value
        for key, value in user_input.items()
        if key not in (CONF_CURL, CONF_APP_VERSION)
    }
    if not curl_text:
        return data

    parsed = parse_curl_command(curl_text)
    parsed.pop(CONF_APP_VERSION, None)
    for key, value in parsed.items():
        if not data.get(key):
            data[key] = value
    return data


def _require_auth_fields(data: dict[str, Any]) -> None:
    """Raise ValueError when merged input still lacks a required field."""
    missing = [key for key in (CONF_COOKIE, CONF_TGT) if not data.get(key)]
    if missing:
        raise ValueError(
            "Fill in " + " and ".join(missing) + ", or paste a full curl command"
        )


def _clean_input(user_input: dict[str, Any]) -> dict[str, Any]:
    """Clean user input and fill defaults."""
    data = {key: value for key, value in user_input.items() if value != ""}
    data.pop(CONF_APP_VERSION, None)
    data.setdefault(CONF_DEVICE_ID, DEFAULT_DEVICE_ID or str(secrets.randbelow(10**20)))
    data.setdefault(CONF_PLATFORM, DEFAULT_PLATFORM)
    data.setdefault(CONF_DEVICE_MODEL, DEFAULT_DEVICE_MODEL)
    data.setdefault(CONF_PLATFORM_VERSION, DEFAULT_PLATFORM_VERSION)
    data.setdefault(CONF_CHANNEL, DEFAULT_CHANNEL)
    data.setdefault(CONF_USER_AGENT, DEFAULT_USER_AGENT)
    return data


def _profile_from_data(data: dict[str, Any]) -> JdSmartDeviceProfile:
    """Build a device profile from login form data."""
    return JdSmartDeviceProfile(
        device_id=data[CONF_DEVICE_ID],
        app_version=cached_app_version(data),
        platform=data[CONF_PLATFORM],
        device_model=data[CONF_DEVICE_MODEL],
        platform_version=data[CONF_PLATFORM_VERSION],
        channel=data[CONF_CHANNEL],
        user_agent=data[CONF_USER_AGENT],
    )


def _login_method_schema() -> vol.Schema:
    """Return login method selector schema."""
    return vol.Schema(
        {
            vol.Required(
                CONF_LOGIN_METHOD,
                default=LOGIN_METHOD_QR,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        LOGIN_METHOD_QR,
                        LOGIN_METHOD_SMS,
                        LOGIN_METHOD_PASSWORD,
                        LOGIN_METHOD_CURL,
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_LOGIN_METHOD,
                )
            )
        }
    )


def _client_from_data(hass: HomeAssistant, data: dict[str, Any]) -> JdSmartClient:
    """Build an API client from config flow data."""
    return JdSmartClient(
        async_get_clientsession(hass),
        JdSmartCredentials(
            cookie=data[CONF_COOKIE],
            tgt=data[CONF_TGT],
            pin=data.get(CONF_PIN),
            sgm_context=data.get(CONF_SGM_CONTEXT),
        ),
        JdSmartDeviceProfile(
            device_id=data[CONF_DEVICE_ID],
            app_version=cached_app_version(data),
            platform=data[CONF_PLATFORM],
            device_model=data[CONF_DEVICE_MODEL],
            platform_version=data[CONF_PLATFORM_VERSION],
            channel=data[CONF_CHANNEL],
            user_agent=data[CONF_USER_AGENT],
        ),
    )


async def _refresh_auth(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Refresh auth data and persist refreshed values into data."""
    new_tgt, new_cookie = await _client_from_data(hass, data).async_refresh_token()
    data[CONF_TGT] = new_tgt
    data[CONF_COOKIE] = new_cookie


async def _fetch_devices(
    hass: HomeAssistant, data: dict[str, Any]
) -> list[JdSmartDevice]:
    """Validate auth by fetching selectable devices."""
    client = _client_from_data(hass, data)
    try:
        return await client.async_get_devices()
    except JdSmartAuthError:
        LOGGER.info("JD Smart device-list auth failed; refreshing token")
        await _refresh_auth(hass, data)
        return await _client_from_data(hass, data).async_get_devices()


def _device_type(device: JdSmartDevice) -> str | None:
    """Return the supported type matching a server device category."""
    if device.category_id is None:
        return None
    return DEVICE_TYPE_BY_CATEGORY.get(device.category_id)


def _split_supported_devices(
    devices: list[JdSmartDevice],
) -> tuple[list[JdSmartDevice], list[JdSmartDevice]]:
    """Split devices by whether their server category is supported."""
    supported = [device for device in devices if _device_type(device) is not None]
    unsupported = [device for device in devices if _device_type(device) is None]
    return supported, unsupported


def _notify_unsupported_devices(hass: HomeAssistant, devices: list[JdSmartDevice]) -> None:
    """Tell the user how to request support for an unrecognized category."""
    profiles = "\n".join(
        "- "
        f"{device.name}: {device.category_name or 'Unknown category'} "
        f"(category_id={device.category_id or 'unknown'}, "
        f"config_type={device.config_type or 'unknown'})"
        for device in devices
    )
    persistent_notification.async_create(
        hass,
        "The following JD Smart device categories are not supported yet:\n"
        f"{profiles}\n\n"
        "Please include the profile and relevant stream information in a "
        f"[pull request]({PULL_REQUEST_URL}).",
        title="JD Smart device type unsupported",
        notification_id=f"{DOMAIN}_unsupported_device_type",
    )


class JdSmartAcConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for JD Smart."""

    VERSION = 1
    _auth_data: dict[str, Any]
    _devices: list[JdSmartDevice]
    _target_entry: Any | None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if self._async_current_entries():
            return await self.async_step_action()
        return await self.async_step_login_method()

    async def async_step_action(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle add-service action selection."""
        errors: dict[str, str] = {}
        if user_input is not None:
            action = user_input[CONF_ACTION]
            if action == ACTION_ACCOUNT_LOGIN:
                return await self.async_step_login_method()
            if action == ACTION_MANUAL_AUTH:
                return await self.async_step_manual_auth()
            if action == ACTION_ADD_DEVICE:
                return await self.async_step_add_device()
            if action == ACTION_REFRESH_AUTH:
                return await self.async_step_refresh_auth()
            errors["base"] = "unknown"

        return self.async_show_form(
            step_id="action",
            data_schema=_action_schema(),
            errors=errors,
        )

    async def async_step_login_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose QR, SMS, password or legacy token/curl login."""
        if user_input is not None:
            method = user_input[CONF_LOGIN_METHOD]
            if hasattr(self, "_qr_key"):
                del self._qr_key
            if method == LOGIN_METHOD_QR:
                return await self.async_step_qr_login()
            if method == LOGIN_METHOD_SMS:
                return await self.async_step_sms_login()
            if method == LOGIN_METHOD_PASSWORD:
                return await self.async_step_password_login()
            if method == LOGIN_METHOD_CURL:
                return await self.async_step_manual_auth()
        return self.async_show_form(
            step_id="login_method",
            data_schema=_login_method_schema(),
        )

    async def _async_prepare_qr(self, notice: str = "") -> None:
        """Request a fresh QR code and publish it for viewing in HA."""
        data = _clean_input({})
        profile = _profile_from_data(data)
        session = async_get_clientsession(self.hass)
        qr = await async_request_login_qr(session, profile)

        www_dir = Path(self.hass.config.path("www"))
        www_dir.mkdir(parents=True, exist_ok=True)
        (www_dir / QR_IMAGE_NAME).write_bytes(qr.png)
        try:
            base_url = get_url(
                self.hass,
                allow_internal=True,
                allow_external=True,
                allow_cloud=True,
            )
        except Exception:  # noqa: BLE001
            base_url = (
                self.hass.config.external_url
                or self.hass.config.internal_url
                or "http://homeassistant.local:8123"
            )
        qr_url = f"{base_url.rstrip('/')}/local/{QR_IMAGE_NAME}?t={int(time.time())}"
        self._qr_key = qr.key
        self._qr_data = data
        self._qr_url = qr_url
        self._qr_notice = notice
        persistent_notification.async_create(
            self.hass,
            "请在京东小家 App 中使用扫一扫，扫描下方二维码并确认登录：\n\n"
            f"![京东小家扫码登录]({qr_url})\n\n"
            f"[打开二维码图片]({qr_url})",
            title="京东小家扫码登录",
            notification_id=QR_NOTIFICATION_ID,
        )

    def _qr_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        """Show the QR confirmation form."""
        return self.async_show_form(
            step_id="qr_login",
            data_schema=vol.Schema({}),
            errors=errors or {},
            description_placeholders={
                "qr_url": getattr(self, "_qr_url", ""),
                "notice": getattr(self, "_qr_notice", ""),
            },
        )

    async def _async_finish_login_flow(
        self, data: dict[str, Any], devices: list[JdSmartDevice]
    ) -> ConfigFlowResult:
        """Persist fresh credentials and continue to device selection."""
        persistent_notification.async_dismiss(self.hass, QR_NOTIFICATION_ID)
        if self._async_current_entries():
            await self._async_update_auth_entries(data)
            return self.async_abort(reason="auth_updated")
        self._auth_data = data
        self._target_entry = None
        configured_feed_ids = _configured_feed_ids(self._async_current_entries())
        self._devices = [
            device
            for device in devices
            if device.feed_id not in configured_feed_ids
        ]
        if not self._devices:
            return self.async_abort(reason="no_devices")
        return await self.async_step_select_device()

    async def _async_fetch_devices_for_login(
        self, data: dict[str, Any]
    ) -> list[JdSmartDevice]:
        """Validate a fresh login and return the account devices."""
        session = async_get_clientsession(self.hass)
        if entries := self._async_current_entries():
            if cached := entries[0].data.get(CONF_LAST_APP_VERSION):
                data[CONF_LAST_APP_VERSION] = cached
        await async_resolve_app_version(session, data)
        client = _client_from_data(self.hass, data)
        try:
            return await client.async_get_devices()
        except JdSmartAuthError:
            LOGGER.info("JD Smart fresh login device-list failed; refreshing token")
            await _refresh_auth(self.hass, data)
            return await _client_from_data(self.hass, data).async_get_devices()

    @staticmethod
    def _data_from_login_result(result: JdSmartLoginResult) -> dict[str, Any]:
        """Build entry data from a successful interactive login."""
        data = _clean_input({})
        data[CONF_TGT] = result.tgt
        data[CONF_PIN] = result.pin
        data[CONF_COOKIE] = _build_cookie_from_tgt("", result.tgt, result.pin)
        return data

    async def async_step_qr_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Login by scanning a QR code with the 京东小家 App."""
        if not hasattr(self, "_qr_key"):
            notice = getattr(self, "_login_notice", "")
            self._login_notice = ""
            try:
                await self._async_prepare_qr(notice)
            except JdSmartLoginError:
                return self.async_show_form(
                    step_id="login_method",
                    data_schema=_login_method_schema(),
                    errors={"base": "qr_request_failed"},
                )
            except JdSmartCannotConnectError:
                return self.async_show_form(
                    step_id="login_method",
                    data_schema=_login_method_schema(),
                    errors={"base": "cannot_connect"},
                )
            return self._qr_form()

        if user_input is None:
            return self._qr_form()

        profile = _profile_from_data(self._qr_data)
        session = async_get_clientsession(self.hass)
        try:
            result = await async_poll_login_qr(session, profile, self._qr_key)
        except JdSmartLoginQrPending as err:
            error = "qr_not_scanned" if err.status == "unscanned" else "qr_not_confirmed"
            return self._qr_form({"base": error})
        except JdSmartLoginError as err:
            LOGGER.info("JD Smart QR login failed: %s", err)
            return self._qr_form({"base": "qr_login_failed"})
        except JdSmartCannotConnectError:
            return self._qr_form({"base": "cannot_connect"})

        data = self._data_from_login_result(result)
        try:
            devices = await self._async_fetch_devices_for_login(data)
        except JdSmartTokenRefreshError:
            return self._qr_form({"base": "token_refresh_failed"})
        except JdSmartAuthError:
            return self._qr_form({"base": "invalid_auth"})
        except JdSmartCannotConnectError:
            return self._qr_form({"base": "cannot_connect"})
        except JdSmartError:
            return self._qr_form({"base": "cannot_connect"})
        return await self._async_finish_login_flow(data, devices)

    async def async_step_password_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Login with JD account and password."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            data = _clean_input({})
            profile = _profile_from_data(data)
            session = async_get_clientsession(self.hass)
            try:
                sid = await async_get_login_captcha_sid(
                    session,
                    profile,
                    4,
                    {"loginName": user_input[CONF_ACCOUNT]},
                )
                result = await async_login_with_password(
                    session,
                    profile,
                    user_input[CONF_ACCOUNT],
                    user_input[CONF_PASSWORD],
                    sid,
                    "",
                )
            except JdSmartCaptchaRequired:
                self._login_notice = (
                    "京东安全校验要求完成滑块验证码，无法在 Home Assistant 中自动完成；"
                    "已切换为扫码登录。请用京东小家 App 扫描下方二维码并确认。"
                )
                return await self.async_step_qr_login()
            except JdSmartLoginError as err:
                errors["base"] = "login_failed"
                placeholders["reason"] = str(err)
            except JdSmartCannotConnectError:
                errors["base"] = "cannot_connect"
            else:
                fresh_data = self._data_from_login_result(result)
                try:
                    devices = await self._async_fetch_devices_for_login(fresh_data)
                except JdSmartTokenRefreshError:
                    errors["base"] = "token_refresh_failed"
                except JdSmartAuthError:
                    errors["base"] = "invalid_auth"
                except JdSmartCannotConnectError:
                    errors["base"] = "cannot_connect"
                except JdSmartError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_login_flow(fresh_data, devices)

        return self.async_show_form(
            step_id="password_login",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT): str,
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_sms_login(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Request an SMS verification code."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            data = _clean_input({})
            profile = _profile_from_data(data)
            session = async_get_clientsession(self.hass)
            try:
                await async_send_login_sms(
                    session,
                    profile,
                    user_input[CONF_PHONE],
                    "86",
                )
            except JdSmartCaptchaRequired:
                self._login_notice = (
                    "京东安全校验要求完成滑块验证码，无法在 Home Assistant 中自动完成；"
                    "已切换为扫码登录。请用京东小家 App 扫描下方二维码并确认。"
                )
                return await self.async_step_qr_login()
            except JdSmartLoginError as err:
                errors["base"] = "login_failed"
                placeholders["reason"] = str(err)
            except JdSmartCannotConnectError:
                errors["base"] = "cannot_connect"
            else:
                self._sms_phone = user_input[CONF_PHONE]
                return await self.async_step_sms_code()

        return self.async_show_form(
            step_id="sms_login",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PHONE): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.TEL
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_sms_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify the SMS code and finish login."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"phone": getattr(self, "_sms_phone", "")}
        if user_input is not None:
            data = _clean_input({})
            profile = _profile_from_data(data)
            session = async_get_clientsession(self.hass)
            try:
                result = await async_login_with_sms(
                    session,
                    profile,
                    getattr(self, "_sms_phone", ""),
                    user_input[CONF_SMS_CODE],
                    "86",
                )
            except JdSmartCaptchaRequired:
                self._login_notice = (
                    "京东安全校验要求完成滑块验证码，已切换为扫码登录。"
                )
                return await self.async_step_qr_login()
            except JdSmartLoginError as err:
                errors["base"] = "login_failed"
                placeholders["reason"] = str(err)
            except JdSmartCannotConnectError:
                errors["base"] = "cannot_connect"
            else:
                fresh_data = self._data_from_login_result(result)
                try:
                    devices = await self._async_fetch_devices_for_login(fresh_data)
                except JdSmartTokenRefreshError:
                    errors["base"] = "token_refresh_failed"
                except JdSmartAuthError:
                    errors["base"] = "invalid_auth"
                except JdSmartCannotConnectError:
                    errors["base"] = "cannot_connect"
                except JdSmartError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_login_flow(fresh_data, devices)

        return self.async_show_form(
            step_id="sms_code",
            data_schema=vol.Schema({vol.Required(CONF_SMS_CODE): str}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_manual_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual authentication input."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = _clean_input(_apply_curl(user_input))
                _require_auth_fields(data)
            except ValueError as err:
                LOGGER.info("JD Smart curl parse failed: %s", err)
                return self.async_show_form(
                    step_id="user",
                    data_schema=_schema(user_input),
                    errors={"base": "invalid_curl"},
                )
            if entry := _primary_entry(self._async_current_entries()):
                if cached := entry.data.get(CONF_LAST_APP_VERSION):
                    data[CONF_LAST_APP_VERSION] = cached
            try:
                await async_resolve_app_version(async_get_clientsession(self.hass), data)
                client = _client_from_data(self.hass, data)
                try:
                    devices = await client.async_get_devices()
                except JdSmartAuthError:
                    LOGGER.info("JD Smart device-list auth failed; refreshing token")
                    await _refresh_auth(self.hass, data)
                    devices = await _client_from_data(self.hass, data).async_get_devices()
            except JdSmartTokenRefreshError:
                errors["base"] = "token_refresh_failed"
            except JdSmartAuthError:
                errors["base"] = "invalid_auth"
            except JdSmartCannotConnectError:
                errors["base"] = "cannot_connect"
            except JdSmartError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                if self._async_current_entries():
                    await self._async_update_auth_entries(data)
                    return self.async_abort(reason="auth_updated")

                self._auth_data = data
                self._target_entry = None
                configured_feed_ids = _configured_feed_ids(
                    self._async_current_entries()
                )
                self._devices = [
                    device
                    for device in devices
                    if device.feed_id not in configured_feed_ids
                ]
                if not self._devices:
                    return self.async_abort(reason="no_devices")
                return await self.async_step_select_device()

        return self.async_show_form(
            step_id="user",
            data_schema=_schema(user_input),
            errors=errors,
        )

    async def async_step_refresh_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Refresh authentication for existing entries."""
        entry = _primary_entry(self._async_current_entries())
        if entry is None:
            return await self.async_step_manual_auth()

        try:
            data = dict(entry.data)
            await async_resolve_app_version(async_get_clientsession(self.hass), data)
            await _refresh_auth(self.hass, data)
        except JdSmartTokenRefreshError as err:
            LOGGER.error("JD Smart token refresh failed from config flow: %s", err)
            return self.async_show_form(
                step_id="action",
                data_schema=_action_schema(),
                errors={"base": "token_refresh_failed"},
                description_placeholders={"reason": str(err)},
            )

        await self._async_update_auth_entries(data)
        return self.async_abort(reason="auth_refreshed")

    async def async_step_add_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Fetch devices with existing auth and add new devices."""
        entry = _primary_entry(self._async_current_entries())
        if entry is None:
            return await self.async_step_manual_auth()

        data = dict(entry.data)
        try:
            await async_resolve_app_version(async_get_clientsession(self.hass), data)
            devices = await _fetch_devices(self.hass, data)
        except JdSmartTokenRefreshError:
            return self.async_show_form(
                step_id="action",
                data_schema=_action_schema(),
                errors={"base": "token_refresh_failed"},
            )
        except JdSmartAuthError:
            return self.async_show_form(
                step_id="action",
                data_schema=_action_schema(),
                errors={"base": "invalid_auth"},
            )
        except JdSmartCannotConnectError:
            return self.async_show_form(
                step_id="action",
                data_schema=_action_schema(),
                errors={"base": "cannot_connect"},
            )
        except JdSmartError:
            return self.async_show_form(
                step_id="action",
                data_schema=_action_schema(),
                errors={"base": "cannot_connect"},
            )

        if _auth_changed(entry.data, data):
            await self._async_update_auth_entries(data)
        self._auth_data = data
        self._target_entry = entry
        configured_feed_ids = _configured_feed_ids(self._async_current_entries())
        self._devices = [
            device for device in devices if device.feed_id not in configured_feed_ids
        ]
        if not self._devices:
            return self.async_abort(reason="no_devices")
        return await self.async_step_select_device()

    async def async_step_select_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle device selection."""
        errors: dict[str, str] = {}
        devices = getattr(self, "_devices", [])
        if user_input is not None:
            selected = user_input[CONF_SELECTED_DEVICES]
            selected_feed_ids = (
                {selected} if isinstance(selected, str) else set(selected)
            )
            selected_devices = [
                device for device in devices if device.feed_id in selected_feed_ids
            ]
            if not selected_devices or len(selected_devices) != len(selected_feed_ids):
                errors["base"] = "unknown"
            else:
                supported_devices, unsupported_devices = _split_supported_devices(
                    selected_devices
                )
                if unsupported_devices:
                    _notify_unsupported_devices(self.hass, unsupported_devices)
                if not supported_devices:
                    errors["base"] = "unsupported_device"
                else:
                    first_device = supported_devices[0]
                    data = {
                        **self._auth_data,
                        CONF_FEED_ID: first_device.feed_id,
                        CONF_DEVICE_NAME: first_device.name,
                        CONF_DEVICES: [
                            _entry_device(device) for device in supported_devices
                        ],
                    }
                    title = (
                        first_device.name
                        if len(supported_devices) == 1
                        else f"JD Smart ({len(supported_devices)} devices)"
                    )
                    target_entry = getattr(self, "_target_entry", None)
                    if target_entry is not None:
                        return self.async_update_reload_and_abort(
                            target_entry,
                            data=_merge_entry_devices(
                                target_entry.data,
                                data,
                                supported_devices,
                            ),
                        )
                    return self.async_create_entry(title=title, data=data)

        options = [
            selector.SelectOptionDict(value=device.feed_id, label=_device_label(device))
            for device in devices
        ]
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SELECTED_DEVICES): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = {**entry.data, **_clean_input(_apply_curl(user_input))}
            except ValueError as err:
                LOGGER.info("JD Smart curl parse failed during reauth: %s", err)
                return self.async_show_form(
                    step_id="reauth_confirm",
                    data_schema=_schema({**entry.data, **user_input}),
                    errors={"base": "invalid_curl"},
                )
            try:
                await async_resolve_app_version(async_get_clientsession(self.hass), data)
                first_feed_id = _entry_devices(entry.data)[0][CONF_FEED_ID]
                await _client_from_data(self.hass, data).async_get_snapshot(
                    first_feed_id
                )
            except JdSmartAuthError:
                errors["base"] = "invalid_auth"
            except JdSmartError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                feed_ids = tuple(
                    device[CONF_FEED_ID] for device in _entry_devices(entry.data)
                )
                for notification_id in auth_refresh_notification_ids(
                    entry.entry_id, feed_ids
                ):
                    persistent_notification.async_dismiss(self.hass, notification_id)
                return self.async_update_reload_and_abort(
                    entry,
                    data=data,
                    reason="auth_refreshed",
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_schema(entry.data),
            errors=errors,
        )

    async def _async_update_auth_entries(self, auth_data: dict[str, Any]) -> None:
        """Update auth fields for all existing entries and reload them."""
        for entry in self._async_current_entries():
            data = dict(entry.data)
            for key in AUTH_KEYS:
                if key in auth_data:
                    data[key] = auth_data[key]
            self.hass.config_entries.async_update_entry(entry, data=data)
            feed_ids = tuple(
                device[CONF_FEED_ID] for device in _entry_devices(entry.data)
            )
            for notification_id in auth_refresh_notification_ids(
                entry.entry_id, feed_ids
            ):
                persistent_notification.async_dismiss(self.hass, notification_id)
            await self.hass.config_entries.async_reload(entry.entry_id)


def _device_label(device: JdSmartDevice) -> str:
    """Return a readable device option label."""
    details = [value for value in (device.room_name, device.category_name) if value]
    suffix = f" - {' / '.join(details)}" if details else ""
    return f"{device.name}{suffix} ({device.feed_id})"


def _entry_device(device: JdSmartDevice) -> dict[str, str]:
    """Serialize a selected device and its server profile."""
    return {
        CONF_FEED_ID: device.feed_id,
        CONF_DEVICE_NAME: device.name,
        CONF_CATEGORY_ID: device.category_id or "",
        CONF_CATEGORY_NAME: device.category_name or "",
        CONF_CONFIG_TYPE: device.config_type or "",
        CONF_DETAIL_TYPE: device.detail_type or "",
        CONF_DEVICE_TYPE: _device_type(device) or "",
    }


def _entry_devices(data: dict[str, Any]) -> list[dict[str, str]]:
    """Return configured devices from new or legacy entry data."""
    if devices := data.get(CONF_DEVICES):
        return devices
    if feed_id := data.get(CONF_FEED_ID):
        return [
            {
                CONF_FEED_ID: feed_id,
                CONF_DEVICE_NAME: data.get(CONF_DEVICE_NAME, ""),
            }
        ]
    return []


def _merge_entry_devices(
    entry_data: dict[str, Any],
    auth_data: dict[str, Any],
    selected_devices: list[JdSmartDevice],
) -> dict[str, Any]:
    """Merge selected devices into an existing entry."""
    devices = {
        device[CONF_FEED_ID]: dict(device) for device in _entry_devices(entry_data)
    }
    for device in selected_devices:
        devices[device.feed_id] = _entry_device(device)

    merged_devices = list(devices.values())
    first_device = merged_devices[0]
    data = {
        **entry_data,
        **{key: auth_data[key] for key in AUTH_KEYS if key in auth_data},
        CONF_FEED_ID: first_device[CONF_FEED_ID],
        CONF_DEVICE_NAME: first_device.get(CONF_DEVICE_NAME, ""),
        CONF_DEVICES: merged_devices,
    }
    return data


def _primary_entry(entries):
    """Return the entry used for account-level add-service actions."""
    return entries[0] if entries else None


def _auth_changed(old_data: dict[str, Any], new_data: dict[str, Any]) -> bool:
    """Return whether auth fields changed."""
    return any(old_data.get(key) != new_data.get(key) for key in AUTH_KEYS)


def _configured_feed_ids(entries) -> set[str]:
    """Return feed IDs already configured in existing entries."""
    feed_ids: set[str] = set()
    for entry in entries:
        feed_ids.update(device[CONF_FEED_ID] for device in _entry_devices(entry.data))
    return feed_ids
