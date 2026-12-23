"""Physical evidence from Frigate, Home Assistant and weather records. Everything here runs on the home
network except weather, which sends only a location rounded to about 1 km."""
import json, logging, time
from datetime import datetime, timezone
import httpx
from . import db, ingest
from .config import MEDIA, OPT, SUPERVISOR_TOKEN

log = logging.getLogger("evidence")
LOGOS = {"amazon", "ups", "fedex", "usps", "dhl", "gls"}
HA = "http://supervisor/core/api"
H = {"Authorization": f"Bearer {SUPERVISOR_TOKEN}"}

def _save(path, url):
    dst = MEDIA / path
    if dst.exists(): return path
    r = httpx.get(url, timeout=60)
    if r.status_code == 200 and len(r.content) > 500:
        dst.parent.mkdir(parents=True, exist_ok=True); dst.write_bytes(r.content); return path

def frigate_events(camera, label, after, before=None):
    out, before = [], before or time.time()
    while True:
        r = httpx.get(f"{OPT['frigate_url']}/api/events", params={"cameras": camera, "labels": label, "after": after, "before": before, "limit": 200, "include_thumbnails": 0}, timeout=30)
        r.raise_for_status(); page = r.json(); out += page
        if len(page) < 200: return out
        before = min(e["start_time"] for e in page)

def import_visits(after):
    """People at the door, paired with a vehicle in the driveway within three minutes."""
    cars = frigate_events(OPT["driveway_camera"], "car", after - 300) if OPT["driveway_camera"] else []
    n = 0
    for e in frigate_events(OPT["door_camera"], "person", after):
        if not e.get("end_time") or db.one("SELECT 1 FROM visits WHERE door_event=?", e["id"]): continue
        sub = e.get("sub_label"); sub = (sub[0] if isinstance(sub, list) else sub) or ""
        near = min((c for c in cars if c["start_time"] - 180 <= e["start_time"] <= (c.get("end_time") or time.time()) + 180), key=lambda c: abs(c["start_time"] - e["start_time"]), default=None)
        csub = (near or {}).get("sub_label"); csub = (csub[0] if isinstance(csub, list) else csub) or ""
        logo = next((l for l in (sub.lower(), csub.lower()) if l in LOGOS), None)
        # A recognised household face only means "not a courier". The name is never stored, and couriers are never profiled.
        db.insert("visits", start_ts=int(e["start_time"]), end_ts=int(e["end_time"]), door_event=e["id"], car_event=near and near["id"], resident=int(bool(sub) and sub.lower() not in LOGOS), logo=logo); n += 1
    return n

def import_porch(after):
    if not SUPERVISOR_TOKEN or not OPT["porch_package_entity"]: return
    r = httpx.get(f"{HA}/history/period/{datetime.fromtimestamp(after, timezone.utc).isoformat()}", headers=H, timeout=30,
                  params={"filter_entity_id": OPT["porch_package_entity"], "end_time": datetime.now(timezone.utc).isoformat(), "minimal_response": "1", "no_attributes": "1"})
    r.raise_for_status()
    prev = None
    for s in (r.json() or [[]])[0]:
        ts = int(datetime.fromisoformat(s["last_changed"]).timestamp())
        if s["state"] == "on" and prev == "off": db.x("INSERT OR IGNORE INTO porch(on_ts) VALUES(?)", ts)
        if s["state"] == "off" and prev == "on": db.x("UPDATE porch SET off_ts=? WHERE off_ts IS NULL AND on_ts<?", ts, ts)
        if s["state"] in ("on", "off"): prev = s["state"]

def correlate():
    """Attach a door visit to each delivery the carrier reported. A match in time is evidence, not proof of
    which company it was, so a match is 'full' only if a package also appeared or a logo was recognised."""
    lags = db.kv("delays", {})
    for s in db.q("SELECT * FROM shipments WHERE status='delivered' AND camera_ts IS NULL AND COALESCE(reported_ts,email_ts)>? AND address!='previous'", int(time.time()) - 9 * 86400):
        rep, L = s["reported_ts"] or s["email_ts"], lags.get(s["carrier"] or "", {})
        want = rep - L.get("report" if s["reported_ts"] else "email", 120)
        c = [v for v in db.q("SELECT * FROM visits WHERE resident=0 AND start_ts BETWEEN ? AND ?", rep - 2700, rep + 420) if not v["logo"] or v["logo"] == s["carrier"]]
        if not c: continue
        porch = lambda v: db.one("SELECT * FROM porch WHERE on_ts BETWEEN ? AND ?", v["start_ts"], v["end_ts"] + 420)
        v = min(c, key=lambda v: abs(v["start_ts"] - want) - (900 if porch(v) else 0) - (900 if v["logo"] else 0))
        full = bool(porch(v) or v["logo"])
        if not full and len(c) > 1 and not L: 
            db.update("shipments", s["id"], verify="review"); continue       # several people came by; do not guess
        p = porch(v); keep_media(v)
        db.update("shipments", s["id"], camera_ts=v["start_ts"], visit_id=v["id"], verify="full" if full else "partial", retrieved_ts=s["retrieved_ts"] or (p or {}).get("off_ts"))
        db.update("visits", v["id"], shipment_id=s["id"]); ingest.settle(s["id"])
        # The carrier's report arrived late: the camera-only placeholder was this same package.
        db.x("DELETE FROM shipments WHERE origin='camera' AND id!=? AND camera_ts BETWEEN ? AND ?", s["id"], v["start_ts"] - 60, v["end_ts"] + 420)
    for s in db.q("SELECT s.id, p.off_ts FROM shipments s JOIN visits v ON v.id=s.visit_id JOIN porch p ON p.on_ts BETWEEN v.start_ts AND v.end_ts+420 WHERE s.retrieved_ts IS NULL AND p.off_ts IS NOT NULL"):
        db.update("shipments", s["id"], retrieved_ts=s["off_ts"])

def keep_media(v):
    f, d = OPT["frigate_url"], f"visits/{v['id']}"
    try:
        db.update("visits", v["id"], snapshot=_save(f"{d}/door.jpg", f"{f}/api/events/{v['door_event']}/snapshot.jpg?bbox=0"), car_snapshot=v["car_event"] and _save(f"{d}/car.jpg", f"{f}/api/events/{v['car_event']}/snapshot.jpg?bbox=0"),
                  clip=_save(f"{d}/clip.mp4", f"{f}/api/{OPT['door_camera']}/start/{v['start_ts']-20}/end/{v['end_ts']+15}/clip.mp4"))
    except httpx.HTTPError as e: log.warning("media: %s", e)

def unmatched_packages(now):
    """A package on the porch that no carrier has reported 90 minutes later. Needs a synced mailbox:
    before that, every package would look unknown."""
    if not db.one("""SELECT 1 FROM accounts WHERE kind='imap' AND enabled=1 AND cursor LIKE '%"ready": true%'"""): return []
    out = []
    for p in db.q("SELECT * FROM porch WHERE on_ts BETWEEN ? AND ?", now - 7 * 86400, now - 5400):
        if db.one("SELECT 1 FROM shipments WHERE status='delivered' AND ABS(actual_ts-?)<5400", p["on_ts"]) or db.one("SELECT 1 FROM shipments WHERE origin='camera' AND camera_ts=?", p["on_ts"]): continue
        v = db.one("SELECT * FROM visits WHERE resident=0 AND shipment_id IS NULL AND ? BETWEEN start_ts-60 AND end_ts+420 ORDER BY start_ts DESC LIMIT 1", p["on_ts"])
        if v: keep_media(v)
        sid = db.insert("shipments", status="delivered", title="Unidentified package", origin="camera", address="current", camera_ts=p["on_ts"], actual_ts=p["on_ts"], actual_src="camera", reliability=.7, verify="camera", visit_id=v and v["id"], retrieved_ts=p["off_ts"], created_ts=now, updated_ts=p["on_ts"])
        db.insert("events", shipment_id=sid, ts=p["on_ts"], status="delivered", text="Package seen at the door with no tracking record", source="camera")
        out.append(sid)
    return out

def weather(lat, lon):
    todo = db.q("SELECT id,actual_ts FROM shipments WHERE actual_ts IS NOT NULL AND weather IS NULL AND address='current' ORDER BY actual_ts DESC LIMIT 400")
    if not todo: return
    byday = {}
    for r in todo: byday.setdefault(datetime.fromtimestamp(r["actual_ts"], timezone.utc).date().isoformat(), []).append(r)
    recent = time.time() - 6 * 86400
    for part, url in ((sorted(d for d in byday if byday[d][0]["actual_ts"] < recent), "https://archive-api.open-meteo.com/v1/archive"), (sorted(d for d in byday if byday[d][0]["actual_ts"] >= recent), "https://api.open-meteo.com/v1/forecast")):
        if not part: continue
        r = httpx.get(url, timeout=40, params={"latitude": round(lat, 2), "longitude": round(lon, 2), "start_date": part[0], "end_date": part[-1], "timezone": "GMT", "timeformat": "unixtime", "temperature_unit": "fahrenheit", "precipitation_unit": "inch",
            "hourly": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,is_day"})
        r.raise_for_status(); h = r.json()["hourly"]; ix = {t: i for i, t in enumerate(h["time"])}
        for d in part:
            for s in byday[d]:
                i = ix.get(round(s["actual_ts"] / 3600) * 3600)
                if i is None or h["temperature_2m"][i] is None: continue
                db.update("shipments", s["id"], weather=json.dumps({"temp": round(h["temperature_2m"][i]), "feels": round(h["apparent_temperature"][i]), "humidity": h["relative_humidity_2m"][i], "rain": h["precipitation"][i], "code": h["weather_code"][i], "day": h["is_day"][i]}))
