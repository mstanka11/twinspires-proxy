"""Live race data for the race board, read from TwinSpires through the signed-in browser:
minutes to post, race status, live win odds and the favourite, scratches, and official results with payouts.

Calls used (found with the recorder on the Debug page; none of them carries account details):
  /adw/track/OddsMtpPost?tracksInfo=GP:TB~OP:TB~...      every listed track at once: current race, MTP, status, odds
  /adw/todays-tracks/OP/Thoroughbred/races/6/entries     runner names, morning line, scratched
  /api/raceresults/results/<date>/OP/Thoroughbred/5      official finish and payouts

It only polls while someone is watching the race board (or looking at its preview), every 30 seconds, one call at
a time through the helper page. The result goes into state["live"], which slate.py draws.
"""
import asyncio
import time
from datetime import timedelta
from urllib.parse import quote

from app.core import load_config, locked, log, state

POLL = 30                    # seconds between polls while the board is watched
WANTED_FOR = 5 * 60          # keep polling this long after the last preview or viewer
ENTRIES_EVERY = 4 * 60       # re-read a current race's runners (for scratches) this often
RESULTS_EVERY = 60           # look for a finished race's official result this often ...
RESULTS_FOR = 45 * 60        # ... for this long after it finished
MAX_RESULT_CALLS = 4         # result calls per poll
TYPE_CODE = {"Thoroughbred": "TB", "Harness": "HS"}
TS = "https://www.twinspires.com"

_s = {"day": None, "races": {}, "entries": {}, "entries_at": {}, "current": {}, "done_at": {}, "res_try": {},
      "res_tries": {}, "at": 0.0, "error": None, "calls": 0, "running": False}


def want(reason="preview"):
    """Note that someone is looking at the race board (keeps live data coming for a few minutes)."""
    state["live_wanted_at"] = time.time()


def wanted():
    return state.get("info_viewers", 0) > 0 or time.time() - state.get("live_wanted_at", 0) < WANTED_FOR


def _key(ttype, code, n):
    return f"{ttype}/{str(code).lower()}/{int(n)}"


async def _get(url):
    from app.browser import lookup_track, worker_page
    async with locked(wait=20):
        p = await worker_page()
        _, data = await lookup_track(p, url, account=False)
    _s["calls"] += 1
    return data


def _live_channels(plan, now):
    out = []
    for ch in plan["channels"]:
        if ch["kind"] != "track" or not ch["races"] or ch["type"] not in TYPE_CODE:
            continue
        first, last = ch["races"][0]["_dt"], ch["races"][-1]["_dt"]
        if first - timedelta(minutes=30) <= now <= last + timedelta(minutes=75):
            out.append(ch)
    return out


def _odds_text(t):
    t = (t or "").strip()
    return t if "/" in t or not t or not t.isdigit() else f"{t}-1"


# ---- applying what TwinSpires says --------------------------------------------------------------------

def _apply_mtp(x, chans):
    code, ttype = str(x.get("brisCode") or "").lower(), x.get("trackType")
    ch = chans.get((ttype, code))
    if not ch or not x.get("raceNum"):
        return
    n, st = int(x["raceNum"]), str(x.get("raceStatus") or "").lower()
    if st not in ("open", "off"):
        return                                         # "Unknown": TwinSpires has nothing for this track right now
    _s["current"][(ttype, code)] = n
    rec = _s["races"].setdefault(_key(ttype, code, n), {})
    rec["status"] = st
    rec["mtp"] = max(0, int(x.get("mtp") or 0)) if st == "open" else 0
    rec["odds"] = [(str(o.get("ProgramNumber")), float(o.get("NumOdds") or 99), _odds_text(o.get("TextOdds")))
                   for o in x.get("winOddsEntries") or []]
    if st == "off":
        _s["done_at"].setdefault(_key(ttype, code, n), time.time())
    for r in ch["races"]:                                # every earlier race has been run
        rn = int(r.get("raceNumber") or 0)
        if rn and rn < n:
            k = _key(ttype, code, rn)
            prev = _s["races"].setdefault(k, {})
            if prev.get("status") != "official":
                prev["status"] = "closed"
                prev.pop("mtp", None)
            _s["done_at"].setdefault(k, time.time())


def _parse_entries(data):
    out = {}
    for e in data if isinstance(data, list) else []:
        pn = str(e.get("programNumber") or "")
        if pn:
            out[pn] = {"name": e.get("name") or "", "scratched": bool(e.get("scratched")),
                       "ml": (e.get("morningLineOdds") or "").replace("/1", "-1")}
    return out


def _parse_results(data):
    """Official finish (top three) and the main exotics, or None while the result is not complete."""
    rd = (data or {}).get("raceDetails") or {}
    if str(rd.get("dataStatus") or "").upper() != "COMPLETE":
        return None
    res = []
    for w in sorted(rd.get("wpsMatrix") or [], key=lambda w: w.get("seq") or 9)[:3]:
        def money(v):
            return f"{float(v):.2f}" if v not in (None, "") else None
        res.append({"pos": w.get("seq"), "program": str(w.get("programNumber") or ""), "name": w.get("horseName") or "",
                    "win": money(w.get("winPayout")), "place": money(w.get("placePayout")), "show": money(w.get("showPayout"))})
    ex = []
    short = {"EX": "Exacta", "TR": "Trifecta", "QD": "Superfecta", "SU": "Superfecta"}
    for p in rd.get("exoticPools") or []:
        name = short.get(p.get("poolCode"))
        if name and p.get("value") is not None and p.get("result"):
            base = float(p.get("base") or 1)
            per = "" if base == 1 else (f" (${base:g})" if base > 1 else f" ({round(base * 100)}¢)")
            ex.append(f"{name} {str(p['result']).replace('/', '-')} ${float(p['value']):,.2f}{per}")
    return {"results": res, "exotics": " · ".join(ex[:3])}


def _publish(plan):
    races = {}
    for k, rec in _s["races"].items():
        out = {x: rec[x] for x in ("status", "mtp", "results", "exotics") if x in rec}
        ent = _s["entries"].get(k) or {}
        odds = [o for o in rec.get("odds") or []            # scratched runners come as NumOdds -1, TextOdds "SCR"
                if 0 < o[1] < 99 and "SCR" not in o[2].upper() and not ent.get(o[0], {}).get("scratched")]
        if odds and rec.get("status") == "open":
            fav = min(odds, key=lambda o: o[1])
            name = ent.get(fav[0], {}).get("name", "")
            out["favorite"] = f"#{fav[0]} {name} {fav[2]}".replace("  ", " ").strip()
        scratched = {pn for pn, e in ent.items() if e.get("scratched")}
        scratched |= {o[0] for o in rec.get("odds") or [] if "SCR" in o[2].upper() or o[1] < 0}
        scr = [f"Scratch #{pn}" + (f" {ent[pn]['name']}" if ent.get(pn, {}).get("name") else "")
               for pn in sorted(scratched, key=lambda x: (len(x), x))]
        if scr and rec.get("status") == "open":
            out["changes"] = scr[:3]
        races[k] = out
    state["live"] = {"races": races, "at": time.time(), "day": plan["day"]}


# ---- one poll ------------------------------------------------------------------------------------------

async def poll_once():
    from app import tracks
    _, plan = tracks.get_plan()
    now = plan["now"]
    if _s["day"] != plan["day"]:                       # a new racing day: start clean
        _s.update(day=plan["day"], races={}, entries={}, entries_at={}, current={}, done_at={}, res_try={}, res_tries={})
    live = _live_channels(plan, now)
    if not live:
        _publish(plan)
        return
    chans = {(c["type"], c["code"].lower()): c for c in live}
    # 1. minutes to post, status and odds for every live track (one call per 20 tracks)
    for i in range(0, len(live), 20):
        info = "~".join(f"{c['code'].upper()}:{TYPE_CODE[c['type']]}" for c in live[i:i + 20])
        data = await _get(f"{TS}/adw/track/OddsMtpPost?tracksInfo={quote(info, safe='~')}")
        for x in data if isinstance(data, list) else []:
            _apply_mtp(x, chans)
    # 2. runners of each track's current race (names for the favourite, scratches)
    for (ttype, code), n in list(_s["current"].items()):
        k = _key(ttype, code, n)
        if (ttype, code) not in chans or _s["races"].get(k, {}).get("status") != "open":
            continue
        if time.time() - _s["entries_at"].get(k, 0) < ENTRIES_EVERY:
            continue
        _s["entries_at"][k] = time.time()
        try:
            _s["entries"][k] = _parse_entries(await _get(f"{TS}/adw/todays-tracks/{code.upper()}/{ttype}/races/{n}/entries?affid=2800"))
        except Exception as e:  # noqa
            log(f"live data: runners for {k} not read ({str(e)[:100]})")
    # 3. official results of races that have finished
    calls = 0
    for k, t_done in sorted(_s["done_at"].items(), key=lambda x: -x[1]):
        rec = _s["races"].get(k, {})
        if rec.get("results") or time.time() - t_done > RESULTS_FOR or calls >= MAX_RESULT_CALLS:
            continue
        if time.time() - _s["res_try"].get(k, 0) < RESULTS_EVERY:
            continue
        ttype, code, n = k.split("/")
        ch = chans.get((ttype, code))
        if not ch:
            continue
        race = next((r for r in ch["races"] if str(r.get("raceNumber")) == n), {})
        date = race.get("raceDate") or plan["day"]
        _s["res_try"][k] = time.time()
        calls += 1
        try:
            parsed = _parse_results(await _get(f"{TS}/api/raceresults/results/{date}/{code.upper()}/{ttype}/{n}"))
        except Exception as e:  # noqa
            parsed = None
            if "HTTP 404" not in str(e):
                log(f"live data: result for {k} not read ({str(e)[:100]})")
        if parsed:
            rec.update(parsed, status="official")
            _s["races"][k] = rec
    _publish(plan)


async def loop():
    """Background: poll while the race board is being watched."""
    await asyncio.sleep(30)
    while True:
        wait = POLL
        try:
            cfg = load_config()
            if (cfg.get("live_data", True) and wanted() and state.get("tracks") and not state.get("signin_mode_at")
                    and not state.get("refreshing")):
                _s["running"] = True
                await poll_once()
                _s["at"], _s["error"] = time.time(), None
        except Exception as e:  # noqa
            _s["error"] = str(e)[:200]
            log(f"live data: {str(e)[:150]}")
            wait = 120
        finally:
            _s["running"] = False
        await asyncio.sleep(wait)


def report():
    races = (state.get("live") or {}).get("races") or {}
    return {"enabled": bool(load_config().get("live_data", True)), "polling": wanted(), "updated": _s["at"],
            "error": _s["error"], "calls": _s["calls"], "tracks_current": len(_s["current"]),
            "races": len(races), "with_results": sum(1 for r in races.values() if r.get("results")),
            "sample": dict(list(races.items())[:5])}
