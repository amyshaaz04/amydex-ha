"""Apply a verified import staged by the local AmyDex admin panel."""

from datetime import timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re

from homeassistant.helpers.event import async_track_time_interval

_LOGGER = logging.getLogger(__name__)
_HASH = re.compile(r"[a-f0-9]{64}")
_JOB = re.compile(r"[a-f0-9]{32}")
_OWNER = "classic_import"
_LIMIT = 16 * 1024 * 1024


def _read_job(directory, photos):
    pending = directory / "pending.json"
    if not pending.is_file():
        return None
    if pending.stat().st_size > 2 * _LIMIT:
        raise ValueError("Import is too large")
    raw = json.loads(pending.read_bytes())
    if not _JOB.fullmatch(raw["job"]) or not _HASH.fullmatch(raw["copyId"]):
        raise ValueError("Invalid migration identifier")
    payload = raw["payload"].encode()
    if len(payload) > _LIMIT or hashlib.sha256(payload).hexdigest() != raw["checksum"]:
        raise ValueError("Migration checksum mismatch")
    copy = json.loads(payload)
    if not isinstance(copy["data"], dict) or not isinstance(copy["photos"], dict):
        raise ValueError("Invalid migration data")
    for digest in set(copy["photos"].values()):
        if not isinstance(digest, str) or not _HASH.fullmatch(digest):
            raise ValueError("Invalid room photo ID")
        source = photos / digest
        if source.stat().st_size > 12 * 1024 * 1024:
            raise ValueError("Room photo is too large")
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise ValueError("Room photo checksum mismatch")
    return raw["job"], raw["copyId"], copy


def _finish(directory, job, state):
    result = directory / "result.pending"
    result.write_text(json.dumps({"job": job, "state": state}), encoding="utf-8")
    result.chmod(0o600)
    os.replace(result, directory / "result.json")
    (directory / "pending.json").unlink(missing_ok=True)


def start_sidebar_migration(hass, view):
    directory = Path(hass.config.path(".storage", "amydex-classic-migration"))
    photos = Path(hass.config.path("homzia", "app_files", _OWNER))

    async def apply_pending(_now=None):
        async with view.store.lock:
            try:
                request = await hass.async_add_executor_job(_read_job, directory, photos)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                _LOGGER.warning("Classic sidebar migration failed file verification")
                await hass.async_add_executor_job(_finish, directory, None, "invalid")
                return
            if request is None:
                return
            job, copy_id, copy = request
            data = await view.store.load()
            current = await view._current(data)
            data = await view.store.load()
            if not current or current.get("migrationJob") != job:
                imported = {
                    "copyId": copy_id, "copy": copy, "owner": _OWNER,
                    "confirmed": True, "navigation": None, "presets": {},
                    "migrationJob": job,
                    "revision": 1 + (current or {}).get("revision", 0),
                }
                if hasattr(view, "sync_registry"):
                    try:
                        view.sync_registry(current, imported)
                    except ValueError:
                        _LOGGER.warning("Classic migration could not apply the floor and area names")
                        await hass.async_add_executor_job(_finish, directory, job, "registry")
                        return
                await view._save(data, imported, previous=current)
            state = "complete"
            await hass.async_add_executor_job(_finish, directory, job, state)

    async_track_time_interval(hass, apply_pending, timedelta(seconds=5))
    hass.async_create_task(apply_pending())
