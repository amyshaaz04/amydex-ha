"""Exercise Classic rule ownership, persistence and runtime permission checks."""

import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest


class HttpError(Exception):
    pass


class NotFound(HttpError):
    pass


class View:
    def json(self, data, status_code=200):
        return status_code, data


class Script:
    def __init__(self, hass, sequence, *_args, **_kwargs):
        self.hass = hass
        self.sequence = sequence
        self.stopped = False

    async def async_run(self, *, context):
        self.hass.runs.append((context.user_id, self.sequence))

    async def async_unload(self):
        self.stopped = True


class Store:
    def __init__(self, *_args, **_kwargs):
        self.data = None

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = copy.deepcopy(data)


async def validated(_hass, items):
    return items


async def attach(hass, _rules, callback, *_):
    hass.callbacks.append(callback)
    return lambda: hass.callbacks.remove(callback)


def dependency(package, **values):
    module = sys.modules[package] = ModuleType(package)
    vars(module).update(values)


for package in ("homeassistant", "homeassistant.auth", "homeassistant.auth.permissions", "homeassistant.components"):
    dependency(package)
dependency("aiohttp", web=SimpleNamespace(
    HTTPBadRequest=HttpError, HTTPUnauthorized=HttpError, HTTPNotFound=NotFound, HTTPForbidden=HttpError,
))
dependency("voluptuous", Invalid=type("Invalid", (Exception,), {}))
dependency("homeassistant.auth.permissions.const", POLICY_CONTROL="control", POLICY_READ="read")
dependency("homeassistant.components.http", HomeAssistantView=View)
dependency("homeassistant.components.http.auth", KEY_HASS_USER="user")
dependency("homeassistant.const", EVENT_HOMEASSISTANT_STARTED="started")
dependency("homeassistant.core", Context=SimpleNamespace)
dependency("homeassistant.exceptions", HomeAssistantError=RuntimeError)
dependency("homeassistant.helpers.storage", Store=Store)
dependency("homeassistant.helpers",
    config_validation=SimpleNamespace(TRIGGER_SCHEMA=list, SCRIPT_SCHEMA=list),
    script=SimpleNamespace(Script=Script, async_validate_actions_config=validated),
    trigger=SimpleNamespace(async_validate_trigger_config=validated, async_initialize_triggers=attach),
)

source = Path(__file__).parents[1] / "amydex_tunnel/homzia_classic_ai/classic_automations.py"
spec = importlib.util.spec_from_file_location("classic_automations", source)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
RULE = "homzia_automation_aaaa0000-0000-0000-0000-000000000000"
CONFIG = {
    "alias": "Outside lights",
    "triggers": [{"trigger": "time", "at": "17:45:00"}],
    "conditions": [{"condition": "state", "entity_id": "binary_sensor.motion", "state": "on"}],
    "actions": [{"action": "light.turn_on", "target": {"entity_id": ["light.front", "light.ceiling"]}}],
}


class Request(dict):
    def __init__(self, user, body=None):
        super().__init__(user=user)
        self.payload = body
        self.content_length = None

    async def read(self):
        return json.dumps(self.payload).encode()

    async def json(self):
        return self.payload


class ClassicRulesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.allowed = {
            ("light.front", "control"), ("light.ceiling", "control"),
            ("binary_sensor.motion", "read"),
        }
        self.owner = SimpleNamespace(id="owner", is_active=True, is_admin=False,
            permissions=SimpleNamespace(check_entity=lambda entity, policy: (entity, policy) in self.allowed))
        self.other = SimpleNamespace(id="other", is_active=True, is_admin=False, permissions=self.owner.permissions)
        async def get_user(uid):
            return {"owner": self.owner, "other": self.other}.get(uid)
        self.hass = SimpleNamespace(auth=SimpleNamespace(async_get_user=get_user), callbacks=[], runs=[])
        self.runtime = module.ClassicRules(self.hass)
        self.view = module.ClassicRulesView(self.runtime)

    async def test_regular_user_save_restore_and_toggle(self):
        self.assertEqual((await self.view.post(Request(self.owner, CONFIG), RULE))[0], 200)
        self.assertEqual((await self.view.get(Request(self.owner), RULE))[1], CONFIG)
        self.assertEqual((await self.view.get(Request(self.other)))[1], {"rules": []})
        with self.assertRaises(NotFound):
            await self.view.delete(Request(self.other), RULE)
        with self.assertRaises(NotFound):
            await self.view.put(Request(self.other, {"enabled": False}), RULE)
        await self.hass.callbacks[0]({}, None)
        self.assertEqual(self.hass.runs[0][0], "owner")
        self.assertEqual((await self.view.put(Request(self.owner, {"enabled": False}), RULE))[0], 200)
        self.assertEqual(self.hass.callbacks, [])
        self.assertEqual((await self.view.put(Request(self.owner, {"enabled": True}), RULE))[0], 200)
        self.assertEqual(self.runtime.store.data["owner"][RULE]["config"], CONFIG)

        restored = module.ClassicRules(self.hass)
        restored.data = await self.runtime.store.async_load()
        self.hass.callbacks.clear()
        await restored.restore()
        await self.hass.callbacks[0]({}, None)
        self.assertEqual(len(self.hass.runs), 2)
        self.allowed.remove(("light.front", "control"))
        await self.hass.callbacks[0]({}, None)
        self.assertEqual(len(self.hass.runs), 2)
        self.assertEqual((await module.ClassicRulesView(restored).delete(Request(self.owner), RULE))[0], 200)
        self.assertEqual(self.hass.callbacks, [])

    async def test_rejects_unpermitted_targets_and_unrestricted_operations(self):
        for action in [
            {"action": "light.turn_on", "target": {"entity_id": "light.private"}},
            {"action": "light.turn_on", "target": {"area_id": "office"}},
            {"action": "light.turn_on", "target": {"entity_id": "light.front"}, "data": {"entity_id": "light.private"}},
            {"action": "homeassistant.restart", "target": {"entity_id": "light.front"}},
            {"action": "{{ 'light.turn_on' }}", "target": {"entity_id": "light.front"}},
            {"if": [], "then": [{"action": "shell_command.restart"}]},
        ]:
            with self.subTest(action=action):
                response = await self.view.post(Request(self.owner, {**CONFIG, "actions": [action]}), RULE)
                self.assertEqual(response[0], 400)
                self.assertEqual(self.hass.callbacks, [])

    async def test_native_rules_are_edited_in_place_and_unrelated_rules_are_preserved(self):
        other_rule = {"id": "installer_rule", "alias": "Installer automation"}
        rows = [{"id": RULE, **copy.deepcopy(CONFIG)}, other_rule]
        self.allowed.add(("automation.native", "control"))
        registry = SimpleNamespace(
            async_get_entity_id=lambda *_: "automation.native", async_remove=lambda *_: None,
        )
        dependency("homeassistant.helpers.entity_registry", async_get=lambda _: registry)
        sys.modules["homeassistant.helpers"].entity_registry = sys.modules["homeassistant.helpers.entity_registry"]
        dependency("homeassistant.util")
        dependency("homeassistant.util.yaml", load_yaml=lambda _: copy.deepcopy(rows), dump=copy.deepcopy)
        def write(_path, value):
            rows[:] = copy.deepcopy(value)
        dependency("homeassistant.util.file", write_utf8_file_atomic=write)
        dependency("homeassistant.components.automation")
        async def validate(_hass, identifier, value):
            self.assertEqual(identifier, value["id"])
        dependency("homeassistant.components.automation.config", async_validate_config_item=validate)
        self.hass.config = SimpleNamespace(path=lambda _: "automations.yaml")
        async def executor(func, *args):
            return func(*args)
        self.hass.async_add_executor_job = executor
        reloads = []
        async def reload(domain, service, data, *, blocking):
            reloads.append((domain, service))
        self.hass.services = SimpleNamespace(async_call=reload)
        view = module.ClassicNativeRulesView(self.hass)
        self.assertEqual((await view.get(Request(self.owner), RULE))[1], CONFIG)
        with self.assertRaises(NotFound):
            await view.get(Request(self.owner), "installer_rule")
        self.assertEqual((await view.post(Request(self.owner, {**CONFIG, "alias": "Renamed"}), RULE))[0], 200)
        self.assertEqual(rows[0]["alias"], "Renamed")
        self.assertEqual(rows[1], other_rule)
        self.allowed.remove(("light.front", "control"))
        self.assertEqual((await view.delete(Request(self.owner), RULE))[0], 400)
        self.allowed.add(("light.front", "control"))
        self.assertEqual((await view.post(Request(self.owner, {**CONFIG, "actions": [{"action": "homeassistant.restart"}]}), RULE))[0], 400)
        self.assertEqual(rows[0]["alias"], "Renamed")
        self.assertEqual((await view.delete(Request(self.owner), RULE))[0], 200)
        self.assertEqual(rows, [other_rule])
        self.assertEqual(len(reloads), 2)

    async def test_notifications_remain_bound_to_the_rule_owner(self):
        actions = [{"action": "homzia_classic_ai.notify", "data": {"title": "Classic", "message": "Lights on"}}]
        self.assertEqual((await self.view.post(Request(self.owner, {**CONFIG, "actions": actions}), RULE))[0], 200)
        await self.hass.callbacks[0]({}, None)
        owner, sequence = self.hass.runs[0]
        self.assertEqual(owner, "owner")
        self.assertEqual(sequence[-1]["action"], "homzia_classic_ai.notify_rule_owner")
        self.assertEqual((await self.view.get(Request(self.owner), RULE))[1]["actions"], actions)


if __name__ == "__main__":
    unittest.main()
