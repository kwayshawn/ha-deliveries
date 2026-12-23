"""Merge facts from every source into one shipment record per physical package."""
import time
from datetime import datetime
from . import db
from .config import OPT, TZ

RANK = {"ordered": 0, "label": 1, "shipped": 2, "delayed": 2, "exception": 2, "attempted": 2, "pickup": 2, "out_for_delivery": 3, "delivered": 9, "cancelled": 9, "return": 9}
OPEN = ("ordered", "label", "shipped", "delayed", "exception", "attempted", "pickup", "out_for_delivery")
HEAD = {"ordered": "Order placed", "label": "Label created", "shipped": "In transit", "delayed": "Delayed", "exception": "Delivery problem", "attempted": "Delivery attempted",
        "pickup": "Ready for pickup", "out_for_delivery": "Out for delivery", "delivered": "Delivered", "cancelled": "Cancelled", "return": "Return started"}

def address_for(text, ts):
    """Current home is used to train arrival times; earlier homes never are."""
    if OPT["home_street"] and OPT["home_street"].lower() in (text or "").lower(): return "current"
    if not OPT["move_in_date"]: return "unknown"
    return "current" if datetime.fromtimestamp(ts, TZ).date().isoformat() >= OPT["move_in_date"] else "previous"

def _find(p, num):
    """The existing record this message is about, or None."""
    if num and (r := db.one("SELECT * FROM shipments WHERE tracking=?", num[1])): return r
    o, k = p.get("order_no"), p.get("ship_key")
    if k and (r := db.one("SELECT * FROM shipments WHERE ship_key=?", k)) and not (num and r["tracking"]): return r
    if not o: return None
    rows = [r for r in db.q("SELECT * FROM shipments WHERE order_no=? ORDER BY id", o)
            if not (num and r["tracking"]) and not (k and r["ship_key"])]
    if p["kind"] in ("cancelled", "return"): return rows[0] if len(rows) == 1 else next((r for r in rows if r["title"] == p.get("title")), None)
    same = [r for r in rows if p.get("title") and r["title"] == p["title"]]
    for group in (same, rows):
        live = [r for r in group if r["status"] in OPEN]
        if live: return max(live, key=lambda r: RANK[r["status"]])
        if p["kind"] == "delivered" or RANK[p["kind"]] < 2:
            near = [r for r in group if abs((r["email_ts"] or 0) - p["ts"]) < 43200 or RANK[p["kind"]] < 2]
            if near: return near[0]

def put(p, source="email"):
    """Apply parsed facts. Returns [(shipment_id, new_status or None, is_new)]."""
    out = []
    for num in (p.get("numbers") or [None]):
        r, now, new = _find(p, num), int(time.time()), False
        st = p["kind"]
        if r is None:
            if st in ("return", "cancelled"): continue
            new = True
            sid = db.insert("shipments", status="ordered" if st != "label" else "label", origin=source, created_ts=now, updated_ts=p["ts"], sender_ok=int(p.get("sender_ok", True)))
            r = db.one("SELECT * FROM shipments WHERE id=?", sid)
        u = {}
        def fill(**kv):
            for a, b in kv.items():
                if b not in (None, "") and r[a] in (None, "", 0): u[a] = b
        fill(retailer=p.get("retailer"), title=p.get("title"), order_no=p.get("order_no"), ship_key=p.get("ship_key"), amount=p.get("amount"), qty=p.get("qty"),
             tracking=num and num[1], instructions=p.get("instructions"), signature=int(bool(p.get("signature"))))
        c = num[0] if num else p.get("carrier")
        if c and (not r["carrier"] or num and not r["tracking"]): u["carrier"] = c
        if p.get("sender_ok"): u["sender_ok"] = 1
        addr = address_for(p.get("text"), p["ts"])
        if addr != "unknown" and r["address"] != "current": u["address"] = addr
        newest = p["ts"] >= (r["updated_ts"] or 0)
        if p.get("eta_date"):
            # The first promise is kept for good, so later revisions cannot flatter a carrier's record.
            if not r["promised_date"]: u.update(promised_date=p["eta_date"], promised_from=p.get("eta_from"), promised_to=p.get("eta_to"))
            elif r["promised_date"] == p["eta_date"] and not r["promised_to"] and p.get("eta_to") and st not in ("delayed",): u.update(promised_from=p.get("eta_from"), promised_to=p["eta_to"])
            if newest: u.update(eta_date=p["eta_date"], eta_from=p.get("eta_from"), eta_to=p.get("eta_to"))
        changed = None
        if st in RANK and st != r["status"] or new:
            if RANK[st] >= 9 and r["status"] != "delivered" or r["status"] not in ("delivered", "cancelled", "return") and RANK[st] >= RANK[r["status"]] - (1 if RANK[st] == 2 else 0) and (newest or RANK[st] > RANK[r["status"]]) \
               or st == "return" and r["status"] == "delivered":
                u["status"] = changed = st
        if p.get("stops") is not None and newest: u["stops"] = p["stops"]
        if st == "ordered": fill(ordered_ts=p["ts"])
        if st == "shipped": fill(shipped_ts=p["ts"])
        if st == "out_for_delivery": fill(ofd_ts=p["ts"])
        if st == "delivered":
            fill(reported_ts=p.get("reported_ts"))
            if source == "email" and (not r["email_ts"] or p["ts"] < r["email_ts"]): u["email_ts"] = p["ts"]
            u["archived"] = 0
        if newest: u["updated_ts"] = p["ts"]
        db.update("shipments", r["id"], **u)
        if changed or not p.get("quiet"): db.x("INSERT OR IGNORE INTO events(shipment_id,ts,status,text,location,source) VALUES(?,?,?,?,?,?)", r["id"], p["ts"], st, p.get("why") or p.get("subject") or HEAD.get(st), p.get("location"), source)
        settle(r["id"])
        out.append((r["id"], changed, new))
    return out

def settle(sid):
    """Choose the best evidence for when the package physically arrived."""
    r = db.one("SELECT * FROM shipments WHERE id=?", sid)
    if r["status"] not in ("delivered", "return"): return
    delays = db.kv("delays", {}).get(r["carrier"] or "", {})
    if r["camera_ts"]: t, src, rel = r["camera_ts"], "camera", 1.0 if r["verify"] == "full" else 0.9
    elif r["reported_ts"]: t, src, rel = r["reported_ts"] - delays.get("report", 0), "carrier", 0.8
    elif r["email_ts"]: t, src, rel = r["email_ts"] - delays.get("email", 0), "email", 0.6
    else: return
    if r["actual_src"] == "manual": return
    db.update("shipments", sid, actual_ts=int(t), actual_src=src, reliability=rel, verify=r["verify"] if r["verify"] in ("full", "partial", "conflict") else "carrier")

def digest(p, save_image, ocr):
    db.x("INSERT INTO mail_days(day,letters,packages,digest_ts) VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET letters=excluded.letters,packages=excluded.packages,digest_ts=excluded.digest_ts", p["day"], p["letters"], p["packages"], p["ts"])
    for i in range(p["letters"]):
        if db.one("SELECT 1 FROM mailpieces WHERE day=? AND n=?", p["day"], i): continue
        img = save_image(p["day"], i, p["images"][i]) if i < len(p["images"]) else None
        txt = ocr(img) if img else None
        db.insert("mailpieces", day=p["day"], n=i, image=img, ocr=txt, sender_guess=guess(txt))
    res = []
    for num in p["numbers"]:
        res += put({"kind": "shipped", "ts": p["ts"], "carrier": "usps", "numbers": [num], "eta_date": p["day"], "subject": "Listed in USPS Informed Delivery", "sender_ok": p["sender_ok"], "text": OPT["home_street"]}, "informed_delivery")
    return res

def guess(txt):
    import re
    for l in (txt or "").splitlines()[:6]:
        l = l.strip(" .,-_|")
        if len(l) > 3 and re.search(r"[A-Za-z]{3}", l) and not re.search(r"\d{5}|presort|postage|paid|first.class|permit", l, re.I): return l[:60]

def sweep():
    """Close out records that stopped updating; nothing is deleted."""
    now = int(time.time()); past = lambda d: datetime.fromtimestamp(now - d * 86400, TZ).date().isoformat()
    # Many senders never confirm delivery. Silence is recorded as "no confirmation", never as delivered.
    db.x("""UPDATE shipments SET archived=1 WHERE archived=0 AND missing=0 AND signature=0 AND updated_ts<? AND status IN ('label','shipped','delayed','out_for_delivery','attempted','pickup')
            AND (eta_date<? OR (eta_date IS NULL AND updated_ts<?) OR status='out_for_delivery')""", now - 3 * 86400, past(3), now - 21 * 86400)
    # Informed Delivery lists a package once and never confirms it, so it closes the day after it was due.
    db.x("UPDATE shipments SET archived=1 WHERE archived=0 AND missing=0 AND origin='informed_delivery' AND retailer IS NULL AND status='shipped' AND eta_date<?", past(1))
    db.x("UPDATE shipments SET archived=1 WHERE archived=0 AND status='ordered' AND manual=0 AND (eta_date<? OR (eta_date IS NULL AND updated_ts<?))", past(3), now - 14 * 86400)
    db.x("UPDATE shipments SET archived=1 WHERE archived=0 AND status IN ('ordered','label','shipped','delayed','exception','attempted','pickup','out_for_delivery') AND updated_ts<?", now - 45 * 86400)
    db.x("UPDATE shipments SET archived=1 WHERE archived=0 AND status IN ('delivered','cancelled','return') AND COALESCE(actual_ts,updated_ts)<?", now - 14 * 86400)
