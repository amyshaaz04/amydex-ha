"""Relay mobile push registrations for authenticated Classic users."""

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER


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
            "config", "register", "unregister", "clear"
        ):
            raise web.HTTPBadRequest()
        payload = {
            "operation": data["operation"],
            "registration": data.get("registration"),
            "installationId": data.get("installationId"),
            "userId": user.id,
        }
        path = self.hass.config.path(".storage", "amydex-classic-ai", "broker.sock")
        try:
            async with aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=path),
                timeout=aiohttp.ClientTimeout(total=12),
            ) as client:
                async with client.post(
                    "http://localhost/push", json=payload, allow_redirects=False
                ) as response:
                    if response.status == 404 and data["operation"] == "config":
                        return self.json({"android": False, "ios": False})
                    if response.status >= 400:
                        return self.json({"error": "Push operation could not be completed."}, status_code=response.status)
                    return self.json(await response.json())
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return self.json({"error": "Push service is unavailable."}, status_code=503)
