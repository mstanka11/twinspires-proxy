"""Shared paths, saved settings and runtime state used by every other module."""
import asyncio
import contextlib
import json
import os
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# ---- paths -----------------------------------------------------------------

DATA = Path(os.getenv("DATA_DIR", "/data"))
DEBUG = DATA / "debug"
LOGOS = DATA / "logos"
for _d in (DEBUG, LOGOS):
    _d.mkdir(parents=True, exist_ok=True)
CONFIG = DATA / "config.json"
HISTORY = DATA / "history.json"
TRACKS_FILE = DATA / "tracks_latest.json"
SYNC_FILE = DATA / "dispatcharr_sync.json"
REGISTRY = DATA / "track_registry.json"
STATIC_INDEX = Path(__file__).parent / "static" / "index.html"

# ---- constants ---------------------------------------------------------------

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")      # fallback only: the real browser's value is used once known
VIDEO_HEADERS = {"Referer": "https://www.twinspires.com/",
                 "Origin": "https://www.twinspires.com", "User-Agent": UA}
FFMPEG_HEADERS = "Referer: https://www.twinspires.com/\r\nOrigin: https://www.twinspires.com\r\n"
TRACKS_URL = "https://www.twinspires.com/adw/todays-tracks?affid=2800&state={state}&sortOrder=nextUp"
DEFAULT_PAGE = ("https://www.twinspires.com/bet/program/video/"
                "fairmount-park/fpk/Thoroughbred/2/advanced")

# ---- saved settings ------------------------------------------------------------

DEFAULT_CFG = {
    "username": "", "password": "", "page": DEFAULT_PAGE,
    "dispatcharr_url": "http://192.168.200.44:9191", "dispatcharr_auth": "password",
    "dispatcharr_user": "", "dispatcharr_pass": "", "dispatcharr_key": "",
    "group_name": "Horse Racing", "range_start": 9000, "range_end": 9099,
    "info_channel": True, "info_name": "Horse Racing Info",
    "timezone": "America/Denver", "run_time": "06:00", "day_start_hour": 6, "us_state": "CO",
    "countries": "USA,CAN", "include_harness": False,
    "exclude_regex": r"Pick|Double|Cross Country|\bP[0-9]\b",
    "public_url": "http://192.168.200.44:9198", "last_race_minutes": 30,
    "sync_daily": False, "auto_paused": False, "logo_base_url": "", "crop_borders": True, "crop_use_gpu": False, "always_include": "", "stream_profile": "", "stream_health": True, "hide_dead_streams": True, "dispatcharr_check_minutes": 5, "warm_ahead_minutes": 20,
    # stability (2.0.0)
    "keepalive_minutes": 20,        # reload the helper page this often so the site renews its own sign-in token
    "refresh_minutes": 60,          # reload the track list this often during the day (0 = only the daily refresh)
    "notify_url": "",               # ntfy / Gotify / Discord / any URL that accepts a POST: sign-in lost and restored
    "vnc_url": "",                  # address of the browser view; blank = http://<this host>:9199/vnc.html
    "block_helper_video": True,     # stop the helper page from playing video in the container's Chrome
    "max_streams": 0,               # most streams this app serves at once (0 = no limit)
    "stream_stall_seconds": 20,     # restart a stream that sends nothing for this long
    "streamapi_version": "",        # learned from the real video player; blank = built-in default
    "live_data": True,              # live odds, race status and results on the race board (polled only while watched)
    "music_mode": "off",            # race board music: off | stream | folder
    "music_url": "",                # live stream address (Icecast/Shoutcast mp3 or aac, or an HLS .m3u8)
    "music_folder": "/data/music",  # folder of music files inside the container
    "music_volume": 60,             # 0 to 100
    "music_shuffle": True,
    "race_music": False,            # fill the quiet parts of race channels with the music above
    "race_music_volume": 35,        # music level under a race channel (0 to 100)
    "race_music_threshold": -45,    # track sound above this (dB) turns the music down; crowd noise should sit below it
    "race_music_always": "",        # track codes that always play music instead of their own sound
    "race_music_never": "",         # track codes that never get music
}
SECRET_KEYS = ("password", "dispatcharr_pass", "dispatcharr_key")
INT_KEYS = ("range_start", "range_end", "last_race_minutes", "day_start_hour", "warm_ahead_minutes", "dispatcharr_check_minutes",
            "keepalive_minutes", "refresh_minutes", "max_streams", "stream_stall_seconds", "music_volume",
            "race_music_volume", "race_music_threshold")
BOOL_KEYS = ("include_harness", "info_channel", "sync_daily", "auto_paused", "crop_borders", "crop_use_gpu", "stream_health",
             "hide_dead_streams", "block_helper_video", "live_data", "music_shuffle", "race_music")


def load_config():
    cfg = dict(DEFAULT_CFG)
    cfg["username"] = os.getenv("TS_USERNAME", "")
    cfg["password"] = os.getenv("TS_PASSWORD", "")
    try:
        saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    except Exception:  # noqa
        saved = {}
    for k, v in saved.items():
        if k in ("username", "password"):
            if v and not cfg[k]:          # environment values win when set
                cfg[k] = v
        elif k in DEFAULT_CFG:            # unknown or retired keys are ignored
            cfg[k] = v
    return cfg


def save_config(**kw):
    try:
        cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    except Exception:  # noqa
        cfg = {}
    cfg.update(kw)
    CONFIG.write_text(json.dumps(cfg))


# ---- runtime state -------------------------------------------------------------

# pw/ctx: the Playwright browser.  worker: long-lived helper page.  manual_page: the page opened
# for signing in by hand.  login: text of the last sign-in action.  signin: result of the last real
# check with TwinSpires.  cache: resolved stream addresses.  tracks/tracks_at: today's track list.
# auth_hdr/sessionid_hdr/lookup_headers: account headers copied from TwinSpires' own page.
state = {"pw": None, "ctx": None, "login": "not attempted", "signin": None, "cache": {}}
lock = asyncio.Lock()                 # one browser task at a time
EVENTS = deque(maxlen=300)
CALLS = deque(maxlen=500)             # every request this app makes to Dispatcharr (see /api/dispatcharr/calls)


def now_local():
    try:
        return datetime.now(ZoneInfo(load_config()["timezone"]))
    except Exception:  # noqa
        return datetime.now(ZoneInfo("UTC"))


def day_start_hour(cfg=None):
    """Hour (0-23) at which the racing day rolls over. Before it, "today" is still yesterday's racing day."""
    try:
        h = int((cfg or load_config()).get("day_start_hour", 6))
    except (TypeError, ValueError):
        h = 6
    return min(max(h, 0), 23)


def racing_day(now=None, cfg=None):
    """The racing day as a date. With a 6 AM start, 2 AM on the 18th still belongs to the 17th."""
    now = now or now_local()
    return (now - timedelta(hours=day_start_hour(cfg))).date()


def log(msg):
    line = f"{now_local().strftime('%I:%M:%S %p').lstrip('0')}  {msg}"
    EVENTS.append(line)
    print(line, flush=True)


@contextlib.asynccontextmanager
async def locked(wait=100):
    """Hold the browser lock, or give up with a clear message if it stays busy."""
    try:
        await asyncio.wait_for(lock.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        raise RuntimeError(f"busy: another browser task has run for over {wait}s; try again shortly")
    try:
        yield
    finally:
        lock.release()


# ---- record each request this app makes to Dispatcharr (time, method, path, reply) -------------------

import logging  # noqa: E402
import re  # noqa: E402


class _DispatcharrCalls(logging.Handler):
    """httpx logs every request. Keep the ones aimed at the saved Dispatcharr address, so it is always
    possible to see exactly what this app sent to Dispatcharr and when."""

    def emit(self, record):
        try:
            msg = record.getMessage()
            m = re.match(r'HTTP Request: (\w+) (\S+) "HTTP/[\d.]+ (\d+) ([^"]*)"', msg)
            if not m:
                return
            base = (load_config().get("dispatcharr_url") or "").rstrip("/")
            if not base or not m.group(2).startswith(base):
                return
            path = m.group(2)[len(base):].split("?")[0]
            CALLS.append(f"{now_local().strftime('%I:%M:%S %p').lstrip('0')}  {m.group(1)} {path}  ->  {m.group(3)} {m.group(4)}")
        except Exception:  # noqa
            pass


_hl = logging.getLogger("httpx")
_hl.setLevel(logging.INFO)
_hl.addHandler(_DispatcharrCalls())
_hl.propagate = False


# ---- helpers added in 2.0.0 --------------------------------------------------------------------

def ua():
    """The user agent of the container's real Chrome (so video requests match the browser), else the fallback."""
    return state.get("ua") or UA


def video_headers():
    return {**VIDEO_HEADERS, "User-Agent": ua()}


_TASKS = set()


def spawn(coro, name=None):
    """Start a background task and keep a reference to it (asyncio may otherwise drop it mid-run)."""
    t = asyncio.create_task(coro, name=name)
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
    return t


async def notify(message, title="Race Channels"):
    """Send a short message to the notification address in Settings (ntfy, Gotify, Discord or any POST endpoint).
    Never raises; returns (ok, detail)."""
    url = (load_config().get("notify_url") or "").strip()
    if not url:
        return False, "No notification address is set."
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
                r = await c.post(url, json={"content": f"**{title}**: {message}"})
            elif "/message" in url and "token=" in url:                 # Gotify
                r = await c.post(url, json={"title": title, "message": message, "priority": 6})
            else:                                                      # ntfy and plain webhooks
                r = await c.post(url, content=message.encode(), headers={"Title": title})
        ok = r.status_code < 300
        log(f"notification {'sent' if ok else 'failed (HTTP ' + str(r.status_code) + ')'}: {message[:80]}")
        return ok, f"HTTP {r.status_code}"
    except Exception as e:  # noqa
        log(f"notification failed: {str(e)[:120]}")
        return False, str(e)[:200]
