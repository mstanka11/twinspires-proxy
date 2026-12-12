"""Dispatcharr API client: sign in, read-only connection test, and the channel + guide sync.

The sync only ever touches things it created itself:
  - channels in the configured group whose guide id starts with "ts-", or whose id it saved last time
  - custom streams that belong to those channels and point at this app's /stream/ address
It refuses to build if somebody else's channel already uses a number in the range.
"""
import asyncio
import json
import re
import time

import httpx

from app import logos as _logos
from app.core import DEBUG, SYNC_FILE, log, now_local, state


async def auth_headers(client, cfg):
    """Headers for Dispatcharr calls: an API key, or a fresh token from the admin username and password."""
    base = cfg["dispatcharr_url"].rstrip("/")
    if cfg["dispatcharr_auth"] == "apikey":
        if not cfg["dispatcharr_key"]:
            raise RuntimeError("No Dispatcharr API key is saved.")
        return {"X-API-Key": cfg["dispatcharr_key"]}
    if not (cfg["dispatcharr_user"] and cfg["dispatcharr_pass"]):
        raise RuntimeError("No Dispatcharr username and password are saved.")
    r = await client.post(base + "/api/accounts/token/",
                          json={"username": cfg["dispatcharr_user"], "password": cfg["dispatcharr_pass"]})
    if r.status_code != 200:
        raise RuntimeError(f"Dispatcharr login failed: HTTP {r.status_code} {r.text[:150]}")
    return {"Authorization": "Bearer " + r.json()["access"]}


def items(j):
    """The list inside a Dispatcharr reply, whether it is paged ({results: [...]}) or a plain list."""
    if isinstance(j, dict):
        return j.get("results") or j.get("channels") or []
    return j if isinstance(j, list) else []


async def quick_check(cfg):
    """Light, read-only check for the background watcher: sign in and ask for one channel. Returns (ok, message)."""
    base = cfg["dispatcharr_url"].rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            h = await auth_headers(c, cfg)
            r = await c.get(base + "/api/channels/channels/", headers=h, params={"page_size": 1})
    except httpx.TransportError as ex:
        return False, f"Cannot reach {base} ({type(ex).__name__}). Is Dispatcharr running?"
    except Exception as ex:  # noqa
        return False, str(ex)[:200]
    if r.status_code == 429:
        return False, "Dispatcharr is rate limiting requests (HTTP 429); the check will try again"
    if r.status_code in (401, 403):
        return False, f"Dispatcharr refused the login (HTTP {r.status_code}); check the username and password or API key"
    if r.status_code >= 400:
        return False, f"Dispatcharr answered HTTP {r.status_code}"
    return True, "Connected"


def record_status(ok, message, auto=True):
    """Save the latest connection result for the Dashboard. Keeps `since` (when it last changed) and logs changes."""
    prev = state.get("dispatcharr") or {}
    changed = prev.get("ok") is not ok
    now = time.time()
    state["dispatcharr"] = {"ok": ok, "message": message, "ts": now, "auto": auto,
                            "at": now_local().strftime("%I:%M %p").lstrip("0"),
                            "since": now if changed or not prev.get("since") else prev["since"]}
    if changed and (prev or not ok):
        log("Dispatcharr connection " + ("restored" if ok else "problem: " + message))


def check_due(cfg):
    """True when the background watcher should check Dispatcharr now."""
    minutes = int(cfg.get("dispatcharr_check_minutes") or 0)
    if minutes <= 0 or not cfg.get("dispatcharr_url"):
        return False
    last = (state.get("dispatcharr") or {}).get("ts")
    return not last or time.time() - last >= minutes * 60


def _visible(plan):
    """The plan without channels the stream check took out (they have no video today)."""
    if not any(c.get("hidden") for c in plan["channels"]):
        return plan
    return {**plan, "channels": [c for c in plan["channels"] if not c.get("hidden")]}


async def test_connection(cfg):
    """Read-only check: sign in, say who Dispatcharr thinks we are, then look at channels, groups,
    guide sources and the channel range. Every refusal is shown with Dispatcharr's own reply."""
    base = cfg["dispatcharr_url"].rstrip("/")
    res = {"ok": False, "steps": [], "refused": []}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            h = await auth_headers(c, cfg)
            res["steps"].append("logged in (" + ("API key" if cfg["dispatcharr_auth"] == "apikey" else "username/password") + ")")

            async def get(label, path, params=None):
                r = await c.get(base + path, headers=h, params=params)
                res["steps"].append(f"{label}: HTTP {r.status_code}")
                if r.status_code >= 400:
                    res["refused"].append({"call": "GET " + path, "status": r.status_code, "reply": r.text[:400]})
                    return None
                try:
                    return r.json()
                except Exception:  # noqa
                    return None

            me = await get("who am I", "/api/accounts/users/me/")
            if isinstance(me, dict):
                res["signed_in_as"] = {k: me.get(k) for k in ("username", "user_level", "is_superuser", "is_staff",
                                                              "permissions", "groups") if k in me}
            j = await get("channel list", "/api/channels/channels/", {"page_size": 1})
            if j is not None:
                res["channel_count"] = j.get("count") if isinstance(j, dict) else len(items(j))
            g = await get("channel groups", "/api/channels/groups/")
            if g is not None:
                res["group_exists"] = cfg["group_name"] in [x.get("name") for x in items(g)]
            e = await get("guide sources", "/api/epg/sources/")
            if e is not None:
                want = cfg["public_url"].rstrip("/") + "/epg.xml"
                res["epg_source_registered"] = any(x.get("url") == want for x in items(e))
            nj = await get("range check", "/api/channels/channels/numbers-in-range/",
                           {"start": cfg["range_start"], "end": cfg["range_end"]})
            if nj is not None:
                res["range_channels_in_use"] = (nj.get("count") if isinstance(nj, dict) and "count" in nj
                                                else len(items(nj)))
            res["ok"] = not res["refused"]
            if res["refused"]:
                res["error"] = "Dispatcharr signed in but refused some requests. See 'refused' for its exact reply."
    except httpx.TransportError as ex:
        res["error"] = (f"Could not reach {base} ({type(ex).__name__}). Check the address and port, "
                        "and that Dispatcharr is running.")
    except Exception as ex:  # noqa
        res["error"] = f"{type(ex).__name__}: {str(ex)[:250]}"
    return res


# ======================================================================= sync

PACE = 0.5           # seconds between requests, so Dispatcharr's rate limit is not triggered
PACE_KEY = 2.0       # API keys have their own attempt limit in Dispatcharr, so go much slower with one
MAX_WAIT = 300.0     # give up after this many seconds of being told to slow down


class SyncError(Exception):
    pass


class Api:
    """Thin Dispatcharr caller: signs in on demand, retries once on 401, keeps a trace for the Debug page."""

    def __init__(self, cfg, client, trace):
        self.cfg, self.c, self.trace = cfg, client, trace
        self.pace = PACE_KEY if cfg["dispatcharr_auth"] == "apikey" else PACE
        self.base = cfg["dispatcharr_url"].rstrip("/")
        self.h = None

    async def call(self, method, path, expect=(200, 201, 204), what="", **kw):
        """One request, paced. If Dispatcharr says slow down (HTTP 429) wait as long as it asks and retry."""
        waited = 0.0
        for attempt in range(1, 12):
            await asyncio.sleep(self.pace)
            if self.h is None:
                try:
                    self.h = await auth_headers(self.c, self.cfg)
                except RuntimeError as e:
                    if "HTTP 429" in str(e) and waited < MAX_WAIT:
                        waited += await self._cool_down(None, path)
                        continue
                    raise
            r = await self.c.request(method, self.base + path, headers=self.h, **kw)
            if r.status_code == 401 and self.cfg["dispatcharr_auth"] != "apikey" and attempt < 11:
                self.h = None
                continue
            if r.status_code == 429:
                self.trace.append({"call": f"{method} {path}", "status": 429, "reply": r.text[:200]})
                if self.cfg["dispatcharr_auth"] == "apikey":
                    # Every retry is one more failed key attempt, which keeps Dispatcharr's limit tripped.
                    raise SyncError("Dispatcharr is limiting API key attempts and this app has stopped trying so "
                                    "it does not keep the limit on. Wait a few minutes, or switch Settings to "
                                    f"'Username and password'. Dispatcharr said: {r.text[:140]}")
                self.pace = min(self.pace * 2, 4.0)          # throttled once: go slower for the rest of the run
                if waited >= MAX_WAIT:
                    raise SyncError(f"Dispatcharr kept answering 'too many requests' for over {int(MAX_WAIT)}s: "
                                    f"{r.text[:160]}")
                waited += await self._cool_down(r, path)
                continue
            break
        body = (kw.get("json") if "json" in kw else None)
        self.trace.append({"call": f"{method} {path}", "params": kw.get("params"),
                           "sent": json.dumps(body)[:300] if body is not None else None,
                           "status": r.status_code, "reply": r.text[:300]})
        if expect and r.status_code not in expect:
            raise SyncError(f"{what or method + ' ' + path}: Dispatcharr answered HTTP {r.status_code}: {r.text[:200]}")
        return r

    async def _cool_down(self, r, path):
        secs = 0.0
        if r is not None:
            try:
                secs = float(r.headers.get("Retry-After") or 0)
            except ValueError:
                secs = 0.0
            if not secs:                                   # DRF says "Expected available in 37 seconds."
                m = re.search(r"(\d+)\s*second", r.text or "")
                secs = float(m.group(1)) if m else 0.0
        secs = min(max(secs, 5.0) + 1, 90)
        log(f"Dispatcharr asked us to slow down; waiting {int(secs)}s before retrying {path}")
        await asyncio.sleep(secs)
        return secs

    async def all(self, path, params=None, what=""):
        """Every row of a list endpoint, following pages."""
        out, params = [], dict(params or {}, page_size=1000)
        url, first = path, True
        for _ in range(50):
            r = await self.call("GET", url, params=params if first else None, what=what)
            j = r.json()
            out += items(j)
            nxt = j.get("next") if isinstance(j, dict) else None
            if not nxt:
                break
            url, first = nxt.replace(self.base, "") if nxt.startswith(self.base) else nxt, False
        return out


def _num(v):
    try:
        return float(v)
    except Exception:  # noqa
        return None


def _saved():
    try:
        return json.loads(SYNC_FILE.read_text())
    except Exception:  # noqa
        return {}


def last_sync():
    return _saved()


async def _find_ours(api, cfg, saved):
    """The group, our channels, and any channels from other sources sitting in our number range."""
    groups = await api.all("/api/channels/groups/", what="channel groups")
    group = next((g for g in groups if g.get("name") == cfg["group_name"]), None)
    chans = await api.all("/api/channels/channels/", what="channel list")
    old_ids = set(saved.get("channels") or [])
    ours, stray_in_group = [], []
    for c in chans:
        mine = c.get("id") in old_ids or (group and c.get("channel_group_id") == group["id"]
                                          and str(c.get("tvg_id") or "").startswith("ts-"))
        if mine:
            ours.append(c)
        elif group and c.get("channel_group_id") == group["id"]:
            stray_in_group.append(c)
    lo, hi = int(cfg["range_start"]), int(cfg["range_end"])
    our_ids = {c["id"] for c in ours}
    in_range = [c for c in chans if c["id"] not in our_ids and _num(c.get("channel_number")) is not None
                and lo <= _num(c["channel_number"]) <= hi]
    return group, ours, stray_in_group, in_range


async def _our_streams(api, cfg, saved, ours):
    """Stream ids tied to our channels (or saved last time), confirmed as our custom streams (one call)."""
    ids = set(saved.get("streams") or [])
    for c in ours:
        ids.update(c.get("streams") or [])
    if not ids:
        return []
    r = await api.call("POST", "/api/channels/streams/by-ids/", json={"ids": sorted(ids)}, what="look up streams")
    return sorted(st["id"] for st in items(r.json())
                  if st.get("is_custom") and "/stream/" in (st.get("url") or ""))


async def _bulk_remove(api, kind, ids):
    """Delete many in one call; anything still there afterwards is deleted one by one."""
    if not ids:
        return 0
    if kind == "channels":
        bulk, body, single = "/api/channels/channels/bulk-delete/", {"channel_ids": ids}, "/api/channels/channels/{}/"
    else:
        bulk, body, single = "/api/channels/streams/bulk-delete/", {"ids": ids}, "/api/channels/streams/{}/"
    await api.call("DELETE", bulk, json=body, expect=None, what=f"bulk delete {kind}")
    if kind == "channels":
        left = [c["id"] for c in await api.all("/api/channels/channels/", what="channel list") if c["id"] in set(ids)]
    else:
        r = await api.call("POST", "/api/channels/streams/by-ids/", json={"ids": ids}, what="look up streams")
        left = [st["id"] for st in items(r.json())]
    for i in left:
        await api.call("DELETE", single.format(i), expect=(200, 204, 404), what=f"delete {kind[:-1]} {i}")
    return len(left)


async def remove_ours(api, cfg, saved, dry=False, found=None):
    group, ours, stray, in_range = found or await _find_ours(api, cfg, saved)
    stream_ids = await _our_streams(api, cfg, saved, ours)
    res = {"channels": len(ours), "streams": len(stream_ids), "group_exists": bool(group),
           "left_alone": [f"{c.get('channel_number')} {c.get('name')}" for c in stray][:10]}
    if dry:
        return res, group
    res["one_by_one"] = await _bulk_remove(api, "channels", [c["id"] for c in ours])
    res["one_by_one"] += await _bulk_remove(api, "streams", stream_ids)
    return res, group


async def _ensure_group(api, cfg, group):
    if group:
        return group["id"]
    r = await api.call("POST", "/api/channels/groups/", json={"name": cfg["group_name"]}, what="create group")
    return r.json()["id"]


async def _ensure_epg_source(api, cfg):
    want = cfg["public_url"].rstrip("/") + "/epg.xml"
    srcs = await api.all("/api/epg/sources/", what="guide sources")
    src = next((x for x in srcs if x.get("url") == want), None)
    if src:
        if src.get("is_active") is False:
            await api.call("PATCH", f"/api/epg/sources/{src['id']}/", json={"is_active": True}, what="enable guide source")
        return src["id"]
    r = await api.call("POST", "/api/epg/sources/",
                       json={"name": "Race Channels", "source_type": "xmltv", "url": want, "is_active": True,
                             "refresh_interval": 0}, what="create guide source")
    return r.json()["id"]


async def _refresh_epg(api, src_id, want_ids, wait=120):
    await api.call("POST", "/api/epg/import/", json={"id": src_id}, expect=(200, 201, 202, 204), what="start guide refresh")
    t0, last = time.time(), {}
    while time.time() - t0 < wait:
        await asyncio.sleep(3)
        last = (await api.call("GET", f"/api/epg/sources/{src_id}/", what="guide source status")).json()
        if last.get("status") == "error":
            raise SyncError(f"Dispatcharr could not read the guide: {last.get('last_message')}")
        if last.get("status") == "success" and int(last.get("epg_data_count") or 0) >= 1:
            break
    else:
        raise SyncError(f"Guide refresh still running after {wait}s (status {last.get('status')}). "
                        "Channels exist; run the build again in a minute to link the guide.")
    data = await api.all("/api/epg/epgdata/", what="guide data list")
    by_tvg = {}
    for d in data:
        es = d.get("epg_source")
        es = es.get("id") if isinstance(es, dict) else es
        if es == src_id:
            by_tvg[d.get("tvg_id")] = d["id"]
    return by_tvg


# ---------------------------------------------------------------- stream profile on our channels

async def _find_profile(api, cfg, rep):
    """The Dispatcharr stream profile named in Settings: (id, name), or (None, '') when blank or not found.
    Every reason it was not used is reported, so a typed name is never silently ignored."""
    want = (cfg.get("stream_profile") or "").strip()
    if not want:
        return None, ""
    try:
        profs = await api.all("/api/core/streamprofiles/", what="stream profile list")
    except Exception as e:  # noqa
        rep["problems"].append(f"Could not read Dispatcharr's stream profiles ({str(e)[:160]}); the stream profile "
                               f"'{want}' was not applied.")
        return None, ""
    if not profs:
        rep["problems"].append(f"Dispatcharr returned no stream profiles, so '{want}' was not applied.")
        return None, ""
    hit = next((x for x in profs if str(x.get("id")) == want or (x.get("name") or "").strip().lower() == want.lower()), None)
    if not hit:
        rep["problems"].append(f"Stream profile '{want}' was not found in Dispatcharr, so it was not applied. Available: "
                               + ", ".join(str(x.get("name", "?")) for x in profs) + ".")
        return None, ""
    if hit.get("is_active") is False:
        rep["problems"].append(f"Stream profile '{hit.get('name')}' is switched off (inactive) in Dispatcharr; "
                               "switch it on there or channels may fall back to the default.")
    return hit["id"], hit.get("name") or want


def _profile_of(ch):
    v = ch.get("stream_profile_id", ch.get("stream_profile"))
    return v.get("id") if isinstance(v, dict) else v


async def _apply_profile(api, chans, pid, name, rep):
    """Put stream profile pid on existing Dispatcharr channels (not the info channel) that do not have it yet,
    then read the channels back to confirm Dispatcharr kept it."""
    targets = [c for c in chans if str(c.get("tvg_id") or "") != "ts-info"]
    todo = [c for c in targets if _profile_of(c) != pid]
    if todo:
        body = [{"id": c["id"], "stream_profile_id": pid} for c in todo]
        r = await api.call("PATCH", "/api/channels/channels/edit/bulk/", json=body, expect=None, what="set stream profile")
        if r.status_code not in (200, 201, 204):           # fall back to one channel at a time
            for u in body:
                await api.call("PATCH", f"/api/channels/channels/{u['id']}/", json={"stream_profile_id": pid},
                               what="set stream profile")
        ids = {c["id"] for c in targets}
        fresh = [c for c in await api.all("/api/channels/channels/", what="channel list") if c.get("id") in ids]
        wrong = [c for c in fresh if _profile_of(c) != pid]
        if wrong:
            rep["problems"].append(f"Dispatcharr did not keep stream profile '{name}' on {len(wrong)} of {len(targets)} "
                                   "channel(s); see /debug/dispatcharr_sync.json for its replies.")
            return len(targets) - len(wrong)
    return len(targets)


async def build(cfg, plan, logo_fn, dry=False, full=False):
    """Build today's channels. Same day as an earlier finished build: keep, add, remove only what changed
    (full=True rebuilds everything). Returns a report; raises nothing."""
    plan = _visible(plan)
    t0 = time.time()
    trace, rep = [], {"ok": False, "dry_run": dry, "steps": [], "problems": []}
    step = rep["steps"].append
    saved = _saved()
    try:
        if not plan["channels"]:
            raise SyncError("There are no channels to build. Refresh today's tracks on the Dashboard first.")
        if not cfg["group_name"].strip():
            raise SyncError("Set a channel group name in Settings; it is how this app finds its own channels.")
        async with httpx.AsyncClient(timeout=30) as c:
            api = Api(cfg, c, trace)
            group, ours, stray, in_range = await _find_ours(api, cfg, saved)
            if in_range:
                names = ", ".join(f"{_num(x.get('channel_number')):g} {x.get('name')}" for x in in_range[:6])
                raise SyncError(f"{len(in_range)} channel(s) that are not from this app already use numbers in "
                                f"{cfg['range_start']}-{cfg['range_end']} ({names}). Nothing was changed. "
                                "Move them or pick another range.")
            lo, hi = int(cfg["range_start"]), int(cfg["range_end"])
            # Same day, earlier build finished: keep what is there, add what is missing, drop what is gone.
            same_day = bool(not full and ours and saved.get("day") == plan["day"] and saved.get("partial") is False)
            keep, gone, add = [], [], list(plan["channels"])
            numbers = {ch["id"]: ch["number"] for ch in plan["channels"]}
            if same_day:
                have = {}
                for c in ours:
                    t = str(c.get("tvg_id") or "")
                    if t in numbers and t not in have:
                        have[t] = c
                    else:
                        gone.append(c)
                keep = [(ch, have[ch["id"]]) for ch in plan["channels"] if ch["id"] in have]
                add = [ch for ch in plan["channels"] if ch["id"] not in have]
                used = {_num(c.get("channel_number")) for _, c in keep}
                for ch in add:                       # a new channel takes its planned number, or the next free one
                    n = float(ch["number"])
                    if n in used:
                        n = next((float(x) for x in range(lo, hi + 1) if float(x) not in used), None)
                        if n is None:
                            raise SyncError(f"No free channel number is left in {lo}-{hi}. Nothing was changed.")
                    used.add(n)
                    numbers[ch["id"]] = int(n) if n == int(n) else n
            rep["same_day"] = same_day
            rep["will_remove"] = {"channels": len(gone) if same_day else len(ours), "group": cfg["group_name"]}
            rep["will_create"] = {"channels": len(add),
                                  "first": plan["channels"][0]["number"], "last": plan["channels"][-1]["number"]}
            if stray:
                rep["problems"].append(f"{len(stray)} other channel(s) in group '{cfg['group_name']}' were left alone.")
            profile_id, profile_name = await _find_profile(api, cfg, rep)
            if dry:
                if profile_id is not None:
                    step(f"Would use stream profile '{profile_name}' on every race channel")
                if same_day:
                    step(f"Would keep {len(keep)} channel(s) already built today, add {len(add)}, remove {len(gone)}")
                else:
                    r, _ = await remove_ours(api, cfg, saved, dry=True, found=(group, ours, stray, in_range))
                    step(f"Would remove {r['channels']} channel(s) and {r['streams']} stream(s) from last time")
                    step(f"Would create {len(plan['channels'])} channels numbered "
                         f"{plan['channels'][0]['number']}-{plan['channels'][-1]['number']}")
                rep["ok"] = True
                return rep
            if same_day:
                stream_ids = await _our_streams(api, cfg, {}, gone) if gone else []
                await _bulk_remove(api, "channels", [c["id"] for c in gone])
                await _bulk_remove(api, "streams", stream_ids)
                kept_streams = set(saved.get("streams") or []) | {x for _, c in keep for x in (c.get("streams") or [])}
                made = {"channels": [c["id"] for _, c in keep], "streams": sorted(kept_streams - set(stream_ids))}
                step(f"Kept {len(keep)} channel(s) already built today, removed {len(gone)}, adding {len(add)}")
            else:
                r, group = await remove_ours(api, cfg, saved, found=(group, ours, stray, in_range))
                SYNC_FILE.write_text(json.dumps({}))          # old ids are gone
                step(f"Removed {r['channels']} channel(s) and {r['streams']} stream(s) from last time")
                made = {"channels": [], "streams": []}
            gid = await _ensure_group(api, cfg, group)
            base = cfg["public_url"].rstrip("/")
            new_ch = []
            logo_by_url = {}
            if add:
                logos = await api.all("/api/channels/logos/", what="logo list")
                logo_by_url = {x.get("url"): x["id"] for x in logos}
            profile_bad = 0
            for ch in add:
                path = ch.get("stream_path") or "/stream/Info/info"
                sr = await api.call("POST", "/api/channels/streams/",
                                    json={"name": ch["name"], "url": base + path, "is_custom": True},
                                    what=f"create stream for {ch['name']}")
                sid = sr.json()["id"]
                made["streams"].append(sid)
                body = {"channel_number": numbers[ch["id"]], "name": ch["name"], "channel_group_id": gid,
                        "tvg_id": ch["id"], "streams": [sid]}
                lp = logo_fn(ch)
                if lp:
                    lurl = lp if lp.startswith("http") else base + lp
                    lid = logo_by_url.get(lurl)
                    if not lid:
                        lr = await api.call("POST", "/api/channels/logos/",
                                            json={"name": "Generic racing logo" if _logos.is_generic(lurl) else ch["name"],
                                                  "url": lurl}, expect=None, what="create logo")
                        if lr.status_code in (200, 201):
                            lid = lr.json()["id"]
                            logo_by_url[lurl] = lid
                        else:
                            rep["problems"].append(f"Logo for {ch['name']} was not accepted (HTTP {lr.status_code}).")
                    if lid:
                        body["logo_id"] = lid
                if profile_id is not None and ch.get("kind") != "info":      # the info picture is already the right format
                    body["stream_profile_id"] = profile_id
                cr = await api.call("POST", "/api/channels/channels/", json=body, what=f"create channel {ch['name']}")
                if "stream_profile_id" in body and _profile_of(cr.json()) != profile_id:
                    profile_bad += 1
                made["channels"].append(cr.json()["id"])
                new_ch.append((ch, cr.json()["id"]))
                SYNC_FILE.write_text(json.dumps({**made, "day": plan["day"], "partial": True}))
            if profile_id is not None:
                # New channels got it when created; channels kept from earlier today (and any new one that did not
                # keep it) are set now, so changing the setting takes effect on a normal build.
                fix = [c for _, c in keep]
                if profile_bad:
                    fix += [{"id": cid, "tvg_id": ch["id"]} for ch, cid in new_ch]
                n_ok = await _apply_profile(api, fix, profile_id, profile_name, rep) if fix else 0
                n_new = len([c for c in add if c.get("kind") != "info"])
                step(f"Stream profile '{profile_name}' on {n_ok + (0 if profile_bad else n_new)} race channel(s)")
            if add:
                step(f"Created {len(new_ch)} channel(s) numbered {min(numbers[c['id']] for c in add)}-"
                     f"{max(numbers[c['id']] for c in add)}")
            else:
                step("No new channels were needed")
            new_ch = [(ch, c["id"]) for ch, c in keep] + new_ch
            src_id = await _ensure_epg_source(api, cfg)
            made["epg_source"] = src_id
            step("Guide source ready: " + base + "/epg.xml")
            by_tvg = await _refresh_epg(api, src_id, [ch["id"] for ch, _ in new_ch])
            assoc = [{"channel_id": cid, "epg_data_id": by_tvg[ch["id"]]} for ch, cid in new_ch if ch["id"] in by_tvg]
            missing = [ch["name"] for ch, _ in new_ch if ch["id"] not in by_tvg]
            if assoc:
                await api.call("POST", "/api/channels/channels/batch-set-epg/", json={"associations": assoc},
                               expect=(200, 201, 204), what="link channels to guide")
            step(f"Linked {len(assoc)} channels to the guide")
            if missing:
                rep["problems"].append("No guide data found for: " + ", ".join(missing[:8]))
            SYNC_FILE.write_text(json.dumps({**made, "day": plan["day"],
                                             "at": time.strftime("%Y-%m-%d %H:%M"), "partial": False}))
            rep["ok"] = True
    except SyncError as e:
        rep["error"] = str(e)
    except httpx.TransportError as e:
        rep["error"] = f"Could not reach Dispatcharr at {cfg['dispatcharr_url']} ({type(e).__name__})."
    except Exception as e:  # noqa
        rep["error"] = f"{type(e).__name__}: {str(e)[:250]}"
    rep["seconds"] = round(time.time() - t0, 1)
    try:
        (DEBUG / "dispatcharr_sync.json").write_text(json.dumps({"report": rep, "trace": trace}, indent=1))
    except Exception:  # noqa
        pass
    log(("Dispatcharr " + ("preview" if dry else "build") + ": ")
        + ("OK, " + "; ".join(rep["steps"]) if rep["ok"] else "FAILED, " + rep.get("error", ""))
        + ("; NOTE: " + " ".join(rep["problems"]) if rep["problems"] else ""))
    return rep


async def set_profile(cfg):
    """Button: put the stream profile from Settings on every race channel this app made, without rebuilding."""
    t0, trace = time.time(), []
    rep = {"ok": False, "steps": [], "problems": []}
    try:
        if not (cfg.get("stream_profile") or "").strip():
            raise SyncError("Type the stream profile name in Settings > Dispatcharr and save first.")
        async with httpx.AsyncClient(timeout=30) as c:
            api = Api(cfg, c, trace)
            _, ours, _, _ = await _find_ours(api, cfg, _saved())
            if not ours:
                raise SyncError("There are no channels from this app in Dispatcharr yet. Use 'Build in Dispatcharr now' first.")
            pid, name = await _find_profile(api, cfg, rep)
            if pid is None:
                raise SyncError(" ".join(rep["problems"]) or "Stream profile not found.")
            n = await _apply_profile(api, ours, pid, name, rep)
            rep["steps"].append(f"Stream profile '{name}' on {n} race channel(s)")
            rep["ok"] = not rep["problems"]
            if rep["problems"]:
                rep["error"] = " ".join(rep["problems"])
    except SyncError as e:
        rep["error"] = str(e)
    except httpx.TransportError as e:
        rep["error"] = f"Could not reach Dispatcharr at {cfg['dispatcharr_url']} ({type(e).__name__})."
    except Exception as e:  # noqa
        rep["error"] = f"{type(e).__name__}: {str(e)[:250]}"
    rep["seconds"] = round(time.time() - t0, 1)
    try:
        (DEBUG / "dispatcharr_profile.json").write_text(json.dumps({"report": rep, "trace": trace}, indent=1))
    except Exception:  # noqa
        pass
    log("Dispatcharr stream profile: " + ("OK, " + "; ".join(rep["steps"]) if rep["ok"] else "FAILED, " + rep.get("error", "")))
    return rep


async def clear(cfg):
    """Remove only what this app created (channels and their custom streams)."""
    trace, rep = [], {"ok": False, "steps": []}
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            api = Api(cfg, c, trace)
            r, _ = await remove_ours(api, cfg, _saved())
            SYNC_FILE.write_text(json.dumps({}))
            rep["steps"].append(f"Removed {r['channels']} channel(s) and {r['streams']} stream(s)")
            rep["ok"] = True
    except SyncError as e:
        rep["error"] = str(e)
    except Exception as e:  # noqa
        rep["error"] = f"{type(e).__name__}: {str(e)[:250]}"
    (DEBUG / "dispatcharr_sync.json").write_text(json.dumps({"report": rep, "trace": trace}, indent=1))
    log("Dispatcharr clear: " + ("OK, " + "; ".join(rep["steps"]) if rep["ok"] else "FAILED, " + rep.get("error", "")))
    return rep


async def sync_logos(cfg, plan, logo_fn):
    """Give the channels this app already made their current logos, without rebuilding anything."""
    plan = _visible(plan)
    t0, trace = time.time(), []
    rep = {"ok": False, "steps": [], "problems": []}
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            api = Api(cfg, c, trace)
            group, ours, stray, in_range = await _find_ours(api, cfg, _saved())
            if not ours:
                raise SyncError("There are no channels from this app in Dispatcharr yet. Use 'Build in Dispatcharr now' first.")
            by_tvg = {str(ch.get("tvg_id")): ch for ch in ours}
            known = await api.all("/api/channels/logos/", what="logo list")
            by_url = {x.get("url"): x["id"] for x in known}
            base = cfg["public_url"].rstrip("/")
            updates, no_logo = [], 0
            for ch in plan["channels"]:
                dch = by_tvg.get(ch["id"])
                lp = logo_fn(ch)
                if not dch:
                    continue
                if not lp:
                    no_logo += 1
                    continue
                url = lp if lp.startswith("http") else base + lp
                if _logos.is_generic(url):
                    no_logo += 1
                lid = by_url.get(url)
                if not lid:
                    r = await api.call("POST", "/api/channels/logos/",
                                       json={"name": "Generic racing logo" if _logos.is_generic(url) else ch["name"],
                                             "url": url}, expect=None, what="create logo")
                    if r.status_code not in (200, 201):
                        rep["problems"].append(f"Dispatcharr did not accept the logo for {ch['name']} (HTTP {r.status_code}).")
                        continue
                    lid = by_url[url] = r.json()["id"]
                if dch.get("logo_id") != lid:
                    updates.append({"id": dch["id"], "logo_id": lid, "name": ch["name"]})
            if updates:
                body = [{"id": u["id"], "logo_id": u["logo_id"]} for u in updates]
                r = await api.call("PATCH", "/api/channels/channels/edit/bulk/", json=body, expect=None, what="set logos")
                if r.status_code not in (200, 201, 204):           # fall back to one channel at a time
                    for u in body:
                        await api.call("PATCH", f"/api/channels/channels/{u['id']}/", json={"logo_id": u["logo_id"]},
                                       what="set logo")
            rep["steps"].append(f"Logos updated on {len(updates)} channel(s); {no_logo} channel(s) use the generic logo (no logo file of their own yet)")
            rep["ok"] = True
    except SyncError as e:
        rep["error"] = str(e)
    except httpx.TransportError as e:
        rep["error"] = f"Could not reach Dispatcharr at {cfg['dispatcharr_url']} ({type(e).__name__})."
    except Exception as e:  # noqa
        rep["error"] = f"{type(e).__name__}: {str(e)[:250]}"
    rep["seconds"] = round(time.time() - t0, 1)
    try:
        (DEBUG / "dispatcharr_logos.json").write_text(json.dumps({"report": rep, "trace": trace}, indent=1))
    except Exception:  # noqa
        pass
    log("Dispatcharr logos: " + ("OK, " + "; ".join(rep["steps"]) if rep["ok"] else "FAILED, " + rep.get("error", "")))
    return rep
