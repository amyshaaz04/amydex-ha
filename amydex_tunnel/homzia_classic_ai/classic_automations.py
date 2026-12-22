"""User-owned Classic automations, with controller entity permissions."""

import asyncio
import logging
import re

import voluptuous as vol
from aiohttp import web

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, script, trigger
from homeassistant.helpers.storage import Store

try:
    from probatio import Invalid as ConfigValidationError
except ImportError:
    ConfigValidationError = vol.Invalid

_VALIDATION_ERRORS = (vol.Invalid, ConfigValidationError)
_LOGGER = logging.getLogger(__name__)
_DOMAIN = "homzia_classic_ai"
_NOTIFY = f"{_DOMAIN}.notify"
_NOTIFY_OWNER = f"{_DOMAIN}.notify_rule_owner"
_RULE = re.compile(r"homzia_(?:automation|schedule)_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
_POWER = {"turn_on", "turn_off", "toggle"}
_SERVICES = {
    "light": _POWER,
    "switch": _POWER,
    "input_boolean": _POWER,
    "fan": _POWER | {"set_percentage", "oscillate", "set_preset_mode"},
    "scene": {"turn_on"},
    "script": {"turn_on"},
    "button": {"press"},
    "input_button": {"press"},
    "cover": {"open_cover", "close_cover", "stop_cover", "set_cover_position", "set_cover_tilt_position"},
    "lock": {"lock", "unlock", "open"},
    "climate": _POWER | {"set_temperature", "set_humidity", "set_hvac_mode", "set_fan_mode", "set_swing_mode", "set_preset_mode"},
    "media_player": _POWER | {"media_play", "media_pause", "media_stop", "media_next_track", "media_previous_track", "volume_set", "volume_mute", "select_source"},
    "select": {"select_option"},
    "input_select": {"select_option"},
    "number": {"set_value"},
    "input_number": {"set_value"},
    "vacuum": {"start", "stop", "return_to_base"},
}
_PARAMETERS = {
    "light.turn_on": {"brightness", "brightness_pct", "color_temp_kelvin", "rgb_color", "effect", "transition"},
    "light.turn_off": {"transition"},
    "fan.set_percentage": {"percentage"},
    "fan.oscillate": {"oscillating"},
    "fan.set_preset_mode": {"preset_mode"},
    "cover.set_cover_position": {"position"},
    "cover.set_cover_tilt_position": {"tilt_position"},
    "climate.set_temperature": {"temperature", "target_temp_high", "target_temp_low", "hvac_mode"},
    "climate.set_humidity": {"humidity"},
    **{f"climate.set_{key}": {key} for key in ("hvac_mode", "fan_mode", "swing_mode", "preset_mode")},
    "media_player.volume_set": {"volume_level"},
    "media_player.volume_mute": {"is_volume_muted"},
    "media_player.select_source": {"source"},
    "select.select_option": {"option"},
    "input_select.select_option": {"option"},
    "number.set_value": {"value"},
    "input_number.set_value": {"value"},
}


def fields(value, keys):
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError("This option requires a controller administrator.")
    return value


def blocks(value):
    if not isinstance(value, list) or len(value) > 50:
        raise ValueError("Use up to 50 items in each section.")
    return value


def literal(value, depth=0):
    if depth > 10:
        raise ValueError("This rule is nested too deeply.")
    if isinstance(value, str) and any(tag in value for tag in ("{{", "{%", "{#")):
        raise ValueError("Templates require a controller administrator.")
    if isinstance(value, dict):
        for key, item in value.items():
            literal(key, depth + 1)
            literal(item, depth + 1)
    elif isinstance(value, list):
        for item in blocks(value):
            literal(item, depth + 1)


def targets(user, value, policy, domain=None):
    values = value if isinstance(value, list) else [value]
    if not values or len(values) > 30:
        raise ValueError("Choose explicit devices for this rule.")
    for entity in values:
        if not isinstance(entity, str) or not _ENTITY.fullmatch(entity) or (
            domain and not entity.startswith(domain + ".")
        ):
            raise ValueError("Choose explicit devices for this rule.")
        if not user.permissions.check_entity(entity, policy):
            raise ValueError("Your account does not have permission for one of these devices.")


def check_conditions(user, items):
    for item in blocks(items):
        kind = item.get("condition") if isinstance(item, dict) else None
        if kind in ("and", "or", "not"):
            fields(item, {"condition", "conditions", "alias", "enabled"})
            check_conditions(user, item.get("conditions"))
        elif kind in ("state", "numeric_state"):
            fields(item, {"condition", "entity_id", "state", "attribute", "above", "below", "for", "match", "alias", "enabled"})
            targets(user, item.get("entity_id"), POLICY_READ)
            if any(key in item and not isinstance(item[key], (float, int)) for key in ("above", "below")):
                raise ValueError("Enter a numeric threshold.")
        elif kind == "time":
            fields(item, {"condition", "after", "before", "weekday", "alias", "enabled"})
            for key in ("before", "after"):
                if key in item and (not isinstance(item[key], str) or not re.fullmatch(r"\d\d?:\d\d(?::\d\d)?", item[key])):
                    raise ValueError("Choose a fixed time.")
        elif kind == "sun":
            fields(item, {"condition", "before", "after", "before_offset", "after_offset", "alias", "enabled"})
        else:
            raise ValueError("This condition requires a controller administrator.")


def check_triggers(user, triggers):
    for item in blocks(triggers):
        if not isinstance(item, dict) or "trigger" in item and "platform" in item:
            raise ValueError("Choose one trigger type.")
        kind = item.get("trigger", item.get("platform"))
        common = {"trigger", "platform", "id", "alias", "enabled"}
        if kind == "time":
            fields(item, common | {"at", "weekday"})
            values = item.get("at")
            values = values if isinstance(values, list) else [values]
            for value in values:
                if not isinstance(value, str):
                    raise ValueError("Choose a fixed time.")
                if not re.fullmatch(r"\d\d?:\d\d(?::\d\d)?", value):
                    targets(user, value, POLICY_READ, "input_datetime")
        elif kind in ("state", "numeric_state"):
            fields(item, common | {"entity_id", "from", "to", "not_from", "not_to", "attribute", "for", "above", "below"})
            targets(user, item.get("entity_id"), POLICY_READ)
            if any(key in item and not isinstance(item[key], (float, int)) for key in ("above", "below")):
                raise ValueError("Enter a numeric threshold.")
        elif kind == "sun":
            fields(item, common | {"event", "offset"})
        elif kind == "time_pattern":
            fields(item, common | {"hours", "minutes", "seconds"})
        else:
            raise ValueError("This trigger requires a controller administrator.")


def check_actions(user, items):
    for item in blocks(items):
        if not isinstance(item, dict):
            raise ValueError("Choose a device action.")
        if "delay" in item:
            fields(item, {"delay", "alias", "enabled"})
        elif "if" in item:
            fields(item, {"if", "then", "else", "alias", "enabled"})
            check_conditions(user, item["if"])
            check_actions(user, item.get("then"))
            check_actions(user, item.get("else", []))
        elif "choose" in item:
            fields(item, {"choose", "default", "alias", "enabled"})
            for choice in blocks(item["choose"]):
                fields(choice, {"conditions", "sequence", "alias"})
                check_conditions(user, choice.get("conditions"))
                check_actions(user, choice.get("sequence"))
            check_actions(user, item.get("default", []))
        elif "sequence" in item or "parallel" in item:
            key = "sequence" if "sequence" in item else "parallel"
            fields(item, {key, "alias", "enabled"})
            check_actions(user, item[key])
        elif "repeat" in item:
            fields(item, {"repeat", "alias", "enabled"})
            repeat = fields(item["repeat"], {"count", "sequence"})
            count = repeat.get("count")
            if type(count) is not int or not 1 <= count <= 20:
                raise ValueError("Choose a fixed repeat count from 1 to 20.")
            check_actions(user, repeat.get("sequence"))
        elif "wait_for_trigger" in item:
            fields(item, {"wait_for_trigger", "timeout", "continue_on_timeout", "alias", "enabled"})
            check_triggers(user, item["wait_for_trigger"])
        elif "stop" in item:
            fields(item, {"stop", "error", "alias", "enabled"})
        elif "condition" in item:
            check_conditions(user, [item])
        else:
            fields(item, {"action", "service", "target", "data", "alias", "enabled", "continue_on_error"})
            name = item.get("action", item.get("service", ""))
            if "action" in item and "service" in item or not isinstance(name, str):
                raise ValueError("Choose one device action.")
            if name == _NOTIFY:
                if "target" in item:
                    raise ValueError("Rule notifications go only to your account.")
                data = fields(item.get("data"), {"title", "message"})
                if any(not isinstance(data.get(key), str) or not 1 <= len(data[key].strip()) <= limit
                       for key, limit in (("title", 100), ("message", 600))):
                    raise ValueError("Enter a notification title and message.")
                continue
            domain, _, action = name.partition(".")
            if action not in _SERVICES.get(domain, set()):
                raise ValueError("This action requires a controller administrator.")
            target = fields(item.get("target"), {"entity_id"})
            targets(user, target.get("entity_id"), POLICY_CONTROL, domain)
            data = fields(item.get("data", {}), _PARAMETERS.get(name, set()))
            for key, value in data.items():
                if isinstance(value, (list, dict)) and not (
                    key == "rgb_color" and isinstance(value, list) and len(value) == 3
                    and all(type(color) is int and 0 <= color <= 255 for color in value)
                ):
                    raise ValueError("Invalid device action value.")


def check_rule(user, config):
    fields(config, {"alias", "description", "trigger", "triggers", "condition", "conditions", "action", "actions", "mode", "max", "max_exceeded"})
    literal(config)
    name = config.get("alias", "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 160:
        raise ValueError("Give the automation a name.")
    sections = []
    for key in ("trigger", "condition", "action"):
        if key in config and key + "s" in config:
            raise ValueError("Each automation section must appear once.")
        sections.append(blocks(config.get(key + "s", config.get(key, []))))
    triggers, conditions, actions = sections
    if not actions:
        raise ValueError("Choose what should happen.")
    check_triggers(user, triggers)
    check_conditions(user, conditions)
    check_actions(user, actions)
    return sections


def owner_notifications(actions):
    """Use the requesting account as the recipient of each notification."""
    transformed = []
    for item in actions:
        item = dict(item)
        for key in ("then", "else", "default", "sequence", "parallel"):
            if key in item:
                item[key] = owner_notifications(item[key])
        if "repeat" in item:
            item["repeat"] = {**item["repeat"], "sequence": owner_notifications(item["repeat"]["sequence"])}
        if "choose" in item:
            item["choose"] = [
                {**choice, "sequence": owner_notifications(choice["sequence"])}
                for choice in item["choose"]
            ]
        if item.get("action", item.get("service")) == _NOTIFY:
            item.pop("service", None)
            item["action"] = _NOTIFY_OWNER
        transformed.append(item)
    return transformed


async def unload(runner):
    await (getattr(runner, "async_unload", None) or runner.async_stop)()


class ClassicRules:
    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, 1, "homzia.classic_automations", private=True, atomic_writes=True)
        self.lock = asyncio.Lock()
        self.data = {}
        self.active = {}

    async def initialize(self):
        self.data = await self.store.async_load() or {}

        async def notify_owner(call):
            owner = call.context.user_id
            user = await self.hass.auth.async_get_user(owner) if owner else None
            if not user or not user.is_active:
                raise HomeAssistantError("A signed-in notification recipient is required.")
            from .classic_push import relay

            status, _ = await relay(self.hass, {
                "operation": "notify", "userId": user.id,
                "registration": {"title": call.data["title"], "body": call.data["message"]},
            })
            if status != 200:
                raise HomeAssistantError("AmyDex could not send this notification.")

        self.hass.services.async_register(
            _DOMAIN, "notify_rule_owner", notify_owner,
            schema=vol.Schema({
                vol.Required("title"): vol.All(str, str.strip, vol.Length(min=1, max=100)),
                vol.Required("message"): vol.All(str, str.strip, vol.Length(min=1, max=600)),
            }),
        )
        if self.hass.is_running:
            await self.restore()
        else:
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self.restore)

    async def restore(self, _event=None):
        async with self.lock:
            for owner, rules in self.data.items():
                user = await self.hass.auth.async_get_user(owner)
                if not user or not user.is_active:
                    continue
                for identifier, record in rules.items():
                    key = (owner, identifier)
                    if key in self.active:
                        continue
                    try:
                        runner, detach = await self.prepare(user, identifier, record)
                    except (*_VALIDATION_ERRORS, ValueError, HomeAssistantError):
                        _LOGGER.warning("Classic automation %s could not start", identifier)
                        continue
                    self.active[key] = (runner, detach)

    async def prepare(self, user, identifier, record):
        config = record["config"]
        triggers, conditions, actions = check_rule(user, config)
        validated = await trigger.async_validate_trigger_config(self.hass, cv.TRIGGER_SCHEMA(triggers))
        prefix = [{"condition": "and", "conditions": conditions}] if conditions else []
        sequence = await script.async_validate_actions_config(self.hass, cv.SCRIPT_SCHEMA([*prefix, *owner_notifications(actions)]))
        mode = config.get("mode", "single")
        limit = config.get("max", 5)
        if mode not in ("single", "restart", "queued", "parallel") or type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("Choose a run mode and a maximum of 1 to 10 runs.")
        runner = script.Script(self.hass, sequence, config["alias"], _DOMAIN, script_mode=mode, max_runs=limit)
        key = (user.id, identifier)

        async def execute(_variables, context=None):
            owner = await self.hass.auth.async_get_user(key[0])
            if not owner or not owner.is_active or self.active.get(key, (None,))[0] is not runner:
                return
            try:
                check_rule(owner, config)
            except ValueError:
                _LOGGER.warning("Classic automation %s lost permission to run", identifier)
                return
            await runner.async_run(
                context=Context(user_id=owner.id, parent_id=context.id if context else None)
            )

        detach = None
        if record["enabled"] and validated:
            def log(level, message, **kwargs):
                _LOGGER.log(level, "Classic automation %s: %s", identifier, message, **kwargs)

            try:
                detach = await trigger.async_initialize_triggers(
                    self.hass, validated, execute, _DOMAIN, config["alias"], log
                )
                if detach is None:
                    raise ValueError("The controller could not start these triggers.")
            except BaseException:
                await unload(runner)
                raise
        return runner, detach

    async def replace(self, user, identifier, record):
        key = (user.id, identifier)
        prepared = await self.prepare(user, identifier, record) if record else None
        account = dict(self.data.get(user.id, {}))
        if record:
            account[identifier] = record
        else:
            account.pop(identifier, None)
        data = {**self.data, user.id: account}
        try:
            await self.store.async_save(data)
        except BaseException:
            if prepared:
                if prepared[1]:
                    prepared[1]()
                await unload(prepared[0])
            raise
        self.data = data
        previous = self.active.pop(key, None)
        if previous:
            if previous[1]:
                previous[1]()
            await unload(previous[0])
        if prepared:
            self.active[key] = prepared


class ClassicRulesView(HomeAssistantView):
    url = "/api/homzia/classic/automations"
    extra_urls = [url + "/{identifier}"]
    name = "homzia:classic_automations"
    requires_auth = True

    def __init__(self, runtime):
        self.runtime = runtime

    def user(self, request, identifier):
        user = request[KEY_HASS_USER]
        if not user.is_active:
            raise web.HTTPUnauthorized()
        if identifier is not None and not _RULE.fullmatch(identifier):
            raise web.HTTPBadRequest()
        return user

    async def get(self, request, identifier=None):
        user = self.user(request, identifier)
        rules = self.runtime.data.get(user.id, {})
        if identifier is not None:
            if identifier not in rules:
                raise web.HTTPNotFound()
            return self.json(rules[identifier]["config"])
        return self.json({"rules": [
            {"id": key, "name": record["config"]["alias"], "enabled": record["enabled"]}
            for key, record in rules.items()
        ]})

    async def change(self, request, identifier, operation):
        user = self.user(request, identifier)
        if identifier is None:
            raise web.HTTPBadRequest()
        if request.content_length is not None and request.content_length > 65536:
            raise web.HTTPRequestEntityTooLarge(max_size=65536, actual_size=request.content_length)
        body = None
        if operation != "delete":
            try:
                raw = await request.read()
                if len(raw) > 65536:
                    raise web.HTTPRequestEntityTooLarge(max_size=65536, actual_size=len(raw))
                body = await request.json()
            except (ValueError, RecursionError):
                raise web.HTTPBadRequest() from None
        async with self.runtime.lock:
            rules = self.runtime.data.get(user.id, {})
            old = rules.get(identifier)
            if old is None and operation != "save":
                raise web.HTTPNotFound()
            if old is None and len(rules) >= 50:
                return self.json({"message": "You can save up to 50 automations."}, status_code=400)
            try:
                if operation == "save":
                    record = {"config": body, "enabled": old["enabled"] if old else True}
                elif operation == "toggle":
                    fields(body, {"enabled"})
                    if type(body.get("enabled")) is not bool:
                        raise ValueError("Choose whether this automation is enabled.")
                    record = {**old, "enabled": body["enabled"]}
                else:
                    record = None
                await self.runtime.replace(user, identifier, record)
            except _VALIDATION_ERRORS:
                return self.json({"message": "The controller could not validate these rule settings."}, status_code=400)
            except ValueError as error:
                return self.json({"message": str(error)}, status_code=400)
        return self.json({"result": "ok"})

    async def post(self, request, identifier=None):
        return await self.change(request, identifier, "save")

    async def put(self, request, identifier=None):
        return await self.change(request, identifier, "toggle")

    async def delete(self, request, identifier=None):
        return await self.change(request, identifier, "delete")


class ClassicNativeRulesView(HomeAssistantView):
    """Manage only existing Classic-created native automations."""

    url = "/api/homzia/classic/native-automations/{identifier}"
    name = "homzia:classic_native_automations"
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass
        self.lock = asyncio.Lock()

    def _user(self, request, identifier):
        from homeassistant.helpers import entity_registry

        user = request[KEY_HASS_USER]
        if not user.is_active:
            raise web.HTTPUnauthorized()
        if not _RULE.fullmatch(identifier):
            raise web.HTTPNotFound()
        registry = entity_registry.async_get(self.hass)
        entity = registry.async_get_entity_id("automation", "automation", identifier)
        if not entity or not user.permissions.check_entity(entity, POLICY_CONTROL):
            raise web.HTTPForbidden()
        return user

    def _config(self, user, row):
        config = {key: value for key, value in row.items() if key not in ("id", "initial_state")}
        check_rule(user, config)
        return config

    async def _read(self, identifier):
        from homeassistant.util.yaml import load_yaml

        path = self.hass.config.path("automations.yaml")
        rows = await self.hass.async_add_executor_job(load_yaml, path)
        if not isinstance(rows, list):
            raise ValueError("Could not read the controller automation file.")
        matches = [(index, row) for index, row in enumerate(rows) if isinstance(row, dict) and row.get("id") == identifier]
        if len(matches) != 1:
            raise web.HTTPNotFound()
        index, row = matches[0]
        return path, rows, index, row

    async def get(self, request, identifier):
        user = self._user(request, identifier)
        async with self.lock:
            try:
                _, _, _, row = await self._read(identifier)
                return self.json(self._config(user, row))
            except ValueError as error:
                return self.json({"message": str(error)}, status_code=400)

    async def change(self, request, identifier, delete=False):
        from homeassistant.components.automation.config import async_validate_config_item
        from homeassistant.helpers import entity_registry
        from homeassistant.util.file import write_utf8_file_atomic
        from homeassistant.util.yaml import dump, load_yaml

        user = self._user(request, identifier)
        body = None
        if not delete:
            if request.content_length is not None and request.content_length > 65536:
                raise web.HTTPBadRequest()
            try:
                if len(await request.read()) > 65536:
                    raise web.HTTPBadRequest()
                body = await request.json()
            except (ValueError, RecursionError):
                raise web.HTTPBadRequest() from None

        async with self.lock:
            try:
                path, rows, index, row = await self._read(identifier)
                self._config(user, row)
                updated = list(rows)
                if delete:
                    updated.pop(index)
                else:
                    _, _, actions = check_rule(user, body)
                    # Native rules do not have the account-bound notification context.
                    if owner_notifications(actions) != actions:
                        raise ValueError("Use a new personal automation for account notifications.")
                    replacement = {"id": identifier, **body}
                    if "initial_state" in row:
                        replacement["initial_state"] = row["initial_state"]
                    await async_validate_config_item(self.hass, identifier, replacement)
                    updated[index] = replacement

                def write_if_current(expected, new):
                    if load_yaml(path) != expected:
                        raise ValueError("The controller automations changed. Refresh and try again.")
                    write_utf8_file_atomic(path, dump(new))

                await self.hass.async_add_executor_job(write_if_current, rows, updated)
                try:
                    # The integration performs this scoped, validated configuration operation.
                    # The native reload service itself is restricted to controller administrators.
                    await self.hass.services.async_call(
                        "automation", "reload", {}, blocking=True,
                    )
                except Exception:
                    await self.hass.async_add_executor_job(write_if_current, updated, rows)
                    await self.hass.services.async_call("automation", "reload", {}, blocking=True)
                    raise
                if delete:
                    registry = entity_registry.async_get(self.hass)
                    entity = registry.async_get_entity_id("automation", "automation", identifier)
                    if entity:
                        registry.async_remove(entity)
            except (*_VALIDATION_ERRORS, HomeAssistantError):
                return self.json({"message": "The controller could not validate or reload these rule settings."}, status_code=400)
            except ValueError as error:
                return self.json({"message": str(error)}, status_code=400)
        return self.json({"result": "ok"})

    async def post(self, request, identifier):
        return await self.change(request, identifier)

    async def delete(self, request, identifier):
        return await self.change(request, identifier, delete=True)
