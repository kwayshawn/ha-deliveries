"""Home Assistant link: MQTT entities, phone notifications, announcements and live state changes."""
import asyncio, json, logging, time
from datetime import datetime
import httpx, paho.mqtt.client as mqtt
from . import db, delay, eta
from .carriers import NAMES
from .config import OPT, SUPERVISOR_TOKEN, TZ, VERSION
from .evidence import H, HA

log = logging.getLogger("ha")
PREFS = {"new": False, "label": False, "shipped": False, "tomorrow": False, "out_for_delivery": True, "eta60": False, "eta30": True, "eta15": False, "stops5": True, "delivered": True, "mail": False, "delayed": True, "attempted": True, "exception": True,
         "signature": True, "unretrieved": False, "unexpected": True, "discrepancy": True, "auth": True, "morning": True, "evening": False, "hide_items": False, "announce": False, "away_only": False, "quiet_from": "21:30", "quiet_to": "07:30"}
def prefs(): return {**PREFS, **db.kv("prefs", {})}
clock = lambda ts: datetime.fromtimestamp(ts, TZ).strftime("%-I:%M %p")
def label(s, hide=False): return (s["title"] if not hide else None) or s["retailer"] or f"{NAMES.get(s['carrier'], 'Unknown')} package"

def in_quiet(p, now=None):
    n = (now or datetime.now(TZ)).strftime("%H:%M"); a, b = p["quiet_from"], p["quiet_to"]
    return (a <= n or n < b) if a > b else a <= n < b

def call(service, data):
    d, s = service.split(".", 1); r = httpx.post(f"{HA}/services/{d}/{s}", headers=H, json=data, timeout=20); r.raise_for_status()
def state(e):
    r = httpx.get(f"{HA}/states/{e}", headers=H, timeout=10); return r.json().get("state") if r.status_code == 200 else None

def notify(kind, key, title, msg, sid=None, actions=False):
    """Each key is sent once, ever. Quiet hours drop everything except problems with the package itself."""
    p = prefs()
    if not p.get(kind) or db.one("SELECT 1 FROM sent WHERE key=?", key): return False
    if in_quiet(p) and kind not in ("attempted", "unexpected", "auth"): return False
    db.x("INSERT OR IGNORE INTO sent VALUES(?,?)", key, int(time.time()))
    if not SUPERVISOR_TOKEN or not OPT["notify_service"]: log.info("notification (not sent, no phone configured): %s", title); return False
    try:
        if p["away_only"] and OPT.get("person_entity") and state(OPT["person_entity"]) == "home": return False
        d = {"tag": f"delivery-{sid or kind}", "group": "deliveries", "url": db.kv("panel_url", "/")}
        if actions and sid: d["actions"] = [{"action": f"DLV_GOT_{sid}", "title": "Got it"}, {"action": f"DLV_MISSING_{sid}", "title": "Not here", "destructive": True}]
        call(OPT["notify_service"], {"title": title, "message": msg, "data": d})
        if p["announce"] and OPT["announce_player"] and OPT["announce_tts"] and kind in ("eta30", "eta15", "stops5", "delivered"):
            if not OPT["announce_presence"] or any(state(e) == "on" for e in OPT["announce_presence"]):
                call("tts.speak", {"entity_id": OPT["announce_tts"], "media_player_entity_id": OPT["announce_player"], "message": msg, "cache": False})
        return True
    except httpx.HTTPError as e: db.health("Notifications", "error", e); return False

TEXT = {"label": "Label created", "shipped": "On its way", "out_for_delivery": "Out for delivery", "delayed": "Delayed", "attempted": "Delivery attempted", "exception": "Delivery problem", "delivered": "Delivered"}
def on_change(p, results):
    """Runs for new mail only, never while history is being imported."""
    if p["kind"] == "digest":
        if p["letters"]: notify("mail", f"mail-{p['day']}", "Mail expected", f"{p['letters']} letters and {p['packages']} packages in today's USPS preview.")
    if time.time() - p["ts"] > 6 * 3600: return
    hide = prefs()["hide_items"]
    for sid, st, new in results:
        s = db.one("SELECT * FROM shipments WHERE id=?", sid); n = label(s, hide); via = NAMES.get(s["carrier"], "")
        if new and not s["order_no"] and s["origin"] in ("email", "informed_delivery") and not s["retailer"]: notify("unexpected", f"unx-{sid}", "Unexpected package", f"{via or 'A carrier'} has a package for you that doesn't match an order.", sid)
        elif new: notify("new", f"new-{sid}", "New shipment", n, sid)
        if st == "delivered":
            # The porch detector already announced this one.
            if db.one("SELECT 1 FROM porch WHERE on_ts>?", int(time.time()) - 1200): continue
            notify("delivered", f"delivered-{sid}", f"Delivered: {n}", f"{via} reported it at {clock(s['reported_ts'] or s['email_ts'])}." + (f" {s['instructions']}." if s["instructions"] else ""), sid, True)
        elif st in TEXT:
            x = eta.predict(s); w = f" Likely {clock(x['lo'])}–{clock(x['hi'])}." if x and x.get("lo") else ""
            why = ""
            if st in ("delayed", "exception", "attempted"):
                try: r = delay.explain(s, via or "The carrier"); why = " " + r["head"] + "." + (" " + r["facts"][0] if r["facts"] else "")
                except Exception as e: log.warning("delay reason: %s", e)
            notify(st, f"{st}-{sid}-{s['eta_date'] or ''}", f"{TEXT[st]}: {n}", f"{via}.{w}{why}", sid)
        if s["signature"] and st in ("shipped", "out_for_delivery"): notify("signature", f"sig-{sid}", "Signature needed", f"{n} needs someone home to sign.", sid)
        if s["stops"] is not None and s["stops"] <= 5 and s["status"] == "out_for_delivery": notify("stops5", f"stops-{sid}", f"{via} is {s['stops']} stops away", n, sid)

def tick(sn):
    """Time-based notifications."""
    now, d = int(time.time()), datetime.now(TZ); hide = prefs()["hide_items"]; today = d.date().isoformat()
    for s in sn["today"]:
        x = s.get("eta") or {}
        if s["status"] == "out_for_delivery" and x.get("mid") and x["basis"] == "historical":
            for k in (15, 30, 60):
                if 0 <= x["mid"] - now <= k * 60: notify(f"eta{k}", f"eta{k}-{s['id']}-{today}", f"{NAMES.get(s['carrier'], 'Delivery')} likely within {k} minutes", f"{label(s, hide)}. Predicted {clock(x['lo'])}–{clock(x['hi'])}, from past arrivals.", s["id"]); break
    for s in sn["waiting"]:
        if now - s["actual_ts"] > 3600: notify("unretrieved", f"wait-{s['id']}", "Package still outside", f"{label(s, hide)}, delivered {clock(s['actual_ts'])}.", s["id"], True)
    if "08:15" <= d.strftime("%H:%M") < "10:00":
        n, m = len(sn["today"]), sn["mail_today"]
        if n or m:
            f = min((x for x in (s.get("eta") for s in sn["today"]) if x and x.get("lo")), key=lambda x: x["lo"], default=None)
            notify("morning", f"am-{today}", "Today's deliveries", f"Good morning. {n} package{'s'*(n!=1)} and {m} piece{'s'*(m!=1)} of mail expected today." + (f" The first is likely between {clock(f['lo'])} and {clock(f['hi'])}." if f else ""))
    if "20:30" <= d.strftime("%H:%M") < "21:30" and (sn["delivered_today"] or sn["today"]):
        notify("evening", f"pm-{today}", "Delivery recap", f"{len(sn['delivered_today'])} arrived today, {len(sn['today'])} still expected, {len(sn['waiting'])} not confirmed picked up.")

SENSORS = [("packages_arriving_today","Packages arriving today","today"),("packages_arriving_tomorrow","Packages arriving tomorrow","tomorrow"),("packages_in_transit","Packages in transit","in_transit"),("packages_out_for_delivery","Packages out for delivery","ofd"),
 ("packages_delivered_today","Packages delivered today","delivered_today"),("expected_mail_today","Expected mail today","mail_today"),("delayed_packages","Delayed packages","delayed"),("unidentified_shipments","Unidentified shipments","unidentified"),
 ("delivery_exceptions","Delivery exceptions","exceptions"),("packages_awaiting_retrieval","Packages awaiting retrieval","waiting"),("next_delivery_eta","Next delivery ETA","next_eta"),("next_delivery_carrier","Next delivery carrier","next_carrier"),("next_delivery_item","Next delivery item","next_item")]
FEED = ("package_activity", "Package activity")
BINARY = [("package_delivered_today","Package delivered today","b_delivered"),("mail_expected","Mail expected","b_mail"),("delivery_imminent","Delivery imminent","b_imminent"),("signature_required","Signature required","b_sign")]
class Mqtt:
    def __init__(s): s.c = None; s.last = None; s.lastb = None
    def start(s):
        cfg = None
        if SUPERVISOR_TOKEN:
            r = httpx.get("http://supervisor/services/mqtt", headers=H, timeout=10)
            if r.status_code == 200: cfg = r.json()["data"]
        if not cfg: db.health("MQTT entities", "off", "No MQTT broker available"); return
        s.c = c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="deliveries"); c.username_pw_set(cfg["username"], cfg["password"]); c.will_set("deliveries/online", "offline", retain=True)
        c.on_connect = lambda *a: (s.discover(), db.health("MQTT entities", "ok")); c.on_disconnect = lambda *a: db.health("MQTT entities", "error", "Disconnected; retrying")
        c.connect_async(cfg["host"], int(cfg["port"])); c.loop_start()
    def discover(s):
        dev = {"identifiers": ["deliveries_app"], "name": "Deliveries", "manufacturer": "Self-hosted", "sw_version": VERSION}
        for dom, rows in (("sensor", SENSORS), ("binary_sensor", BINARY)):
            for oid, name, key in rows:
                cfg = {"unique_id": f"deliveries_{oid}", "default_entity_id": f"{dom}.{oid}", "name": name, "device": dev, "state_topic": "deliveries/state", "value_template": "{{ value_json.%s }}" % key, "availability_topic": "deliveries/online"}
                if key == "next_eta": cfg["device_class"] = "timestamp"
                elif dom == "sensor" and not key.startswith("next"): cfg["unit_of_measurement"] = "pieces" if key == "mail_today" else "packages"
                # One entity carries the short list; individual parcels never become entities, so the database stays small.
                if oid == "packages_arriving_today": cfg.update(json_attributes_topic="deliveries/list")
                s.c.publish(f"homeassistant/{dom}/deliveries/{oid}/config", json.dumps(cfg), retain=True)
        s.c.publish("homeassistant/sensor/deliveries/package_activity/config", json.dumps({"unique_id": "deliveries_package_activity", "default_entity_id": "sensor.package_activity", "name": "Package activity", "icon": "mdi:package-variant-closed", "device": dev,
            "state_topic": "deliveries/board", "value_template": "{{ value_json.open }}", "unit_of_measurement": "packages", "json_attributes_topic": "deliveries/board", "availability_topic": "deliveries/online"}), retain=True)
        s.c.publish("deliveries/online", "online", retain=True); s.last = None; s.lastb = None
    def publish(s, sn):
        if not s.c or not s.c.is_connected(): return
        hide = prefs()["hide_items"]; nx = min((x for x in sn["today"] if (x.get("eta") or {}).get("mid") or (x.get("eta") or {}).get("hi")), key=lambda x: x["eta"].get("mid") or x["eta"]["hi"], default=None) or (sn["today"] or [None])[0]
        t = nx and nx.get("eta") and (nx["eta"].get("mid") or nx["eta"].get("hi")); now = time.time()
        st = {k: len(sn[k]) if isinstance(sn[k], list) else sn[k] for _, _, k in SENSORS if k in sn}
        st.update(next_eta=datetime.fromtimestamp(t, TZ).isoformat(timespec="minutes") if t else None, next_carrier=NAMES.get(nx["carrier"], "Unknown") if nx else "None", next_item=label(nx, hide)[:200] if nx else "None",
                  b_delivered="ON" if sn["delivered_today"] else "OFF", b_mail="ON" if sn["mail_today"] else "OFF", b_sign="ON" if any(x["signature"] for x in sn["today"]) else "OFF",
                  b_imminent="ON" if any(x["status"] == "out_for_delivery" and ((x["stops"] is not None and x["stops"] <= 5) or ((x.get("eta") or {}).get("mid") and -900 <= x["eta"]["mid"] - now <= 1800)) for x in sn["today"]) else "OFF")
        ls = {"deliveries": [{"item": label(x, hide)[:80], "carrier": NAMES.get(x["carrier"], "Unknown"), "status": x["status"], "from": clock(x["eta"]["lo"]) if (x.get("eta") or {}).get("lo") else None, "to": clock(x["eta"]["hi"]) if (x.get("eta") or {}).get("hi") else None} for x in sn["today"][:10]]}
        from . import views
        bd = views.board(sn, hide); bd["open"] = sum(x["stage"] != "delivered" for x in bd["packages"]); b = json.dumps(bd, sort_keys=True)
        if b != s.lastb: s.lastb = b; s.c.publish("deliveries/board", b, retain=True)
        cur = json.dumps([st, ls], sort_keys=True)
        if cur != s.last: s.last = cur; s.c.publish("deliveries/state", json.dumps(st), retain=True); s.c.publish("deliveries/list", json.dumps(ls), retain=True)

async def listen(on_porch):
    """Live porch-package changes and taps on notification buttons."""
    import websockets
    while True:
        try:
            async with websockets.connect("ws://supervisor/core/websocket", max_size=2**24) as w:
                await w.recv(); await w.send(json.dumps({"type": "auth", "access_token": SUPERVISOR_TOKEN}))
                if json.loads(await w.recv())["type"] != "auth_ok": raise RuntimeError("Home Assistant refused the connection")
                await w.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "mobile_app_notification_action"}))
                await w.send(json.dumps({"id": 2, "type": "subscribe_trigger", "trigger": {"platform": "state", "entity_id": OPT["porch_package_entity"]}}))
                db.health("Home Assistant", "ok")
                async for m in w:
                    m = json.loads(m)
                    if m.get("type") != "event": continue
                    if m["id"] == 2: await asyncio.to_thread(on_porch)
                    else:
                        a = m["event"]["data"].get("action", "")
                        if a.startswith("DLV_") and a.rsplit("_", 1)[1].isdigit(): await asyncio.to_thread(act, int(a.rsplit("_", 1)[1]), "retrieved" if "GOT" in a else "missing", "phone")
        except Exception as e: db.health("Home Assistant", "error", e)
        await asyncio.sleep(20)

def act(sid, what, who):
    now, s = int(time.time()), db.one("SELECT * FROM shipments WHERE id=?", sid)
    if not s: return None
    if what == "retrieved":
        db.update("shipments", sid, retrieved_ts=s["retrieved_ts"] or now, missing=0)
        if s["status"] != "delivered": db.update("shipments", sid, status="delivered", actual_ts=now, actual_src="manual", reliability=.5, verify="manual")
    elif what == "missing": db.update("shipments", sid, missing=1, verify="conflict")
    elif what == "found": db.update("shipments", sid, missing=0)
    elif what == "archive": db.update("shipments", sid, archived=1)
    elif what == "unarchive": db.update("shipments", sid, archived=0)
    else: return None
    db.insert("events", shipment_id=sid, ts=now, status=what, text={"retrieved": "Picked up", "missing": "Reported missing", "found": "Found", "archive": "Archived", "unarchive": "Restored"}[what], source="you")
    db.audit(who, f"{what} #{sid}"); return db.one("SELECT * FROM shipments WHERE id=?", sid)
