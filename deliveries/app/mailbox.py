"""Read-only mailbox sync. Folders are opened read-only and messages fetched with BODY.PEEK, so nothing is
ever marked read, moved or deleted. Bodies are parsed in memory and not kept."""
import email, imaplib, json, logging, re, time
from datetime import datetime, timedelta
import httpx
from . import db, emailparse, ingest, ocr
from .config import MEDIA, OPT, TZ
from .secrets_store import seal, unseal

log = logging.getLogger("mailbox")
HOSTS = {"gmail": "imap.gmail.com", "icloud": "imap.mail.me.com", "yahoo": "imap.mail.yahoo.com", "outlook": "outlook.office365.com"}
MS = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"
GM = ("(subject:(shipped OR shipping OR shipment OR delivery OR delivered OR deliver OR arriving OR tracking OR package OR order OR ordered OR dispatched OR refund OR return OR delayed) "
      "OR from:(usps.com OR ups.com OR fedex.com OR dhl.com OR ontrac.com OR uniuni.com OR shipveho.com OR amazon.com)) -category:promotions -category:social")
WANT = re.compile(r"ship|deliver|arriv|track|package|parcel|order|dispatch|refund|return|delay|daily digest|on (its|the) way", re.I)

def msft_start(client_id):
    r = httpx.post(MS + "/devicecode", data={"client_id": client_id, "scope": SCOPE}, timeout=20); r.raise_for_status(); return r.json()
def msft_poll(client_id, code):
    r = httpx.post(MS + "/token", data={"client_id": client_id, "device_code": code, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}, timeout=20).json()
    return r.get("refresh_token")

def connect(acc):
    s = unseal(acc["secret"]); c = imaplib.IMAP4_SSL(s["host"], int(s.get("port", 993)), timeout=60)
    if s.get("refresh"):
        t = httpx.post(MS + "/token", data={"client_id": s["client_id"], "refresh_token": s["refresh"], "grant_type": "refresh_token", "scope": SCOPE}, timeout=20).json()
        if "access_token" not in t: raise RuntimeError("Microsoft sign-in expired; reconnect the account")
        if t.get("refresh_token"): db.update("accounts", acc["id"], secret=seal({**s, "refresh": t["refresh_token"]}))
        c.authenticate("XOAUTH2", lambda _: f"user={s['user']}\1auth=Bearer {t['access_token']}\1\1".encode())
    else: c.login(s["user"], s["password"])
    return c

def test(host, user, password, port=993):
    c = imaplib.IMAP4_SSL(host, port, timeout=30)
    try: c.login(user, password); typ, _ = c.select("INBOX", readonly=True); return typ == "OK"
    finally:
        try: c.logout()
        except Exception: pass

def _folder(c, gmail):
    if gmail:
        for l in c.list()[1] or []:
            m = re.match(rb'\(([^)]*)\) "[^"]*" (.+)$', l or b"")
            if m and rb"\All" in m[1]: return m[2].decode()     # includes archived mail
    return "INBOX"

def _search(c, gmail, *crit):
    crit = list(crit) + (["X-GM-RAW", '"%s"' % GM] if gmail else [])
    typ, d = c.uid("SEARCH", None, *crit)
    if typ != "OK": raise RuntimeError(f"search refused: {d}")
    return sorted(int(u) for u in (d[0] or b"").split())

def _process(acc, c, uids, on_change, live, gmail, progress):
    for i in range(0, len(uids), 50):
        chunk = uids[i:i + 50]; want = chunk
        if not gmail:
            typ, d = c.uid("FETCH", ",".join(map(str, chunk)), "(UID BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])"); want = []
            for part in d:
                if isinstance(part, tuple):
                    h = email.message_from_bytes(part[1], policy=email.policy.default)
                    if WANT.search(str(h["Subject"] or "")): want.append(int(re.search(rb"UID (\d+)", part[0])[1]))
        for u in want:
            typ, d = c.uid("FETCH", str(u), "(BODY.PEEK[])")
            raw = next((p[1] for p in d or [] if isinstance(p, tuple)), None)
            if not raw: continue
            try: handle(raw, acc["id"], on_change if live else None)
            except Exception as e: log.warning("message %s could not be parsed: %s", u, type(e).__name__)
        progress(chunk[-1])

def handle(raw, account, on_change=None):
    p = emailparse.parse(raw)
    if not p["kind"] or db.one("SELECT 1 FROM messages WHERE mid=?", p["mid"]): return None
    if p["kind"] == "digest": res = ingest.digest(p, save_scan, ocr.read)
    else:
        if not p.get("title") or not p.get("retailer"): ocr.assist(p)
        res = ingest.put(p)
    db.x("INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?,?,?)", p["mid"], account, p["ts"], p["sender"], p["subject"], p["kind"], res[0][0] if res else None)
    if on_change: on_change(p, res)
    return p, res

def save_scan(day, n, data):
    f = MEDIA / "mail" / day / f"{n}.jpg"; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(data)
    return f"mail/{day}/{n}.jpg"

def sync(acc, on_change=None, budget=240):
    """New mail first, then the last 90 days, then everything older, resuming where it stopped."""
    cur, t0 = json.loads(acc["cursor"] or "{}"), time.time()
    save = lambda: db.update("accounts", acc["id"], cursor=json.dumps(cur))
    c = connect(acc)
    try:
        gmail = unseal(acc["secret"])["host"] == "imap.gmail.com"
        typ, _ = c.select(_folder(c, gmail), readonly=True)
        if typ != "OK": raise RuntimeError("mailbox could not be opened")
        val = (c.response("UIDVALIDITY")[1] or [b"0"])[0]; val = (val or b"0").decode()
        if cur.get("val") not in (None, val): cur.clear()           # server renumbered; messages table prevents repeats
        cur["val"] = val
        if "split" not in cur: cur["split"] = (datetime.now(TZ) - timedelta(90)).strftime("%d-%b-%Y")
        new = [u for u in _search(c, gmail, "UID", f"{cur.get('uid', 0) + 1}:*", "SINCE", cur["split"]) if u > cur.get("uid", 0)]
        def fwd(u): cur["uid"] = u; save()
        _process(acc, c, new, on_change, cur.get("ready", False), gmail, fwd)
        cur["ready"] = True; save()
        if not cur.get("done"):
            old = [u for u in _search(c, gmail, "BEFORE", cur["split"]) if u > cur.get("back", 0)]
            cur["left"] = len(old)
            for i in range(0, len(old), 100):
                if time.time() - t0 > budget: break
                def back(u): cur["back"] = u; cur["left"] = sum(x > u for x in old); save()
                _process(acc, c, old[i:i + 100], None, False, gmail, back)
            else: cur["done"], cur["left"] = True, 0
            save()
        db.update("accounts", acc["id"], last_ok=int(time.time()), last_error=None)
    finally:
        try: c.logout()
        except Exception: pass
