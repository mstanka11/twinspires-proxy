"""Recording TwinSpires' own data calls while you browse, so the race board can be taught to read live odds,
race status, scratches and results.

While recording is on, every JSON reply (and every text message on a live-update connection) that a page in the
container's browser receives is saved under data/debug/discovery/, after removing anything about the account:
- calls whose address mentions accounts, wallets, balances, logins, bets placed, history and similar are skipped;
- only GET requests are kept (nothing that submits anything, such as a bet);
- fields with account-type names (email, balance, token, name of the account holder ...) are blanked;
- anything that looks like an email address or a login token is blanked wherever it appears;
- analytics and advertising hosts are ignored.
The recording can then be downloaded as one zip from the Debug page.
"""
import io
import json
import re
import time
import zipfile
from urllib.parse import parse_qsl, urlencode, urlparse

from app.core import DEBUG, log

DIR = DEBUG / "discovery"
MAX_FILES = 600
MAX_BODY = 3_000_000
MAX_FRAMES_PER_SOCKET = 150

_state = {"until": 0.0, "n": 0, "bytes": 0, "skipped": 0, "hosts": {}, "started": 0.0, "sockets": 0}

SKIP_URL = re.compile(
    r"account|wallet|balance|profile|/users?\b|/me\b|customer|member|deposit|withdraw|payment|cashier|bank|"
    r"login|logout|signin|sign-in|auth|session|token|identity|kyc|verify|password|preference|favorit|notification|"
    r"message|inbox|promo|bonus|offer|reward|tax|w2g|statement|history|my-?bets|mybets|wager|ticket|funds|"
    r"geo(comply|location)|consent", re.I)
SKIP_HOST = re.compile(
    r"google|doubleclick|facebook|segment|newrelic|nr-data|datadog|optimizely|braze|appsflyer|hotjar|clarity|"
    r"sentry|bugsnag|amplitude|mixpanel|tiktok|twitter|bing|adsrvr|criteo|onetrust|cookielaw|quantum|"
    r"launchdarkly|branch\.io|zendesk|liveperson|intercom|akamaihd|cloudflareinsights|yahoo|pinterest|reddit",
    re.I)
SECRET_KEY = re.compile(           # jockey, trainer and owner names (jockeyFirstName ...) are public and kept
    r"^(user|usr|uid|h|hash|ip|sid|card|first_?name|last_?name|full_?name|display_?name|nick_?name)$|"
    r"account|balance|email|e_mail|phone|mobile|address|street|postal|zip_?code|password|passwd|token|jwt|"
    r"session|cookie|ssn|social_?security|birth|dob|card_?number|credit|bank|routing|customer|member|user_?name|"
    r"user_?id|login|wallet|funds|deposit|withdraw|device|fingerprint|secret|auth|signature|tkhash|sech", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
JWT = re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}")


def active():
    return time.time() < _state["until"]


def start(minutes=15):
    DIR.mkdir(parents=True, exist_ok=True)
    for f in DIR.glob("*"):
        f.unlink()
    _state.update(until=time.time() + max(1, min(int(minutes), 60)) * 60, n=0, bytes=0, skipped=0, hosts={},
                  started=time.time(), sockets=0)
    log(f"recording TwinSpires data calls for {minutes} minutes (account details removed)")
    return status()


def stop():
    was = active()
    _state["until"] = 0.0
    if was:
        log(f"recording stopped: {_state['n']} replies saved")
    return status()


def status():
    files = sorted(DIR.glob("*.json")) if DIR.exists() else []
    return {"recording": active(), "seconds_left": max(0, int(_state["until"] - time.time())),
            "saved": len([f for f in files if f.name != "index.json"]), "skipped_private": _state["skipped"],
            "bytes": sum(f.stat().st_size for f in files), "hosts": _state["hosts"]}


# ---- removing account details ----------------------------------------------------------------------

def _clean_text(s):
    return JWT.sub("…token…", EMAIL.sub("…email…", s))


def redact(obj, depth=0):
    """Copy of a JSON value with account-type fields blanked."""
    if depth > 60:
        return "…"
    if isinstance(obj, dict):
        return {k: ("…" if SECRET_KEY.search(str(k)) and not isinstance(v, (dict, list)) else
                    ({} if SECRET_KEY.search(str(k)) and isinstance(v, dict) and str(k).lower() in ("account", "customer", "user") else
                     redact(v, depth + 1)))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v, depth + 1) for v in obj]
    if isinstance(obj, str):
        return _clean_text(obj)
    return obj


def clean_url(url):
    u = urlparse(url)
    q = urlencode([(k, "…" if SECRET_KEY.search(k) else _clean_text(v)) for k, v in parse_qsl(u.query, keep_blank_values=True)])
    return f"{u.scheme}://{u.netloc}{_clean_text(u.path)}" + (f"?{q}" if q else "")


def _skip(url):
    u = urlparse(url)
    return bool(SKIP_HOST.search(u.netloc) or SKIP_URL.search(u.path) or SKIP_URL.search(u.query))


def _save(kind, url, payload, status_code=None):
    if _state["n"] >= MAX_FILES:
        return
    _state["n"] += 1
    host = urlparse(url).netloc
    _state["hosts"][host] = _state["hosts"].get(host, 0) + 1
    slug = re.sub(r"[^A-Za-z0-9]+", "_", urlparse(url).path).strip("_")[-60:] or "root"
    name = f"{_state['n']:04d}_{kind}_{slug}.json"
    rec = {"time": time.strftime("%H:%M:%S"), "kind": kind, "url": clean_url(url), "status": status_code, "data": payload}
    text = json.dumps(rec, indent=1, ensure_ascii=False)
    (DIR / name).write_text(text, encoding="utf-8")
    _state["bytes"] += len(text)


async def on_response(resp):
    """Called for every response in the container's browser (see browser.py)."""
    if not active():
        return
    try:
        req = resp.request
        if req.method != "GET" or req.resource_type not in ("xhr", "fetch"):
            return
        if _skip(resp.url):
            _state["skipped"] += 1
            return
        ctype = (resp.headers or {}).get("content-type", "")
        body = await resp.body()
        if len(body) > MAX_BODY:
            _save("reply", resp.url, {"note": f"reply too large to keep ({len(body)} bytes)"}, resp.status)
            return
        text = body.decode("utf-8", errors="replace").strip()
        if "json" not in ctype and not text[:1] in ("{", "["):
            return
        try:
            data = json.loads(text)
        except Exception:  # noqa
            return
        _save("reply", resp.url, redact(data), resp.status)
    except Exception:  # noqa
        pass


def on_websocket(ws):
    """Live-update connections (odds and race status often arrive this way): keep their text messages."""
    if not active() or _skip(ws.url):
        return
    _state["sockets"] += 1
    count = {"n": 0}

    def frame(payload):
        if not active() or count["n"] >= MAX_FRAMES_PER_SOCKET:
            return
        if isinstance(payload, (bytes, bytearray)):
            return
        count["n"] += 1
        text = payload.strip()
        m = re.match(r"^(\d*)(.*)$", text, re.S)          # socket.io style "42[...]" prefixes
        body = m.group(2) if m and m.group(2)[:1] in ("{", "[") else text
        try:
            data = redact(json.loads(body))
        except Exception:  # noqa
            data = _clean_text(text[:4000])
        _save("live", ws.url, data)

    try:
        ws.on("framereceived", frame)
    except Exception:  # noqa
        pass


def attach_page(page):
    try:
        page.on("websocket", on_websocket)
    except Exception:  # noqa
        pass


def bundle():
    """The recording as one zip, with a short note on what is inside."""
    buf = io.BytesIO()
    st = status()
    note = ("Race Channels: recording of TwinSpires data calls, for building the race board's live data.\n"
            "Account, wallet, login, betting and history calls were skipped; account-type fields, email addresses\n"
            "and tokens were blanked. Only GET replies and live-update messages are included.\n\n"
            f"Replies saved: {st['saved']}   Skipped as private: {st['skipped_private']}\n"
            "Hosts: " + ", ".join(f"{h} ({n})" for h, n in sorted(st["hosts"].items(), key=lambda x: -x[1])) + "\n")
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", note)
        if DIR.exists():
            for f in sorted(DIR.glob("*.json")):
                z.write(f, f"discovery/{f.name}")
    return buf.getvalue()
