"""Per-user mobile menu settings and enforced Intercom access."""

import asyncio
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

KEY = "homzia.app_menu"
DEFAULTS = {
    "configuration": True,
    "user": True,
    "logged_in_devices": True,
    "intercom": True,
}


class AppMenu:
    def __init__(self, hass: HomeAssistant) -> None:
        self.store = Store(hass, 1, KEY)
        self.lock = asyncio.Lock()
        self.data: dict[str, dict[str, bool]] | None = None

    async def get(self, user_id: str) -> dict[str, bool]:
        async with self.lock:
            if self.data is None:
                self.data = await self.store.async_load() or {}
            return {**DEFAULTS, **self.data.get(user_id, {})}

    async def set(self, user_id: str, settings: dict[str, bool]) -> None:
        async with self.lock:
            if self.data is None:
                self.data = await self.store.async_load() or {}
            self.data[user_id] = settings
            await self.store.async_save(self.data)


def setup_app_menu(hass: HomeAssistant) -> None:
    hass.data[KEY] = AppMenu(hass)
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_set)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {"type": "homzia_app/menu/get", vol.Required("user_id"): str}
)
@websocket_api.async_response
async def ws_get(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    user = await hass.auth.async_get_user(msg["user_id"])
    if user is None or user.system_generated:
        connection.send_error(msg["id"], "user_not_found", "User not found")
        return
    connection.send_result(msg["id"], await hass.data[KEY].get(user.id))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        "type": "homzia_app/menu/set",
        vol.Required("user_id"): str,
        vol.Required("configuration"): bool,
        vol.Required("user"): bool,
        vol.Required("logged_in_devices"): bool,
        vol.Optional("intercom"): bool,
    }
)
@websocket_api.async_response
async def ws_set(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    user = await hass.auth.async_get_user(msg["user_id"])
    if user is None or user.system_generated:
        connection.send_error(msg["id"], "user_not_found", "User not found")
        return
    previous = await hass.data[KEY].get(user.id)
    settings = {key: msg.get(key, previous[key]) for key in DEFAULTS}
    await hass.data[KEY].set(user.id, settings)
    intercom = hass.data.get("homzia.intercom")
    if intercom is not None:
        await intercom.reconcile_access()
    connection.send_result(msg["id"], settings)
