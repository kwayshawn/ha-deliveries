"""Why is it late? Starts from what the carrier wrote, then checks how long the package has sat, the weather
where it was at the time, and active government storm alerts. What a carrier said, what the evidence suggests,
and what is unknown are always kept apart."""
import json, re, time
from datetime import datetime, timezone
import httpx
from . import db
from .config import DEMO, TZ

CAUSES = [("weather", r"weather|winter storm|snow|\bice\b|hurricane|tornado|flood|natural disaster", "bad weather"), ("damage", r"damag", "the package was damaged"), ("mechanical", r"mechanical|break ?down|vehicle (accident|problem)|accident|derail", "a truck, plane or train problem"),
 ("connection", r"late (trailer|flight|train|arrival)|missed (the |its |a )?(connection|flight|scheduled|sort|cut)|(trailer|flight|train) (arrived|was) late", "it missed its connection"), ("missort", r"incorrectly (sorted|routed)|mis-?sort|mis-?rout|wrong (facility|location|station)|sent to the (wrong|incorrect)", "it was sent the wrong way"),
 ("customs", r"customs|clearance|\bimport\b|\bduties\b|broker", "customs is holding it"), ("address", r"(incorrect|incomplete|invalid|wrong) (street |delivery )?(address|number)|address (information|correction|is|could)|apartment (number)?", "there is a problem with the address"),
 ("access", r"not in\b|business (is |was )?closed|no access|could not (access|deliver)|receiver .{0,20}(unavailable|not available)|attempt", "nobody could take the delivery"), ("holiday", r"holiday|high volume|peak (season|volume)|increased volume", "holiday volume"),
 ("security", r"security|police|civil", "a security or local disruption"), ("operating", r"operating conditions|operational|network (disruption|delay)|beyond (our|the) control|emergency", '"operating conditions" (trouble in its own network)')]
CAUSES = [(k, re.compile(p, re.I), t) for k, p, t in CAUSES]
BAD = {56: "freezing drizzle", 57: "freezing drizzle", 66: "freezing rain", 67: "freezing rain", 73: "snow", 75: "heavy snow", 86: "heavy snow showers", 95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail"}
GEO = {"t": 0}

def classify(t): return next(((k, w) for k, p, w in CAUSES if p.search(t or "")), (None, None))
def sentence(text):
    """The one line in an email that explains a delay."""
    for l in re.split(r"(?<=[.!?])\s+|\n", (text or "")[:6000]):
        if 12 < len(l) < 260 and re.search(r"delay|late|reschedul|exception|unable|held|due to", l, re.I) and classify(l)[0]: return l.strip()

def geocode(place):
    """City-level only, cached for good, at most one lookup a second (OpenStreetMap's rule)."""
    k = "geo:" + place.lower()[:80]; v = db.kv(k)
    if v is not None: return v or None
    if DEMO or time.time() - GEO["t"] < 1.1: return None
    GEO["t"] = time.time()
    try: r = httpx.get("https://nominatim.openstreetmap.org/search", params={"q": place, "format": "json", "limit": 1, "countrycodes": "us" if re.search(r", [A-Z]{2}$", place) else ""}, headers={"User-Agent": "self-hosted-deliveries/1.0"}, timeout=10).json(); v = [float(r[0]["lat"]), float(r[0]["lon"])] if r else False
    except Exception: return None
    db.setkv(k, v); return v or None

def weather_at(xy, ts):
    """Worst conditions in the 14 hours before the delay, or '' if it was calm, or None if unknown."""
    try:
        h = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=25, params={"latitude": round(xy[0], 2), "longitude": round(xy[1], 2), "past_days": 7, "forecast_days": 1, "timezone": "GMT", "timeformat": "unixtime", "precipitation_unit": "inch", "wind_speed_unit": "mph", "hourly": "weather_code,wind_gusts_10m,snowfall,precipitation"}).json()["hourly"]
        ix = [i for i, t in enumerate(h["time"]) if ts - 14 * 3600 <= t <= ts + 3600 and h["weather_code"][i] is not None]
        if not ix: return None
        out = [BAD[h["weather_code"][i]] for i in ix if h["weather_code"][i] in BAD]; g = max(h["wind_gusts_10m"][i] or 0 for i in ix); w = sum(h["precipitation"][i] or 0 for i in ix)
        return ", ".join(dict.fromkeys(([max(set(out), key=out.count)] if out else []) + ([f"gusts to {round(g)} mph"] if g >= 45 else []) + ([f"{w:.1f} inches of rain"] if w >= 1 else [])))
    except Exception: return None

def alerts(xy):
    try:
        r = httpx.get("https://api.weather.gov/alerts/active", params={"point": f"{xy[0]:.2f},{xy[1]:.2f}"}, headers={"User-Agent": "self-hosted-deliveries/1.0"}, timeout=20)
        return list(dict.fromkeys(f["properties"]["event"] for f in r.json()["features"] if f["properties"].get("severity") in ("Severe", "Extreme", "Moderate")))[:2]
    except Exception: return []

clock = lambda t: datetime.fromtimestamp(t, TZ).strftime("%a %-I:%M %p")
def explain(s, carrier):
    """{'head','cause','sure','said','facts'}; sure is 'stated', 'likely' or 'unknown'."""
    ev = db.q("SELECT ts,text,location,status,source FROM events WHERE shipment_id=? AND source!='you' ORDER BY ts DESC,id DESC LIMIT 25", s["id"]); now = int(time.time())
    hit = next(((e, *classify(e["text"])) for e in ev if classify(e["text"])[0] and re.search(r"delay|late|due to|held|unable|exception|reschedul|missed|mechanical|weather|damag|incorrect|customs|clearance|attempt|not in", e["text"], re.I)), None)
    loc = next((e["location"] for e in ev if e["location"]), None); facts = []
    if loc:
        here = [e for e in ev if e["location"]]; since = here[0]["ts"]
        for e in here:
            if e["location"] != loc: break
            since = e["ts"]
        if now - since > 10 * 3600: facts.append(f"It has been in {loc} since {clock(since)}.")
    at = hit[0]["ts"] if hit else next((e["ts"] for e in ev if e["status"] in ("delayed", "exception")), ev[0]["ts"] if ev else now); xy = geocode(loc) if loc else None; wx = weather_at(xy, at) if xy else None; al = alerts(xy) if xy else []
    d = datetime.fromtimestamp(at, TZ); peak = (d.month, d.day) >= (12, 8) and (d.month, d.day) <= (12, 27) or d.month == 11 and d.day >= 26
    cause, words, sure = (hit[1], hit[2], "stated") if hit else (None, None, "unknown")
    if cause in (None, "operating") and wx: words, sure = f"weather around {loc} ({wx})", "likely"; facts.append(f"{wx.capitalize()} hit {loc} in the hours before the delay.")
    elif cause in (None, "operating") and wx == "": facts.append(f"No severe weather was recorded in {loc} around then, so weather is unlikely.")
    if cause in (None, "operating") and sure != "likely" and peak: facts.append("It is the busiest shipping stretch of the year, which makes missed flights and full hubs more common.")
    if al: facts.append(f"{' and '.join(al)} in effect there now, which could slow it further.")
    if cause == "operating" and sure == "stated": facts.insert(0, "Carriers use that phrase for internal trouble such as a missed flight, a backed-up hub or staffing. They don't say which.")
    if not hit and not ev: head = f"{carrier} has sent no details"
    elif sure == "unknown": head = f"{carrier} hasn't given a reason"
    elif sure == "likely": head = f"Probably {words}"
    else: head = f"{carrier} says {words}"
    return {"head": head, "cause": cause, "sure": sure, "said": hit[0]["text"] if hit else None, "facts": facts, "place": loc, "ts": now}

def is_late(s):
    t = datetime.now(TZ).date().isoformat()
    return s["status"] in ("delayed", "exception", "attempted") or s["status"] in ("shipped", "out_for_delivery") and bool((s["eta_date"] and s["eta_date"] < t) or (s["promised_date"] and s["eta_date"] and s["eta_date"] > s["promised_date"]))

def run():
    from .carriers import NAMES
    for s in db.q("SELECT * FROM shipments WHERE archived=0 AND status IN ('shipped','delayed','exception','attempted','out_for_delivery')"):
        if not is_late(s):
            if s["delay"]: db.update("shipments", s["id"], delay=None)
            continue
        old = json.loads(s["delay"]) if s["delay"] else None; newest = (db.one("SELECT MAX(id) m FROM events WHERE shipment_id=?", s["id"]) or {}).get("m")
        if old and old.get("ev") == newest and time.time() - old["ts"] < 5400: continue
        if time.time() - GEO["t"] < 1.2: time.sleep(1.2)
        db.update("shipments", s["id"], delay=json.dumps({**explain(s, NAMES.get(s["carrier"]) or s["retailer"] or "The carrier"), "ev": newest}))
