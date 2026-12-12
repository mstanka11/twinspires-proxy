"""Keeping streams ready and checking that they work.

While a track is racing (from a little before its first post until after its last race) the app checks its
live feed in the background: it looks the stream up, makes sure it sends a picture, works out whether it is
HD or standard quality, and remembers the result. That means the first person to tune in finds the stream
already looked up (fast start), and a feed that sends nothing shows up on the Channels tab before you try it.
"""
import asyncio
import json
import time
from datetime import timedelta

from app.core import DATA, load_config, log, now_local, racing_day, state

HEALTH_FILE = DATA / "health.json"
_busy = asyncio.Lock()
STALE = 30 * 60          # re-check a working feed every 30 minutes while it is live
RETRY = 10 * 60          # re-check a failing feed every 10 minutes
GAP = 2                  # seconds between two channel checks
STRIKES = 3              # this many "no video" results in a row ...
STRIKE_SPAN = 15 * 60    # ... spread over at least this long, before a channel is taken out of Dispatcharr


def _load():
    today = racing_day().isoformat()
    h = state.get("health")
    if h and h.get("day") == today:
        return h
    try:
        j = json.loads(HEALTH_FILE.read_text())
        if j.get("day") == today:
            state["health"] = j
            return j
    except Exception:  # noqa
        pass
    state["health"] = {"day": today, "items": {}}
    return state["health"]


def _save():
    try:
        HEALTH_FILE.write_text(json.dumps(state["health"]))
    except Exception:  # noqa
        pass


def key_of(ch):
    return f"{ch['type']}/{ch['code']}"


def window(ch, cfg, now=None):
    """('before'|'live'|'done', first_post, last_post) for a track channel, with a lead-in before its first race."""
    now = now or now_local()
    races = ch["races"]
    first, last = races[0]["_dt"], races[-1]["_dt"]
    ahead = timedelta(minutes=int(cfg.get("warm_ahead_minutes") or 20))
    tail = timedelta(minutes=int(cfg.get("last_race_minutes") or 30) + 10)
    if now < first - ahead:
        return "before", first, last
    if now > last + tail:
        return "done", first, last
    return "live", first, last


async def check_one(ch, learn=True, fresh=False, judge=True):
    """Check one track channel's real feed. Returns and stores a result record.
    With judge=False the caller decides later whether the result counts towards hiding the channel."""
    from app.streams import _has_data, active_for, resolve_track      # late import: streams needs the browser modules
    h = _load()
    key = key_of(ch)
    t0 = time.time()
    rec = {"at": time.time(), "state": "error", "detail": "", "hd": None, "crop": None, "took": 0.0}
    live = active_for(key)
    if live:
        # Someone is watching it right now and data is flowing: that is the best check there is,
        # and it avoids opening a second connection to the video host.
        rec.update(state="ok", hd=live["quality"] == "HD", detail=("HD" if live["quality"] == "HD" else "Standard quality") + ", playing now")
        if judge:
            _judge(h, key, rec, ch, learn)
        h["items"][key] = rec
        _save()
        return rec
    try:
        entry = state["cache"].get(key)
        usable = entry and not fresh and time.time() < entry["expires"] - 900
        if not usable:
            entry = await resolve_track(ch["code"], ch["type"], force=fresh, learn=learn)
        ok = await _has_data(entry["stream_url"], 6)
        if not ok and usable:                       # an old address can stop working: look it up again once
            entry = await resolve_track(ch["code"], ch["type"], force=True, learn=learn)
            ok = await _has_data(entry["stream_url"], 6)
        rec["hd"] = not entry.get("sd_fallback")
        rec["crop"] = entry.get("crop")
        if ok:
            rec["state"] = "ok"
            rec["detail"] = "HD" if rec["hd"] else ("Standard quality" + (", border cropped" if rec["crop"] and load_config().get("crop_borders", True) else ""))
        else:
            rec["state"] = "nodata"
            rec["detail"] = "The feed answered but sent no picture"
    except Exception as e:  # noqa
        rec["state"], rec["detail"] = "error", str(e)[:200]
        # TwinSpires itself says there is no video for this track (as opposed to a sign-in or network problem)
        rec["novideo"] = "no streams returned" in rec["detail"] or "no HL2S provider" in rec["detail"]
    rec["took"] = round(time.time() - t0, 1)
    if judge:
        _judge(h, key, rec, ch, learn)
    else:
        prev = h["items"].get(key, {})
        rec["strikes"], rec["first_strike"], rec["hidden"] = prev.get("strikes", 0), prev.get("first_strike"), bool(prev.get("hidden"))
    h["items"][key] = rec
    _save()
    return rec


def _judge(h, key, rec, ch, learn):
    """Decide whether this channel should be out of Dispatcharr: it must show "no video" several times in a row,
    over at least a quarter of an hour, while it is really on air. One good check puts it straight back."""
    prev = h["items"].get(key, {})
    rec["strikes"], rec["first_strike"], rec["hidden"] = prev.get("strikes", 0), prev.get("first_strike"), bool(prev.get("hidden"))
    no_video = rec["state"] == "nodata" or (rec["state"] == "error" and rec.get("novideo"))
    if rec["state"] == "ok":
        rec["strikes"], rec["first_strike"] = 0, None
        if rec["hidden"]:
            rec["hidden"] = False
            state["health_sync_needed"] = True
            log(f"Stream check: {ch['name']} has video again; it will be put back in Dispatcharr")
    elif no_video and learn:
        rec["strikes"] += 1
        rec["first_strike"] = rec["first_strike"] or time.time()
        if (rec["strikes"] >= STRIKES and time.time() - rec["first_strike"] >= STRIKE_SPAN and not rec["hidden"]
                and load_config().get("hide_dead_streams", True)):
            rec["hidden"] = True
            state["health_sync_needed"] = True
            log(f"Stream check: {ch['name']} has no video ({rec['strikes']} checks in a row); it will be taken out of Dispatcharr")


def _judge_batch(h, done):
    """Count this round's results towards hiding channels, unless every channel failed at once. That points
    at TwinSpires or the sign-in (not at the tracks), so nothing is counted and nothing is hidden."""
    bad = [r for _, _, r in done if r["state"] != "ok"]
    systemic = len(done) >= 3 and len(bad) == len(done)
    if systemic:
        log(f"Stream check: all {len(done)} channels checked failed at once; treating it as a TwinSpires or sign-in "
            "problem, so no channel is counted as having no video")
        state["health_systemic_at"] = time.time()
    for ch, learn, rec in done:
        _judge(h, key_of(ch), rec, ch, learn and not systemic)
        h["items"][key_of(ch)] = rec
    _save()


def hidden_keys():
    """Channels (type/code) currently judged to have no video today."""
    return {k for k, v in _load()["items"].items() if v.get("hidden")}


async def maybe_sync():
    """After a channel was hidden or brought back, make the same-day change in Dispatcharr (one build for all of them)."""
    from app import tracks
    cfg = load_config()
    if (not state.get("health_sync_needed") or cfg.get("auto_paused") or not cfg.get("hide_dead_streams", True)
            or state.get("syncing") or state.get("refreshing") or time.time() - state.get("health_sync_at", 0) < RETRY):
        return
    _, plan = tracks.get_plan()
    last = tracks.dispatcharr.last_sync()
    if last.get("day") != plan["day"] or last.get("partial", True):        # nothing built today: the next build will just leave them out
        state["health_sync_needed"] = False
        return
    state["health_sync_at"] = time.time()
    state["syncing"] = True
    try:
        from app.main import logo_for
        rep = await tracks.run_sync(reason="stream check", logo_fn=logo_for)
        if rep.get("ok"):
            state["health_sync_needed"] = False
            log("Stream check: Dispatcharr updated. " + "; ".join(rep.get("steps", [])[:3]))
        else:
            log("Stream check: Dispatcharr update failed (will retry): " + str(rep.get("error", ""))[:150])
    finally:
        state["syncing"] = False


async def run(only=None, force_all=False):
    """Check channels that are live now (or just `only` one code). Serial and gentle; stops early if lookups keep failing."""
    from app import tracks
    if _busy.locked():
        return {"started": False, "reason": "A check is already running."}
    async with _busy:
        state["health_running"] = True
        try:
            cfg, plan = tracks.get_plan()
            now = now_local()
            h = _load()
            todo = []
            for ch in plan["channels"]:
                if ch["kind"] != "track" or not ch["races"]:
                    continue
                if only and ch["code"].lower() != only.lower():
                    continue
                w = window(ch, cfg, now)[0]
                if only:
                    todo.append((ch, w == "live"))
                    continue
                if w != "live":
                    continue
                rec = h["items"].get(key_of(ch))
                age = time.time() - rec["at"] if rec else None
                due = (force_all or rec is None or (rec["state"] == "ok" and age > STALE)
                       or (rec["state"] != "ok" and age > RETRY))
                if due:
                    todo.append((ch, True))
            todo.sort(key=lambda t: h["items"].get(key_of(t[0]), {}).get("at", 0))
            todo = todo[:(len(todo) if (only or force_all) else 6)]
            errors = 0
            done = []
            for ch, learn in todo:
                if state.get("signin_mode_at"):
                    break                                   # someone is signing in by hand: leave the browser alone
                rec = await check_one(ch, learn=learn, fresh=bool(only or force_all), judge=bool(only))
                done.append((ch, learn, rec))
                errors = errors + 1 if rec["state"] == "error" and not rec.get("novideo") else 0
                if errors >= 3 and not only:
                    state["health_pause_until"] = time.time() + RETRY
                    log("Stream checks paused for 10 minutes: three lookups in a row failed (is the TwinSpires sign-in current?)")
                    break
                await asyncio.sleep(GAP)
            if not only:
                _judge_batch(h, done)
            return {"started": True, "checked": len(done)}
        finally:
            state["health_running"] = False
            try:
                await maybe_sync()
            except Exception as e:  # noqa
                log(f"Stream check update to Dispatcharr failed: {str(e)[:150]}")


def report():
    """Per-channel stream status for the web page."""
    from app import tracks
    cfg, plan = tracks.get_plan()
    h = _load()
    now = now_local()
    items, counts = {}, {"live": 0, "ok": 0, "standard": 0, "bad": 0, "waiting": 0, "hidden": 0}
    for ch in plan["channels"]:
        if ch["kind"] != "track" or not ch["races"]:
            continue
        w, first, _ = window(ch, cfg, now)
        rec = h["items"].get(key_of(ch))
        item = {"window": w, "starts": first.strftime("%I:%M %p").lstrip("0"), "state": rec["state"] if rec else "untested",
                "detail": rec["detail"] if rec else "", "hd": rec["hd"] if rec else None,
                "at": rec["at"] if rec else None, "took": rec["took"] if rec else None,
                "hidden": bool(rec and rec.get("hidden")), "strikes": rec.get("strikes", 0) if rec else 0}
        items[ch["code"]] = item
        if w == "live":
            counts["live"] += 1
            if not rec:
                counts["waiting"] += 1
            elif rec["state"] == "ok":
                counts["ok"] += 1
                counts["standard"] += 0 if rec["hd"] else 1
            else:
                counts["bad"] += 1
        if item["hidden"]:
            counts["hidden"] += 1
    return {"day": h["day"], "running": bool(state.get("health_running")), "enabled": bool(cfg.get("stream_health", True)),
            "items": items, "counts": counts}


async def loop():
    """Background: keep live feeds looked up and checked."""
    await asyncio.sleep(120)
    while True:
        try:
            cfg = load_config()
            if (cfg.get("stream_health", True) and not cfg.get("auto_paused") and state.get("tracks")
                    and not state.get("refreshing") and not state.get("syncing") and not state.get("signin_mode_at")
                    and time.time() >= state.get("health_pause_until", 0)):
                await run()
        except Exception as e:  # noqa
            log(f"stream check loop: {str(e)[:150]}")
        await asyncio.sleep(120)
