"""Authenticated Classic chat using the AmyDex Tunnel's private socket."""

from contextvars import ContextVar
import logging
import re

import aiohttp
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.helpers import instance_id
from homeassistant.helpers.storage import Store

from .account import ClassicAccountView
from .classic_automations import ClassicNativeRulesView, ClassicRules, ClassicRulesView
from .app_store import AppBlobView, AppStore, AppStoreView, ClassicTransferView, ControllerDiscoveryView
from .classic_home import ClassicHomePhotoView, ClassicHomeView
from .classic_sidebar_migration import start_sidebar_migration
from .device_sessions import DeviceSessionsView
from .classic_push import ClassicPushView, register_notifications
from .homzee import AIView, Homzee, ProviderError, PROVIDERS


_LOGGER = logging.getLogger(__name__)


class ClassicAI(Homzee):
    def __init__(self, hass):
        self._request_keys = ContextVar("classic_ai_request_keys", default=None)
        super().__init__(hass)
        self.store = Store(hass, 1, "homzia.classic_ai", private=True)
        self.config_store = Store(hass, 1, "homzia.classic_ai.config", private=True, atomic_writes=True)

    def managed_keys(self):
        return self._request_keys.get() or {}

    async def _site_broker_get(self, endpoint, seconds):
        path = self.hass.config.path(".storage", "amydex-classic-ai", "broker.sock")
        timeout = aiohttp.ClientTimeout(total=seconds)
        try:
            async with aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=path), timeout=timeout
            ) as client:
                async with client.get(
                    f"http://localhost/{endpoint}", allow_redirects=False
                ) as reply:
                    reply.raise_for_status()
                    data = await reply.json()
                return data if isinstance(data, dict) else {}
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return {}

    async def site_ai_enabled(self):
        enabled = (await self._site_broker_get("status", 1.0)).get("enabled")
        return enabled if isinstance(enabled, bool) else None

    async def load_site_keys(self):
        data = await self._site_broker_get("credentials", 14.0)
        credentials = data.get("credentials")
        if not isinstance(credentials, list):
            return {}
        return {
            item["provider"]: item["key"]
            for item in credentials
            if isinstance(item, dict)
            and item.get("provider") in PROVIDERS
            and isinstance(item.get("key"), str)
            and item["key"]
        }


class ClassicAIView(AIView):
    name = "homzia:classic_ai"

    async def handle(self, request, action):
        if (request.method, action) not in {("GET", "status"), ("POST", "chat")}:
            raise web.HTTPNotFound()
        user = request[KEY_HASS_USER]
        if not user.is_active:
            raise web.HTTPUnauthorized()
        engine = self.engine
        if action == "status":
            enabled = await engine.site_ai_enabled()
            if enabled is None:
                return self.json({"sitePolicy": True, "pending": True})
            return self.json(
                {
                    "sitePolicy": True,
                    "managed": enabled,
                    "enabled": enabled,
                    "configured": enabled,
                }
            )
        keys = await engine.load_site_keys()
        if not keys:
            return self.json(
                {"code": "amydex_ai_unavailable", "message": "AmyDex AI Access is unavailable."},
                status_code=403,
            )
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise web.HTTPBadRequest()
        # Accept only the Classic chat fields. Controller scope and permissions
        # are evaluated by the shared agent under this signed-in user's context.
        chat = {
            key: body[key]
            for key in ("text", "areaId", "conversationId", "requestId")
            if key in body
        }
        if any(
            not isinstance(value, str) or len(value) > (8000 if key == "text" else 128)
            for key, value in chat.items()
        ):
            raise web.HTTPBadRequest()
        chat["credentialMode"] = "managed"
        context = engine._request_keys.set(keys)
        try:
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            return self.json(await engine.chat(user, token, chat))
        except ProviderError as error:
            if error.status == 401:
                return self.json(
                    {"message": "The AI provider rejected its AmyDex credential."},
                    status_code=502,
                )
            return self.json({"message": str(error)}, status_code=error.status)
        finally:
            engine._request_keys.reset(context)


class ClassicAppInfo(HomeAssistantView):
    url = "/api/homzia/app/info"
    name = "homzia:classic_app_info"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        user = request[KEY_HASS_USER]
        return self.json({
            "controller_id": await instance_id.async_get(self.hass),
            "name": self.hass.config.location_name,
            "user": {"id": user.id, "name": user.name, "is_admin": user.is_admin},
        })


class ClassicImportStoreView(AppStoreView):
    """Limit stock-controller writes to verified Classic migration archives."""

    async def post(self, request):
        uid = request[KEY_HASS_USER].id
        try:
            operations = (await request.json())["operations"]
            prefix = re.escape(f"users/{uid}/classicImports/")
            if not isinstance(operations, list) or any(
                op["kind"] != "set"
                or not re.fullmatch(prefix + r"[0-9a-f]{64}(?:/parts/[0-9]+)?", op["path"])
                for op in operations
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid Classic migration operation") from None
        return await super().post(request)


async def async_setup(hass, config):
    """Register authenticated Classic services on a stock controller."""
    store = AppStore(hass)
    store.store = Store(hass, 1, "homzia.classic_app_data", private=True, atomic_writes=True)
    shared_home = ClassicHomeView(store, hass)
    for view in (
        ClassicAppInfo(hass), ControllerDiscoveryView(hass), ClassicImportStoreView(store),
        ClassicTransferView(store), AppBlobView(hass), DeviceSessionsView(store),
        shared_home, ClassicHomePhotoView(store), ClassicAccountView(hass), ClassicPushView(hass),
    ):
        hass.http.register_view(view)
    rules = ClassicRules(hass)
    await rules.initialize()
    hass.http.register_view(ClassicRulesView(rules))
    hass.http.register_view(ClassicNativeRulesView(hass))
    start_sidebar_migration(hass, shared_home)
    shared_home.start_registry_sync()
    register_notifications(hass)
    try:
        engine = ClassicAI(hass)
        await engine.load()
    except Exception:
        _LOGGER.exception("Classic shared storage is available, but Classic AI could not start")
    else:
        hass.http.register_view(ClassicAIView(engine))
    return True
