"""Controller execution for private app automations and schedules."""
import asyncio
import copy
from datetime import datetime, timedelta
import json
import logging
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import web

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.const import EVENT_STATE_CHANGED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, callback
from homeassistant.helpers import instance_id
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)
OPERATORS = {"==", "!=", ">", ">=", "<", "<=", "contains"}


def clock(value):
    parsed = datetime.strptime(value, "%H:%M")
    return parsed.hour * 60 + parsed.minute


def zone(value, fallback):
    return ZoneInfo(value or fallback)


def compare(actual, operator, expected):
    if actual is None:
        return False
    actual = json.dumps(actual) if isinstance(actual, bool) else str(actual)
    expected = str(expected)
    if operator == "==":
        return actual == expected
    if operator == "!=":
        return actual != expected
    if operator == "contains":
        return expected.lower() in actual.lower()
    try:
        a, b = float(actual), float(expected)
        return {">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}[operator]
    except (TypeError, ValueError, KeyError):
        return False


def validate_rule(rule, kind, timezone):
    """Validate app JSON before accepting it into controller storage."""
    if not isinstance(rule.get("name"), str) or not rule["name"].strip():
        raise ValueError("Give the rule a name")
    actions = rule.get("actions")
    if not isinstance(actions, list) or not 1 <= len(actions) <= 200:
        raise ValueError("Add between 1 and 200 actions")

    def action(item, depth=0):
        if not isinstance(item, dict) or depth > 10:
            raise ValueError("Invalid action")
        type_ = item.get("type")
        if type_ == "device":
            action(item["action"], depth + 1)
        elif type_ == "delay":
            if not 0 <= int(item["delayMs"]) <= 86400000:
                raise ValueError("Delay must be between zero and 24 hours")
        elif type_ == "notification":
            if not str(item.get("message", "")).strip():
                raise ValueError("Notification message is empty")
        elif type_ is None:
            if not all(isinstance(item.get(key), str) and item[key] for key in ("entityId", "domain", "service")):
                raise ValueError("Choose a device and action")
            if item.get("serviceData") is not None and not isinstance(item["serviceData"], dict):
                raise ValueError("Invalid service data")
        else:
            raise ValueError("Unsupported action")

    for item in actions:
        action(item)

    def temporal(item):
        zone(item.get("timeZone"), timezone)
        for key in ("time", "after", "before"):
            if item.get(key):
                clock(item[key])
        days = item.get("days", item.get("repeatDays", []))
        if not isinstance(days, list) or any(day not in range(1, 8) for day in days):
            raise ValueError("Invalid repeat days")
        if abs(int(item.get("offsetMinutes", 0))) > 1440:
            raise ValueError("Sun offset must be within 24 hours")

    def condition(item, depth=0):
        if item is None:
            return
        if not isinstance(item, dict) or depth > 10:
            raise ValueError("Invalid condition")
        type_ = item.get("type")
        if type_ in ("and", "or"):
            for child in item["children"]:
                condition(child, depth + 1)
        elif type_ == "not":
            condition(item["child"], depth + 1)
        elif type_ == "time_window":
            temporal(item)
        elif type_ == "state":
            if item.get("operator") not in OPERATORS or not item.get("entityId"):
                raise ValueError("Invalid state condition")
        else:
            raise ValueError("Unsupported condition")

    if kind == "schedules":
        temporal(rule)
        if rule.get("triggerType", "time") not in ("time", "sunrise", "sunset"):
            raise ValueError("Unsupported schedule trigger")
        if rule.get("triggerType", "time") == "time":
            clock(rule["time"])
        if rule.get("date"):
            datetime.fromisoformat(rule["date"])
    else:
        triggers = rule.get("triggers")
        if not isinstance(triggers, list) or not 1 <= len(triggers) <= 50:
            raise ValueError("Choose at least one trigger")
        for trigger in triggers:
            type_ = trigger.get("type")
            if type_ in ("time", "sun"):
                temporal(trigger)
                if type_ == "time":
                    clock(trigger["time"])
                elif trigger.get("event") not in ("sunrise", "sunset"):
                    raise ValueError("Choose sunrise or sunset")
            elif type_ == "entity_state":
                if not trigger.get("entityId") or trigger.get("operator", "==") not in OPERATORS:
                    raise ValueError("Invalid entity trigger")
                if not 0 <= int(trigger.get("debounceMs", 1500)) <= 86400000:
                    raise ValueError("Invalid debounce")
            elif type_ != "manual":
                raise ValueError("Unsupported trigger")
        condition(rule.get("condition"))
        if any(not 0 <= int(rule.get(key, 0)) <= 86400000 for key in ("cooldownMs", "loopGuardMs")):
            raise ValueError("Invalid cooldown")


class AppRuntime:
    def __init__(self, hass, store):
        self.hass, self.store = hass, store
        self.controller_id = None
        self.stopping = False
        self.running = {}
        self.manual_runs = set()
        self.run_ids = {}
        self.last_fired = {}
        self.debounce = {}
        self.unsubscribers = []

    async def start(self):
        self.controller_id = await instance_id.async_get(self.hass)
        await self.store.load()
        for uid, path, rule in list(self.rules(include_manual=True)):
            if rule.get("executionStatus") == "running":
                await self.save_status(uid, path, {"executionStatus": "interrupted", "lastError": "Controller restarted during execution."})
        self.unsubscribers = [
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self.state_changed),
            self.hass.bus.async_listen("homzia_app_data_changed", self.data_changed),
            async_track_time_interval(self.hass, self.tick, timedelta(seconds=10)),
        ]
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.stop)

    @callback
    def data_changed(self, event):
        for (uid, path), task in list(self.running.items()):
            rule = self.store.data.get("users", {}).get(uid, {}).get("documents", {}).get(path)
            if rule is None or ((uid, path) not in self.manual_runs and not rule.get("isEnabled", True) and rule.get("executionStatus") == "running"):
                task.cancel()

    @callback
    def stop(self, event):
        self.stopping = True
        for unsub in self.unsubscribers:
            unsub()
        for task in (*self.running.values(), *self.debounce.values()):
            task.cancel()

    def rules(self, include_manual=False):
        for uid, account in (self.store.data or {}).get("users", {}).items():
            for path, rule in account["documents"].items():
                parts = path.split("/")
                if len(parts) == 6 and parts[:4] == ["users", uid, "haDevices", self.controller_id] and parts[4] in ("automations", "schedules"):
                    yield uid, path, rule
                elif include_manual and len(parts) == 8 and parts[:4] == ["users", uid, "haDevices", self.controller_id] and parts[4:7] in (["appData", "customScenes", "items"], ["appData", "customButtons", "items"], ["appData", "customAVRemotes", "items"], ["appData", "customACRemotes", "items"]):
                    yield uid, path, rule

    def allowed_day(self, item, now):
        local = now.astimezone(zone(item.get("timeZone"), self.hass.config.time_zone))
        if item.get("date") and local.date().isoformat() != item["date"][:10]:
            return False
        days = item.get("days", item.get("repeatDays", []))
        return not days or local.isoweekday() in days

    def due(self, item, now, type_):
        if not self.allowed_day(item, now):
            return False
        local = now.astimezone(zone(item.get("timeZone"), self.hass.config.time_zone))
        if type_ == "time":
            return clock(item["time"]) == local.hour * 60 + local.minute
        event = item.get("event", type_)
        for delta in (-1, 0, 1):
            date = dt_util.as_local(now).date() + timedelta(days=delta)
            point = get_astral_event_date(self.hass, event, date)
            if point is not None:
                point += timedelta(minutes=item.get("offsetMinutes", 0))
                if point.replace(second=0, microsecond=0) == now.replace(second=0, microsecond=0):
                    return True
        return False

    async def tick(self, now):
        if not self.hass.is_running:
            return
        for uid, path, rule in list(self.rules()):
            if not rule.get("isEnabled", True):
                continue
            try:
                triggers = [rule] if "/schedules/" in path else rule["triggers"]
                for index, trigger in enumerate(triggers):
                    type_ = trigger.get("triggerType", trigger.get("type", "time"))
                    if type_ in ("time", "sun", "sunrise", "sunset") and self.due(trigger, now, type_):
                        local = now.astimezone(zone(trigger.get("timeZone"), self.hass.config.time_zone))
                        key = f"{local:%Y-%m-%dT%H:%M}"
                        self.launch(uid, path, key)
            except (ValueError, KeyError, TypeError):
                _LOGGER.exception("Invalid saved rule %s", path)

    @callback
    def state_changed(self, event):
        if not self.hass.is_running:
            return
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if new is None:
            return
        for uid, path, rule in self.rules():
            if not rule.get("isEnabled", True) or "/automations/" not in path:
                continue
            for index, trigger in enumerate(rule.get("triggers", [])):
                if trigger.get("type") != "entity_state" or trigger.get("entityId") != new.entity_id:
                    continue
                attribute = trigger.get("attribute")
                actual = new.attributes.get(attribute) if attribute else new.state
                before = old.attributes.get(attribute) if old and attribute else old.state if old else None
                if actual == before:
                    continue
                key = (uid, path, index)
                if pending := self.debounce.pop(key, None):
                    pending.cancel()
                if trigger.get("from") and (old is None or old.state != trigger["from"]):
                    continue
                if trigger.get("to") and new.state != trigger["to"]:
                    continue
                if (attribute or trigger.get("value")) and not compare(actual, trigger.get("operator", "=="), trigger.get("value", trigger.get("to", ""))):
                    continue
                async def fire(uid=uid, path=path, key=key, trigger=trigger):
                    try:
                        await asyncio.sleep(trigger.get("debounceMs", 1500) / 1000)
                        rule = self.store.data.get("users", {}).get(uid, {}).get("documents", {}).get(path, {})
                        triggers = rule.get("triggers", [])
                        if key[2] < len(triggers) and triggers[key[2]] == trigger:
                            self.launch(uid, path, None)
                    finally:
                        if self.debounce.get(key) is asyncio.current_task():
                            self.debounce.pop(key, None)
                self.debounce[key] = self.hass.async_create_background_task(fire(), "Homzia state debounce")

    def condition(self, item, now):
        if item is None:
            return True
        type_ = item["type"]
        if type_ == "and":
            return all(self.condition(child, now) for child in item["children"])
        if type_ == "or":
            return any(self.condition(child, now) for child in item["children"])
        if type_ == "not":
            return not self.condition(item["child"], now)
        if type_ == "state":
            state = self.hass.states.get(item["entityId"])
            actual = state.attributes.get(item["attribute"]) if state and item.get("attribute") else state.state if state else None
            return compare(actual, item["operator"], item["value"])
        if type_ == "time_window":
            if not self.allowed_day(item, now):
                return False
            local = now.astimezone(zone(item.get("timeZone"), self.hass.config.time_zone))
            minute = local.hour * 60 + local.minute
            after, before = item.get("after"), item.get("before")
            if after and before and clock(after) > clock(before):
                return minute >= clock(after) or minute <= clock(before)
            return (not after or minute >= clock(after)) and (not before or minute <= clock(before))
        return False

    def launch(self, uid, path, occurrence, manual=False, command=None):
        key = (uid, path)
        if key in self.running:
            return None
        self.run_ids[key] = uuid4().hex
        task = self.hass.async_create_background_task(self.run(uid, path, occurrence, manual, command), "Homzia controller rule")
        self.running[key] = task
        if manual:
            self.manual_runs.add(key)
        def finished(_):
            self.running.pop(key, None)
            self.manual_runs.discard(key)
        task.add_done_callback(finished)
        return task

    async def save_status(self, uid, path, values, notification=None):
        async with self.store.lock:
            data = await self.store.load()
            account = data["users"].get(uid)
            if account is None or path not in account["documents"]:
                return
            if execution_id := self.run_ids.get((uid, path)):
                values = {**values, "executionId": execution_id}
            account["documents"][path].update(values)
            if notification:
                account["documents"][f"users/{uid}/pushNotifications/{uuid4().hex}"] = notification
            account["revision"] += 1
            await self.store.store.async_save(data)
            self.hass.bus.async_fire("homzia_app_data_changed", {"user_id": uid, "revision": account["revision"]})

    async def run(self, uid, path, occurrence, manual, command=None):
        account = (await self.store.load())["users"].get(uid, {})
        current = account.get("documents", {}).get(path)
        if not current or (not manual and not current.get("isEnabled", True)):
            return
        rule = copy.deepcopy(current)
        parts = path.split("/")
        if len(parts) == 8 and parts[5] in {"customAVRemotes", "customACRemotes"}:
            override = rule.get("buttonOverrides", {}).get(command)
            if override and rule.get("irOutput"):
                override["irOutput"] = rule["irOutput"]
            rule["actions"] = [override] if override else []
        now = dt_util.utcnow()
        if occurrence and rule.get("lastTriggerKey") == occurrence:
            return
        cooldown = max(rule.get("cooldownMs", 0), rule.get("loopGuardMs", 0)) / 1000
        last = self.last_fired.get((uid, path))
        if last is None and rule.get("lastExecutedAt"):
            value = rule["lastExecutedAt"]
            value = value.get("__timestamp") if isinstance(value, dict) else value
            last = dt_util.parse_datetime(value)
        if last and last.tzinfo is None:
            last = last.replace(tzinfo=zone(None, self.hass.config.time_zone))
        if last and (now - last).total_seconds() < cooldown:
            if manual:
                await self.save_status(uid, path, {"executionStatus": "skipped", "lastError": "The automation is in its cooldown period."})
            return
        try:
            if len(parts) == 6:
                validate_rule(rule, parts[4], self.hass.config.time_zone)
            else:
                validate_rule({**rule, "time": "00:00", "triggerType": "time", "date": None}, "schedules", self.hass.config.time_zone)
            user = await self.hass.auth.async_get_user(uid)
            if user is None or not user.is_active:
                raise ValueError("Rule owner is inactive")
            def check_reads(item):
                if isinstance(item, dict):
                    if item.get("type") in ("state", "entity_state") and not user.permissions.check_entity(item["entityId"], POLICY_READ):
                        raise ValueError("Rule references an entity the owner cannot read")
                    for value in item.values():
                        check_reads(value)
                elif isinstance(item, list):
                    for value in item:
                        check_reads(value)
            check_reads(rule.get("condition"))
            check_reads(rule.get("triggers"))
            if not self.condition(rule.get("condition"), now):
                if manual:
                    await self.save_status(uid, path, {"executionStatus": "skipped", "lastError": "The automation conditions are not met."})
                return
            self.last_fired[(uid, path)] = now
            stamp = now.isoformat()
            await self.save_status(uid, path, {"executionStatus": "running", "lastExecutedAt": stamp,
                **({"lastTriggerKey": occurrence} if occurrence else {}), "lastError": None})
            context = Context(user_id=uid)
            for action in rule["actions"]:
                latest = (self.store.data or {}).get("users", {}).get(uid, {}).get("documents", {}).get(path)
                if latest is None or (not manual and not latest.get("isEnabled", True)):
                    await self.save_status(uid, path, {"executionStatus": "cancelled"})
                    return
                await self.action(uid, path, action, user, context)
            values = {"executionStatus": "completed", "lastCloudAttemptAt": stamp, "lastCloudOk": True, "lastCloudError": None}
            if "/schedules/" in path and rule.get("date") and not manual:
                values["isEnabled"] = False
            await self.save_status(uid, path, values)
        except asyncio.CancelledError:
            await self.save_status(uid, path, {"executionStatus": "interrupted" if self.stopping else "cancelled", "lastError": "Controller stopped during execution." if self.stopping else None})
            raise
        except Exception as error:
            _LOGGER.exception("Homzia rule failed: %s", path)
            await self.save_status(uid, path, {"executionStatus": "failed", "lastError": str(error), "lastCloudAttemptAt": now.isoformat(), "lastCloudOk": False, "lastCloudError": str(error)})

    async def action(self, uid, path, action, user, context, depth=0):
        if depth > 10:
            raise ValueError("Custom button recursion limit")
        current_user = await self.hass.auth.async_get_user(uid)
        if current_user is None or not current_user.is_active:
            raise ValueError("Rule owner is inactive")
        user = current_user
        type_ = action.get("type")
        if type_ == "delay":
            await asyncio.sleep(action["delayMs"] / 1000)
            return
        if type_ == "notification":
            await self.save_status(uid, path, {}, {"title": action.get("title") or "Homzia Lite", "message": action["message"], "createdAt": {"__timestamp": dt_util.utcnow().isoformat()}})
            return
        if type_ == "device":
            return await self.action(uid, path, action["action"], user, context, depth + 1)
        entity, domain, service = action["entityId"], action["domain"], action["service"]
        # App layout IDs are references into this owner's controller documents.
        if entity.startswith("scene.custom_"):
            entity, domain = entity.removeprefix("scene.custom_"), "custom_scene"
        elif entity.startswith("widget.custom_button."):
            entity, domain = entity.removeprefix("widget.custom_button."), "custom_button"
        elif entity.startswith("automation.app_"):
            target = rule_path(uid, self.controller_id, "automations", entity.removeprefix("automation.app_"))
            if target not in self.store.data["users"][uid]["documents"]:
                raise ValueError("The linked automation does not exist")
            if service not in {"turn_on", "turn_off"}:
                raise ValueError("Choose whether to enable or disable the automation")
            await self.save_status(uid, target, {"isEnabled": service == "turn_on"})
            return
        elif entity.startswith(("widget.custom_remote.", "widget.custom_climate.")):
            kind = "remotes" if entity.startswith("widget.custom_remote.") else "climates"
            ident = entity.split(".", 2)[2]
            target = rule_path(uid, self.controller_id, kind, ident)
            document = self.store.data["users"][uid]["documents"].get(target, {})
            command = (action.get("serviceData") or {}).get("command")
            override = copy.deepcopy(document.get("buttonOverrides", {}).get(command))
            if not override:
                raise ValueError("The linked remote button is not configured")
            if document.get("irOutput"):
                override["irOutput"] = document["irOutput"]
            await self.action(uid, path, override, user, context, depth + 1)
            return
        if domain in {"custom_scene", "custom_button"} or entity.startswith("custom_button."):
            prefix = "/".join(path.split("/")[:4])
            collection = "customScenes" if domain == "custom_scene" else "customButtons"
            ident = entity.removeprefix("custom_button.") if collection == "customButtons" else entity.removeprefix("custom_scene.")
            if not ident or "/" in ident:
                raise ValueError("Invalid saved action reference")
            document = self.store.data["users"][uid]["documents"].get(f"{prefix}/appData/{collection}/items/{ident}")
            if document is None or not document.get("actions"):
                raise ValueError("The linked scene or button has no saved actions")
            for child in document["actions"]:
                await self.action(uid, path, child, user, context, depth + 1)
            return
        if domain in {"local_automation", "app_automation"}:
            target = rule_path(uid, self.controller_id, "automations", entity)
            task = self.launch(uid, target, None, manual=True)
            if task is None:
                raise ValueError("The linked automation is already running")
            await task
            result = self.store.data["users"][uid]["documents"].get(target, {})
            if result.get("executionStatus") != "completed":
                raise ValueError(result.get("lastError") or "The linked automation did not run")
            return
        if domain == "ir_code":
            metadata=action.get('serviceData') or {}
            if metadata.get('ir_file_id'):
                action={**action,'irFileId':metadata['ir_file_id'],'irCodeId':metadata.get('ir_code_id'),'irCodeName':metadata.get('ir_code_name')}
            if action.get("irFileId") or action.get("irOutput"):
                from .ir import send_ir
                await send_ir(self.hass, self.store, uid, self.controller_id, action, user, context)
                return
            remote, command = action.get("remoteEntityId"), action.get("irCode")
            if not isinstance(remote, str) or not remote.startswith("remote.") or not isinstance(command, str) or not command:
                raise ValueError("Choose an IR transmitter and a saved command in Custom remotes")
            if not user.permissions.check_entity(remote, POLICY_CONTROL):
                raise ValueError("Not allowed to use this IR transmitter")
            format_ = action.get("irFormat", "learned")
            if format_ in {"broadlink", "base64", "b64"} and not command.startswith("b64:"):
                command = "b64:" + command
            elif format_ not in {"learned", "command", "broadlink", "base64", "b64"} and not command.startswith("b64:"):
                raise ValueError("Learn this IR command using the transmitter integration before linking it")
            data = {"entity_id": remote, "command": command}
            if action.get("irDevice"):
                data["device"] = action["irDevice"]
            await self.hass.services.async_call("remote", "send_command", data, blocking=True, context=context)
            return
        if not user.permissions.check_entity(entity, POLICY_CONTROL):
            raise ValueError(f"Not allowed to control {entity}")
        data = dict(action.get("serviceData") or {})
        targets = data.get("entity_id", entity)
        targets = [targets] if isinstance(targets, str) else targets
        if not isinstance(targets, list) or any(not user.permissions.check_entity(target, POLICY_CONTROL) for target in targets):
            raise ValueError("Action targets are not permitted")
        if not user.is_admin and any(key in data for key in ("area_id", "device_id", "floor_id", "label_id")):
            raise ValueError("Use explicit entity targets")
        data["entity_id"] = targets
        if not self.hass.services.has_service(domain, service):
            raise ValueError(f"Action {domain}.{service} is unavailable")
        if domain == "av_system":
            # A/V services use a scalar system ID; validate all targets above first.
            for target in targets:
                await self.hass.services.async_call(domain, service, {**data, "entity_id": target}, blocking=True, context=context)
            return
        if domain == "media_player" and service.startswith("media_") and "volume_level" in data:
            volume = data.pop("volume_level")
            await self.hass.services.async_call(domain, "volume_set", {"entity_id": targets, "volume_level": volume}, blocking=True, context=context)
        await self.hass.services.async_call(domain, service, data, blocking=True, context=context)


def validate_remote(document):
    name = document.get("name")
    mappings = document.get("buttonOverrides")
    if not isinstance(name, str) or not name.strip() or len(name) > 100 or not isinstance(mappings, dict) or len(mappings) > 200:
        raise ValueError("Give the remote a name and valid button mappings")
    buttons = document.get("buttons")
    if buttons is not None:
        if not isinstance(buttons, list) or not 1 <= len(buttons) <= 100:
            raise ValueError("Add between 1 and 100 remote buttons")
        seen = set()
        for button in buttons:
            if not isinstance(button, dict) or not isinstance(button.get("id"), str) or not 1 <= len(button["id"]) <= 80 or button["id"] in seen or not isinstance(button.get("label"), str) or not 1 <= len(button["label"]) <= 50:
                raise ValueError("Remote buttons need unique IDs and names")
            seen.add(button["id"])
            for key, lower, upper in (("row",0,99),("column",0,11),("span",1,12)):
                if type(button.get(key)) is not int or not lower <= button[key] <= upper:
                    raise ValueError("Invalid remote button position")
            if button["column"] + button["span"] > 12:
                raise ValueError("Remote button extends past the grid")
    output = document.get("irOutput")
    if output is not None and (not isinstance(output, dict) or output.get("type") not in {"entity", "usb", "globalcache"} or not isinstance(output.get("id"), str) or len(output["id"]) > 120):
        raise ValueError("Choose a valid IR output")
    for command, action in mappings.items():
        if not isinstance(command, str) or not 1 <= len(command) <= 80 or not isinstance(action, dict):
            raise ValueError("Invalid remote button")
        if action.get("irFileId") and (not output or not output.get("id") or not isinstance(action["irFileId"], str) or "/" in action["irFileId"] or not isinstance(action.get("irCodeName"), str)):
            raise ValueError("Choose a saved IR code and a transmitter output")
        validate_rule({"name": name, "actions": [action], "time": "00:00"}, "schedules", "UTC")
        if action.get("domain") == "ir_code" and not action.get("irFileId") and (not isinstance(action.get("remoteEntityId"), str) or not action["remoteEntityId"].startswith("remote.") or not isinstance(action.get("irCode"), str) or not action["irCode"]):
            raise ValueError("Choose an IR transmitter and a saved command")


def rule_path(uid, controller_id, kind, ident):
    if not isinstance(ident, str) or not ident or "/" in ident or ident in {".", ".."}:
        raise ValueError("Choose a valid saved action")
    prefix = f"users/{uid}/haDevices/{controller_id}"
    if kind in {"automations", "schedules"}:
        return f"{prefix}/{kind}/{ident}"
    collection = {"scenes": "customScenes", "buttons": "customButtons", "remotes": "customAVRemotes", "climates": "customACRemotes"}.get(kind)
    if collection is None:
        raise ValueError("Choose a valid saved action")
    return f"{prefix}/appData/{collection}/items/{ident}"


class RunRuleView(HomeAssistantView):
    url = "/api/homzia/app/run"
    name = "homzia:app:run"
    requires_auth = True

    def __init__(self, runtime):
        self.runtime = runtime

    def document(self, request, kind, ident):
        user = request[KEY_HASS_USER]
        try:
            path = rule_path(user.id, self.runtime.controller_id, kind, ident)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from error
        document = (self.runtime.store.data or {}).get("users", {}).get(user.id, {}).get("documents", {}).get(path)
        if document is None:
            raise web.HTTPNotFound(text="Saved action not found")
        return user, path, document

    async def get(self, request):
        user, path, document = self.document(request, request.query.get("kind"), request.query.get("id"))
        running = (user.id, path) in self.runtime.running
        return self.json({"executionId": self.runtime.run_ids.get((user.id, path), document.get("executionId")),
            "status": "running" if running else document.get("executionStatus", "idle"),
            "error": document.get("lastError")})

    async def post(self, request):
        body = await request.json()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Choose a valid saved action")
        user, path, document = self.document(request, body.get("kind"), body.get("id"))
        command = body.get("command")
        if body.get("kind") in {"remotes", "climates"} and (not isinstance(command, str) or command not in document.get("buttonOverrides", {})):
            raise web.HTTPBadRequest(text="Link this remote button before using it")
        task = self.runtime.launch(user.id, path, None, manual=True, command=command)
        return self.json({"started": task is not None, "executionId": self.runtime.run_ids.get((user.id, path))})
