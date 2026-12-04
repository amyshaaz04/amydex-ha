"""Controller-owned Homzia AI configuration and authenticated conversation API."""

import logging
import traceback
import asyncio
import base64
import json
import hashlib
import hmac
import time
import uuid
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import KEY_HASS_USER
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from .providers import Providers, ProviderError, PROVIDERS
from .agent import Agent
from .environment import Environment
from .layout import AppLayout

KEY = "homzia.ai"
DEFAULT_PHRASE = {
    "id": "default-homzee",
    "phrase": "Hey Homzee",
    "enabled": True,
    "voiceId": "female",
    "userIds": [],
    "deviceIds": [],
    "areaIds": [],
    "floorIds": [],
}


class Homzee:
    def __init__(self, hass):
        self.hass = hass

        self.environment = Environment(hass)
        self.layout = AppLayout(hass)
        self.store = Store(hass, 1, KEY, private=True)
        self.config_store = Store(hass, 1, f"{KEY}.config", private=True, atomic_writes=True)
        self.config = {
            "enabled": False,
            "provider": "gemini",
            "keys": {},
            "wakePhrases": [DEFAULT_PHRASE.copy()],
            "smartAi": {"enabled": False, "areaIds": []},
        }
        self.evidence = {}
        self.completed = {}
        self.action_results = {}
        self.memories = {}
        self.history = {}
        self.recent_live = {}
        self.audit = []
        self.busy = set()
        self.requests = {}
        self.providers = Providers(async_get_clientsession(hass), self.managed_keys)
        self.agent = Agent(self)

    def managed_keys(self):
        manager = self.hass.data.get("homzia_license_manager")
        return manager.client.managed_ai_keys() if manager and manager.is_active() else {}

    def ai_status(self):
        managed = self.managed_keys()
        profile = self.providers.configured_profile(self.config)
        return {
            "enabled": bool(self.config.get("enabled") or managed),
            "configured": profile is not None,
            "managed": bool(managed),
            "sitePolicy": "homzia_license_manager" in self.hass.data,
            "provider": profile[0] if profile else self.config.get("provider"),
        }

    async def load(self):
        stored = await self.store.async_load() or {}
        self.evidence = stored.get("evidence", {})
        config = await self.config_store.async_load()
        if config is None and "config" in stored:
            config = stored["config"]
            await self.config_store.async_save(config)
        self.config.update(config or {})
        self.memories = stored.get("memories", {})
        self.recent_live = stored.get("recentLive", {})
        self.audit = stored.get("audit", [])[-200:]

    async def save(self):
        await self.config_store.async_save(self.config)
        await self.store.async_save(
            {
                "evidence": self.evidence,
                "memories": self.memories,
                "recentLive": self.recent_live,
                "audit": self.audit[-200:],
            }
        )

    def identity(self, user, body):
        if not user or not user.is_active:
            raise ProviderError("Please sign in again.", 401)
        if not (self.config.get("enabled") or self.managed_keys()):
            raise ProviderError("Homzia AI is disabled.", 403)
        phrase_id = body.get("wakePhraseId")
        if not phrase_id:
            default = next(
                (
                    p
                    for p in self.config.get("wakePhrases", [])
                    if p.get("id") == "default-homzee"
                ),
                DEFAULT_PHRASE,
            )
            return {
                **DEFAULT_PHRASE,
                "classicNativeRooms": body.get("credentialMode") == "managed",
                "voiceId": default.get("voiceId", "female"),
                "areaIds": [body["areaId"]]
                if body.get("areaId") and body["areaId"] != "__all__"
                else [],
                "floorIds": [body['floorId']] if body.get('floorId') else [],
            }
        phrase = next(
            (p for p in self.config.get("wakePhrases", []) if p["id"] == phrase_id),
            None,
        )
        if (
            not phrase
            or not phrase.get("enabled", True)
            or phrase.get("userIds")
            and user.id not in phrase["userIds"]
            or phrase.get("deviceIds")
            and body.get("deviceId") not in phrase["deviceIds"]
        ):
            raise ProviderError(
                "This wake phrase is not assigned to your user and device.", 403
            )
        if phrase.get("deviceIds"):
            store = self.hass.data.get("homzia.app_data_store")
            record = (
                (store.data if store else {})
                .get("users", {})
                .get(user.id, {})
                .get("documents", {})
                .get(
                    "users/" + user.id + "/devices/" + str(body.get("deviceId", "")), {}
                )
            )
            expected = record.get("installationKeyHash")
            proof = str(body.get("deviceProof", ""))
            if (
                not expected
                or not proof
                or not hmac.compare_digest(
                    expected, hashlib.sha256(proof.encode()).hexdigest()
                )
            ):
                raise ProviderError(
                    "This wake phrase belongs to another signed-in device.", 403
                )
        return phrase

    def memory_key(self, user, token, body=None):
        refresh = self.hass.auth.async_validate_access_token(token)
        if refresh is None or refresh.user.id != user.id:
            raise ProviderError("Sign in to use personal memory.", 401)
        if body and body.get("deviceId") and body.get("deviceProof"):
            store = self.hass.data.get("homzia.app_data_store")
            record = ((store.data if store else {}).get("users", {}).get(user.id, {})
                      .get("documents", {}).get("users/" + user.id + "/devices/" + str(body["deviceId"]), {}))
            expected = record.get("installationKeyHash", "")
            proof = hashlib.sha256(str(body["deviceProof"]).encode()).hexdigest()
            if expected and hmac.compare_digest(expected, proof):
                return user.id + ":device:" + str(body["deviceId"])
        return user.id + ":session:" + refresh.id

    def public(self, user, device_id="", manage=False):
        phrases = [
            p
            for p in self.config.get("wakePhrases", [])
            if p.get("enabled", True)
            and (not p.get("userIds") or user.id in p["userIds"])
            and (not p.get("deviceIds") or device_id in p["deviceIds"])
        ]
        speech_profile = self.providers.configured_profile(self.config, speech=True)
        result = {
            **self.ai_status(),
            "speechProvider": speech_profile[0] if speech_profile else None,
            "speechSupported": speech_profile is not None,
            "wakePhrases": phrases,
            "appStructure": self.layout.structure(user.id),
            "voiceId": next(
                (
                    p.get("voiceId", "female")
                    for p in phrases
                    if p.get("id") == "default-homzee"
                ),
                "female",
            ),
        }
        if user.is_admin and manage:
            result.update(
                speechProvider=self.config.get("speechProvider", ""),
                model=self.config.get("model", ""),
                configuredProviders=list(self.config.get("keys", {})),
                wakePhrases=self.config.get("wakePhrases", []),
                smartAi=self.config.get("smartAi", {}),
                audit=self.audit[-50:],
                appStructures={uid: self.layout.structure(uid) for uid in
                    ((self.hass.data.get('homzia.app_data_store').data or {}).get('users', {})
                     if self.hass.data.get('homzia.app_data_store') else {})},
            )
        return result

    async def update(self, user, body):
        if not user.is_admin:
            raise ProviderError("Only an administrator can configure Homzia AI.", 403)
        provider = body.get("provider", self.config["provider"])
        if provider not in PROVIDERS:
            raise ProviderError("Choose a supported provider.", 400)
        speech = body.get("speechProvider", self.config.get("speechProvider", ""))
        if speech and speech not in ("gemini", "openai"):
            raise ProviderError("Choose Gemini or OpenAI for speech.", 400)
        keys = dict(self.config.get("keys", {}))
        if body.get("removeKey"):
            keys.pop(provider, None)
        if "apiKey" in body and str(body["apiKey"]).strip():
            key = str(body["apiKey"]).strip()
            if len(key) > 4096 or any(c in key for c in "\r\n"):
                raise ProviderError("Enter a valid API key.", 400)
            keys[provider] = key
        phrases = body.get("wakePhrases", self.config.get("wakePhrases", []))
        if not isinstance(phrases, list) or len(phrases) > 30:
            raise ProviderError("Use up to 30 wake phrases.", 400)
        normalized = []
        seen = set()
        for p in phrases:
            phrase = str(p.get("phrase", "")).strip()
            if len(phrase) < 3 or len(phrase) > 80 or phrase.casefold() in seen:
                raise ProviderError(
                    "Wake phrases must be unique and contain 3–80 characters.", 400
                )
            seen.add(phrase.casefold())
            entry = {
                "id": str(p.get("id") or uuid.uuid4().hex),
                "phrase": phrase,
                "enabled": p.get("enabled", True),
                "voiceId": "male" if p.get("voiceId") == "male" else "female",
            }
            for key in ("userIds", "deviceIds", "areaIds", "floorIds"):
                values = p.get(key, [])
                if (
                    not isinstance(values, list)
                    or len(values) > 100
                    or not all(isinstance(v, str) and len(v) < (300 if key in ("areaIds", "floorIds") else 160) for v in values)
                ):
                    raise ProviderError("Choose valid users, devices and rooms.", 400)
                entry[key] = values
            normalized.append(entry)
        smart = body.get("smartAi", self.config.get("smartAi", {}))
        if not isinstance(smart, dict) or any(
            not isinstance(smart.get(key, []), list) or len(smart.get(key, [])) > 30
            or not all(isinstance(value, str) and len(value) < 300 for value in smart.get(key, []))
            for key in ("areaIds", "floorIds")
        ):
            raise ProviderError("Choose Smart AI rooms.", 400)
        self.config.update(
            enabled=body.get("enabled", self.config["enabled"]) is True,
            provider=provider,
            speechProvider=speech,
            model=str(body.get("model", self.config.get("model", "")))[:120],
            keys=keys,
            wakePhrases=normalized,
            smartAi={
                "enabled": smart.get("enabled") is True,
                "pausedUntil": self.config.get("smartAi",{}).get("pausedUntil",0),
                "areaIds": smart.get("areaIds", [])[:30],
                "ownerId": user.id,
                "floorIds": smart.get("floorIds", [])[:30],
            },
        )
        if not self.config["enabled"]:
            self.history.clear()
        await self.save()
        self.hass.bus.async_fire("homzia_ai_config_updated")
        return self.public(user, manage=True)

    async def chat(self, user, token, body):
        managed_only = body.get("credentialMode") == "managed"
        if managed_only and not self.managed_keys():
            raise ProviderError("AmyDex AI Access is unavailable for this controller.", 403)
        self.identity(user, body)
        request_id = str(body.get("requestId") or "")[:100]
        request_key = (user.id, request_id)
        if request_id and request_key in self.completed:
            return self.completed[request_key]
        now = time.monotonic()
        recent = [t for t in self.requests.get(user.id, []) if now - t < 60]
        if len(recent) >= 20 or user.id in self.busy:
            raise ProviderError("Please wait for the current reply.", 429)
        self.requests[user.id] = [*recent, now]
        self.busy.add(user.id)
        managed_context = self.providers.managed_only.set(managed_only)
        try:
            async with asyncio.timeout(100):
                result = await self.agent.run(user, token, body)
            self.audit.append(
                {
                    "at": time.time(),
                    "userId": user.id,
                    "model": result["model"],
                    "actions": [
                        {"tool": a["tool"], "deviceId":a["result"].get("entityId"),"success": "error" not in a["result"],"verified":a["result"].get("verified") is True}
                        for a in result["actions"]
                    ],
                }
            )
            if request_id:
                self.completed[request_key] = result
                if len(self.completed) > 100:
                    self.completed.pop(next(iter(self.completed)))
            await self.save()
            return result
        finally:
            self.providers.managed_only.reset(managed_context)
            self.busy.discard(user.id)


class AIView(HomeAssistantView):
    url = "/api/homzia/ai/{action}"
    name = "homzia:ai"
    requires_auth = True

    def __init__(self, engine):
        self.engine = engine

    async def get(self, request, action):
        return await self.handle(request, action)

    async def post(self, request, action):
        return await self.handle(request, action)

    async def handle(self, request, action):
        engine = self.engine
        user = request[KEY_HASS_USER]
        try:
            if action == "status" and request.method == "GET":
                return self.json(engine.ai_status())
            if action == 'structure' and request.method == 'GET':
                return self.json(engine.layout.structure(user.id))
            if action == "config" and request.method == "GET":
                return self.json(
                    engine.public(
                        user,
                        request.query.get("deviceId", ""),
                        request.query.get("manage") == "1",
                    )
                )
            body = await request.json() if request.method == "POST" else {}
            if not isinstance(body, dict) or len(json.dumps(body)) > 8000000:
                raise ProviderError("The request is too large.", 413)
            if action == "location" and request.method == "POST":
                engine.identity(user, body)
                return self.json(engine.environment.share_location(user.id, body))
            if action == "config" and request.method == "POST":
                return self.json(await engine.update(user, body))
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if action in ("chat", "voice"):
                if action == "voice":
                    engine.identity(user, body)
                    if body.get("audio"):
                        audio = base64.b64decode(body["audio"], validate=True)
                        if len(audio) > 4000000:
                            raise ProviderError(
                                "Please use a shorter voice message.", 413
                            )
                        body["text"] = await engine.providers.transcribe(
                            engine.config,
                            audio,
                            str(body.get("mimeType") or "audio/wav"),
                        )
                result = await engine.chat(user, token, body)
                if action == "voice":
                    result["transcript"] = body.get("text", "")
                    try:
                        result["audio"] = base64.b64encode(
                            await engine.providers.speak(
                                engine.config, result["responseText"], result["voiceId"]
                            )
                        ).decode()
                        result["mimeType"] = "audio/wav"
                    except ProviderError as error:
                        result["ttsMessage"] = str(error)
                return self.json(result)
            if action == "speak":
                phrase = engine.identity(user, body)
                audio = await engine.providers.speak(
                    engine.config,
                    str(body.get("text", ""))[:8000],
                    phrase.get("voiceId", "female"),
                )
                return self.json(
                    {"audio": base64.b64encode(audio).decode(), "mimeType": "audio/wav"}
                )
            if action=="memory":
                from .experience import memory_rows, edit_memory
                if request.method=="GET":return self.json({"items":memory_rows(engine,engine.memory_key(user,token))})
                if request.method=="POST":return self.json(await edit_memory(engine,user,body,token))
            if action=="smart":
                if not user.is_admin:raise ProviderError("Smart AI management requires an administrator.",403)
                if request.method=="POST":
                    minutes=body.get("pauseMinutes")
                    if not isinstance(minutes,int) or isinstance(minutes,bool) or minutes<0 or minutes>1440:raise ProviderError("Choose a pause of up to 24 hours.",400)
                    engine.config.setdefault("smartAi",{})["pausedUntil"]=time.time()+minutes*60 if minutes else 0
                    await engine.save()
                return self.json({"config":engine.config.get("smartAi",{}),"history":[entry for entry in engine.audit if entry.get("source")=="smartAi" and entry.get("userId")==user.id][-50:]})
            return self.json(
                {"message": "This AI option is unavailable."}, status_code=404
            )
        except ProviderError as error:
            logging.getLogger(__name__).warning("Homzee provider/request error status=%s", error.status)
            return self.json({"message": str(error)}, status_code=error.status)
        except (ValueError, TypeError, KeyError) as error:
            frame=traceback.extract_tb(error.__traceback__)[-1]
            logging.getLogger(__name__).error("Homzee request failure type=%s function=%s line=%s",type(error).__name__,frame.name,frame.lineno)
            return self.json(
                {"message": "Check the AI request and try again."}, status_code=400
            )
        except Exception as error:
            frame=traceback.extract_tb(error.__traceback__)[-1]
            logging.getLogger(__name__).error("Homzee request failure type=%s function=%s line=%s",type(error).__name__,frame.name,frame.lineno)
            return self.json(
                {
                    "message": "Homzia AI could not complete this request. Please try again."
                },
                status_code=503,
            )


async def setup(hass):
    from .room_policy import clear_controller_rooms
    await clear_controller_rooms(hass)
    engine = Homzee(hass)
    await engine.load()
    hass.data[KEY] = engine
    from .live import LiveView

    hass.http.register_view(LiveView(engine))
    from .evidence import EvidenceView

    hass.http.register_view(EvidenceView(engine))
    hass.http.register_view(AIView(engine))
    from .smart import setup_smart

    setup_smart(engine)
