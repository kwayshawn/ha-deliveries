"""Clearly labelled demonstration data. Runs only with DEMO=1 and writes only to demo.sqlite."""
import random, time
from datetime import datetime, timedelta
from . import db, eta, ingest
from .config import DEMO, TZ
def seed():
    assert DEMO; random.seed(4); now = datetime.now(TZ); n = 0
    ts = lambda d, m: int((datetime(d.year, d.month, d.day, tzinfo=TZ) + timedelta(minutes=m)).timestamp())
    H = {"usps": (820, 25, .5), "amazon": (965, 55, .7), "ups": (1050, 45, .25), "fedex": (735, 70, .2)}
    items = ["Phone case", "LED night lights", "Cat6 patch cables", "Coffee filters", "Air filter 20x20", "Running shoes", "Desk lamp", "Paper towels"]
    for back in range(110, 0, -1):
        d = now.date() - timedelta(back)
        for c, (mu, sd, p) in H.items():
            if random.random() > p or c == "usps" and d.weekday() == 6: continue
            m = random.gauss(mu + (25 if d.weekday() > 4 else 0), sd); n += 1; a = ts(d, m); r = random.choice(["Amazon"] if c == "amazon" else ["Target", "Etsy", "Best Buy", "Nike"])
            w = (int(m // 60 - 2) * 60, int(m // 60 + 2) * 60) if c != "usps" else (None, 1260); w = w if c != "amazon" else (840, 1080)
            sid = db.insert("shipments", carrier=c, tracking=f"DEMO{n:06}", retailer=r, title=random.choice(items), order_no=f"D-{n}", amount=round(random.uniform(9, 90), 2), status="delivered", address="current", promised_date=d.isoformat(), eta_date=d.isoformat(), eta_from=w[0] and ts(d, w[0]), eta_to=ts(d, w[1]), promised_from=w[0] and ts(d, w[0]), promised_to=ts(d, w[1]),
                ofd_ts=ts(d, 500), reported_ts=a + 240, email_ts=a + 420, camera_ts=a if back < 60 else None, actual_ts=a, actual_src="camera", reliability=1 if back < 60 else .8, verify="full" if back < 60 else "carrier", retrieved_ts=a + random.randint(600, 14000), ordered_ts=a - 200000, archived=int(back > 13), created_ts=a, updated_ts=a, origin="email")
            db.insert("events", shipment_id=sid, ts=a, status="delivered", source="demo")
    eta.train(); T, t = now.date(), int(time.time())
    def live(**k): 
        ev = k.pop("ev", []); sid = db.insert("shipments", address="current", origin="email", created_ts=t, updated_ts=t - 600, **k)
        for a, s, x, l in ev: db.insert("events", shipment_id=sid, ts=a, status=s, text=x, location=l, source="demo")
    I = T.isoformat()
    live(carrier="amazon", tracking="TBA000000000001", retailer="Amazon", title="Rechargeable headlamp", order_no="D-900", status="out_for_delivery", eta_date=I, promised_date=I, eta_from=ts(T, 840), eta_to=ts(T, 1080), stops=12, ofd_ts=ts(T, 500), ev=[(ts(T, 500), "out_for_delivery", "Out for delivery", "Macon, GA"), (ts(T, 200), "scan", "Arrived at facility", "Atlanta, GA")])
    live(carrier="usps", tracking="DEMO900002", retailer="Etsy", title="Ceramic planter", status="out_for_delivery", eta_date=I, promised_date=I, eta_to=ts(T, 1260), ofd_ts=ts(T, 480), ev=[(ts(T, 480), "out_for_delivery", "Out for delivery", "Macon, GA")])
    live(carrier="ontrac", tracking="DEMO900003", retailer="Nike", title="Pegasus running shoes", status="out_for_delivery", eta_date=I, promised_date=I, eta_from=ts(T, 960), eta_to=ts(T, 1200), signature=1)
    live(carrier="ups", tracking="DEMO900004", retailer="Best Buy", title="27-inch monitor", status="shipped", eta_date=(T + timedelta(1)).isoformat(), promised_date=(T + timedelta(1)).isoformat(), ev=[(t - 90000, "scan", "Departed facility", "Louisville, KY"), (t - 30000, "scan", "Arrived at facility", "Chattanooga, TN")])
    live(carrier="fedex", tracking="DEMO900005", retailer="Target", title="Storage bins, set of 4", status="delayed", eta_date=(T + timedelta(3)).isoformat(), promised_date=(T + timedelta(1)).isoformat())
    live(carrier="uniuni", tracking="DEMO900006", status="shipped", eta_date=(T + timedelta(2)).isoformat())
    live(carrier="amazon", retailer="Amazon", title="Phone accessories", order_no="D-901", status="ordered")
    y = T - timedelta(1); live(carrier="amazon", retailer="Amazon", title="LED night lights", order_no="D-902", status="delivered", actual_ts=ts(y, 985), camera_ts=ts(y, 985), reported_ts=ts(y, 989), email_ts=ts(y, 991), verify="full", actual_src="camera", promised_date=y.isoformat(), instructions="Front door", weather='{"temp":54,"feels":51,"humidity":62,"rain":0,"code":2,"day":1}')
    for k in range(6):
        d = (T - timedelta(k)).isoformat(); L = [1, 2, 5, 0, 4, 2][k]; db.x("INSERT INTO mail_days VALUES(?,?,?,?,?,?)", d, L, [0, 1, 3, 2, 0, 0][k], t, "expected", None)
        for i in range(L): db.insert("mailpieces", day=d, n=i, sender_guess=["Sample Bank", None, "Sample Utility"][i % 3], state="received" if k > 1 else "expected")
    db.setkv("home_xy", [32.84, -83.63])
    for k, v in {"macon, ga": [32.8407, -83.6324], "atlanta, ga": [33.749, -84.388], "louisville, ky": [38.2527, -85.7585], "chattanooga, tn": [35.0456, -85.3097]}.items(): db.setkv("geo:" + k, v)
if __name__ == "__main__": db.conn(); seed()
