"""Allow an authenticated user to rename their own Classic controller login."""

import asyncio
import time

from aiohttp import web
from homeassistant.auth import providers
from homeassistant.auth.providers import homeassistant
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER


_InvalidStepUp = getattr(providers, "InvalidStepUpError", homeassistant.InvalidAuth)


class ClassicAccountView(HomeAssistantView):
    url = "/api/homzia/app/username"
    name = "homzia:classic_account_username"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass
        self._lock = asyncio.Lock()
        self._failed = {}

    async def post(self, request):
        user = request[KEY_HASS_USER]
        if not user.is_active or user.system_generated:
            raise web.HTTPForbidden()
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"username", "current_password"}:
                raise ValueError
            username, password = body["username"], body["current_password"]
            if (not isinstance(username, str) or not username.strip()
                    or len(username) > 128 or not isinstance(password, str)
                    or not password or len(password) > 1024):
                raise ValueError
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None

        try:
            provider = homeassistant.async_get_provider(self.hass)
        except RuntimeError:
            raise web.HTTPUnprocessableEntity(text="Local controller sign-in is unavailable") from None

        async with self._lock:
            credential = next((
                credential for credential in user.credentials
                if credential.auth_provider_type == provider.type
                and credential.auth_provider_id == provider.id
            ), None)
            if credential is None:
                raise web.HTTPUnprocessableEntity(text="This account has no local controller login")

            now = time.monotonic()
            attempts, expires = self._failed.get(user.id, (0, now))
            if now >= expires:
                attempts, expires = 0, now + 60
            if attempts >= 5:
                raise web.HTTPTooManyRequests(headers={"Retry-After": str(max(1, int(expires - now) + 1))})
            try:
                verify_step_up = getattr(provider, "async_verify_step_up", None)
                if verify_step_up is not None:
                    await verify_step_up(user, {"password": password}, None)
                else:
                    if await self.hass.auth.async_get_enabled_mfa(user):
                        raise web.HTTPUnprocessableEntity(
                            text="Change the username in Home Assistant for this account"
                        )
                    await provider.async_validate_login(credential.data["username"], password)
            except (_InvalidStepUp, homeassistant.InvalidAuth):
                self._failed[user.id] = (attempts + 1, expires)
                raise web.HTTPForbidden(text="Invalid current password") from None
            self._failed.pop(user.id, None)

            normalized = username.strip().casefold()
            if not normalized or len(normalized) > 128:
                raise web.HTTPBadRequest(text="Invalid username")
            if normalized != credential.data["username"]:
                try:
                    await provider.async_change_username(credential, normalized)
                except homeassistant.InvalidUsername:
                    raise web.HTTPConflict(text="That username is already in use") from None

            return self.json({"username": credential.data["username"], "user_id": user.id})
