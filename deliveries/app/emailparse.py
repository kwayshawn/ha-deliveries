"""Turn one email into structured shipment facts.

Email is untrusted input: HTML is reduced to text, remote content is never fetched, and links are never
stored or shown (tracking links are rebuilt from the tracking number)."""
import email, email.policy, re
from datetime import date, datetime, timedelta
from email.utils import parseaddr, parsedate_to_datetime
from bs4 import BeautifulSoup
from . import carriers, delay
from .config import TZ

RETAIL = {"amazon.com":"Amazon","walmart.com":"Walmart","target.com":"Target","bestbuy.com":"Best Buy","apple.com":"Apple","costco.com":"Costco","samsclub.com":"Sam's Club",
 "homedepot.com":"Home Depot","lowes.com":"Lowe's","ebay.com":"eBay","etsy.com":"Etsy","shein.com":"SHEIN","sheinemail.com":"SHEIN","temu.com":"Temu","temuemail.com":"Temu",
 "aliexpress.com":"AliExpress","tiktokshop.com":"TikTok Shop","shop.app":"Shop","nike.com":"Nike","adidas.com":"adidas","newegg.com":"Newegg","chewy.com":"Chewy",
 "wayfair.com":"Wayfair","cvs.com":"CVS","walgreens.com":"Walgreens"}
PLATFORM = ("shopifyemail.com","shopify.com","klaviyomail.com","shipstation.com","narvar.com","aftership.com","route.com","parcellab.com")
# Marketing and account mail that mentions deliveries but is not about one.
NOISE_SENDER = re.compile(r"^(store-news|customer-reviews|enews|news|newsletter|marketing|promo|deals|offers|mcinfo|accountconfirm)", re.I)
NOISE_SUBJ = re.compile(r"(passcode|password|profile was changed|user ids?\b|review it on|did your .* meet|rate your|get it delivered free|ships? free|free shipping|% off|sale\b|deals?\b|welcome to|leave a review|how did we do|time to order|skill is now linked|gets? noticed)", re.I)
KIND = [("cancelled", r"\bcancell?ed\b|cancellation"), ("return", r"\breturn (request|label|started|received|confirmed)|\brefund(ed)?\b|your return"),
 ("attempted", r"delivery attempt|attempted (to deliver|delivery)|missed (you|delivery)|unable to deliver|couldn.t deliver"),
 ("delayed", r"\bdelay(ed)?\b|running late|arriving late|new (estimated )?delivery date|rescheduled"),
 ("exception", r"delivery exception|\bexception\b|problem with (your )?(delivery|package|shipment)|action (needed|required).*(delivery|package)|undeliverable"),
 ("delivered", r"\bdelivered\b(?! free)"), ("out_for_delivery", r"out for delivery|arriving today|is arriving now|is nearby|stops away|will (be delivered|arrive) today|delivery today|is on its way to you now"),
 ("label", r"label (has been )?created|shipping label|shipment information (sent|received)|preparing (your )?(order|shipment)|ready to ship"),
 ("shipped", r"\bshipped\b|on (its|the) way|has shipped|shipment (from|is)|in transit|scheduled (for )?delivery|package (is )?(coming|arriving)|arriving (tomorrow|soon)|delivery (update|scheduled)|tracking (number|info)"),
 ("ordered", r"\bordered\b|order (confirm|received|placed|#)|confirmation of your order|thanks? (you )?for your (order|purchase)|your .{0,30}order\b|receipt")]
KIND = [(k, re.compile(p, re.I)) for k, p in KIND]
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
DAYS = "monday tuesday wednesday thursday friday saturday sunday".split()

def domain(addr): return addr.rsplit("@", 1)[-1].lower()
def _match(dom, table):
    for k, v in table.items():
        if dom == k or dom.endswith("." + k): return v

def body(msg):
    plain, html = "", ""
    for p in msg.walk():
        if p.is_multipart() or p.get_content_disposition() == "attachment": continue
        t = p.get_content_type()
        if t not in ("text/plain", "text/html"): continue
        try: s = p.get_content()
        except Exception: s = (p.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if t == "text/plain": plain += s
        else: html += s
    raw = plain
    if html:
        soup = BeautifulSoup(html[:3_000_000], "html.parser")
        hrefs = " ".join(a.get("href", "") for a in soup.find_all("a"))
        for t in soup(["script", "style", "head", "title"]): t.decompose()
        txt = soup.get_text("\n")
        raw = txt if len(txt.strip()) > 40 else plain
    else: hrefs = " ".join(re.findall(r"https?://\S+", plain))
    raw = re.sub(r"[\u034f\u200b-\u200f\u2060\ufeff\u00ad\u2007]", "", raw).replace("\u00a0", " ").replace("\u202f", " ")
    raw = re.sub(r"[ \t]+", " ", raw); raw = re.sub(r"\s*\n\s*", "\n", raw).strip()
    return raw[:60000], hrefs[:60000]

def _clock(h, m, ap, ap2=None):
    h, m, ap = int(h), int(m or 0), (ap or ap2 or "").lower().replace(".", "")
    if h > 12 or h == 0 and ap: return None
    if ap.startswith("p") and h != 12: h += 12
    if ap.startswith("a") and h == 12: h = 0
    return h * 60 + m

def window(t):
    T = r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?"
    m = re.search(T + r"\s*(?:-|–|—|to|and)\s*" + r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)", t, re.I)
    if m:
        a, b = _clock(m[1], m[2], m[3], m[6]), _clock(m[4], m[5], m[6])
        if a is not None and b is not None:
            if a > b and not m[3]: a -= 720
            if 0 <= a < b: return a, b
    m = re.search(r"\b(?:by|before)\s+(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)", t, re.I)
    if m and (b := _clock(m[1], m[2], m[3])): return None, b
    return None, None

def when(t, sent):
    """First delivery date in a phrase, relative to the day the email was sent."""
    low, d0 = t.lower(), sent.date()
    if re.search(r"\b(today|tonight)\b", low): return d0
    if "tomorrow" in low: return d0 + timedelta(1)
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", low)
    mo = (MONTHS[m[1]], int(m[2]), m[3]) if m else None
    if not mo and (m := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", low)): mo = (int(m[1]), int(m[2]), m[3])
    if mo:
        try:
            y = int(mo[2]) + (2000 if len(mo[2]) == 2 else 0) if mo[2] else d0.year
            d = date(y, mo[0], mo[1])
            if not mo[2] and (d0 - d).days > 60: d = date(y + 1, mo[0], mo[1])   # December mail about January
            return d if -3 <= (d - d0).days <= 120 else None
        except ValueError: return None
    for i, n in enumerate(DAYS):
        if re.search(rf"\b{n}\b", low): return d0 + timedelta((i - d0.weekday()) % 7)

ETA = re.compile(r"(?:arriv(?:ing|es?)|(?:estimated|scheduled|expected|guaranteed)\s+(?:delivery|arrival)(?:\s+date)?|deliver(?:y|ed)\s+(?:date|by|on|window)|will be delivered|expected (?:by|on)|get it (?:by|on))[\s:]*([^\n]{0,60}(?:\n[^\n]{0,60}){0,3})", re.I)

def eta(text, subject, sent):
    for src in (subject, text[:8000]):
        for m in ETA.finditer(src):
            d = when(m[0], sent)
            if d: return d, *window(m[0])
    return None, None, None

DTIME = re.compile(r"(?:delivered|delivery (?:date|time))[^\n]{0,80}(?:\n[^\n]{0,60}){0,3}", re.I)
def stated_time(text, sent):
    """The carrier's own delivery clock time, when the email prints one."""
    for m in DTIME.finditer(text[:8000]):
        c = re.search(r"\b(\d{1,2}):(\d{2})\s*([ap]\.?m\.?)", m[0], re.I)
        if c and (mins := _clock(*c.groups())) is not None:
            d = when(m[0], sent) or sent.date()
            t = datetime(d.year, d.month, d.day, mins // 60, mins % 60, tzinfo=TZ)
            if timedelta(0) <= sent - t + timedelta(minutes=2) < timedelta(days=3): return int(t.timestamp())

def title(subject, text, retailer):
    s = re.sub(r"[\u201c\u201d]", '"', subject)
    m = re.search(r'"([^"]{3,120})"', s)
    if m: return m[1].strip()
    m = re.search(r"(?:ordered|shipped|delivered|out for delivery|arriving \w+)\s*:?\s*(\d+) items?:?\s*(.+)$", s, re.I)
    if m: return m[2].strip()
    m = re.search(r"\n([^\n]{8,120})\n(?:[^\n]*\n){0,2}?(?:qty|quantity)\b", "\n" + text, re.I)
    if m and not re.search(r"https?:|order|total|\$", m[1], re.I): return m[1].strip()

def parse(raw):
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    subj = re.sub(r"\s+", " ", str(msg.get("Subject", ""))).strip()
    try: sent = parsedate_to_datetime(str(msg.get("Date"))).astimezone(TZ)
    except Exception: sent = datetime.now(TZ)
    dom, local = domain(addr), addr.split("@")[0]
    out = {"mid": str(msg.get("Message-ID") or f"{addr}|{sent.timestamp()}|{subj}").strip(), "ts": int(sent.timestamp()), "sender": addr.lower(),
           "subject": subj[:200], "kind": None}
    auth = " ".join(str(v) for v in msg.get_all("Authentication-Results", [])).lower()
    out["sender_ok"] = not auth or "dkim=pass" in auth or "dmarc=pass" in auth
    if dom.endswith("informeddelivery.usps.com"): return {**out, **digest(msg, subj, sent)}
    hint, retailer = _match(dom, carriers.SENDERS), _match(dom, RETAIL)
    if NOISE_SENDER.match(local) or NOISE_SUBJ.search(subj): return out
    text, hrefs = body(msg)
    kind = next((k for k, p in KIND if p.search(subj)), None)
    nums = carriers.find(subj + "\n" + text, hint)
    if not nums: nums = [n for n in carriers.find(hrefs, hint) if n[0] in ("ups", "amazon", "usps")]      # links are full of random codes
    order = re.search(r"\b(\d{3}-\d{7}-\d{7})\b", subj + text + hrefs) or \
            re.search(r"\border\s*(?:number|no\.?|id)?\s*(?:#|:|\n)\s*#?([A-Z0-9][A-Z0-9-]{3,24})\b", subj + "\n" + text, re.I)
    order = order[1] if order and re.search(r"\d", order[1]) else None
    if not kind and nums: kind = next((k for k, p in KIND if p.search(text[:1500])), "shipped")
    # Food, tickets and store pickups send "order" emails too, but nothing is coming to the house.
    if not nums and re.search(r"pick ?up order|ready for pick ?up|pick(ed)? up (in|at) (the )?store|curbside|order.{0,20}(ready for you|unavailable)|item was unavailable|review your order updates|\btickets?\b|showtime|reservation|dine.?in|carry.?out|takeout|e-?gift|gift card|digital (order|download)|subscription (renew|receipt)", subj + "\n" + text[:1500], re.I): return out
    if kind == "ordered" and not retailer and not nums and not re.search(r"ship(ping)? (to|address|method)|deliver(y|ing) (to|address)", text, re.I): return out
    # Unknown senders need hard evidence, otherwise newsletters would become parcels.
    if not kind or not (hint or nums or (order and kind)): return out
    if hint and not (nums or order) and kind == "ordered": return out
    # Conversations about packages are not packages.
    if re.match(r"(re|fwd?|aw):", subj, re.I) or subj.endswith("?"): return out
    if not (retailer or hint or nums) and not re.search(r"no-?_?reply|order|ship|store|track|deliver|support|service|info|hello|notif|sales|shop", addr, re.I): return out
    if not retailer and not hint:
        m = re.search(r"(?:shipment|order|package) from ([A-Z][\w&' .-]{2,40}?)(?: is| has|$|[,.:])", subj)
        retailer = (m[1] if m else None) or name.strip('" ') or dom.split(".")[-2].title()
        if any(dom.endswith(p) for p in PLATFORM) and not name and not m: retailer = text.split("\n", 1)[0][:40]
    if hint and not retailer:
        m = re.search(r"\b(?:from|shipped by|shipper)[:\s]+([A-Z][A-Za-z0-9&'. -]{2,40})", text)
        retailer = m[1].strip(" .") if m else None
    d, a, b = eta(text, subj, sent)
    mins = lambda v: None if v is None or d is None else int(datetime(d.year, d.month, d.day, v // 60, v % 60, tzinfo=TZ).timestamp())
    key = re.search(r"(?:shipmentId|packageId)(?:=|%3D)([A-Za-z0-9]{6,20})", hrefs)
    amt = re.search(r"(?:order |grand )?total[:\s]*\$\s?([\d,]+\.\d{2})", text, re.I)
    stops = re.search(r"\b(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten) stops? away", subj + " " + text, re.I)
    words = "zero one two three four five six seven eight nine ten".split()
    ins = re.search(r"(?:left (?:at|near|by|in|with)|delivered to|handed to|location:)[ :]*([^\n.]{3,50})", text, re.I)
    qty = re.search(r"\b(\d+) items?\b", subj)
    out.update(kind=kind, retailer=retailer, carrier=nums[0][0] if nums else hint or ("amazon" if retailer == "Amazon" else None),
        numbers=nums[:12], order_no=order, ship_key=key[1] if key else None, title=title(subj, text, retailer), qty=int(qty[1]) if qty else None,
        amount=float(amt[1].replace(",", "")) if amt and kind == "ordered" else None,
        eta_date=d.isoformat() if d and kind not in ("delivered", "cancelled", "return") else None,
        eta_from=mins(a) if kind != "delivered" else None, eta_to=mins(b) if kind != "delivered" else None,
        stops=(int(stops[1]) if stops[1].isdigit() else words.index(stops[1].lower())) if stops else None,
        reported_ts=stated_time(text, sent) if kind == "delivered" else None,
        signature=bool(re.search(r"signature (is |will be )?(required|needed)", text, re.I) and not re.search(r"no signature (is |will be )?(required|needed)", text, re.I)),
        why=delay.sentence(text) if kind in ("delayed", "exception", "attempted") else None,
        instructions=ins[1].strip() if ins and kind == "delivered" else None, text=text)
    return out

def digest(msg, subj, sent):
    text, _ = body(msg)
    m = re.search(r"(\d+)\s*mailpiece\(?s?\)?\s*and\s*(\d+)\s*inbound package", text, re.I)
    if not m: return {"kind": None}
    d = when(subj, sent) or sent.date()
    imgs = []
    for p in msg.walk():
        if p.get_content_type() not in ("image/jpeg", "image/jpg"): continue
        fn = (p.get_filename() or p.get("Content-ID") or "").lower()
        if re.search(r"mailerprovided|^<?ra_0|logo|content|banner|icon", fn): continue      # advertiser artwork, not a scan
        data = p.get_payload(decode=True) or b""
        if 2000 < len(data) < 5_000_000 and data[:2] == b"\xff\xd8": imgs.append(data)
    return {"kind": "digest", "day": d.isoformat(), "letters": int(m[1]), "packages": int(m[2]), "images": imgs[:int(m[1])],
            "numbers": [n for n in carriers.find(text, "usps") if n[0] == "usps"], "text": text}
