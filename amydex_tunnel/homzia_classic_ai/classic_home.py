"""Shared Classic home data for the authenticated accounts on one controller."""

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.core import callback
from homeassistant.helpers import area_registry, floor_registry

from .app_store import transform
from .classic_registry import edit_shared_layout, registry_deletions, rooms, sync_registry

_SELECTION = hashlib.sha256(b"homzia:classic:active-migration:v1").hexdigest()
_DIGEST = re.compile(r"[a-f0-9]{64}")
_PRESETS = {"customScenes", "customButtons", "widgetNames"}
_LAYOUT = "classic_home"
_NATIVE = "native-layout"


def read_archive(documents, owner, copy_id):
    if not isinstance(copy_id, str) or not _DIGEST.fullmatch(copy_id):
        raise ValueError("Invalid copy ID")
    root = f"users/{owner}/classicImports/{copy_id}"
    manifest = documents[root]
    count = manifest.get("parts")
    if (manifest.get("version") != 1 or manifest.get("state") != "verified"
            or type(count) is not int or not 0 < count <= len(documents)):
        raise ValueError("Invalid archive manifest")
    payload = base64.b64decode("".join(
        documents[f"{root}/parts/{part}"]["data"] for part in range(count)
    ), validate=True)
    if hashlib.sha256(payload).hexdigest() != manifest.get("sha256"):
        raise ValueError("Archive checksum mismatch")
    copy = json.loads(payload)
    if (not isinstance(copy.get("data"), dict) or not isinstance(copy.get("photos"), dict)
            or not all(isinstance(digest, str) and _DIGEST.fullmatch(digest)
                       for digest in copy["photos"].values())):
        raise ValueError("Invalid archive data")
    return copy


def _upgrade_existing(data):
    """Reuse a single, previously confirmed setup without another migration."""
    confirmed = []
    for uid, user_data in data["users"].items():
        documents = user_data.get("documents", {})
        selection = documents.get(f"users/{uid}/classicImports/{_SELECTION}")
        if not isinstance(selection, dict) or selection.get("state") != "confirmed":
            continue
        try:
            copy_id = selection["copyId"]
            archive = read_archive(documents, uid, copy_id)
        except (ValueError, KeyError, TypeError, AttributeError, binascii.Error):
            continue
        confirmed.append({
            "copyId": copy_id, "copy": archive, "owner": uid, "confirmed": True,
            "navigation": selection.get("navigation"), "presets": selection.get("presets") or {},
        })
    return confirmed[0] if len(confirmed) == 1 else None


def _native_home():
    return {
        "copyId": _NATIVE, "copy": {"data": {}, "photos": {}},
        "confirmed": False, "navigation": [], "presets": {}, "revision": 0,
    }


def _public(home):
    if home is None:
        return {"home": None, "layoutVersion": 1}
    return {"home": {
        "revision": 0,
        **{key: value for key, value in home.items()
           if key not in {"owner", "migrationJob"}},
    }, "layoutVersion": 1}


class ClassicHomeView(HomeAssistantView):
    url = "/api/homzia/app/classic-home"
    name = "homzia:classic_app_home"
    requires_auth = True

    def __init__(self, store, hass):
        self.store = store
        self.hass = hass

    def sync_registry(self, previous, current, removed_native=()):
        sync_registry(self.hass, previous, current, removed_native)

    def start_registry_sync(self):
        hass = self.hass
        areas = area_registry.async_get(hass)
        parents = {area.id: area.floor_id for area in areas.async_list_areas()}

        async def reconcile(children=None):
            async with self.store.lock:
                await self._current(await self.store.load(), children)

        @callback
        def area_changed(event):
            area_id = event.data.get("area_id")
            if event.data["action"] == "remove":
                parents.pop(area_id, None)
                hass.async_create_task(reconcile())
            elif area_id and (area := areas.async_get_area(area_id)) is not None:
                old_floor = parents.get(area_id)
                if (area.floor_id is None and old_floor is not None
                        and floor_registry.async_get(hass).async_get_floor(old_floor) is None):
                    # HA may detach the areas before its floor callback is delivered.
                    return
                parents[area_id] = area.floor_id

        @callback
        def floor_changed(event):
            if event.data["action"] != "remove":
                return
            floor_id = event.data["floor_id"]
            children = {area_id for area_id, parent in parents.items() if parent == floor_id}
            hass.async_create_task(reconcile({floor_id: children}))

        hass.bus.async_listen(area_registry.EVENT_AREA_REGISTRY_UPDATED, area_changed)
        hass.bus.async_listen(floor_registry.EVENT_FLOOR_REGISTRY_UPDATED, floor_changed)

    async def _current(self, data, children=None):
        home = data.get(_LAYOUT)
        if home is None and (home := _upgrade_existing(data)) is not None:
            await self._save(data, home)
            data = self.store.data
        updated = registry_deletions(self.hass, home, children)
        if updated is not home:
            await self._save(data, updated)
        return updated

    async def _save(self, data, home, *, previous=None):
        updated = {**data, _LAYOUT: home}
        if previous is not None:
            updated["classic_home_previous"] = previous
        await self.store.store.async_save(updated)
        self.store.data = updated

    async def get(self, request):
        if not request[KEY_HASS_USER].is_active:
            raise web.HTTPForbidden()
        async with self.store.lock:
            return self.json(_public(await self._current(await self.store.load())))

    async def post(self, request):
        user = request[KEY_HASS_USER]
        if not user.is_active:
            raise web.HTTPForbidden()
        try:
            body = await request.json()
            action = body["action"]
            copy_id = body.get("copyId")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise web.HTTPBadRequest() from None

        async with self.store.lock:
            data = await self.store.load()
            current = await self._current(data)
            # _current can persist an upgrade. Keep that document on later saves.
            data = await self.store.load()
            if current is None and copy_id == _NATIVE and action in {"navigation", "preset"}:
                current = _native_home()
            if action == "reimport":
                if current is None or current["copyId"] != body.get("previousCopyId"):
                    raise web.HTTPConflict(text="The shared home changed")
                if current["confirmed"]:
                    raise web.HTTPConflict(text="Migration is complete for this controller")
                if not user.is_admin and user.id != current["owner"]:
                    raise web.HTTPForbidden(text="Only the installer or migration owner can reimport this setup")
            if action == "reimport" or (action == "publish" and
                    (current is None or current["copyId"] == _NATIVE)):
                try:
                    documents = data["users"].get(user.id, {}).get("documents", {})
                    archive = read_archive(documents, user.id, copy_id)
                except (ValueError, KeyError, TypeError, AttributeError, binascii.Error):
                    raise web.HTTPBadRequest(text="The signed-in account has no such verified copy") from None
                candidate = {
                    "copyId": copy_id, "copy": archive, "owner": user.id,
                    "confirmed": False, "navigation": None, "presets": {},
                    "revision": 1 + (current or {}).get("revision", 0),
                }
                if current and current["copyId"] == _NATIVE:
                    candidate["nativeNavigation"] = current["navigation"]
                    candidate["nativePresets"] = current["presets"]
                if current is not None and not current["confirmed"] and current["copyId"] == copy_id:
                    return self.json(_public(current))
                await self._save(data, candidate, previous=current)
                return self.json(_public(candidate))
            if current is None or current["copyId"] != copy_id:
                raise web.HTTPConflict(text="The shared home changed")
            if action == "publish":
                return self.json(_public(current))
            if action == "confirm":
                if copy_id == _NATIVE:
                    raise web.HTTPBadRequest()
                if current["confirmed"]:
                    return self.json(_public(current))
                updated = {**current, "confirmed": True}
            elif action == "navigation":
                expected = body.get("revision")
                if expected is not None and expected != current.get("revision", 0):
                    raise web.HTTPConflict(text="The shared layout changed")
                value = body.get("navigation")
                if not isinstance(value, list) or any(
                        not isinstance(row, dict) or not isinstance(row.get("id"), str)
                        for row in value):
                    raise web.HTTPBadRequest()
                updated = {**current, "navigation": transform(value)}
                updated.pop("nativeNavigation", None)
                removed_native = body.get("removedNative", [])
                if not isinstance(removed_native, list) or any(
                        not isinstance(row_id, str) for row_id in removed_native):
                    raise web.HTTPBadRequest()
                try:
                    if not user.is_admin:
                        if removed_native:
                            raise PermissionError("An administrator must remove controller rooms.")
                        edit_shared_layout(self.hass, current, updated)
                    elif rooms(current) != rooms(updated) or removed_native:
                        self.sync_registry(current, updated, removed_native)
                except PermissionError as error:
                    raise web.HTTPForbidden(text=str(error)) from error
                except ValueError as error:
                    raise web.HTTPConflict(text=str(error)) from error
            elif action == "preset":
                section, row_id, value = body.get("section"), body.get("id"), body.get("value")
                if (not isinstance(section, str) or section not in _PRESETS
                        or not isinstance(row_id, str) or not row_id
                        or (value is not None and not isinstance(value, dict))):
                    raise web.HTTPBadRequest()
                if section == "widgetNames" and (
                    value is None or set(value) != {"name"}
                    or not isinstance(value["name"], str)
                    or not 1 <= len(value["name"].strip()) <= 100
                    or len(row_id) > 180
                ):
                    raise web.HTTPBadRequest(text="Enter a widget name from 1 to 100 characters")
                presets = dict(current["presets"])
                if section not in presets:
                    group = current["copy"]["data"].get(section, {})
                    if not isinstance(group, dict):
                        group = {}
                    document = group.get("document") or {}
                    items = group.get("items") or {}
                    deleted = document.get("deletedItemIds") or {}
                    if items:
                        presets[section] = [{**row, "id": key} for key, row in items.items()
                                            if isinstance(row, dict) and deleted.get(key) is not True]
                    else:
                        presets[section] = document.get("data") or []
                    native = (current.get("nativePresets") or {}).get(section) or []
                    presets[section] = [*presets[section], *native]
                rows = {row["id"]: row for row in presets[section]
                        if isinstance(row, dict) and isinstance(row.get("id"), str)}
                if value is None:
                    rows.pop(row_id, None)
                else:
                    rows[row_id] = {**transform(value), "id": row_id}
                presets[section] = list(rows.values())
                updated = {**current, "presets": presets}
            else:
                raise web.HTTPBadRequest()

            updated["revision"] = current.get("revision", 0) + 1
            await self._save(data, updated)
            return self.json(_public(updated))


class ClassicHomePhotoView(HomeAssistantView):
    url = "/api/homzia/app/classic-home/photo/{digest}"
    name = "homzia:classic_app_home_photo"
    requires_auth = True

    def __init__(self, store):
        self.store = store

    def _path(self, owner, digest):
        return Path(self.store.hass.config.path("homzia", "app_files", owner, digest))

    async def get(self, request, digest):
        if not request[KEY_HASS_USER].is_active:
            raise web.HTTPForbidden()
        if not _DIGEST.fullmatch(digest):
            raise web.HTTPNotFound()
        async with self.store.lock:
            home = (await self.store.load()).get(_LAYOUT)
            if home is None:
                raise web.HTTPNotFound()
            owner = (home["owner"] if digest in home["copy"]["photos"].values()
                     else "classic_home")
        hass = self.store.hass
        path = self._path(owner, digest)
        if not await hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "private, no-store", "Content-Type": "image/png"})

    async def put(self, request, digest):
        if not request[KEY_HASS_USER].is_active:
            raise web.HTTPForbidden()
        if not _DIGEST.fullmatch(digest):
            raise web.HTTPBadRequest()
        if not request.content_length or request.content_length > 12 * 1024 * 1024:
            raise web.HTTPBadRequest(text="Invalid photo size")
        body = await request.read()
        if hashlib.sha256(body).hexdigest() != digest:
            raise web.HTTPBadRequest(text="Photo checksum mismatch")
        path = self._path("classic_home", digest)

        def save():
            if path.is_file():
                return
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = path.with_suffix(".pending")
            temporary.write_bytes(body)
            temporary.chmod(0o600)
            os.replace(temporary, path)

        async with self.store.lock:
            await self.store.hass.async_add_executor_job(save)
        return self.json({"stored": True})
