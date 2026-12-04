"""Private user memory, action receipts, and read-only device diagnostics."""
import hashlib
import time
from .providers import ProviderError

def memory_rows(engine, user_id):
    return [{"id":hashlib.sha256(str(value).encode()).hexdigest()[:24],"subject":"Preference","content":str(value)}
            for value in engine.memories.get(user_id, [])[-50:]]

async def edit_memory(engine,user,body,token=""):
    operation=body.get("operation", "clear")
    values=list(engine.memories.get(engine.memory_key(user,token), []))
    if operation=="clear": values=[]
    elif operation in ("create","update","delete"):
        content=str(body.get("content", "")).strip()
        if operation!="delete" and (not content or len(content)>1000):
            raise ProviderError("Use a preference of up to 1000 characters.",400)
        rows=memory_rows(engine,engine.memory_key(user,token))
        index=next((i for i,row in enumerate(rows) if row["id"]==body.get("id")),None)
        if operation=="create": values.append(content)
        elif index is None: raise ProviderError("This memory is no longer available. Refresh and try again.",404)
        elif operation=="delete": values.pop(index)
        else: values[index]=content
    else: raise ProviderError("Choose a valid memory action.",400)
    engine.memories[engine.memory_key(user,token)]=values[-50:]
    # Stale conversation text must not restore an edited or forgotten preference.
    engine.history={key:value for key,value in engine.history.items() if key[0]!=engine.memory_key(user,token)}
    await engine.save()
    return {"success":True,"items":memory_rows(engine,engine.memory_key(user,token))}

def receipts(actions):
    rows=[]
    for action in actions:
        tool=action.get("tool", "")
        if tool not in ("call_service","run_app_program","save_app_program","delete_app_program","save_program","delete_program"):continue
        result=action.get("result") or {}
        status="FAILED" if result.get("error") or result.get("success") is False else "VERIFIED" if result.get("verified") is True else "UNCONFIRMED"
        rows.append({"tool":tool,"name":result.get("device") or result.get("name") or tool.replace("_"," "),"status":status,
                     "detail":"Confirmed by the controller." if status=="VERIFIED" else "The action could not be completed." if status=="FAILED" else "Command sent; result not confirmed."})
    return rows

def diagnostics(hass, device):
    current=hass.states.get(device["entity_id"])
    integration=None
    try:
        from homeassistant.helpers import entity_registry
        entry=entity_registry.async_get(hass).async_get(device["entity_id"])
        config=hass.config_entries.async_get_entry(entry.config_entry_id) if entry and entry.config_entry_id else None
        if config:integration={"name":config.title,"type":config.domain,"status":getattr(config.state,"value",str(config.state))}
    except (AttributeError,ImportError):pass
    return {"device":device,"integration":integration,"checkedAt":time.time(),"online":device["state"] not in ("unavailable","unknown"),
            "lastReportedAt":getattr(current,"last_updated",None).isoformat() if getattr(current,"last_updated",None) else None,
            "physicalFaultConfirmed":False,"nextStep":"Check device power and network if offline. Compare the requested action with supportedControls if online; online status alone does not prove every command works."}
