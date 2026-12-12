"""Today's track list: loading it, remembering refresh history, and the daily schedule."""
import asyncio
import json
import time

from app import dispatcharr, guide, health, logos
from app.browser import (check_signed_in, keepalive, keepalive_due, kill_browser, lookup_track, reset_worker,
                         signin_check_due, signin_mode, unblock_helper, worker_page)
from app.core import DEBUG, HISTORY, TRACKS_FILE, TRACKS_URL, lock, load_config, locked, log, now_local, racing_day, state


def read_history():
    try:
        return json.loads(HISTORY.read_text())
    except Exception:  # noqa
        return []


def add_history(entry):
    rows = read_history()
    rows.insert(0, entry)
    HISTORY.write_text(json.dumps(rows[:50]))


def get_plan():
    """Settings plus today's channel plan built from the saved track list."""
    cfg = load_config()
    plan = guide.build_plan(state.get("tracks") or [], cfg)
    if cfg.get("hide_dead_streams", True):                  # channels the stream check found to have no video today
        gone = health.hidden_keys()
        for ch in plan["channels"]:
            if ch["kind"] == "track" and f"{ch['type']}/{ch['code']}" in gone:
                ch["hidden"] = True
    return cfg, plan


async def _fetch_track_list():
    url = TRACKS_URL.format(state=load_config()["us_state"] or "CO")
    async with locked():
        p = await worker_page()
        try:
            return await lookup_track(p, url, account=False)     # public data: no account headers needed
        except RuntimeError as e:
            if "web page instead of data" not in str(e):
                raise
            log("track list came back as a web page; reloading the helper page and trying once more")
            unblock_helper("TwinSpires sent a web page instead of the track list")
            await reset_worker()
            p = await worker_page()
            try:
                await p.screenshot(path=str(DEBUG / "worker_page.png"))
            except Exception:  # noqa
                pass
            return await lookup_track(p, url, account=False)


def _usable(data):
    """Keep only track records that have what the app needs; return (records, how many were dropped)."""
    good = [t for t in data if isinstance(t, dict) and t.get("brisCode") and t.get("type")]
    return good, len(data) - len(good)


def _channel_ids():
    try:
        return {c["id"] for c in get_plan()[1]["channels"]}
    except Exception:  # noqa
        return set()


async def refresh_tracks(reason="manual", quiet=False):
    """Load today's track list. quiet=True (the hourly refresh) writes history only when the channel list changes
    or the refresh fails; returns the entry plus 'changed'."""
    t0 = time.time()
    before = _channel_ids()
    try:
        raw, data = await asyncio.wait_for(_fetch_track_list(), timeout=150)
        if not isinstance(data, list) or not data:
            raise RuntimeError(f"unexpected track list reply: {raw[:200]}")
        data, dropped = _usable(data)
        if not data:
            raise RuntimeError("the track list had no usable tracks (no track codes); kept the previous list")
        if dropped:
            log(f"track list: {dropped} record(s) without a track code or type were skipped")
            raw = json.dumps(data)
        TRACKS_FILE.write_text(raw)
        state["tracks"], state["tracks_at"] = data, time.time()
        new_tracks = logos.record(data)
        if new_tracks:
            log(f"{new_tracks} new track(s) added to the track registry")
        asyncio.create_task(logos.check_external(logos.all_keys()))
        _, plan = get_plan()
        after = {c["id"] for c in plan["channels"]}
        changed = after != before
        note = "; ".join(plan["warnings"])
        if quiet and changed and before:
            added, gone = sorted(after - before), sorted(before - after)
            note = "; ".join(x for x in (("new: " + ", ".join(added)) if added else "",
                                         ("gone: " + ", ".join(gone)) if gone else "", note) if x)
        entry = {"at": now_local().strftime("%b %d, %I:%M %p").replace(" 0", " "), "day": plan["day"],
                 "status": "ok", "reason": reason, "tracks": plan["tracks_total"],
                 "channels": plan["tracks_planned"], "races": plan["races_total"],
                 "seconds": round(time.time() - t0, 1), "note": note}
        if not quiet or changed:
            add_history(entry)
        log(f"track list refreshed ({reason}): {plan['tracks_total']} tracks, "
            f"{plan['tracks_planned']} channels, {plan['races_total']} races" + (" (channel list changed)" if changed and quiet else ""))
        return {**entry, "changed": changed}
    except asyncio.TimeoutError:
        await kill_browser()
        err = "timed out after 150s; browser restarted"
    except Exception as e:  # noqa
        err = str(e)
    err = " ".join(err.split())
    if quiet:
        log(f"track list refresh failed ({reason}); keeping the list loaded earlier: {err[:200]}")
        raise RuntimeError(err)
    add_history({"at": now_local().strftime("%b %d, %I:%M %p").replace(" 0", " "),
                 "day": racing_day().isoformat(), "status": "failed", "reason": reason,
                 "tracks": 0, "channels": 0, "races": 0,
                 "seconds": round(time.time() - t0, 1), "note": err[:240]})
    log(f"track list refresh failed ({reason}): {err}")
    raise RuntimeError(err)


def load_saved_tracks():
    """After a restart, pick up the last saved track list so the page and guide work straight away."""
    try:
        if TRACKS_FILE.exists():
            state["tracks"] = json.loads(TRACKS_FILE.read_text())
            state["tracks_at"] = TRACKS_FILE.stat().st_mtime
            logos.record(state["tracks"])
            log(f"loaded saved track list: {len(state['tracks'])} tracks")
    except Exception as e:  # noqa
        log(f"could not read saved track list: {e}")


async def run_sync(preview=False, reason="manual", logo_fn=None, full=False):
    """Build today's channels and guide in Dispatcharr (or just preview), and remember the outcome."""
    cfg, plan = get_plan()
    if not preview:
        await logos.check_external(logos.all_keys(), cfg)          # so the channels get the latest logo files
    rep = await dispatcharr.build(cfg, plan, logo_fn or (lambda ch: None), dry=preview, full=full)
    if not preview:
        state["sync"] = {"ok": rep["ok"], "reason": reason, "day": plan["day"],
                         "at": now_local().strftime("%b %d, %I:%M %p").replace(" 0", " "),
                         "message": "; ".join(rep.get("steps", [])) if rep["ok"] else rep.get("error", "")}
    return rep


def _synced_today(day):
    s = dispatcharr.last_sync()
    return s.get("day") == day and not s.get("partial", True)


async def scheduler():
    """Once a day, after the configured time, load the day's tracks and rebuild the guide.
    Also re-checks the TwinSpires sign-in every few hours so the Dashboard stays honest."""
    await asyncio.sleep(45)
    while True:
        wait = 60
        try:
            cfg = load_config()
            now = now_local()
            hh, mm = (int(x) for x in cfg["run_time"].split(":"))
            due = now.hour * 60 + now.minute >= hh * 60 + mm
            done = any(h.get("day") == racing_day(now, cfg).isoformat() and h.get("status") == "ok"
                       for h in read_history())
            paused = bool(cfg.get("auto_paused"))          # master pause: no daily refresh, no daily build
            if signin_mode():                               # signing in by hand: leave the browser alone
                await asyncio.sleep(wait)
                continue
            if due and not done and not paused and not state.get("refreshing"):
                state["refreshing"] = True
                try:
                    await refresh_tracks("scheduled")
                except Exception:  # noqa
                    wait = 1800           # try again in 30 minutes
                finally:
                    state["refreshing"] = False
            if (cfg.get("sync_daily") and not paused and state.get("tracks") and not state.get("syncing")
                    and not state.get("refreshing")):
                _, plan = get_plan()
                today_ok = any(h.get("day") == plan["day"] and h.get("status") == "ok" for h in read_history())
                if today_ok and plan["channels"] and not _synced_today(plan["day"]) \
                        and time.time() - state.get("sync_try", 0) > 1800:
                    state["sync_try"] = time.time()
                    state["syncing"] = True
                    try:
                        from app.main import logo_for
                        await run_sync(reason="scheduled", logo_fn=logo_for)
                    finally:
                        state["syncing"] = False
            every = int(cfg.get("refresh_minutes") or 0)
            if (every > 0 and done and not paused and not state.get("refreshing") and not state.get("syncing")
                    and time.time() - state.get("tracks_at", 0) > every * 60
                    and time.time() - state.get("periodic_try", 0) > every * 60):
                state["periodic_try"] = time.time()
                state["refreshing"] = True
                try:
                    res = await refresh_tracks("hourly", quiet=True)
                except Exception:  # noqa
                    res = None
                finally:
                    state["refreshing"] = False
                if (res and res.get("changed") and cfg.get("sync_daily") and _synced_today(res["day"])
                        and not state.get("syncing")):
                    log("the channel list changed during the day; updating Dispatcharr")
                    state["syncing"] = True
                    try:
                        from app.main import logo_for
                        await run_sync(reason="track list changed", logo_fn=logo_for)
                    finally:
                        state["syncing"] = False
            if dispatcharr.check_due(cfg) and not state.get("syncing"):
                ok, msg = await dispatcharr.quick_check(cfg)
                dispatcharr.record_status(ok, msg)
            if keepalive_due() and not state.get("refreshing") and not lock.locked():
                await keepalive()
            if signin_check_due() and not state.get("refreshing") and not lock.locked():
                await check_signed_in("scheduled")
        except Exception as e:  # noqa
            log(f"scheduler error: {e}")
            wait = 300
        await asyncio.sleep(wait)
