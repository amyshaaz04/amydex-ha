"""Relay authenticated Classic device registrations and automation alerts."""

import aiohttp
import voluptuous as vol
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_register_admin_service


async def relay(hass, payload):
    path = hass.config.path(".storage", "amydex-classic-ai", "broker.sock")
    async with aiohttp.ClientSession(
        connector=aiohttp.UnixConnector(path=path),
        timeout=aiohttp.ClientTimeout(total=12),
    ) as client:
        async with client.post(
            "http://localhost/push", json=payload, allow_redirects=False
        ) as response:
            return response.status, await response.json()


def register_notifications(hass):
    async def notify(call):
        try:
            status, _ = await relay(hass, {
                "operation": "notify-site",
                "registration": {"title": call.data["title"], "body": call.data["message"]},
            })
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise HomeAssistantError("AmyDex push is unavailable.") from error
        if status != 200:
            raise HomeAssistantError("AmyDex could not send this notification.")

    async_register_admin_service(hass, "homzia_classic_ai", "notify", notify,
        schema=vol.Schema({
            vol.Required("title"): vol.All(str, str.strip, vol.Length(min=1, max=100)),
            vol.Required("message"): vol.All(str, str.strip, vol.Length(min=1, max=600)),
        }))


class ClassicPushView(HomeAssistantView):
    url = "/api/homzia/app/push"
    name = "homzia:classic_push"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        user = request[KEY_HASS_USER]
        if not user.is_active:
            raise web.HTTPUnauthorized()
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if not isinstance(data, dict) or data.get("operation") not in (
            "config", "register", "unregister", "clear", "notify"
        ):
            raise web.HTTPBadRequest()
        payload = {
            "operation": data["operation"],
            "registration": data.get("registration"),
            "installationId": data.get("installationId"),
            "userId": user.id,
        }
        try:
            status, result = await relay(self.hass, payload)
            if status == 404 and data["operation"] == "config":
                return self.json({"android": False, "ios": False})
            if status >= 400:
                return self.json({"error": "Push operation could not be completed."}, status_code=status)
            return self.json(result)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return self.json({"error": "Push service is unavailable."}, status_code=503)
