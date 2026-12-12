"""Track logos: a registry of every track ever seen, and where each track's logo lives.

Logos are looked up by track code (fpk.png) and the info channel's is info.png. A logo can live on
an outside file server (for example Caddy) set as the "logo address", or in this app's own logos folder.
The outside server wins when it has the file. Dispatcharr fetches logos itself, so the address must be
one Dispatcharr can reach."""
import asyncio
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.core import LOGOS, REGISTRY, load_config, log, now_local, racing_day, state

EXTS = (".png", ".jpg", ".jpeg", ".webp")
FAV_EXTS = (".png", ".ico", ".svg", ".jpg", ".jpeg", ".webp")
_MIME = {".png": "image/png", ".ico": "image/x-icon", ".svg": "image/svg+xml",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


# ------------------------------------------------------------ registry of every track seen

def read_registry():
    try:
        return json.loads(REGISTRY.read_text())
    except Exception:  # noqa
        return {}


def record(tracks):
    """Remember every track in a day's list, whatever its type or country. Returns how many are new."""
    reg, today, new = read_registry(), racing_day().isoformat(), 0
    for t in tracks or []:
        code = (t.get("brisCode") or "").strip()
        if not code:
            continue
        row = reg.get(code)
        if row is None:
            row, new = {"code": code, "first_seen": today, "days_seen": 0, "last_day": ""}, new + 1
            reg[code] = row
        row.update(name=t.get("name") or code, type=t.get("type") or "", country=t.get("hostCountry") or "")
        row["last_seen"] = today
        if row.get("last_day") != today:
            row["days_seen"], row["last_day"] = row.get("days_seen", 0) + 1, today
    try:
        REGISTRY.write_text(json.dumps(reg, indent=1))
    except Exception as e:  # noqa
        log(f"could not save the track registry: {e}")
    return new


def pinned_codes(cfg):
    """Track codes the person added by hand: they get a channel whatever the type, country or name filters say."""
    return {c.strip().lower() for c in (cfg.get("always_include") or "").split(",") if c.strip()}


def gets_channel(row, cfg):
    """Would this track be given a channel under the current settings (ignoring whether it races today)?"""
    if (row.get("code") or "").lower() in pinned_codes(cfg):
        return True
    allowed = {"Thoroughbred"} | ({"Harness"} if cfg.get("include_harness") else set())
    if row.get("type") not in allowed:
        return False
    countries = {c.strip().upper() for c in (cfg.get("countries") or "").split(",") if c.strip()}
    if countries and (row.get("country") or "").upper() not in countries:
        return False
    rx = cfg.get("exclude_regex")
    return not (rx and re.search(rx, row.get("name") or "", re.I))


# ------------------------------------------------------------ where each logo is

def local_logo(key):
    for ext in EXTS:
        if (LOGOS / f"{key.lower()}{ext}").exists():
            return f"/logos/{key.lower()}{ext}"
    return None


def logo_url_for(key):
    """Address of the logo for a key: the outside server's file if it has one, else the app's own folder.
    Uses the last check; never makes a network call."""
    ext = (state.get("logo_urls") or {}).get(key.lower())
    return ext or local_logo(key)


async def check_external(keys, cfg=None):
    """Ask the outside file server which of these logo files exist. Fills state['logo_urls']."""
    cfg = cfg or load_config()
    base = (cfg.get("logo_base_url") or "").rstrip("/")
    found = {}
    if not base:
        state["logo_urls"], state["logo_checked"] = {}, time.time()
        return {"checked": 0, "found": 0, "error": ""}
    sem, err = asyncio.Semaphore(6), []

    async def one(client, key):
        async with sem:
            for ext in EXTS:
                url = f"{base}/{key.lower()}{ext}"
                try:
                    r = await client.head(url)
                    if r.status_code == 405:                       # server refuses HEAD: ask for one byte
                        r = await client.get(url, headers={"Range": "bytes=0-0"})
                except httpx.HTTPError as e:
                    err.append(f"{type(e).__name__}")
                    return
                if r.status_code in (200, 206):
                    found[key.lower()] = url
                    return

    async with httpx.AsyncClient(timeout=6, follow_redirects=True) as c:
        await asyncio.gather(*(one(c, k) for k in sorted(set(keys))))
    state["logo_urls"], state["logo_checked"] = found, time.time()
    msg = ""
    if err and not found:
        msg = f"Could not reach {base} ({err[0]}). Check the logo address."
    log(f"logo check: {len(found)} of {len(set(keys))} found on {base}" + (f"; {msg}" if msg else ""))
    return {"checked": len(set(keys)), "found": len(found), "error": msg}


def all_keys():
    return [r["code"] for r in read_registry().values()] + ["info", GENERIC_KEY] + list(GENERIC_TYPES.values())


def known_tracks(cfg, scope="channels"):
    """Rows for the Logos tab."""
    reg = read_registry()
    rows = []
    for r in reg.values():
        wants = gets_channel(r, cfg)
        if scope == "channels" and not wants:
            continue
        url = logo_url_for(r["code"])
        rows.append({**{k: r.get(k) for k in ("code", "name", "type", "country", "last_seen", "days_seen")},
                     "gets_channel": wants, "pinned": r["code"].lower() in pinned_codes(cfg), "logo": url, "generic": not url, "generic_logo": generic_url(r.get("type")), "file": f"{r['code'].lower()}.png"})
    if scope == "missing":
        rows = [x for x in rows if x["gets_channel"] and not x["logo"]]
    rows.sort(key=lambda x: (not x["gets_channel"], (x["name"] or "").lower()))
    return rows


# ---- the browser tab icon ----------------------------------------------------------------------

def _default_favicon():
    import io
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([2, 2, 62, 62], fill=(47, 107, 255, 255))
    try:
        f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
    except OSError:
        f = ImageFont.load_default()
    d.text((32, 33), "RC", font=f, fill=(255, 255, 255, 255), anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


async def favicon():
    """(bytes, mime) for the page's tab icon: favicon.png/.ico/.svg on the logo server, else one uploaded to
    this app, else a built-in one. Fetched here (not by the browser) so https pages show it too."""
    cached = state.get("favicon")
    if cached and time.time() - cached[2] < 300:
        return cached[0], cached[1]
    found = None
    base = (load_config().get("logo_base_url") or "").rstrip("/")
    if base:
        try:
            async with httpx.AsyncClient(timeout=5, follow_redirects=True) as c:
                for ext in FAV_EXTS:
                    r = await c.get(f"{base}/favicon{ext}")
                    if r.status_code == 200 and r.content and "text/html" not in r.headers.get("content-type", ""):
                        found = (r.content, _MIME[ext])
                        break
        except Exception:  # noqa
            pass
    if not found:
        for ext in FAV_EXTS:
            p = LOGOS / f"favicon{ext}"
            if p.exists():
                found = (p.read_bytes(), _MIME[ext])
                break
    if not found:
        found = (_default_favicon(), "image/png")
    state["favicon"] = (found[0], found[1], time.time())
    return found


# ---- the generic logo: used for any track that has no logo of its own ------------------------------

GENERIC_KEY = "default"
GENERIC_TYPES = {"thoroughbred": "default-thoroughbred", "harness": "default-harness"}


def generic_key(ttype=None):
    """Which generic logo a race type uses: default-thoroughbred, default-harness, else default."""
    t = (ttype or "").lower()
    for word, key in GENERIC_TYPES.items():
        if word in t:
            return key
    return GENERIC_KEY


def generic_url(ttype=None):
    """Address of the generic logo for a race type. Order: that type's own generic file (default-thoroughbred.png,
    default-harness.png) on the logo server or uploaded here, then default.png the same way, then the built-in
    picture. Always returns an address."""
    key = generic_key(ttype)
    return (logo_url_for(key) or (logo_url_for(GENERIC_KEY) if key != GENERIC_KEY else None)
            or f"/logos/{key}.png")


def is_generic(url):
    """True when this logo address is one of the generic logos (so the page can label it as generic)."""
    return bool(url) and Path(urlparse(url).path).name.lower().startswith(GENERIC_KEY)


def generic_png(key="default"):
    """The built-in generic logo: a horseshoe on a dark tile; the wording and accent colour follow the type."""
    import io
    from PIL import Image, ImageDraw, ImageFont
    w, h = 600, 400
    label, accent = {"default-thoroughbred": ("THOROUGHBRED", (47, 107, 255, 255)),
                     "default-harness": ("HARNESS RACING", (46, 160, 90, 255))}.get(key, ("HORSE RACING", (47, 107, 255, 255)))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=48, fill=(21, 30, 51, 255), outline=accent, width=8)
    cx, cy, r = w // 2, 150, 92
    d.arc([cx - r, cy - r, cx + r, cy + r], start=-30, end=210, fill=(231, 236, 246, 255), width=34)
    for ang in (-12, 22, 56, 124, 158, 192):                     # nail holes along the shoe
        import math
        x = cx + (r) * math.cos(math.radians(ang))
        y = cy + (r) * math.sin(math.radians(ang))
        d.ellipse([x - 7, y - 7, x + 7, y + 7], fill=(21, 30, 51, 255))
    try:
        f1 = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 46)
        f2 = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 26)
    except OSError:
        f1 = f2 = ImageFont.load_default()
    d.text((w // 2, 295), label, font=f1, fill=(231, 236, 246, 255), anchor="mm")
    d.text((w // 2, 345), "generic logo", font=f2, fill=(139, 152, 182, 255), anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
