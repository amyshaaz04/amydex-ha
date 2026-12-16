"""Exercise the staged import and atomic shared state update."""
import asyncio
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace


for name in ("homeassistant", "homeassistant.helpers", "homeassistant.helpers.event"):
    sys.modules[name] = ModuleType(name)
sys.modules["homeassistant.helpers.event"].async_track_time_interval = lambda *_: None
source = Path(__file__).parents[1] / "amydex_tunnel/homzia_classic_ai/classic_sidebar_migration.py"
spec = importlib.util.spec_from_file_location("classic_sidebar_migration", source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class InMemoryView:
    def __init__(self):
        self.data = {"classic_home": {
            "copyId": "native-layout", "navigation": [{"id": "local"}],
            "presets": {}, "revision": 2,
        }}
        self.store = SimpleNamespace(lock=asyncio.Lock(), load=self.load)

    async def load(self):
        return self.data

    async def _current(self, data):
        return data["classic_home"]

    async def _save(self, data, home, *, previous):
        assert data["classic_home"] == previous
        self.data["classic_home"] = copy.deepcopy(home)


async def check(root):
    directory = root / ".storage/amydex-classic-migration"
    directory.mkdir(parents=True)
    photos = root / "homzia/app_files/classic_import"
    photos.mkdir(parents=True)
    photo = b"room-photo"
    photo_id = hashlib.sha256(photo).hexdigest()
    (photos / photo_id).write_bytes(photo)

    def stage(job, copy_id, *, checksum=None):
        payload = json.dumps({
            "data": {"navigation": {"items": {"floor": {"areas": [{"id": "kitchen"}]}}}},
            "photos": {"photo": photo_id},
        })
        (directory / "pending.json").write_text(json.dumps({
            "job": job, "copyId": copy_id, "payload": payload,
            "checksum": checksum or hashlib.sha256(payload.encode()).hexdigest(),
        }))

    async def executor(function, *args):
        return function(*args)

    tasks = []
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(root.joinpath(*parts))),
        async_add_executor_job=executor, async_create_task=lambda coro: tasks.append(coro),
    )
    view = InMemoryView()

    async def apply():
        module.start_sidebar_migration(hass, view)
        await tasks.pop()
        assert not (directory / "pending.json").exists()
        return json.loads((directory / "result.json").read_text())["state"]

    stage("d" * 32, "e" * 64, checksum="bad")
    assert await apply() == "invalid"
    assert view.data["classic_home"]["copyId"] == "native-layout"

    stage("a" * 32, "b" * 64)
    assert await apply() == "complete"
    shared = view.data["classic_home"]
    assert shared["confirmed"] and shared["owner"] == "classic_import"
    assert shared["copy"]["data"]["navigation"]["items"]["floor"]["areas"][0]["id"] == "kitchen"
    assert shared["nativeNavigation"] == [{"id": "local"}]

    stage("c" * 32, "b" * 64)
    assert await apply() == "complete"
    stage("d" * 32, "c" * 64)
    assert await apply() == "existing"
    assert view.data["classic_home"]["copyId"] == "b" * 64


with tempfile.TemporaryDirectory() as work:
    asyncio.run(check(Path(work)))
print("Verified import activation, read-back, retry, and protection of existing migration.")
