"""Optional: Parcel app (Premium). One documented API that covers hundreds of carriers with scan locations."""
import re, time
from datetime import datetime
import httpx
from . import db, ingest
from .config import TZ
from .secrets_store import unseal
ST = {0: "delivered", 2: "shipped", 3: "pickup", 4: "out_for_delivery", 6: "attempted", 7: "exception", 8: "label"}
MAP = (("usps","usps"),("ups","ups"),("fedex","fedex"),("amz","amazon"),("amazon","amazon"),("dhlecom","dhl_ecom"),("dhl","dhl"),("ontrac","ontrac"),("laser","ontrac"),("uniuni","uniuni"),("speedx","speedx"),("veho","veho"),("gls","gls"),("yun","yunexpress"),("cainiao","cainiao"),("yanwen","yanwen"),("gofo","gofo"))

def _t(s):
    for f in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%B %d, %Y %H:%M", "%A, %B %d, %Y %I:%M %p", "%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%B %d, %Y"):
        try: return int(datetime.strptime(s.strip(), f).replace(tzinfo=TZ).timestamp())
        except ValueError: pass

def sync(acc, on_change=None):
    r = httpx.get("https://api.parcel.app/external/deliveries/", params={"filter_mode": "recent"}, headers={"api-key": unseal(acc["secret"])["key"]}, timeout=30)
    r.raise_for_status(); d = r.json()
    if not d.get("success"): raise RuntimeError(d.get("error_message") or "Parcel refused the request")
    now = int(time.time())
    for x in d["deliveries"]:
        st = ST.get(x["status_code"])
        if not st: continue
        c = next((v for k, v in MAP if k in x["carrier_code"].lower()), None); evs = [(e, _t(e.get("date") or "")) for e in x.get("events", [])]; last = next(((e, t) for e, t in evs if t), (None, None))
        a, b = x.get("timestamp_expected"), x.get("timestamp_expected_end"); a = a or _t(x.get("date_expected") or ""); timed = bool(x.get("timestamp_expected") or re.search(r"[1-9]\d?:\d\d", x.get("date_expected") or ""))
        p = {"kind": st, "ts": min(last[1] or now, now), "numbers": [(c, x["tracking_number"])], "title": x.get("description") or None, "carrier": c, "sender_ok": True, "subject": (last[0] or {}).get("event"), "location": (last[0] or {}).get("location"),
             "eta_date": datetime.fromtimestamp(a, TZ).date().isoformat() if a and st != "delivered" else None, "eta_from": a if timed and b else None, "eta_to": b if b else a if timed else None, "reported_ts": last[1] if st == "delivered" else None}
        res = ingest.put(p, "parcel")
        for e, t in evs:
            if t: db.x("INSERT OR IGNORE INTO events(shipment_id,ts,status,text,location,source) VALUES(?,?,?,?,?,?)", res[0][0] if res else None, t, "scan", e["event"][:200], e.get("location"), "parcel")
        if on_change and res and any(s for _, s, _ in res): on_change(p, res)
    db.update("accounts", acc["id"], last_ok=now, last_error=None)
