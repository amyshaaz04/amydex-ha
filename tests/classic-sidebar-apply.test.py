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


class Registry:
    def __init__(self, key):
        self.key = key
        self.entries = {}
        self.next_id = 0

    def async_list_floors(self):
        return self.entries.values()

    async_list_areas = async_list_floors

    def async_create(self, **fields):
        self.next_id += 1
        return self.async_update(str(self.next_id), **fields)

    def async_update(self, entry_id, **fields):
        entry = SimpleNamespace(**{self.key: entry_id}, **fields)
        self.entries[entry_id] = entry
        return entry

    def async_delete(self, entry_id):
        del self.entries[entry_id]


floor_registry = Registry("floor_id")
area_registry = Registry("id")
helpers = sys.modules["homeassistant.helpers"]
helpers.floor_registry = SimpleNamespace(async_get=lambda _: floor_registry)
helpers.area_registry = SimpleNamespace(async_get=lambda _: area_registry)
registry_spec = importlib.util.spec_from_file_location("classic_registry", source.with_name("classic_registry.py"))
registry_module = importlib.util.module_from_spec(registry_spec)
registry_spec.loader.exec_module(registry_module)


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

    def sync_registry(self, previous, current):
        registry_module.sync_registry(None, previous, current)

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
    assert "nativeNavigation" not in shared

    floor = next(iter(floor_registry.entries.values()))
    area = next(iter(area_registry.entries.values()))
    assert (floor.name, area.name, area.floor_id) == ("floor", "kitchen", floor.floor_id)
    external = floor_registry.async_create(name="External")
    edited = {**shared, "navigation": [
        {"id": "floor", "pageType": "floor", "label": "Renamed", "areas": [
            {"id": "new-area", "title": "Office"},
        ]},
    ]}
    registry_module.sync_registry(None, shared, edited)
    assert floor_registry.entries[floor.floor_id].name == "Renamed"
    assert floor_registry.entries[external.floor_id].name == "External"
    assert [(item.name, item.floor_id) for item in area_registry.entries.values()] == [("Office", floor.floor_id)]
    registry_module.sync_registry(None, edited, shared)

    # A restart between storage and the receipt must not apply the same job twice.
    stage("a" * 32, "b" * 64)
    assert await apply() == "complete"
    assert view.data["classic_home"]["revision"] == shared["revision"]

    shared["navigation"] = [{"id": "edited-floor", "pageType": "floor"}]
    shared["presets"] = {"customScenes": [{"id": "old-scene"}]}
    stage("c" * 32, "b" * 64)
    assert await apply() == "complete"
    restored = view.data["classic_home"]
    assert restored["navigation"] is None
    assert restored["presets"] == {}
    assert restored["revision"] == shared["revision"] + 1

    stage("d" * 32, "c" * 64)
    assert await apply() == "complete"
    assert view.data["classic_home"]["copyId"] == "c" * 64


with tempfile.TemporaryDirectory() as work:
    asyncio.run(check(Path(work)))

floor_registry.entries.clear()
area_registry.entries.clear()
initial = {"navigation": [
    {"id": "floor", "pageType": "floor", "label": "Upstairs", "areas": [
        {"id": "study", "title": "Study", "categoryEntities": {"Light": ["light.study"]}},
        {"id": "guest", "title": "Guest", "categoryEntities": {"Switch": ["switch.guest"]}},
    ]},
    {"id": "outside", "pageType": "area", "label": "Outside"},
    {"id": "overview", "pageType": "blank", "label": "Overview"},
]}
registry_module.sync_registry(None, None, initial)
floor_id = initial["registryRooms"]["floors"]["floor"]
study = initial["registryRooms"]["areas"]["study"]
guest = initial["registryRooms"]["areas"]["guest"]
outside = initial["registryRooms"]["areas"]["outside"]
area_registry.async_delete(study)
after_area = registry_module.registry_deletions(None, initial)
assert [area["id"] for area in after_area["navigation"][0]["areas"]] == ["guest"]
assert "light.study" not in json.dumps(after_area)

extra = area_registry.async_create(name="Native only", floor_id=floor_id)
floor_registry.async_delete(floor_id)
area_registry.async_update(guest, name="Guest", floor_id=None)
area_registry.async_update(extra.id, name="Native only", floor_id=None)
after_floor = registry_module.registry_deletions(None, after_area, {floor_id: {guest, extra.id}})
assert [row["id"] for row in after_floor["navigation"]] == ["outside", "overview"]
assert "switch.guest" not in json.dumps(after_floor)
assert set(area_registry.entries) == {outside}
assert registry_module.registry_deletions(None, after_floor) is after_floor

native_floor = floor_registry.async_create(name="Native floor")
native_area = area_registry.async_create(name="Native area", floor_id=native_floor.floor_id)
floor_registry.async_delete(native_floor.floor_id)
assert registry_module.registry_deletions(None, None, {native_floor.floor_id: {native_area.id}}) is None
assert set(area_registry.entries) == {outside}

app_home = {"navigation": [{"id": "lower", "pageType": "floor", "label": "Lower"}]}
registry_module.sync_registry(None, None, app_home)
lower = app_home["registryRooms"]["floors"]["lower"]
area_registry.async_create(name="Assigned from Home Assistant", floor_id=lower)
registry_module.sync_registry(None, app_home, {"navigation": []})
assert set(area_registry.entries) == {outside}

print("Verified import replacement and room deletion in both directions.")

# Regular users can edit the app layout and rename linked rooms, without
# changing native topology or creating links by reusing other room names.
floor = floor_registry.async_create(name="Regular floor")
area = area_registry.async_create(name="Regular room", floor_id=floor.floor_id)
rows = [{
    "id": f"ha_floor_{floor.floor_id}", "pageType": "floor", "label": floor.name,
    "areas": [{"id": f"ha_area_{area.id}", "label": area.name}],
}]
edited = copy.deepcopy(rows)
edited[0]["label"] = "Renamed floor"
edited[0]["areas"][0].update(label="Renamed room", categoryEntities={"Lights": ["light.lobby"]})
target = {"navigation": edited}
registry_module.edit_shared_layout(None, {"navigation": rows}, target)
assert floor_registry.entries[floor.floor_id].name == "Renamed floor"
assert area_registry.entries[area.id].name == "Renamed room"
assert target["navigation"][0]["areas"][0]["categoryEntities"]["Lights"] == ["light.lobby"]
try:
    registry_module.edit_shared_layout(None, target, {"navigation": []})
except PermissionError:
    pass
else:
    raise AssertionError("A regular user must not remove native rooms")
assert area.id in area_registry.entries
