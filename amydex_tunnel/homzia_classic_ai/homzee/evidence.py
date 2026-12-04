"""Private, bounded evidence for on-demand camera answers."""

from pathlib import Path
import time
import uuid
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.auth.permissions.const import POLICY_READ


async def capture(engine, user, entity, image, mime):
    if len(image) > 8000000:
        return None
    id = uuid.uuid4().hex
    folder = Path(engine.hass.config.path("homzia", "ai_evidence", user.id))
    path = folder / (id + ".image")

    def write():
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(image)
        path.chmod(0o600)

    await engine.hass.async_add_executor_job(write)
    records = engine.evidence.setdefault(user.id, {})
    records[id] = {"entity": entity, "mime": mime, "at": time.time()}
    stale = sorted(records, key=lambda key: records[key]["at"])[:-30]
    stale += [
        key
        for key in records
        if time.time() - records[key]["at"] > 7 * 86400 and key not in stale
    ]
    for key in stale:
        records.pop(key, None)
        await engine.hass.async_add_executor_job(
            lambda key=key: (folder / (key + ".image")).unlink(missing_ok=True)
        )
    await engine.save()
    return "/api/homzia/ai/evidence/" + id


class EvidenceView(HomeAssistantView):
    url = "/api/homzia/ai/evidence/{id}"
    name = "homzia:ai:evidence"
    requires_auth = True

    def __init__(self, engine):
        self.engine = engine

    async def get(self, request, id):
        user = request[KEY_HASS_USER]
        record = self.engine.evidence.get(user.id, {}).get(id)
        if (
            not record
            or time.time() - record["at"] > 7 * 86400
            or not user.permissions.check_entity(record["entity"], POLICY_READ)
        ):
            raise web.HTTPNotFound()
        if len(id) != 32 or any(c not in "0123456789abcdef" for c in id):
            raise web.HTTPNotFound()
        path = Path(
            self.engine.hass.config.path(
                "homzia", "ai_evidence", user.id, id + ".image"
            )
        )
        if not await self.engine.hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound()
        return web.FileResponse(
            path,
            headers={
                "Content-Type": record["mime"],
                "Cache-Control": "private, no-store",
            },
        )
