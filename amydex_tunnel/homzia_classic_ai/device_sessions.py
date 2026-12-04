"""Controller-authenticated app installations and shared intercom names."""

from datetime import UTC, datetime
import hashlib
import hmac
import re

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_HASS_REFRESH_TOKEN_ID, KEY_HASS_USER


def installation_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise web.HTTPBadRequest(text="Invalid installation identifier")
    return value


def device_name(value):
    if (
        not isinstance(value, str)
        or not 2 <= len(value.strip()) <= 50
        or any(ord(c) < 32 for c in value)
    ):
        raise web.HTTPBadRequest(text="Device name must contain 2 to 50 characters")
    return value.strip()


def endpoint_for(service, uid, identifier):
    if service is None:
        return None
    return next(
        (
            e
            for e in service.state["endpoints"].values()
            if e.get("kind") == "APP_DEVICE"
            and e.get("ownerId") == uid
            and e.get("installationId") == identifier
        ),
        None,
    )


def public_device(hass, uid, identifier, record, endpoint, now):
    token = hass.auth.async_get_refresh_token(record.get("refreshTokenId", ""))
    logged_in = (
        token is not None
        and token.user.id == uid
        and token.user.is_active
        and (
            getattr(token, "expire_at", None) is None
            or token.expire_at > now.timestamp()
        )
    )
    seen = record.get("lastSeen")
    try:
        age = (now - datetime.fromisoformat(seen)).total_seconds()
    except ValueError, TypeError:
        age = 999999
    return {
        "userId": uid,
        "deviceId": identifier,
        "deviceName": endpoint["name"]
        if endpoint
        else record.get("name", "Homzia Lite app"),
        "deviceNameConfigured": bool(endpoint or record.get("nameConfigured")),
        "platform": record.get("platform", ""),
        "model": record.get("model", ""),
        "isLoggedIn": logged_in,
        "online": logged_in and 0 <= age < 90,
        "lastSeen": seen,
    }


def validate_self_rename(request, uid, identifier, record):
    """Bind native device naming to its authenticated sign-in, not a claimed ID."""
    if (
        uid != request[KEY_HASS_USER].id
        or request.headers.get("X-Homzia-Installation") != identifier
        or not request.get(KEY_HASS_REFRESH_TOKEN_ID)
        or record.get("refreshTokenId") != request[KEY_HASS_REFRESH_TOKEN_ID]
    ):
        raise web.HTTPForbidden(text="Only this device can rename itself")


class DeviceSessionsView(HomeAssistantView):
    url = "/api/homzia/app/devices"
    name = "homzia:app:devices"
    requires_auth = True

    def __init__(self, store):
        self.store = store

    async def get(self, request):
        user = request[KEY_HASS_USER]
        service = self.store.hass.data.get("homzia.intercom")
        result = []
        async with self.store.lock:
            data = await self.store.load()
            for uid, account in data["users"].items():
                if uid != user.id and not user.is_admin:
                    continue
                for path, record in account.get("documents", {}).items():
                    parts = path.split("/")
                    if len(parts) != 4 or parts[:3] != ["users", uid, "devices"]:
                        continue
                    item = public_device(
                        self.store.hass,
                        uid,
                        parts[3],
                        record,
                        endpoint_for(service, uid, parts[3]),
                        datetime.now(UTC),
                    )
                    if item["isLoggedIn"]:
                        if uid == user.id:
                            item["refreshTokenId"] = record.get("refreshTokenId")
                            item["isCurrent"] = bool(
                                item["refreshTokenId"] and item["refreshTokenId"]
                                == request.get(KEY_HASS_REFRESH_TOKEN_ID)
                            )
                        else:
                            item["isCurrent"] = False
                        result.append(item)
        return self.json({"devices": result})

    async def post(self, request):
        user = request[KEY_HASS_USER]
        body = await request.json()
        if not isinstance(body, dict) or body.get("action") not in (None, "rename"):
            raise web.HTTPBadRequest(text="Invalid device operation")
        identifier = installation_id(body.get("deviceId"))
        if request.headers.get("X-Homzia-Installation") != identifier:
            raise web.HTTPForbidden(
                text="Installation identifier does not match this app"
            )
        uid = body.get("userId", user.id)
        if not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid):
            raise web.HTTPBadRequest(text="Invalid account identifier")
        if uid != user.id and not user.is_admin:
            raise web.HTTPForbidden()
        rename = body.get("action") == "rename"
        if rename and (
            uid != user.id or request.headers.get("X-Homzia-Installation") != identifier
        ):
            raise web.HTTPForbidden(text="Only this device can rename itself")
        if not rename and uid != user.id:
            raise web.HTTPForbidden()
        service = self.store.hass.data.get("homzia.intercom")
        # Match intercom's lock order: endpoint state before app-data storage.
        lock = service.lock if service else self.store.lock
        async with lock:
            if service:
                async with self.store.lock:
                    result = await self._update(
                        request, body, uid, identifier, rename, service
                    )
            else:
                result = await self._update(
                    request, body, uid, identifier, rename, None
                )
            if (
                rename
                and service
                and service.state.get("enabled")
                and endpoint_for(service, uid, identifier)
            ):
                await service.apply()
            return self.json(result)

    async def _update(self, request, body, uid, identifier, rename, service):
        data = await self.store.load()
        account = data["users"].setdefault(uid, {"revision": 0, "documents": {}})
        path = f"users/{uid}/devices/{identifier}"
        record = account["documents"].get(path)
        if rename and record is None:
            raise web.HTTPNotFound()
        if rename:
            validate_self_rename(request, uid, identifier, record)
        record = dict(record or {})
        endpoint = endpoint_for(service, uid, identifier)
        if rename:
            name = device_name(body.get("name"))
            record["nameConfigured"] = True
        elif endpoint:
            name = endpoint["name"]
        elif record.get("name") and (
            record.get("nameConfigured") or (
                record["name"] != "Homzia Lite app" and body.get("systemName") is not True
            )
        ):
            name = record["name"]
        else:
            name = device_name(body.get("name", "Homzia Lite app"))
        record["name"] = name
        if not rename:
            token_id = request.get(KEY_HASS_REFRESH_TOKEN_ID)
            if not token_id:
                raise web.HTTPForbidden(text="A signed-in app session is required")
            proof = body.get("installationKey")
            if proof is not None and (
                not isinstance(proof, str)
                or not re.fullmatch(r"[A-Za-z0-9_=-]{40,128}", proof)
            ):
                raise web.HTTPBadRequest(text="Invalid installation proof")
            proof_hash = hashlib.sha256(proof.encode()).hexdigest() if proof else None
            expected_hash = record.get("installationKeyHash") or (endpoint or {}).get(
                "installationKeyHash"
            )
            if (
                expected_hash
                and proof_hash
                and not hmac.compare_digest(expected_hash, proof_hash)
            ):
                raise web.HTTPForbidden(text="Installation proof does not match")
            if record.get("refreshTokenId") and record["refreshTokenId"] != token_id:
                previous = self.store.hass.auth.async_get_refresh_token(
                    record["refreshTokenId"]
                )
                proven = (
                    expected_hash
                    and proof_hash
                    and hmac.compare_digest(expected_hash, proof_hash)
                )
                legacy_signed_out = (
                    previous is None
                    and expected_hash is None
                    and proof_hash is not None
                )
                if not proven and not legacy_signed_out:
                    raise web.HTTPForbidden(
                        text="This installation belongs to another sign-in"
                    )
            if proof_hash:
                record["installationKeyHash"] = proof_hash
            record.update(
                refreshTokenId=token_id,
                lastSeen=datetime.now(UTC).isoformat(),
                platform=str(body.get("platform", record.get("platform", "")))[:40],
                model=str(body.get("model", record.get("model", "")))[:100],
            )
        if rename and endpoint:
            endpoint["name"] = name
            await service.save()
        account["documents"][path] = record
        account["revision"] += 1
        await self.store.store.async_save(data)
        self.store.hass.bus.async_fire(
            "homzia_app_data_changed", {"user_id": uid, "revision": account["revision"]}
        )
        return public_device(
            self.store.hass, uid, identifier, record, endpoint, datetime.now(UTC)
        )


async def note_session(hass, request):
    """Enroll existing app versions through their authenticated profile refresh."""
    identifier = request.headers.get("X-Homzia-Installation")
    store = hass.data.get("homzia.app_data_store")
    if not identifier or store is None or not request.get(KEY_HASS_REFRESH_TOKEN_ID):
        return
    installation_id(identifier)
    user = request[KEY_HASS_USER]
    data = await store.load()
    record = (
        data["users"]
        .get(user.id, {})
        .get("documents", {})
        .get(f"users/{user.id}/devices/{identifier}", {})
    )
    try:
        age = (
            datetime.now(UTC) - datetime.fromisoformat(record.get("lastSeen", ""))
        ).total_seconds()
    except ValueError, TypeError:
        age = 999999
    if (
        0 <= age < 25
        and record.get("refreshTokenId") == request[KEY_HASS_REFRESH_TOKEN_ID]
    ):
        return
    body = {"deviceId": identifier, "name": "Homzia Lite app"}
    await DeviceSessionsView(store).post(_ProfileRequest(request, body))


class _ProfileRequest(dict):
    def __init__(self, request, body):
        super().__init__(request)
        self.body = body
        self.headers = request.headers

    async def json(self):
        return self.body
