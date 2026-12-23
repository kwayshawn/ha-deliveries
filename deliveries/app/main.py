import asyncio, csv, hmac, io, logging, os, shutil, time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
import httpx
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from . import carrier_api, carriers, db, eta, evidence, ha, ingest, mailbox, ocr, parcel, views
from .config import DATA, DEMO, IS_HA_APP, MEDIA, OPT, SUPERVISOR_TOKEN, TZ
from .secrets_store import seal, unseal

os.umask(0o077); logging.basicConfig(level=OPT["log_level"].upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"); logging.getLogger("httpx").setLevel("WARNING")
log = logging.getLogger("deliveries"); STATIC = Path(__file__).parent / "static"; bus = ha.Mqtt(); PASSWORD = os.getenv("DASHBOARD_PASSWORD", ""); wake = {}

async def every(name, fn, secs):
    """Run forever; a failure is recorded, backed off and retried without touching the other jobs."""
    fails = 0; wake[name] = asyncio.Event()
    while True:
        try:
            r = await asyncio.to_thread(fn); fails = 0
            if r != "off": db.health(name, "ok", r or "")
            else: db.health(name, "off")
        except Exception as e: fails += 1; db.health(name, "error", f"{type(e).__name__}: {e}"); log.warning("%s failed: %s", name, e)
        wait = (secs() if callable(secs) else secs) * min(2 ** fails, 16)
        try: await asyncio.wait_for(wake[name].wait(), wait); wake[name].clear()
        except asyncio.TimeoutError: pass

def mail_pace():
    if db.one("SELECT 1 FROM shipments WHERE status='out_for_delivery' AND archived=0"): return 120
    if any('"done"' not in (a["cursor"] or "") for a in db.q("SELECT cursor FROM accounts WHERE kind='imap' AND enabled=1")): return 60
    return 300 if 6 <= datetime.now(TZ).hour < 22 else 1200

def job_mail():
    acc = db.q("SELECT * FROM accounts WHERE kind='imap' AND enabled=1"); bad = []
    if not acc: return "off"
    for a in acc:
        try: mailbox.sync(a, ha.on_change)
        except Exception as e:
            db.update("accounts", a["id"], last_error=str(e)[:200]); bad.append(a["label"])
            if "AUTH" in str(e).upper() or "expired" in str(e): ha.notify("auth", f"auth-{a['id']}-{datetime.now(TZ).date()}", "Email needs reconnecting", f"{a['label']} stopped accepting the sign-in.")
    if bad: raise RuntimeError("Could not read " + ", ".join(bad))
def job_parcel():
    a = db.one("SELECT * FROM accounts WHERE kind='parcel' AND enabled=1")
    if not a: return "off"
    parcel.sync(a, ha.on_change)
def job_carriers(force=False):
    acc = db.q("SELECT * FROM accounts WHERE kind IN ('ups','fedex','dhl') AND enabled=1"); bad = []
    if not acc: return "off"
    for a in acc:
        try: carrier_api.sync(a, ha.on_change, force)
        except Exception as e:
            db.update("accounts", a["id"], last_error=str(e)[:200]); bad.append(f"{a['label']}: {e}")
            if isinstance(e, PermissionError): ha.notify("auth", f"auth-{a['id']}-{datetime.now(TZ).date()}", f"{a['label']} needs reconnecting", str(e))
    if bad: raise RuntimeError("; ".join(bad)[:250])
def job_camera():
    if not OPT["frigate_url"] or DEMO: return "off"
    after = max(db.kv("frigate_after", 0) - 900, int(time.time()) - 8 * 86400); evidence.import_visits(after); evidence.import_porch(int(time.time()) - 11 * 86400 if not db.kv("porch_seeded") else int(time.time()) - 86400)
    db.setkv("porch_seeded", 1); db.setkv("frigate_after", int(time.time())); evidence.correlate()
    for sid in evidence.unmatched_packages(int(time.time())):
        if need(sid)["camera_ts"] < time.time() - 6 * 3600: continue          # old finds are listed, not announced
        ha.notify("unexpected", f"cam-{sid}", "Package with no tracking", "The door camera saw a package that no carrier has reported.", sid, True)
    now = int(time.time())
    for s in db.q("SELECT * FROM shipments WHERE status='delivered' AND camera_ts IS NULL AND verify='carrier' AND email_ts BETWEEN ? AND ?", now - 10800, now - 1800):
        if not db.one("SELECT 1 FROM visits WHERE start_ts BETWEEN ? AND ?", s["email_ts"] - 3600, now): ha.notify("discrepancy", f"nocam-{s['id']}", "Marked delivered, nobody seen", f"{ha.label(s, ha.prefs()['hide_items'])}: the door camera saw no one within an hour of the carrier's report.", s["id"], True)
def job_weather():
    if DEMO or not SUPERVISOR_TOKEN: return "off"
    c = httpx.get(evidence.HA + "/config", headers=evidence.H, timeout=10).json(); evidence.weather(c["latitude"], c["longitude"])
def job_model(): ingest.sweep(); return f"model {eta.train()['version']}"
def job_publish():
    if not DEMO: ingest.sweep()
    sn = views.snapshot(record=not DEMO); bus.publish(sn)
    if not DEMO: ha.tick(sn)
def job_clean():
    keep = db.kv("retention", {"clips": 180, "photos": 730, "mail": 365}); now = time.time()
    for pat, days in (("visits/*/clip.mp4", keep["clips"]), ("visits/*/*.jpg", keep["photos"]), ("mail/*/*.jpg", keep["mail"])):
        for f in MEDIA.glob(pat):
            if f.stat().st_mtime < now - days * 86400: f.unlink()
    db.x("DELETE FROM visits WHERE shipment_id IS NULL AND start_ts<?", int(now) - 30 * 86400); db.x("DELETE FROM sent WHERE ts<?", int(now) - 120 * 86400); db.x("DELETE FROM audit WHERE ts<?", int(now) - 365 * 86400); db.x("PRAGMA optimize")

@asynccontextmanager
async def life(app):
    db.conn(); MEDIA.mkdir(parents=True, exist_ok=True)
    for r in db.q("SELECT id,tracking FROM shipments WHERE carrier IN ('uniuni','speedx') AND origin='email' AND tracking IS NOT NULL"):
        if not carriers.find(r["tracking"]): db.x("DELETE FROM shipments WHERE id=?", r["id"])        # 1.0.1 read ordinary words as numbers
    if IS_HA_APP:
        try: i = httpx.get("http://supervisor/addons/self/info", headers=evidence.H, timeout=10).json()["data"]; db.setkv("panel_url", f"/hassio/ingress/{i['slug']}")
        except Exception as e: log.warning("panel address unknown: %s", e)
        try: bus.start()
        except Exception as e: db.health("MQTT entities", "error", e)
    jobs = [every("Prediction model", job_model, 6 * 3600), every("Dashboard and entities", job_publish, 60), every("Storage cleanup", job_clean, 86400)]
    if not DEMO: jobs += [every("Email", job_mail, mail_pace), every("Parcel app", job_parcel, lambda: 300 if mail_pace() == 120 else 900), every("Carrier connections", job_carriers, 300), every("Camera evidence", job_camera, 180), every("Weather", job_weather, 3600)]
    if IS_HA_APP: jobs.append(ha.listen(lambda: (wake["Camera evidence"].set() if "Camera evidence" in wake else None)))
    ts = [asyncio.create_task(j) for j in jobs]; yield
    for t in ts: t.cancel()

app = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
CSP = "default-src 'self'; img-src 'self' data: https://tile.openstreetmap.org; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'"

def authed(req):
    if DEMO: return True
    if IS_HA_APP: return req.client.host in ("172.30.32.2", "127.0.0.1")         # only Home Assistant's signed-in proxy
    try: return unseal(req.cookies.get("dlv", ""))["until"] > time.time()
    except Exception: return False

@app.middleware("http")
async def guard(req: Request, nxt):
    p = req.url.path
    if p != "/healthz" and not authed(req) and (IS_HA_APP or p.startswith(("/api/", "/media/")) and p != "/api/login"): return JSONResponse({"error": "sign in"}, 401)
    if req.method not in ("GET", "HEAD") and req.headers.get("x-deliveries") != "1": return JSONResponse({"error": "refused"}, 403)
    r = await nxt(req); r.headers.update({"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "strict-origin-when-cross-origin"})
    if p.startswith("/api/"): r.headers["Cache-Control"] = "no-store"
    elif not p.startswith("/media/"): r.headers["Cache-Control"] = "no-cache"
    return r

who = lambda r: r.headers.get("x-remote-user-name") or r.headers.get("x-remote-user-display-name") or "local"
def need(sid):
    s = db.one("SELECT * FROM shipments WHERE id=?", sid)
    if not s: raise HTTPException(404)
    return s

@app.get("/healthz")
def healthz(): db.one("SELECT 1 a"); return {"ok": True}
@app.post("/api/login")
def login(b: dict = Body()):
    time.sleep(.6)
    if not PASSWORD or not hmac.compare_digest(str(b.get("password", "")).encode(), PASSWORD.encode()): raise HTTPException(401)
    r = JSONResponse({"ok": True}); r.set_cookie("dlv", seal({"until": time.time() + 90 * 86400}), max_age=90 * 86400, httponly=True, samesite="strict", secure=os.getenv("COOKIE_SECURE", "1") == "1"); return r
@app.get("/api/overview")
def overview(): return {**views.snapshot(), "problems": db.q("SELECT name,detail FROM health WHERE state='error'"), "accounts": db.one("SELECT COUNT(*) n FROM accounts")["n"], "hour": datetime.now(TZ).hour}
@app.get("/api/shipments")
def shipments(q: str = "", carrier: str = "", status: str = "", show: str = "all", limit: int = 100, offset: int = 0):
    w, a = ["1=1"], []
    if q: w.append("(title LIKE ? OR retailer LIKE ? OR tracking LIKE ? OR order_no LIKE ?)"); a += [f"%{q[:80]}%"] * 4
    if carrier: w.append("carrier=?"); a.append(carrier)
    if status: w.append("status=?"); a.append(status)
    w.append({"open": "archived=0 AND status NOT IN ('delivered','cancelled','return')", "returns": "(status='return' OR id IN (SELECT shipment_id FROM events WHERE status='return'))", "orders": "order_no IS NOT NULL", "camera": "camera_ts IS NOT NULL", "unknown": "retailer IS NULL AND order_no IS NULL", "missing": "missing=1", "delivered": "status='delivered'"}.get(show, "1=1"))
    rows = db.q(f"SELECT * FROM shipments WHERE {' AND '.join(w)} ORDER BY COALESCE(actual_ts,updated_ts) DESC LIMIT ? OFFSET ?", *a, min(limit, 200), offset)
    return {"items": [views.deco(r) for r in rows], "total": db.one(f"SELECT COUNT(*) n FROM shipments WHERE {' AND '.join(w)}", *a)["n"]}
@app.get("/api/shipments/{sid}")
def shipment(sid: int):
    s = views.deco(need(sid), True); s["events"] = db.q("SELECT ts,status,text,location,source FROM events WHERE shipment_id=? ORDER BY ts DESC,id DESC", sid); s["emails"] = db.q("SELECT ts,sender,subject,kind FROM messages WHERE shipment_id=? ORDER BY ts DESC", sid)
    s["predictions"] = db.q("SELECT ts,lo,mid,hi,method FROM predictions WHERE shipment_id=? ORDER BY ts", sid); s["siblings"] = db.q("SELECT id,title,status FROM shipments WHERE order_no=? AND id!=?", s["order_no"], sid) if s["order_no"] else []; return s
@app.post("/api/shipments/{sid}/{what}")
def action(sid: int, what: str, req: Request):
    need(sid); r = ha.act(sid, what, who(req))
    if not r: raise HTTPException(400)
    return views.deco(r)
@app.patch("/api/shipments/{sid}")
def edit(sid: int, req: Request, b: dict = Body()):
    need(sid); u = {k: str(b[k])[:200] or None for k in ("title", "retailer") if k in b}
    if b.get("carrier") in carriers.NAMES: u["carrier"] = b["carrier"]
    if b.get("date"):
        try: d = datetime.strptime(b["date"], "%Y-%m-%d"); at = lambda t: int(datetime.strptime(f"{b['date']} {t}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp()) if t else None; u.update(eta_date=b["date"], eta_from=at(b.get("from")), eta_to=at(b.get("to")))
        except ValueError: raise HTTPException(400, "That date or time could not be read")
    db.update("shipments", sid, **u); db.audit(who(req), f"edited #{sid}"); return shipment(sid)
@app.post("/api/add")
def add(req: Request, b: dict = Body()):
    raw = str(b.get("tracking", "")).strip()[:60]; f = carriers.find(raw.upper(), b.get("carrier")); num = f[0] if f else ((b.get("carrier") if b.get("carrier") in carriers.NAMES else None), raw.upper().replace(" ", ""))
    if len(num[1]) < 6: raise HTTPException(400, "That doesn't look like a tracking number")
    r = ingest.put({"kind": "shipped", "ts": int(time.time()), "numbers": [num], "title": str(b.get("title", ""))[:120] or None, "eta_date": b.get("date") or None, "subject": "Added by you", "sender_ok": True}, "you"); db.update("shipments", r[0][0], manual=1); db.audit(who(req), f"added #{r[0][0]}"); return shipment(r[0][0])
@app.get("/api/mail")
def mail(days: int = 30):
    d = db.q("SELECT * FROM mail_days ORDER BY day DESC LIMIT ?", min(days, 400))
    for x in d: x["pieces"] = db.q("SELECT id,n,image,sender_guess,state FROM mailpieces WHERE day=? ORDER BY n", x["day"])
    return d
@app.post("/api/mail/{pid}/{state}")
def mailstate(pid: int, state: str, req: Request):
    if state not in ("received", "missing", "expected"): raise HTTPException(400)
    db.update("mailpieces", pid, state=state, state_ts=int(time.time())); db.audit(who(req), f"mail {pid} {state}"); return {"ok": True}
@app.post("/api/mailday/{day}/received")
def maildayok(day: str):
    db.x("UPDATE mailpieces SET state='received',state_ts=? WHERE day=? AND state='expected'", int(time.time()), day); db.x("UPDATE mail_days SET state='received',state_ts=? WHERE day=?", int(time.time()), day); return {"ok": True}
@app.get("/api/calendar")
def calendar(month: str):
    a = datetime.strptime(month, "%Y-%m").replace(tzinfo=TZ); b = (a + timedelta(32)).replace(day=1); out = {}
    for s in db.q("SELECT * FROM shipments WHERE actual_ts>=? AND actual_ts<? ORDER BY actual_ts", int(a.timestamp()), int(b.timestamp())): out.setdefault(eta.day(s["actual_ts"]).isoformat(), []).append(views.deco(s))
    for s in db.q("SELECT * FROM shipments WHERE archived=0 AND status NOT IN ('delivered','cancelled','return') AND eta_date>=? AND eta_date<?", a.date().isoformat(), b.date().isoformat()): out.setdefault(s["eta_date"], []).append(views.deco(s))
    return {"days": out, "mail": {m["day"]: m["letters"] for m in db.q("SELECT day,letters FROM mail_days WHERE day LIKE ?", month + "%")}}
GEO = {}
@app.get("/api/map")
def mapdata():
    home = db.kv("home_xy")
    if not home and SUPERVISOR_TOKEN: c = httpx.get(evidence.HA + "/config", headers=evidence.H, timeout=10).json(); home = [c["latitude"], c["longitude"]]; db.setkv("home_xy", home)
    pts = []
    for s in db.q("SELECT * FROM shipments WHERE archived=0 AND status NOT IN ('delivered','cancelled','return')"):
        ev = db.q("SELECT location,ts,text FROM events WHERE shipment_id=? AND location IS NOT NULL AND location!='' ORDER BY ts", s["id"]); path = [{**e, "xy": x} for e in ev[-8:] if (x := geocode(e["location"]))]
        if path: pts.append({"id": s["id"], "title": ha.label(s), "carrier": s["carrier"], "path": path})
    return {"home": home, "items": pts, "unlocated": db.one("SELECT COUNT(*) n FROM shipments WHERE archived=0 AND status NOT IN ('delivered','cancelled','return')")["n"] - len(pts)}
def geocode(place):
    """City-level only, cached forever, at most one lookup per second (OpenStreetMap's rule)."""
    k = "geo:" + place.lower()[:80]; v = db.kv(k)
    if v is not None: return v or None
    if DEMO or time.time() - GEO.get("t", 0) < 1.1: return None
    GEO["t"] = time.time()
    try: r = httpx.get("https://nominatim.openstreetmap.org/search", params={"q": place, "format": "json", "limit": 1}, headers={"User-Agent": "self-hosted-deliveries/1.0"}, timeout=10).json(); v = [float(r[0]["lat"]), float(r[0]["lon"])] if r else False
    except Exception: return None
    db.setkv(k, v); return v or None
@app.get("/api/analytics")
def analytics(): return views.analytics()
@app.get("/api/settings")
def settings():
    size = lambda p: sum(f.stat().st_size for f in MEDIA.glob(p) if f.is_file()); du = shutil.disk_usage(MEDIA)
    acc = db.q("SELECT id,kind,label,last_ok,last_error,cursor FROM accounts")
    for a in acc: c = __import__("json").loads(a.pop("cursor") or "{}"); a["history"] = "complete" if c.get("done") else f"{c['left']} older emails left" if "left" in c else "starting" if a["kind"] == "imap" else None
    return {"accounts": acc, "health": db.q("SELECT * FROM health ORDER BY name"), "prefs": ha.prefs(), "retention": db.kv("retention", {"clips": 180, "photos": 730, "mail": 365}), "storage": {"photos": size("visits/*/*.jpg"), "clips": size("visits/*/*.mp4"), "mail": size("mail/*/*.jpg"), "nphotos": len(list(MEDIA.glob("visits/*/*.jpg"))), "nclips": len(list(MEDIA.glob("visits/*/*.mp4"))), "free": du.free, "total": du.total},
            "phone": OPT["notify_service"], "move_in": OPT["move_in_date"], "audit": db.q("SELECT ts,who,what FROM audit ORDER BY id DESC LIMIT 15")}
@app.post("/api/settings")
def save(req: Request, b: dict = Body()):
    if "prefs" in b: db.setkv("prefs", {k: (bool(v) if isinstance(ha.PREFS[k], bool) else str(v)[:5]) for k, v in b["prefs"].items() if k in ha.PREFS})
    if "retention" in b: db.setkv("retention", {k: max(7, min(3650, int(b["retention"][k]))) for k in ("clips", "photos", "mail")})
    db.audit(who(req), "changed settings"); return {"ok": True}
@app.post("/api/accounts")
def account(req: Request, b: dict = Body()):
    k = b.get("provider")
    if k in carrier_api.NAMES:
        sec, label, kind = {"id": str(b.get("user", "")).strip(), "secret": str(b.get("password", "")).strip()}, carrier_api.NAMES[k], k
        try: ok = carrier_api.test(k, sec)
        except PermissionError as e: raise HTTPException(400, f"{e}. Check that both were copied fully and are the production keys, not test ones.")
        except httpx.HTTPError as e: raise HTTPException(400, f"Could not reach {label} ({type(e).__name__}).")
    elif k == "parcel": key = str(b.get("password", "")).strip(); sec, label, kind = {"key": key}, "Parcel app", "parcel"; r = httpx.get("https://api.parcel.app/external/deliveries/", headers={"api-key": key}, timeout=20); ok = r.status_code == 200 and r.json().get("success")
    else:
        host = mailbox.HOSTS.get(k) or str(b.get("host", "")).strip(); user, pw = str(b.get("user", "")).strip(), str(b.get("password", "")).strip(); pw = pw.replace(" ", "") if k in ("gmail", "yahoo") else pw; sec, label, kind = {"host": host, "user": user, "password": pw}, user, "imap"
        try: ok = mailbox.test(host, user, pw)
        except Exception as e: raise HTTPException(400, "The mail server refused that sign-in. Use an app password, not your normal password." if "LOGIN" in str(e).upper() or "AUTH" in str(e).upper() else f"Could not reach the mail server ({type(e).__name__}).")
    if not ok: raise HTTPException(400, "That key was not accepted.")
    db.x("DELETE FROM accounts WHERE label=? AND kind=?", label, kind); db.insert("accounts", kind=kind, label=label, secret=seal(sec)); db.audit(who(req), f"connected {label}")
    n = "Parcel app" if kind == "parcel" else "Email" if kind == "imap" else "Carrier connections"; n in wake and loop_set(n); return {"ok": True}
def loop_set(n): app.state.loop.call_soon_threadsafe(wake[n].set)
@app.middleware("http")
async def keeploop(req, nxt): app.state.loop = asyncio.get_running_loop(); return await nxt(req)
@app.post("/api/microsoft/start")
def ms1(b: dict = Body()): return mailbox.msft_start(str(b["client_id"]).strip())
@app.post("/api/microsoft/finish")
def ms2(req: Request, b: dict = Body()):
    t = mailbox.msft_poll(b["client_id"], b["device_code"])
    if not t: return {"ok": False}
    db.insert("accounts", kind="imap", label=b["user"], secret=seal({"host": mailbox.HOSTS["outlook"], "user": b["user"], "client_id": b["client_id"], "refresh": t})); db.audit(who(req), f"connected {b['user']}"); return {"ok": True}
@app.delete("/api/accounts/{aid}")
def disconnect(aid: int, req: Request): db.x("DELETE FROM accounts WHERE id=?", aid); db.audit(who(req), f"disconnected account {aid}"); return {"ok": True}
@app.post("/api/refresh")
def refresh():
    db.x("UPDATE shipments SET checked_ts=NULL WHERE archived=0 AND COALESCE(checked_ts,0)<?", int(time.time()) - 300)
    [loop_set(n) for n in ("Email", "Carrier connections", "Parcel app", "Camera evidence", "Dashboard and entities") if n in wake]; return {"ok": True}
@app.get("/api/export.csv")
def export():
    rows = db.q("SELECT * FROM shipments ORDER BY id"); f = io.StringIO(); w = csv.writer(f)
    safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in "=+-@" and v[:1] else v          # spreadsheets must not run email text as a formula
    if rows: w.writerow(rows[0].keys()); [w.writerow([safe(v) for v in r.values()]) for r in rows]
    return Response(f.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="deliveries.csv"'})
@app.get("/media/{path:path}")
def media(path: str):
    f = (MEDIA / path).resolve()
    if not f.is_relative_to(MEDIA.resolve()) or not f.is_file(): raise HTTPException(404)
    return FileResponse(f)
app.mount("/", StaticFiles(directory=STATIC, html=True))
