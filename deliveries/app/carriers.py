"""Tracking-number recognition. Check digits are verified wherever the carrier defines one, so order
numbers and phone numbers are not mistaken for parcels."""
import re
from urllib.parse import quote

NAMES = {"usps":"USPS","ups":"UPS","fedex":"FedEx","amazon":"Amazon","dhl":"DHL","dhl_ecom":"DHL eCommerce","ontrac":"OnTrac",
 "uniuni":"UniUni","speedx":"SpeedX","veho":"Veho","bettertrucks":"Better Trucks","gls":"GLS","yunexpress":"YunExpress","cainiao":"Cainiao",
 "yanwen":"Yanwen","gofo":"GOFO","intl":"International post","asendia":"Asendia","osm":"OSM Worldwide","passport":"Passport","aci":"ACI Logistix",
 "roadie":"Roadie","walmart":"Walmart delivery","target":"Target / Shipt","doordash":"DoorDash","ubereats":"Uber Eats","instacart":"Instacart","gopuff":"Gopuff"}
URL = {"usps":"https://tools.usps.com/go/TrackConfirmAction?tLabels={}","ups":"https://www.ups.com/track?tracknum={}",
 "fedex":"https://www.fedex.com/fedextrack/?trknbr={}","amazon":"https://www.amazon.com/gp/your-account/order-history",
 "dhl":"https://www.dhl.com/us-en/home/tracking.html?tracking-id={}","dhl_ecom":"https://webtrack.dhlecs.com/?trackingnumber={}",
 "ontrac":"https://www.ontrac.com/tracking/?number={}","uniuni":"https://www.uniuni.com/tracking/?no={}","gls":"https://www.gls-us.com/tracking?trackingNumbers={}",
 "yunexpress":"https://www.yuntrack.com/parcelTracking?id={}","cainiao":"https://global.cainiao.com/newDetail.htm?mailNoList={}","intl":"https://tools.usps.com/go/TrackConfirmAction?tLabels={}"}
# Senders that are themselves carriers or delivery services.
SENDERS = {"usps.com":"usps","ups.com":"ups","fedex.com":"fedex","dhl.com":"dhl","ontrac.com":"ontrac","lasership.com":"ontrac","uniuni.com":"uniuni",
 "speedx.io":"speedx","shipveho.com":"veho","bettertrucks.com":"bettertrucks","gls-us.com":"gls","roadie.com":"roadie","doordash.com":"doordash",
 "uber.com":"ubereats","instacart.com":"instacart","gopuff.com":"gopuff","shipt.com":"target","passportshipping.com":"passport"}

# Service level printed in every 1Z number. Codes shippers negotiate privately are left out rather than guessed.
UPS_SERVICE = {"01":"Next Day Air","02":"2nd Day Air","03":"Ground","12":"3 Day Select","13":"Next Day Air Saver","14":"Next Day Air Early","59":"2nd Day Air A.M.","YW":"SurePost (may be handed to USPS)"}
def ups_parts(t):
    """(shipper account, service) from a valid 1Z number."""
    return (t[2:8], UPS_SERVICE.get(t[8:10])) if t and t.startswith("1Z") and len(t) == 18 else (None, None)

def link(c, t): return URL[c].format(quote(t or "")) if c in URL and (t or c == "amazon") else None

def ups_ok(s):
    n = [int(c) if c.isdigit() else (ord(c) - 63) % 10 for c in s[2:]]
    return (10 - (sum(n[0:15:2]) + 2 * sum(n[1:15:2])) % 10) % 10 == n[15]
def mod10(s):
    return (10 - sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(s[:-1]))) % 10) % 10 == int(s[-1])
def _fx12(s): return sum(int(d) * w for d, w in zip(s[:11], (3,1,7,3,1,7,3,1,7,3,1))) % 11 % 10 == int(s[11])
def s10(s):
    r = 11 - sum(int(d) * w for d, w in zip(s[2:10], (8,6,4,2,3,5,9,7))) % 11
    return {10: 0, 11: 5}.get(r, r) == int(s[10])

def find(text, hint=None):
    """Return [(carrier, number)] in order of appearance. `hint` is the carrier implied by the sender."""
    out, low = {}, text.lower()
    def add(c, n, pos): out.setdefault(n, (pos, c))
    for m in re.finditer(r"\b1Z(?:\s?[0-9A-Z]){16}\b", text):
        n = re.sub(r"\s", "", m[0])
        if ups_ok(n): add("ups", n, m.start())
    for m in re.finditer(r"\bTBA\d{12}\b", text): add("amazon", m[0], m.start())
    for m in re.finditer(r"\b(?:420\d{5}(?:\d{4})?[ ]?)?(9[1-5]\d{2}(?:[ ]?\d{4}){4}(?:[ ]?\d{2})?|9[1-5]\d{18,20})\b", text):
        n = re.sub(r"\D", "", m[1])
        if len(n) in (20, 22) and mod10(n): add("usps", n, m.start())
    for m in re.finditer(r"\b([A-Z]{2})(\d{9})([A-Z]{2})\b", text):
        if s10(m[0]): add("usps" if m[3] == "US" else "yanwen" if m[3] == "YP" else "intl", m[0], m.start())
    for pat, c in ((r"\b[CD]\d{14}\b","ontrac"),(r"\b(?:1LS|LX|LS)\d{8,16}\b","ontrac"),(r"\bUUS\w{0,4}\d{8,18}\b","uniuni"),(r"\bUNI\w{0,4}\d{8,18}\b","uniuni"),
                   (r"\bSPX\w{0,5}\d{8,22}\b","speedx"),(r"\bGFUS\d{10,20}\b","gofo"),(r"\bYT\d{16}\b","yunexpress"),(r"\bLP\d{14,18}\b","cainiao"),
                   (r"\bGM\d{16,20}\b","dhl_ecom")):
        for m in re.finditer(pat, text): add(c, m[0], m.start())
    if hint == "fedex" or "fedex" in low:
        for m in re.finditer(r"(?<![\w-])(?<!\d )(\d{4}[ ]?\d{4}[ ]?\d{4}|\d{15})(?![\w-])(?! \d)", text):
            n = re.sub(r"\s", "", m[1])
            if (len(n) == 12 and _fx12(n)) or (len(n) == 15 and mod10(n)): add("fedex", n, m.start())
    if hint == "dhl" or "dhl" in low:
        for m in re.finditer(r"(?<![\w-])\d{10}(?![\w-])", text):
            if int(m[0][:9]) % 7 == int(m[0][9]): add("dhl", m[0], m.start())
    return [(c, n) for n, (p, c) in sorted(out.items(), key=lambda i: i[1][0])]
