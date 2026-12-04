"""Authenticated, controller-local storage for the Homzia mobile application."""
import asyncio
import copy
import logging
import re
from datetime import UTC, datetime

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.core import HomeAssistant
from homeassistant.helpers import instance_id
from homeassistant.helpers.storage import Store

from .device_sessions import DeviceSessionsView, note_session, validate_self_rename
from .app_menu import KEY as APP_MENU_KEY
from .app_runtime import AppRuntime, RunRuleView, validate_rule, validate_remote


class AppStore:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store = Store(hass, 1, "homzia.app_data", private=True)
        self.lock = asyncio.Lock()
        self.data = None

    async def load(self):
        if self.data is None:
            self.data = await self.store.async_load() or {"users": {}}
        return self.data


def transform(value, previous=None):
    if isinstance(value, dict):
        op = value.get("__op")
        if op == "timestamp":
            return {"__timestamp": datetime.now(UTC).isoformat()}
        if op == "increment":
            return (previous if isinstance(previous, (int, float)) else 0) + value["value"]
        if op == "union":
            result = list(previous or [])
            for item in value["values"]:
                if item not in result:
                    result.append(item)
            return result
        if op == "remove":
            return [item for item in (previous or []) if item not in value["values"]]
        return {key: transform(item, (previous or {}).get(key) if isinstance(previous, dict) else None)
                for key, item in value.items() if key not in {"password", "token", "access_token", "refresh_token"}}
    if isinstance(value, list):
        return [transform(item) for item in value]
    return value


def apply_fields(document, data):
    for field, value in data.items():
        parts = field.split(".")
        target = document
        for part in parts[:-1]:
            if not isinstance(target.get(part), dict):
                target[part] = {}
            target = target[part]
        key = parts[-1]
        if isinstance(value, dict) and value.get("__op") == "delete":
            target.pop(key, None)
        elif key not in {"password", "token", "access_token", "refresh_token"}:
            target[key] = transform(value, target.get(key))


def controller_hostname(hass: HomeAssistant) -> str:
    """Use the host managed by Supervisor, rather than the Core container name."""
    from homeassistant.components.hassio.coordinator import get_host_info
    from homeassistant.components.hassio import HassioNotReadyError

    try:
        return get_host_info(hass).get("hostname") or "homzia-lite"
    except HassioNotReadyError:
        return "homzia-lite"


class AppInfoView(HomeAssistantView):
    url = "/api/homzia/app/info"
    name = "homzia:app:info"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    async def _note_session(self, request):
        try:
            await note_session(self.hass, request)
        except (OSError, ValueError, web.HTTPException) as error:
            logging.getLogger(__name__).warning("App session presence could not be saved (%s)", type(error).__name__)

    async def get(self, request):
        user = request[KEY_HASS_USER]
        self.hass.async_create_task(self._note_session(request), "Homzia app session presence")
        return self.json({"controller_id": await instance_id.async_get(self.hass),
                          "name": self.hass.config.location_name, "hostname": controller_hostname(self.hass),
                          "user": {"id": user.id, "name": user.name, "is_admin": user.is_admin, "is_owner": user.is_owner, "username": next((credential.data.get("username") for credential in user.credentials if credential.auth_provider_type == "homeassistant"), None)},
                          "app_menu": await self.hass.data[APP_MENU_KEY].get(user.id),
                          "capabilities": {"controller_rules": True, "controller_actions": True, "intercom": bool(self.hass.data.get("homzia.intercom") and await self.hass.data["homzia.intercom"].allowed(user, request.headers.get("X-Homzia-Installation", ""))), "intercom_enabled": bool(self.hass.data.get("homzia.intercom") and self.hass.data["homzia.intercom"].state["enabled"]), "ollama": any(entry.disabled_by is None for entry in self.hass.config_entries.async_entries("ollama"))}, "time_zone": self.hass.config.time_zone, "internal_url": self.hass.config.internal_url, "external_url": self.hass.config.external_url})


class ClassicTransferView(HomeAssistantView):
    url = "/api/homzia/app/classic-transfer"
    name = "homzia:app:classic-transfer"
    requires_auth = True

    def __init__(self, store):
        self.store = store

    async def get(self, request):
        uid = request[KEY_HASS_USER].id
        prefix = f"users/{uid}/classicImports/"
        async with self.store.lock:
            data = await self.store.load()
            documents = data["users"].get(uid, {}).get("documents", {})
            verified = any(
                path.startswith(prefix)
                and re.fullmatch(r"[0-9a-f]{64}", path.removeprefix(prefix))
                and isinstance(value, dict)
                and value.get("state") == "verified"
                and value.get("version") == 1
                and type(value.get("parts")) is int
                and value["parts"] > 0
                for path, value in documents.items()
            )
        return self.json({"verified": verified})


class AppStoreView(HomeAssistantView):
    url = "/api/homzia/app/data"
    name = "homzia:app:data"
    requires_auth = True

    def __init__(self, store):
        self.store = store

    async def get(self, request):
        user = request[KEY_HASS_USER]
        async with self.store.lock:
            data = await self.store.load()
            return self.json(data["users"].get(user.id, {"revision": 0, "documents": {}}))

    async def post(self, request):
        user = request[KEY_HASS_USER]
        try:
            body = await request.json()
            ops = body["operations"]
            request_id = body.get("request_id")
            if request_id is not None and (not isinstance(request_id, str) or not 1 <= len(request_id) <= 128):
                raise ValueError
            if not isinstance(ops, list) or len(ops) > 500:
                raise ValueError
            for op in ops:
                path = op["path"]
                if not isinstance(path, str) or len(path) > 2048 or len(path.split("/")) % 2 or any(part in ("", ".", "..") for part in path.split("/")):
                    raise ValueError
                if path.split("/")[0] in {"users", "registered_users"} and path.split("/")[1] != user.id:
                    raise web.HTTPForbidden()
                if op["kind"] not in ("set", "update", "delete"):
                    raise ValueError
                if op["kind"] != "delete" and not isinstance(op.get("data"), dict):
                    raise ValueError
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest(text="Invalid document operation") from None
        async with self.store.lock:
            data = await self.store.load()
            current = data["users"].get(user.id, {"revision": 0, "documents": {}})
            request_id = body.get("request_id")
            if request_id and request_id in current.get("requests", []):
                return self.json(current)
            if "revision" in body and body["revision"] != current["revision"]:
                raise web.HTTPConflict(text="Document revision changed")
            changed = copy.deepcopy(current)
            for op in ops:
                path = op["path"]
                parts = path.split("/")
                if len(parts) == 4 and parts[:3] == ["users", user.id, "devices"] and (
                    op["kind"] == "delete" or (op["kind"] == "set" and not op.get("merge"))
                    or any(key.split(".")[0] in {"name", "deviceName", "refreshTokenId", "installationKeyHash"} for key in op.get("data", {}))):
                    validate_self_rename(request, user.id, parts[3], current["documents"].get(path, {}))
                if op["kind"] == "delete":
                    changed["documents"].pop(path, None)
                else:
                    if op["kind"] == "update" and path not in changed["documents"]:
                        raise web.HTTPNotFound(text="Document not found")
                    document = changed["documents"].get(path, {}) if op.get("merge") or op["kind"] == "update" else {}
                    apply_fields(document, op["data"])
                    changed["documents"][path] = document
            try:
                for op in ops:
                    parts = op["path"].split("/")
                    if len(parts) == 6 and parts[2] == "ha_devices" and parts[4] == "ir_outputs":
                        if not user.is_admin: raise web.HTTPForbidden(text="Only an administrator can manage IR outputs")
                        if op["kind"] != "delete":
                            from .ir.outputs import validate_output
                            changed['documents'][op['path']]=validate_output(changed['documents'][op['path']])
                    if len(parts) == 6 and parts[2] == "ha_devices" and parts[4] == "ir_files":
                        if not user.is_admin:
                            raise web.HTTPForbidden(text="Only an administrator can manage IR libraries")
                        if op["kind"] != "delete":
                            from .ir.formats import normalize_codes
                            library = changed["documents"][op["path"]]
                            if not isinstance(library.get("name"), str) or not library["name"].strip() or not isinstance(library.get("codes"), list):
                                raise ValueError("Give the IR file a name and valid codes")
                            library['codes']=normalize_codes(library['codes'], allow_pending=True)
                            output=library.get('irOutput')
                            if output is not None and (not isinstance(output,dict) or output.get('type') not in {'usb','entity','globalcache'} or not isinstance(output.get('id'),str) or '/' in output['id']):
                                raise ValueError('Choose a valid IR output')
                    if len(parts) == 8 and parts[4:7] in (["appData", "customAVRemotes", "items"], ["appData", "customACRemotes", "items"]):
                        if not user.is_admin:
                            raise web.HTTPForbidden(text="Only a controller administrator can program custom remotes")
                        if op["kind"] != "delete":
                            validate_remote(changed["documents"][op["path"]])
                    if len(parts) == 6 and parts[4] in {"automations", "schedules"} and op["kind"] != "delete":
                        validate_rule(changed["documents"][op["path"]], parts[4], self.store.hass.config.time_zone)
            except (ValueError, KeyError, TypeError) as error:
                raise web.HTTPBadRequest(text=f"Invalid rule: {error}") from error
            changed["revision"] += 1
            if request_id:
                changed["requests"] = (changed.get("requests", []) + [request_id])[-128:]
            data["users"][user.id] = changed
            await self.store.store.async_save(data)
            self.store.hass.bus.async_fire("homzia_app_data_changed", {"user_id": user.id, "revision": changed["revision"]})
            return self.json(changed)


async def async_setup_app_store(hass: HomeAssistant):
    store = AppStore(hass)
    hass.data["homzia.app_data_store"] = store
    runtime = AppRuntime(hass, store)
    hass.data["homzia.app_runtime"] = runtime
    await runtime.start()
    from .apple_push import async_setup_apple_push
    await async_setup_apple_push(hass, store)
    from .ir import IRView, setup_services
    hass.http.register_view(IRView(hass))
    await setup_services(hass, store, runtime.controller_id)
    hass.http.register_view(RunRuleView(runtime))
    hass.http.register_view(ControllerDiscoveryView(hass))
    hass.http.register_view(AppBlobView(hass))
    hass.http.register_view(AppInfoView(hass))
    hass.http.register_view(AppStoreView(store))
    hass.http.register_view(ClassicTransferView(store))
    hass.http.register_view(DeviceSessionsView(store))

class AppBlobView(HomeAssistantView):
    url = "/api/homzia/app/blob/{blob_id}"
    name = "homzia:app:blob"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    def path(self, request, blob_id):
        from pathlib import Path
        import re
        if not re.fullmatch(r"[a-f0-9]{64}", blob_id):
            raise web.HTTPBadRequest()
        return Path(self.hass.config.path("homzia", "app_files", request[KEY_HASS_USER].id, blob_id))

    async def get(self, request, blob_id):
        path = self.path(request, blob_id)
        if not await self.hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, no-store", "Content-Type": "image/png"})

    async def put(self, request, blob_id):
        import os
        path = self.path(request, blob_id)
        if request.content_length is None or request.content_length > 12 * 1024 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=12 * 1024 * 1024, actual_size=request.content_length or 0)
        data = await request.read()
        def write():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = path.with_suffix(".pending")
            temporary.write_bytes(data)
            temporary.chmod(0o600)
            os.replace(temporary, path)
        await self.hass.async_add_executor_job(write)
        return self.json({"stored": True})

    async def delete(self, request, blob_id):
        path = self.path(request, blob_id)
        await self.hass.async_add_executor_job(lambda: path.unlink(missing_ok=True))
        return self.json({"deleted": True})

class ControllerDiscoveryView(HomeAssistantView):
    url = "/api/homzia/controller/info"
    name = "homzia:controller:discovery"
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request):
        return self.json({"product": "Homzia Lite", "controller_id": await instance_id.async_get(self.hass), "name": self.hass.config.location_name, "hostname": controller_hostname(self.hass)})
