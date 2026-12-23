"""Direct carrier connections, using the owner's own developer keys. Each asks only about packages already
known to be coming here, and polls more often as delivery approaches."""
import re, time, uuid
from datetime import datetime
import httpx
from . import db, ingest
from .config import TZ
from .secrets_store import unseal

TOK = {}
NAMES = {"ups": "UPS", "fedex": "FedEx", "dhl": "DHL"}
OPEN = "('ordered','label','shipped','delayed','exception','attempted','pickup','out_for_delivery')"

def token(kind, s):
    t = TOK.get((kind, s["id"]))
    if t and t[1] > time.time() + 60: return t[0]
    if kind == "ups": r = httpx.post("https://onlinetools.ups.com/security/v1/oauth/token", auth=(s["id"], s["secret"]), data={"grant_type": "client_credentials"}, timeout=20)
    else: r = httpx.post("https://apis.fedex.com/oauth/token", data={"grant_type": "client_credentials", "client_id": s["id"], "client_secret": s["secret"]}, timeout=20)
    if r.status_code in (400, 401, 403): raise PermissionError(f"{NAMES[kind]} refused those keys")
    r.raise_for_status(); j = r.json(); TOK[kind, s["id"]] = (j["access_token"], time.time() + int(j.get("expires_in", 3000))); return j["access_token"]

def test(kind, s):
    if kind != "dhl": return bool(token(kind, s))
    r = httpx.get("https://api-eu.dhl.com/track/shipments", params={"trackingNumber": "0000000000"}, headers={"DHL-API-Key": s["secret"]}, timeout=20)
    return r.status_code not in (401, 403)          # "not found" still proves the key works

def _local(d, t="000000"):
    try: return int(datetime.strptime(d + (t or "000000")[:6].ljust(6, "0"), "%Y%m%d%H%M%S").replace(tzinfo=TZ).timestamp())
    except (ValueError, TypeError): return None
def _iso(s):
    try: d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError): return None
    return int((d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp())
day = lambda ts: datetime.fromtimestamp(ts, TZ).date().isoformat()
place = lambda *a: ", ".join(x.title() if x.isupper() and len(x) > 2 else x for x in a if x) or None

def status(text):
    """Plain-language carrier wording to one of our stages."""
    t = (text or "").lower()
    for k, p in (("delivered", r"^delivered|\bdelivered\b(?!.*(not|attempt))"), ("out_for_delivery", r"out for delivery|on (fedex )?vehicle for delivery|loaded on delivery vehicle"), ("attempted", r"attempt|\bnot in\b|could not deliver"),
                 ("pickup", r"ready for (customer )?pick|access point|hold at location"), ("return", r"return(ing|ed)? to (sender|shipper)"), ("delayed", r"delay|rescheduled|\blate\b"), ("exception", r"exception|damage|lost|address (issue|correction)"),
                 ("label", r"label (has been )?created|shipment information sent|order processed|ready for ups|pre-transit")):
        if re.search(p, t): return k
    return "shipped"

def ups(num, s):
    r = httpx.get(f"https://onlinetools.ups.com/api/track/v1/details/{num}", params={"locale": "en_US", "returnMilestones": "true"}, timeout=30, headers={"Authorization": "Bearer " + token("ups", s), "transId": uuid.uuid4().hex, "transactionSrc": "deliveries"})
    if r.status_code == 404: return None
    r.raise_for_status(); ship = (r.json().get("trackResponse", {}).get("shipment") or [{}])[0]; pk = next((p for p in ship.get("package") or [] if p.get("trackingNumber", num) == num), None)
    if not pk: return None
    acts = [{"ts": _local(a.get("date"), a.get("time")), "text": (a.get("status", {}).get("description") or "").strip(), "location": place(a.get("location", {}).get("address", {}).get("city"), a.get("location", {}).get("address", {}).get("stateProvince"))} for a in pk.get("activity") or []]
    cur = pk.get("currentStatus", {}); st = status(cur.get("description") or (acts[0]["text"] if acts else ""))
    dates = {d.get("type"): d.get("date") for d in pk.get("deliveryDate") or []}; tm = pk.get("deliveryTime") or {}; d = dates.get("RDD") or dates.get("SDD")
    if st in ("shipped", "label") and (dates.get("RDD") or re.search("delay", str(cur), re.I)): st = "delayed" if st == "shipped" else st
    return {"kind": st, "text": cur.get("description"), "acts": acts, "date": d, "first": dates.get("SDD"), "from": _local(d, tm["startTime"]) if d and tm.get("startTime") and tm.get("type") != "DEL" else None,
            "to": _local(d, tm["endTime"]) if d and tm.get("endTime") and tm.get("type") != "DEL" else None, "done": _local(dates.get("DEL"), tm.get("endTime")) if dates.get("DEL") else None, "service": (pk.get("service") or {}).get("description"),
            "signature": bool(re.search("signature", str(pk.get("additionalServices")), re.I)), "left": (pk.get("deliveryInformation") or {}).get("location")}

def fedex(num, s):
    r = httpx.post("https://apis.fedex.com/track/v1/trackingnumbers", headers={"Authorization": "Bearer " + token("fedex", s), "X-locale": "en_US"}, timeout=30, json={"includeDetailedScans": True, "trackingInfo": [{"trackingNumberInfo": {"trackingNumber": num}}]})
    r.raise_for_status(); t = (((r.json().get("output") or {}).get("completeTrackResults") or [{}])[0].get("trackResults") or [{}])[0]
    if t.get("error") or not t.get("latestStatusDetail"): return None
    L = t["latestStatusDetail"]; when = {d["type"]: _iso(d.get("dateTime")) for d in t.get("dateAndTimes") or []}; w = (t.get("estimatedDeliveryTimeWindow") or {}).get("window") or {}
    e = _iso(w.get("ends")) or when.get("ESTIMATED_DELIVERY"); loc = lambda x: place((x or {}).get("city"), (x or {}).get("stateOrProvinceCode"))
    return {"kind": status(L.get("statusByLocale") or L.get("description")), "text": L.get("description") or L.get("statusByLocale"), "acts": [{"ts": _iso(a.get("date")), "text": a.get("eventDescription") or "", "location": loc(a.get("scanLocation"))} for a in t.get("scanEvents") or []],
            "date": day(e).replace("-", "") if e else None, "first": None, "from": _iso(w.get("begins")), "to": _iso(w.get("ends")) or (e if e and datetime.fromtimestamp(e, TZ).hour else None), "done": when.get("ACTUAL_DELIVERY"), "service": (t.get("serviceDetail") or {}).get("description"),
            "signature": bool(re.search(r"signature (required|option)|direct signature|adult signature", str(t.get("specialHandlings") or t.get("shipmentDetails")), re.I)), "left": (t.get("deliveryDetails") or {}).get("locationDescription")}

def dhl(num, s):
    r = httpx.get("https://api-eu.dhl.com/track/shipments", params={"trackingNumber": num}, headers={"DHL-API-Key": s["secret"]}, timeout=30)
    if r.status_code == 404: return None
    r.raise_for_status(); t = (r.json().get("shipments") or [None])[0]
    if not t: return None
    L = t.get("status") or {}; loc = lambda x: ((x.get("location") or {}).get("address") or {}).get("addressLocality"); f = t.get("estimatedDeliveryTimeFrame") or {}; e = _iso(f.get("estimatedThrough")) or _iso(t.get("estimatedTimeOfDelivery"))
    st = {"delivered": "delivered", "pre-transit": "label", "failure": "exception"}.get(L.get("statusCode")) or status(L.get("description") or L.get("status"))
    return {"kind": st, "text": L.get("description") or L.get("status"), "acts": [{"ts": _iso(a.get("timestamp")), "text": a.get("description") or a.get("status") or "", "location": loc(a)} for a in t.get("events") or []], "date": day(e).replace("-", "") if e else None, "first": None,
            "from": _iso(f.get("estimatedFrom")), "to": _iso(f.get("estimatedThrough")), "done": _iso(L.get("timestamp")) if st == "delivered" else None, "service": (t.get("details") or {}).get("product", {}).get("productName"), "signature": False, "left": None}
FETCH = {"ups": ups, "fedex": fedex, "dhl": dhl}

def due(s, kind, now):
    age = now - (s["checked_ts"] or 0); today = day(now)
    gap = 600 if s["status"] == "out_for_delivery" else 1500 if s["eta_date"] and s["eta_date"] <= today else 7200
    return age >= gap * (2 if kind == "dhl" else 1)

def sync(acc, on_change=None, force=False):
    kind, s, now = acc["kind"], unseal(acc["secret"]), int(time.time()); carr = ("dhl", "dhl_ecom") if kind == "dhl" else (kind,)
    rows = db.q(f"SELECT * FROM shipments WHERE carrier IN ({','.join('?' * len(carr))}) AND tracking IS NOT NULL AND archived=0 AND status IN {OPEN} ORDER BY eta_date IS NULL, eta_date LIMIT 40", *carr)
    for r in rows:
        if not force and not due(r, kind, now): continue
        x = FETCH[kind](r["tracking"], s); db.update("shipments", r["id"], checked_ts=now)
        if x: apply(r, x, now, kind, on_change)
    db.update("accounts", acc["id"], last_ok=now, last_error=None)

def apply(r, x, now, kind, on_change=None):
    d = x["date"] and f"{x['date'][:4]}-{x['date'][4:6]}-{x['date'][6:]}"; f = x["first"] and f"{x['first'][:4]}-{x['first'][4:6]}-{x['first'][6:]}"
    if not r["promised_date"] and f and f != d: db.update("shipments", r["id"], promised_date=f)            # the carrier's original date, before the delay
    p = {"kind": x["kind"], "ts": now, "quiet": True, "numbers": [(r["carrier"], r["tracking"])], "carrier": r["carrier"], "eta_date": d if x["kind"] != "delivered" else None, "eta_from": x["from"], "eta_to": x["to"], "reported_ts": x["done"], "signature": x["signature"],
         "instructions": x["left"], "sender_ok": True, "subject": x["text"], "location": x["acts"][0]["location"] if x["acts"] else None}
    res = ingest.put(p, kind)
    if x["service"]: db.update("shipments", r["id"], service=x["service"][:80])
    for a in x["acts"][:40]:
        if a["ts"] and a["text"]: db.x("INSERT OR IGNORE INTO events(shipment_id,ts,status,text,location,source) VALUES(?,?,?,?,?,?)", r["id"], a["ts"], "scan", a["text"][:200], a["location"], kind)
    if on_change and any(st for _, st, _ in res): on_change(p, res)
