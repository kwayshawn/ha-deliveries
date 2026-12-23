"""Read models shared by the dashboard, Home Assistant entities and notifications."""
import json, time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import mean, median
from . import carriers, db, eta
from .config import DEMO, TZ, VERSION

def deco(s, full=False):
    s["carrier_name"] = carriers.NAMES.get(s["carrier"], "Unknown carrier"); s["link"] = carriers.link(s["carrier"], s["tracking"]) if s["sender_ok"] or s["tracking"] else None
    s["eta"] = eta.predict(s); s["delay"] = json.loads(s["delay"]) if s["delay"] else None; s["punctual"] = eta.punctuality(s) if s["status"] == "delivered" else None
    s["weather"] = json.loads(s["weather"]) if s["weather"] else None
    acct, svc = carriers.ups_parts(s["tracking"]); s["service"] = s["service"] or svc; s["sender_hint"] = None; s["unconfirmed"] = bool(s["archived"] and s["status"] in ("label", "shipped", "delayed", "out_for_delivery", "attempted", "pickup"))
    if acct and not s["retailer"]:
        # Every UPS shipper has its own account code, so an earlier package can reveal who this one is from.
        m = db.one("SELECT retailer FROM shipments WHERE tracking LIKE ? AND retailer IS NOT NULL ORDER BY updated_ts DESC LIMIT 1", f"1Z{acct}%"); s["sender_hint"] = m and m["retailer"]
    s["unidentified"] = not s["retailer"] and not s["order_no"] and not s["manual"]
    if s["visit_id"]:
        v = db.one("SELECT * FROM visits WHERE id=?", s["visit_id"]); s["media"] = {k: v[k] for k in ("snapshot", "car_snapshot", "clip")} if v else None
        if full and v: s["visit"] = {k: v[k] for k in ("start_ts", "end_ts", "logo")}
    return s

def snapshot(record=False):
    now = int(time.time()); td = datetime.now(TZ).date(); T, M = td.isoformat(), (td + timedelta(1)).isoformat(); W = (td + timedelta(7)).isoformat(); t0 = int(datetime(td.year, td.month, td.day, tzinfo=TZ).timestamp())
    live = [deco(s) for s in db.q("SELECT * FROM shipments WHERE archived=0")]
    op = [s for s in live if s["status"] not in ("delivered", "cancelled", "return")]
    if record: [eta.record(s, s["eta"]) for s in op]
    dt = lambda s: (s["eta"] or {}).get("date") or s["eta_date"]
    key = lambda s: ((s["eta"] or {}).get("mid") or (s["eta"] or {}).get("hi") or 9e12, s["id"])
    done = [s for s in live if s["status"] == "delivered"]
    md = db.one("SELECT * FROM mail_days WHERE day=?", T)
    r = {"now": now, "demo": DEMO, "version": VERSION,
     "today": sorted((s for s in op if s["status"] == "out_for_delivery" and (dt(s) or T) >= T and (dt(s) or T) == T or dt(s) == T), key=key), "tomorrow": [s for s in op if dt(s) == M],
     "week": [s for s in op if dt(s) and T <= dt(s) <= W], "ofd": [s for s in op if s["status"] == "out_for_delivery"], "in_transit": [s for s in op if s["status"] in ("shipped", "delayed")],
     "awaiting": [s for s in op if s["status"] in ("ordered", "label")], "delayed": [s for s in op if s["status"] == "delayed" or (dt(s) and dt(s) < T) or (s["promised_date"] and s["eta_date"] and s["eta_date"] > s["promised_date"])],
     "delivered_today": [s for s in done if (s["actual_ts"] or 0) >= t0], "signature": [s for s in op if s["signature"]], "exceptions": [s for s in live if s["status"] in ("exception", "attempted") or s["missing"]],
     "unidentified": [s for s in live if s["unidentified"] and (s["status"] != "delivered" or not s["retrieved_ts"])], "waiting": [s for s in done if not s["retrieved_ts"] and not s["missing"] and (s["actual_ts"] or 0) > now - 3 * 86400],
     "mail_today": md["letters"] if md else 0, "mail_known": bool(md), "mail_state": md and md["state"], "digest_packages": md["packages"] if md else 0}
    return r

STAGE = {"ordered": "Ordered", "label": "Label created", "shipped": "In transit", "delayed": "Delayed", "exception": "Problem", "attempted": "Delivery attempted", "pickup": "Ready for pickup", "out_for_delivery": "Out for delivery", "delivered": "Delivered"}
def when(s):
    """Short arrival text for the wall dashboard."""
    c = lambda t: datetime.fromtimestamp(t, TZ).strftime("%-I:%M %p").replace(":00", ""); e = s["eta"] or {}; now = datetime.now(TZ).date()
    dl = lambda d: "Today" if d == now else "Tomorrow" if d == now + timedelta(1) else "Yesterday" if d == now - timedelta(1) else d.strftime("%a, %b %-d")
    if s["status"] == "delivered": return f"{dl(datetime.fromtimestamp(s['actual_ts'], TZ).date())}, {c(s['actual_ts'])}" if s["actual_ts"] else "Delivered"
    d = e.get("date") or s["eta_date"]
    if not d: return "No date yet"
    d = datetime.fromisoformat(d).date()
    if d < now: return "Was due " + ("yesterday" if dl(d) == "Yesterday" else dl(d))
    return dl(d) + (f", {c(e['lo'])} to {c(e['hi'])}" if e.get("lo") and e.get("hi") else f", by {c(e['hi'])}" if e.get("hi") else "")

def board(sn, hide=False):
    """Everything the wall dashboard shows: open packages by arrival, then the newest updates."""
    nm = lambda s: (None if hide else s["title"]) or (f"{s['retailer']} order" if s["retailer"] else None) or (f"Probably from {s['sender_hint']}" if s.get("sender_hint") else f"{s['carrier_name']} package")
    rows = [deco(s) for s in db.q("SELECT * FROM shipments WHERE archived=0 AND status NOT IN ('cancelled','return')")]; rows = [r for r in rows if r["status"] != "delivered" or (r["actual_ts"] or 0) > sn["now"] - 2 * 86400]
    rows.sort(key=lambda r: (r["status"] == "delivered", (r["eta"] or {}).get("date") or r["eta_date"] or "9", (r["eta"] or {}).get("mid") or (r["eta"] or {}).get("hi") or 9e12, -(r["actual_ts"] or 0)))
    out = []
    for r in rows[:18]:
        ev = db.one("SELECT ts,text,status,location FROM events WHERE shipment_id=? AND source!='you' ORDER BY ts DESC,id DESC LIMIT 1", r["id"]) or {}
        out.append({"id": r["id"], "item": nm(r)[:60], "store": (r["retailer"] or "")[:30], "carrier": r["carrier_name"], "stage": r["status"], "status": STAGE.get(r["status"], r["status"]), "when": when(r), "last": (ev.get("text") or "")[:90], "place": ev.get("location"), "ts": ev.get("ts"), "sign": bool(r["signature"]) and r["status"] != "delivered", "stops": r["stops"] if r["status"] == "out_for_delivery" else None, "why": (r["delay"] or {}).get("head"), "whysure": (r["delay"] or {}).get("sure"), "facts": ((r["delay"] or {}).get("facts") or [])[:2], "out": bool(r["status"] == "delivered" and not r["retrieved_ts"])})
    ids = {r["id"]: nm(r)[:60] for r in rows}
    ev = [e for e in db.q("SELECT shipment_id i,ts,status,text,location FROM events WHERE source!='you' AND ts>? ORDER BY ts DESC,id DESC LIMIT 60", sn["now"] - 10 * 86400) if e["i"] in ids]
    return {"packages": out, "activity": [{"item": ids[e["i"]], "ts": e["ts"], "text": (e["text"] if e["status"] == "scan" else STAGE.get(e["status"], e["text"]) or "")[:90], "place": e["location"], "stage": e["status"]} for e in ev[:14]]}

def analytics():
    rows = db.q("SELECT * FROM shipments"); cur = [r for r in rows if r["status"] == "delivered" and r["address"] == "current" and r["actual_ts"]]
    mdl = db.kv("model") or {"carriers": {}}; dl = db.kv("delays", {}); by = defaultdict(list); [by[r["carrier"] or "unknown"].append(r) for r in cur]
    C = []
    for c, v in sorted(by.items(), key=lambda i: -len(i[1])):
        t = sorted(eta.mod(r["actual_ts"]) for r in v); n = len(t); pc = Counter(eta.punctuality(r) for r in v); known = sum(k for p, k in pc.items() if p != "Not enough information")
        bt = ((mdl["carriers"].get(c) or {}).get("bt")) or None
        ofd = [r["actual_ts"] - r["ofd_ts"] for r in v if r["ofd_ts"] and 0 < r["actual_ts"] - r["ofd_ts"] < 64800]
        C.append({"carrier": c, "name": carriers.NAMES.get(c, "Unidentified"), "n": n, "first": t[0], "last": t[-1], "median": median(t), "lo": t[int(.1 * (n - 1))], "hi": t[int(.9 * (n - 1) + .5)], "spread": t[int(.9 * (n - 1) + .5)] - t[int(.1 * (n - 1))], "punctual": dict(pc),
                  "ontime": round(100 * sum(pc[k] for k in ("On time", "Early", "A day early")) / known) if known >= 5 else None, "known": known, "delay": dl.get(c), "ofd": round(mean(ofd) / 60) if ofd else None, "bt": bt})
    heat = [[0] * 24 for _ in range(7)]
    for r in cur: d = datetime.fromtimestamp(r["actual_ts"], TZ); heat[d.weekday()][d.hour] += 1
    mon, spend = Counter(), defaultdict(float)
    for r in rows:
        if r["status"] == "delivered" and r["actual_ts"]: mon[datetime.fromtimestamp(r["actual_ts"], TZ).strftime("%Y-%m")] += 1
    seen = set()
    for r in rows:
        if r["amount"] and r["order_no"] not in seen and r["status"] != "cancelled": seen.add(r["order_no"]); spend[datetime.fromtimestamp(r["ordered_ts"] or r["created_ts"], TZ).strftime("%Y-%m")] += r["amount"]
    out = [r["retrieved_ts"] - r["actual_ts"] for r in cur if r["retrieved_ts"] and r["retrieved_ts"] > r["actual_ts"]]
    wet = lambda w: [abs(r["actual_ts"] - r["m"]) for r in w]
    rain = {"wet": 0, "dry": 0}; med = {c["carrier"]: c["median"] for c in C}
    g = {"wet": [], "dry": []}
    for r in cur:
        if r["weather"]: g["wet" if json.loads(r["weather"])["rain"] > .02 else "dry"].append(eta.mod(r["actual_ts"]) - med[r["carrier"] or "unknown"])
    visits = [v["end_ts"] - v["start_ts"] for v in db.q("SELECT v.* FROM visits v JOIN shipments s ON s.visit_id=v.id")]
    return {"totals": {"found": len(rows), "delivered": sum(r["status"] == "delivered" for r in rows), "current": len(cur), "previous": sum(r["address"] == "previous" for r in rows), "camera": sum(bool(r["camera_ts"]) for r in rows), "unidentified": sum(not r["retailer"] and not r["order_no"] for r in rows),
             "no_tracking": sum(r["origin"] == "camera" for r in rows), "mail": (db.one("SELECT SUM(letters) n FROM mail_days")["n"] or 0), "mail_days": db.one("SELECT COUNT(*) n FROM mail_days")["n"]},
        "carriers": C, "heat": heat, "months": sorted(mon.items())[-12:], "spend": [[k, round(v, 2)] for k, v in sorted(spend.items())[-12:]], "retailers": Counter(r["retailer"] for r in rows if r["retailer"]).most_common(8),
        "outside_min": round(median(out) / 60) if out else None, "outside_n": len(out), "rain": {k: {"n": len(v), "shift": round(median(v))} for k, v in g.items() if len(v) >= 5}, "visit_s": round(median(visits)) if visits else None, "visit_n": len(visits),
        "live30": eta.live_accuracy(30), "live90": eta.live_accuracy(90), "model": {"version": mdl.get("version"), "ts": mdl.get("ts")}, "log": db.kv("model_log", [])}
