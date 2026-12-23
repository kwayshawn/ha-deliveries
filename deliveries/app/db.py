import json, sqlite3, threading, time
from .config import DATA, DEMO

SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments(
 id INTEGER PRIMARY KEY, carrier TEXT, tracking TEXT, retailer TEXT, title TEXT, qty INTEGER, order_no TEXT,
 ship_key TEXT, amount REAL, status TEXT NOT NULL DEFAULT 'ordered', address TEXT NOT NULL DEFAULT 'unknown',
 promised_date TEXT, promised_from INTEGER, promised_to INTEGER, eta_date TEXT, eta_from INTEGER, eta_to INTEGER,
 stops INTEGER, ofd_ts INTEGER, shipped_ts INTEGER, ordered_ts INTEGER,
 reported_ts INTEGER, email_ts INTEGER, camera_ts INTEGER, actual_ts INTEGER, actual_src TEXT, reliability REAL,
 retrieved_ts INTEGER, signature INTEGER DEFAULT 0, instructions TEXT, origin TEXT, verify TEXT DEFAULT 'none',
 sender_ok INTEGER DEFAULT 1, archived INTEGER DEFAULT 0, missing INTEGER DEFAULT 0, manual INTEGER DEFAULT 0,
 visit_id INTEGER, weather TEXT, created_ts INTEGER, updated_ts INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ix_track ON shipments(tracking) WHERE tracking IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_order ON shipments(order_no);
CREATE INDEX IF NOT EXISTS ix_status ON shipments(status, archived);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, shipment_id INTEGER REFERENCES shipments(id) ON DELETE CASCADE,
 ts INTEGER, status TEXT, text TEXT, location TEXT, source TEXT, UNIQUE(shipment_id, ts, status, source));
CREATE TABLE IF NOT EXISTS messages(mid TEXT PRIMARY KEY, account INTEGER, ts INTEGER, sender TEXT, subject TEXT, kind TEXT, shipment_id INTEGER);
CREATE TABLE IF NOT EXISTS mail_days(day TEXT PRIMARY KEY, letters INTEGER, packages INTEGER, digest_ts INTEGER, state TEXT DEFAULT 'expected', state_ts INTEGER);
CREATE TABLE IF NOT EXISTS mailpieces(id INTEGER PRIMARY KEY, day TEXT, n INTEGER, image TEXT, ocr TEXT, sender_guess TEXT,
 state TEXT DEFAULT 'expected', state_ts INTEGER, UNIQUE(day, n));
CREATE TABLE IF NOT EXISTS visits(id INTEGER PRIMARY KEY, start_ts INTEGER, end_ts INTEGER, door_event TEXT UNIQUE, car_event TEXT,
 resident INTEGER DEFAULT 0, logo TEXT, snapshot TEXT, car_snapshot TEXT, clip TEXT, shipment_id INTEGER);
CREATE TABLE IF NOT EXISTS porch(id INTEGER PRIMARY KEY, on_ts INTEGER UNIQUE, off_ts INTEGER);
CREATE TABLE IF NOT EXISTS predictions(id INTEGER PRIMARY KEY, shipment_id INTEGER, ts INTEGER, day TEXT, lo INTEGER, mid INTEGER, hi INTEGER,
 method TEXT, model TEXT, official_from INTEGER, official_to INTEGER);
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, kind TEXT, label TEXT, secret TEXT, cursor TEXT, last_ok INTEGER, last_error TEXT, enabled INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS health(name TEXT PRIMARY KEY, state TEXT, detail TEXT, ts INTEGER, ok_ts INTEGER);
CREATE TABLE IF NOT EXISTS sent(key TEXT PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts INTEGER, who TEXT, what TEXT);
"""
_l = threading.RLock()
_c = None

def conn():
    global _c
    if _c is None:
        DATA.mkdir(parents=True, exist_ok=True)
        # Demonstration data always lives in its own file and can never mix with real deliveries.
        _c = sqlite3.connect(DATA / ("demo.sqlite" if DEMO else "deliveries.sqlite"), check_same_thread=False, isolation_level=None)
        _c.row_factory = sqlite3.Row
        _c.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;" + SCHEMA)
        have = {r[1] for r in _c.execute("PRAGMA table_info(shipments)")}
        for col, t in (("service", "TEXT"), ("checked_ts", "INTEGER"), ("delay", "TEXT")):
            if col not in have: _c.execute(f"ALTER TABLE shipments ADD COLUMN {col} {t}")
    return _c

def q(sql, *a):
    with _l: return [dict(r) for r in conn().execute(sql, a).fetchall()]
def one(sql, *a):
    r = q(sql, *a); return r[0] if r else None
def x(sql, *a):
    with _l: return conn().execute(sql, a)
def insert(t, **kv):
    return x(f"INSERT INTO {t}({','.join(kv)}) VALUES({','.join('?'*len(kv))})", *kv.values()).lastrowid
def update(t, id, **kv):
    if kv: x(f"UPDATE {t} SET {','.join(k+'=?' for k in kv)} WHERE id=?", *kv.values(), id)
def kv(k, default=None):
    r = one("SELECT v FROM kv WHERE k=?", k); return json.loads(r["v"]) if r else default
def setkv(k, v): x("INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, json.dumps(v))
def health(name, state, detail=""):
    now = int(time.time())
    x("INSERT INTO health VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET state=excluded.state,detail=excluded.detail,ts=excluded.ts,ok_ts=COALESCE(excluded.ok_ts,ok_ts)",
      name, state, str(detail)[:300], now, now if state == "ok" else None)
def audit(who, what): insert("audit", ts=int(time.time()), who=who or "", what=what[:300])
def snapshot():
    """Consistent copy, taken before each Home Assistant backup."""
    dst = sqlite3.connect(DATA / "backup.sqlite")
    with _l: conn().backup(dst)
    dst.close()

if __name__ == "__main__": snapshot()
