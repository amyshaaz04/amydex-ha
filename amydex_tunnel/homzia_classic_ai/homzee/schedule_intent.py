"""Complete one-time power schedules; complex requests stay with the tool agent."""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def once_power_schedule(text):
    text = text.strip().lower().rstrip('.!?')
    numbers = {'one':1,'two':2,'three':3,'four':4,'five':5,'six':6,'seven':7,'eight':8,'nine':9,'ten':10,'eleven':11,'twelve':12,'fifteen':15,'thirty':30,'sixty':60}
    text = re.sub(r'\b('+'|'.join(numbers)+r')\b(?=\s*(?:seconds?|minutes?|hours?|am|pm)\b)',lambda m:str(numbers[m[0]]),text)
    if re.search(r"\b(?:if|when|unless|except|every|daily|repeat|then|and|never|not)\b|don['’]t|[;?]",text): return None
    day = re.search(r'\b(today|tomorrow)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b',text)
    delay = re.search(r'\bin\s+(\d+)\s*(seconds?|minutes?|hours?)\b',text)
    if day and delay:return None
    if day:
        hour,minute=int(day[2]),int(day[3] or 0)
        if not 1<=hour<=12 or not 0<=minute<=59:return None
        timing={'dayOffset':int(day[1]=='tomorrow'),'hour':hour%12+(12 if day[4]=='pm' else 0),'minute':minute}
        text=text[:day.start()]+' '+text[day.end():]
    elif delay:
        seconds=int(delay[1])*(3600 if delay[2].startswith('hour') else 60 if delay[2].startswith('minute') else 1)
        if not 30<=seconds<=366*86400:return None
        timing={'delaySeconds':seconds};text=text[:delay.start()]+' '+text[delay.end():]
    else:return None
    text=re.sub(r'^(?:(?:please|can you|could you|would you)\s+)*','',text).strip()
    text=re.sub(r'^(?:(?:make|create|add|set)\s+)?(?:(?:a|an|the)\s+)?(?:schedule|timer|automation)\b\s*','',text)
    text=re.sub(r'\s+',' ',text);text=re.sub(r'^(?:(?:for|to|at)\s+)+','',text).strip()
    m=re.fullmatch(r'(?:turn|switch)\s+(on|off)\s+(.+)',text)
    if m:power,target=m[1],m[2]
    else:
        m=re.fullmatch(r'(.+?)\s+(?:(?:to\s+)?(?:turn|switch)\s+)?(on|off)',text)
        if not m:return None
        target,power=re.sub(r'^(?:turn|switch)\s+','',m[1]),m[2]
    target=re.sub(r'^(?:the|my)\s+','',target).strip()
    if not target or len(target)>100 or re.match(r'^(?:all|both|every)\b',target) or re.search(r'\b(?:tomorrow|today|at|am|pm|schedule|timer|automation)\b',target):return None
    return {**timing,'target':target,'power':power}


def resolve_once_schedule(intent,now,zone):
    zone=ZoneInfo(zone);now=now.astimezone(timezone.utc)
    if intent.get('delaySeconds'):chosen=now+timedelta(seconds=intent['delaySeconds'])
    else:
        local=now.astimezone(zone);day=local.date()+timedelta(days=intent['dayOffset'])
        wall=datetime(day.year,day.month,day.day,intent['hour'],intent['minute'])
        candidates={}
        for fold in (0,1):
            candidate=wall.replace(tzinfo=zone,fold=fold).astimezone(timezone.utc)
            if candidate.astimezone(zone).replace(tzinfo=None)==wall:candidates[candidate.timestamp()]=candidate
        if len(candidates)!=1:raise ValueError('That local time is skipped or repeated by a clock change. Please specify an exact time with its timezone offset.')
        chosen=next(iter(candidates.values()))
    if (chosen-now).total_seconds()<30:raise ValueError('That time has already passed or is too close. Please choose a later time.')
    # The existing app scheduler uses minute precision. Never run before the requested instant.
    chosen=chosen.astimezone(zone)
    if chosen.second or chosen.microsecond:chosen=(chosen.astimezone(timezone.utc)+timedelta(minutes=1)).replace(second=0,microsecond=0).astimezone(zone)
    return chosen
