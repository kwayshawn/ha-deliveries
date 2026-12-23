"""Personal arrival prediction.

Learns when each carrier actually reaches this house. Several simple estimators compete in a walk-forward
backtest (each delivery is predicted using only earlier ones) and the best one per carrier is used. Window
width comes from real past errors, and a confidence percentage is shown only once there are enough scored
predictions to measure it."""
import time
from datetime import datetime, timedelta
from statistics import mean, median
from . import db
from .config import TZ

HALF_LIFE, MIN_USE, MIN_TEST, MIN_CONF, TARGET = 60, 4, 6, 30, 0.8
mod = lambda ts: (lambda d: d.hour * 60 + d.minute + d.second / 60)(datetime.fromtimestamp(ts, TZ))
day = lambda ts: datetime.fromtimestamp(ts, TZ).date()

def wq(pairs, p):
    pairs = sorted(pairs); tot = sum(w for _, w in pairs); acc = 0
    for v, w in pairs:
        acc += w
        if acc >= p * tot: return v
    return pairs[-1][0]

def weights(hist, t, dow=False):
    return [(h["m"], h["rel"] * 0.5 ** (max(0, t - h["ts"]) / 86400 / HALF_LIFE) *
             ((3 if day(h["ts"]).weekday() == day(t).weekday() else 2 if (day(h["ts"]).weekday() > 4) == (day(t).weekday() > 4) else 1) if dow else 1)) for h in hist]

def m_mean(h, t, o): return mean(x["m"] for x in h)
def m_recent(h, t, o): return wq(weights(h, t), .5)
def m_weekday(h, t, o): return wq(weights(h, t, True), .5)
def m_window(h, t, o):
    """Recent median, restricted to the carrier's own window when there is one."""
    w = weights(h, t)
    if o:
        inside = [(m, k) for m, k in w if o[0] <= m <= o[1]]
        if len(inside) >= 3: return wq(inside, .5)
        return min(max(wq(w, .5), o[0]), o[1])
    return wq(w, .5)
METHODS = {"average": m_mean, "recent": m_recent, "weekday": m_weekday, "window": m_window}
LABEL = {"average": "plain historical average", "recent": "recent-weighted median", "weekday": "weekday-weighted median", "window": "recent median inside the official window"}

def history(carrier=None):
    rows = db.q("SELECT id,carrier,actual_ts,reliability,eta_from,eta_to FROM shipments WHERE status='delivered' AND address='current' AND actual_ts IS NOT NULL" + (" AND carrier=?" if carrier else "") + " ORDER BY actual_ts", *([carrier] if carrier else []))
    out, last = [], {}
    for r in rows:
        # Boxes dropped together are one visit, not several independent observations.
        if r["carrier"] in last and r["actual_ts"] - last[r["carrier"]] < 600: continue
        last[r["carrier"]] = r["actual_ts"]
        o = (mod(r["eta_from"]) if r["eta_from"] else 480, mod(r["eta_to"])) if r["eta_to"] and day(r["eta_to"]) == day(r["actual_ts"]) else None
        out.append({"ts": r["actual_ts"], "m": mod(r["actual_ts"]), "rel": r["reliability"] or .5, "o": o, "carrier": r["carrier"]})
    return out

def score(errs):
    a = [abs(e) for e in errs]
    return {"n": len(a), "mae": round(mean(a), 1), "median": round(median(a), 1), "rmse": round(mean(e * e for e in errs) ** .5, 1), **{f"w{k}": round(100 * sum(e <= k for e in a) / len(a)) for k in (15, 30, 60)}}

def spread(errs):
    a = sorted(abs(e) for e in errs); return a[min(len(a) - 1, int(TARGET * (len(a) + 1)))] if a else None

def backtest(h):
    """Predict every delivery from strictly earlier ones."""
    errs = {k: [] for k in METHODS}; off = []; paired = {k: [] for k in METHODS}; cover = {k: [] for k in METHODS}
    for i in range(MIN_USE, len(h)):
        # same-day deliveries would not have been known in time
        past = [x for x in h[:i] if day(x["ts"]) < day(h[i]["ts"])]
        if len(past) < MIN_USE: continue
        for k, f in METHODS.items():
            e = h[i]["m"] - f(past, h[i]["ts"], h[i]["o"])
            if len(errs[k]) >= MIN_TEST: cover[k].append(abs(e) <= max(15, spread(errs[k])))
            errs[k].append(e)
            if h[i]["o"]: paired[k].append(e)
        if h[i]["o"]: off.append(h[i]["m"] - sum(h[i]["o"]) / 2)
    if not errs["recent"]: return None
    best = min(errs, key=lambda k: mean(abs(e) for e in errs[k])) if len(errs["recent"]) >= MIN_TEST else "recent"
    c = cover[best]
    dow = {}
    for x, e in zip(h[-len(errs[best]):], errs[best]): dow.setdefault(day(x["ts"]).weekday(), []).append(abs(e))
    return {"best": best, "scores": {k: score(v) for k, v in errs.items()}, "official": score(off) if off else None, "vs_official": score(paired[best]) if off else None,
            "spread": max(15, spread(errs[best])), "coverage": round(100 * mean(c)) if len(c) >= MIN_CONF else None, "tested": len(c),
            "weekday": {k: round(mean(v)) for k, v in dow.items()}, "errors": [round(e) for e in errs[best]][-60:]}

def delays():
    """Median lag between the camera seeing a delivery and the carrier or its email saying so."""
    out = {}
    for c in {r["carrier"] for r in db.q("SELECT DISTINCT carrier FROM shipments WHERE camera_ts IS NOT NULL")}:
        for key, col in (("report", "reported_ts"), ("email", "email_ts")):
            v = [r["d"] for r in db.q(f"SELECT {col}-camera_ts d FROM shipments WHERE carrier=? AND camera_ts IS NOT NULL AND {col} IS NOT NULL", c)]
            if len(v) >= 5: out.setdefault(c, {})[key] = int(median(v)); out[c][key + "_n"] = len(v)
    return out

def train():
    old = db.kv("model") or {"version": 0, "carriers": {}}
    db.setkv("delays", delays())
    res = {}
    for c in {h["carrier"] for h in history() if h["carrier"]}:
        h = history(c); bt = backtest(h)
        res[c] = {"n": len(h), "bt": bt}
        prev = (old["carriers"].get(c) or {}).get("bt")
        # Keep the previous choice unless the new one wins on the same, current data (automatic rollback).
        if bt and prev and prev["best"] != bt["best"] and bt["scores"][prev["best"]]["mae"] - bt["scores"][bt["best"]]["mae"] < 1: bt["best"] = prev["best"]
    model = {"version": old["version"] + 1, "ts": int(time.time()), "carriers": res}
    db.setkv("model", model)
    log = db.kv("model_log", [])[-59:] + [{"v": model["version"], "ts": model["ts"], "mae": {c: r["bt"]["scores"][r["bt"]["best"]]["mae"] for c, r in res.items() if r["bt"]}}]
    db.setkv("model_log", log); return model

def predict(s, now=None):
    """Prediction for one open shipment, or a plain statement of why there is none."""
    now = now or int(time.time())
    if s["status"] in ("delivered", "cancelled", "return", "ordered", "label", "pickup"): return None
    d = s["eta_date"] or (day(now).isoformat() if s["status"] == "out_for_delivery" else None)
    if s["status"] == "out_for_delivery" and d < day(now).isoformat() and s["ofd_ts"] and day(s["ofd_ts"]) == day(now): d = day(now).isoformat()
    if not d: return {"basis": "none", "why": "None of your connected sources has given a delivery date yet."}
    if d < day(now).isoformat(): return {"basis": "none", "date": d, "why": "The expected date has passed with no delivery confirmation."}
    noon = int(datetime.fromisoformat(d + "T12:00").replace(tzinfo=TZ).timestamp()); at = lambda m: noon + int(round((m - 720) * 60))
    o = (mod(s["eta_from"]) if s["eta_from"] else None, mod(s["eta_to"])) if s["eta_to"] and day(s["eta_to"]).isoformat() == d else None
    # Only what was known before that day may be used.
    h = [x for x in history(s["carrier"]) if day(x["ts"]).isoformat() < d]
    bt = ((db.kv("model") or {}).get("carriers", {}).get(s["carrier"]) or {}).get("bt")
    name = s["carrier"] and __import__("app.carriers", fromlist=["NAMES"]).NAMES.get(s["carrier"], s["carrier"]) or "This carrier"
    if len(h) < MIN_USE:
        why = f"{name} has {len(h)} timed deliveries at this address; {MIN_USE} are needed before I predict."
        if o: return {"basis": "official", "date": d, "lo": at(o[0]) if o[0] is not None else None, "hi": at(o[1]), "why": "Carrier's own window. " + why}
        return {"basis": "none", "date": d, "why": why}
    if o and o[0] is not None and bt and bt["official"] and bt["official"]["n"] >= MIN_TEST and bt["official"]["mae"] < bt["vs_official"]["mae"]:
        return {"basis": "official", "date": d, "lo": at(o[0]), "mid": at(sum(o) / 2), "hi": at(o[1]), "why": f"{name}'s own window has been closer than my prediction here ({bt['official']['mae']:.0f} against {bt['vs_official']['mae']:.0f} minutes average miss), so I'm using theirs."}
    k = bt["best"] if bt else "recent"
    win = (o[0] if o[0] is not None else 480, o[1]) if o else None
    mid = METHODS[k](h, noon, win); w = weights(h, noon)
    sp = bt["spread"] if bt else max(30, (wq(w, .9) - wq(w, .1)) / 2)
    lo, hi = mid - sp, mid + sp
    note = []
    if d == day(now).isoformat() and mod(now) > lo:
        n = mod(now); late = [(m, x) for m, x in w if m > n]
        if len(late) >= 3: mid, lo, hi = wq(late, .5), n, max(wq(late, .85), n + 15); note.append(f"it has not come by {datetime.fromtimestamp(now, TZ):%-I:%M %p}, so only later past arrivals count")
        elif win and win[1] > n: lo, hi, mid = n, win[1], (n + win[1]) / 2; note.append("later than almost every past arrival, so this falls back to the official window")
        else: return {"basis": "none", "date": d, "why": f"Later than every one of {len(h)} past {name} arrivals here. It may still come tonight, but history gives no useful time."}
    if win and k == "window" and not note: lo, hi = max(lo, win[0]), min(hi, win[1])
    if hi - lo < 15: lo, hi = mid - 8, mid + 8
    conf = bt["coverage"] if bt and not note else None
    return {"basis": "historical", "date": d, "lo": at(lo), "mid": at(mid), "hi": at(hi), "method": k, "n": len(h), "confidence": conf, "tested": bt["tested"] if bt else 0, "model": (db.kv("model") or {}).get("version"),
            "why": f"{LABEL[k].capitalize()} of {len(h)} past {name} arrivals at this house" + (f"; {note[0]}" if note else "") + "." + ("" if conf else " Not enough scored predictions yet to state a percentage.")}

def record(s, p):
    if not p or p["basis"] != "historical": return
    last = db.one("SELECT * FROM predictions WHERE shipment_id=? ORDER BY ts DESC LIMIT 1", s["id"])
    if last and last["day"] == p["date"] and abs(last["mid"] - p["mid"]) < 300: return
    db.insert("predictions", shipment_id=s["id"], ts=int(time.time()), day=p["date"], lo=p["lo"], mid=p["mid"], hi=p["hi"], method=p["method"], model=str(p["model"]), official_from=s["eta_from"], official_to=s["eta_to"])

def live_accuracy(days):
    """Error of the last prediction made at least 30 minutes ahead of each real delivery."""
    rows = db.q("""SELECT s.carrier, s.actual_ts a, p.* FROM shipments s JOIN predictions p ON p.id=(SELECT id FROM predictions WHERE shipment_id=s.id AND ts<=s.actual_ts-1800 ORDER BY ts DESC LIMIT 1)
                   WHERE s.actual_ts>?""", int(time.time()) - days * 86400)
    if not rows: return None
    return {**score([(r["a"] - r["mid"]) / 60 for r in rows]), "inside": round(100 * sum(r["lo"] <= r["a"] <= r["hi"] for r in rows) / len(rows))}

def punctuality(s):
    """Against the original promise, never a revised one."""
    if s["status"] != "delivered" or not s["actual_ts"] or not s["promised_date"]: return "Not enough information"
    delta = (day(s["actual_ts"]) - datetime.fromisoformat(s["promised_date"]).date()).days
    if delta < 0: return "A day early" if delta == -1 else "Early"
    if delta > 0: return "A day late" if delta == 1 else "Significantly late"
    if s["promised_to"]:
        if s["actual_ts"] > s["promised_to"] + 300: return "Late" if s["actual_ts"] < s["promised_to"] + 7200 else "Significantly late"
        if s["promised_from"] and s["actual_ts"] < s["promised_from"] - 300: return "Early"
    return "On time"
