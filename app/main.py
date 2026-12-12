"""Web routes. The work itself lives in the other modules:
core (settings, state), browser (Chrome, sign-in, TwinSpires calls), streams (track -> playable stream),
tracks (daily track list and schedule), guide (channel plan and XMLTV), dispatcharr (Dispatcharr client)."""
import asyncio
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import os

from fastapi import FastAPI, File, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from app import browser, dispatcharr, guide, logos, tracks
from app.core import (BOOL_KEYS, CALLS, DEBUG, DEFAULT_CFG, EVENTS, INT_KEYS, LOGOS, SECRET_KEYS, STATIC_INDEX,
                      lock, load_config, locked, log, notify, now_local, save_config, spawn, state)
from app import health, live, streams, version
from app.streams import check_track_data, gpu_test, info_response, resolve_track

app = FastAPI()


@app.on_event("startup")
async def startup():
    tracks.load_saved_tracks()
    spawn(logos.check_external(logos.all_keys()))
    log(f"Race Channels v{version.VERSION} started")
    spawn(tracks.scheduler())
    spawn(health.loop())
    spawn(live.loop())
    spawn(_first_signin_check())


async def _first_signin_check():
    """Start Chrome and check the sign-in soon after start-up, so the Dashboard is right from the beginning."""
    await asyncio.sleep(20)
    if not browser.signin_mode():
        await browser.check_signed_in("start-up")


@app.on_event("shutdown")
async def shutdown():
    streams.stop_streams()
    try:
        await asyncio.wait_for(browser.save_session(), 10)
    except Exception:  # noqa
        pass


@app.get("/api/ping")
def api_ping():
    """Light check for Docker's health check: the web server answers."""
    return {"ok": True}


# ---- page ----------------------------------------------------------------------

@app.get("/")
async def home():
    if STATIC_INDEX.exists():
        return FileResponse(STATIC_INDEX)
    return HTMLResponse("<p>app/static/index.html is missing from the container image.</p>")


# ---- settings --------------------------------------------------------------------

@app.get("/api/config")
def api_get_config():
    cfg = load_config()
    out = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    for k in SECRET_KEYS:
        out[k + "_set"] = bool(cfg.get(k))        # secrets are never sent back
    return out


@app.post("/api/config")
async def api_set_config(request: Request):
    body = await request.json()
    warnings, upd = [], {}
    for k in DEFAULT_CFG:
        if k not in body:
            continue
        v = body[k]
        if k in SECRET_KEYS and (v is None or v == ""):
            continue                      # blank secret box means keep the saved one
        if k in INT_KEYS:
            try:
                v = int(v)
            except Exception:  # noqa
                warnings.append(f"{k}: needs a whole number; not saved.")
                continue
        elif k in BOOL_KEYS:
            v = bool(v)
        else:
            v = "" if v is None else str(v).strip()
        if k == "page" and v and "/bet/program/video/" not in v:
            warnings.append("Race video page: not saved. It must contain /bet/program/video/ "
                            "(click VIDEO on a track, then copy the address).")
            continue
        if k == "page" and not v:
            continue
        if k == "timezone":
            try:
                ZoneInfo(v)
            except Exception:  # noqa
                warnings.append(f"Timezone '{v}' is not a valid name such as America/Denver; not saved.")
                continue
        if k == "run_time" and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", v):
            warnings.append("Daily run time must look like 06:00; not saved.")
            continue
        if k == "dispatcharr_check_minutes" and not 0 <= v <= 1440:
            warnings.append("Dispatcharr check interval must be 0 (off) to 1440 minutes; not saved.")
            continue
        if k == "day_start_hour" and not 0 <= v <= 23:
            warnings.append("Day starts at must be an hour from 0 to 23; not saved.")
            continue
        if k == "exclude_regex":
            try:
                re.compile(v)
            except re.error as e:
                warnings.append(f"Exclude pattern is not valid ({e}); not saved.")
                continue
        if k in ("keepalive_minutes", "refresh_minutes") and not (v == 0 or 5 <= v <= 1440):
            warnings.append(f"{k}: use 0 (off) or 5 to 1440 minutes; not saved.")
            continue
        if k == "max_streams" and not 0 <= v <= 50:
            warnings.append("Most streams at once must be 0 (no limit) to 50; not saved.")
            continue
        if k == "stream_stall_seconds" and not 8 <= v <= 120:
            warnings.append("Restart a stalled stream after: use 8 to 120 seconds; not saved.")
            continue
        if k == "music_volume" and not 0 <= v <= 100:
            warnings.append("Music volume must be 0 to 100; not saved.")
            continue
        if k == "race_music_volume" and not 0 <= v <= 100:
            warnings.append("Race channel music volume must be 0 to 100; not saved.")
            continue
        if k == "race_music_threshold" and not -70 <= v <= -10:
            warnings.append("Race channel music threshold must be -70 to -10 dB; not saved.")
            continue
        if k in ("race_music_always", "race_music_never"):
            v = ",".join(sorted({c.strip().lower() for c in v.split(",") if re.fullmatch(r"[A-Za-z0-9_-]{1,12}", c.strip())}))
        if k == "music_mode" and v not in ("off", "stream", "folder"):
            warnings.append("Music must be off, stream or folder; not saved.")
            continue
        if k == "music_url" and v and not re.match(r"(https?|rtmps?|icy)://", v):
            warnings.append("Music stream address must start with http:// or https://; not saved.")
            continue
        if k == "music_folder" and v and not v.startswith("/"):
            warnings.append("Music folder must be a full path inside the container, such as /data/music; not saved.")
            continue
        if k in ("notify_url", "vnc_url") and v and not re.match(r"https?://", v):
            warnings.append(f"{k}: must start with http:// or https://; not saved.")
            continue
        if k in ("dispatcharr_url", "public_url", "logo_base_url"):
            v = v.rstrip("/")
        if k == "logo_base_url" and v and not re.match(r"https?://", v):
            warnings.append("Logo address must start with http:// or https://; not saved.")
            continue
        upd[k] = v
    if upd:
        if upd.get("page") and upd["page"] != load_config()["page"]:
            state["cache"].clear()
        save_config(**upd)
        if any(k.startswith("dispatcharr_") and k != "dispatcharr_check_minutes" for k in upd) and state.get("dispatcharr"):
            state["dispatcharr"]["ts"] = 0            # address or login changed: check again right away
        log("settings saved: " + ", ".join(k for k in upd if k not in SECRET_KEYS)
            + (" + secrets" if any(k in SECRET_KEYS for k in upd) else ""))
    return {"saved": sorted(k for k in upd if k not in SECRET_KEYS), "warnings": warnings}


# ---- browser view through this page's own address (works behind a reverse proxy) -----------------------------
# The browser view (noVNC) is served at /vnc/ on the same address and port as this page, and its connection to the
# VNC server is bridged here, so it works from http://IP:9198, from a proxy domain and over https alike. The VNC
# password still protects it. (Port 9199 keeps working too.)

NOVNC_DIR = Path(os.getenv("NOVNC_DIR", "/usr/share/novnc"))
VNC_TARGET = os.getenv("VNC_TARGET", "127.0.0.1:5900")


@app.get("/vnc")
@app.get("/vnc/")
def vnc_home():
    return RedirectResponse("/vnc/vnc.html?autoconnect=1&resize=scale&path=vnc/websockify")


@app.websocket("/vnc/websockify")
async def vnc_bridge(ws: WebSocket):
    """Carry the browser view's connection to the VNC server inside the container (what websockify does)."""
    wanted = [p.strip() for p in (ws.headers.get("sec-websocket-protocol") or "").split(",") if p.strip()]
    await ws.accept(subprotocol="binary" if "binary" in wanted else None)
    host, _, port = VNC_TARGET.rpartition(":")
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port)), 5)
    except Exception as e:  # noqa
        log(f"browser view: the VNC server is not answering ({str(e)[:80]}); it restarts on its own in a few seconds")
        await ws.close(code=1011)
        return

    async def to_vnc():
        try:
            while True:
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                data = msg.get("bytes") if msg.get("bytes") is not None else (msg.get("text") or "").encode()
                writer.write(data)
                await writer.drain()
        except (WebSocketDisconnect, ConnectionError, RuntimeError):
            pass

    async def to_browser():
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await ws.send_bytes(data)
        except (WebSocketDisconnect, ConnectionError, RuntimeError):
            pass

    tasks = [asyncio.create_task(to_vnc()), asyncio.create_task(to_browser())]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in tasks:
        t.cancel()
    try:
        writer.close()
    except Exception:  # noqa
        pass
    try:
        await ws.close()
    except Exception:  # noqa
        pass


@app.get("/vnc/{name:path}")
def vnc_files(name: str):
    """noVNC's own page and scripts."""
    p = (NOVNC_DIR / name).resolve()
    if not str(p).startswith(str(NOVNC_DIR.resolve())) or not p.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p)


# ---- TwinSpires sign-in -------------------------------------------------------------

@app.post("/api/manual_login/open")
async def api_manual_open():
    try:
        return await browser.manual_open()
    except Exception as e:  # noqa
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/manual_login/close")
async def api_manual_close():
    try:
        return {"closed": True, "signin": await browser.manual_close()}
    except Exception as e:  # noqa
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/login_now")
async def api_login_now():
    """Experimental automatic sign-in, in the background."""
    state["login"] = "automatic sign-in running"
    spawn(browser.auto_login())
    return {"started": True}


@app.post("/api/signin/check")
async def api_signin_check():
    return await browser.check_signed_in("requested")


@app.post("/api/browser/restart")
async def api_browser_restart():
    """Start Chrome again (the saved sign-in is kept). Use it if the browser view is blank or stuck."""
    try:
        return {"restarted": True, "signin": await browser.restart_browser()}
    except Exception as e:  # noqa
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/display")
def api_display():
    return browser.display_status()


@app.post("/api/notify/test")
async def api_notify_test():
    ok, detail = await notify("Test message from Race Channels.")
    return {"ok": ok, "detail": detail}


# ---- status, plan, guide -----------------------------------------------------------------

@app.get("/api/version")
def api_version():
    return version.info()


@app.get("/api/status")
def api_status():
    cfg = load_config()
    out = {"version": version.VERSION, "login": state["login"], "signin": state.get("signin"), "busy": lock.locked(),
           "session": state.get("session_info"), "browser": browser.browser_alive(), "display": browser.display_status(),
           "signin_mode": browser.signin_mode(), "active_streams": len(streams.ACTIVE),
           "vnc_url": cfg.get("vnc_url") or "",
           "dispatcharr": state.get("dispatcharr"), "sync": state.get("sync"),
           "syncing": bool(state.get("syncing")), "sync_daily": cfg.get("sync_daily", False), "auto_paused": cfg.get("auto_paused", False),
           "last_sync": dispatcharr.last_sync().get("at"),
           "now": now_local().strftime("%a %b %d, %I:%M %p").replace(" 0", " "),
           "timezone": cfg["timezone"], "run_time": cfg["run_time"],
           "has_credentials": bool(cfg["username"] and cfg["password"]),
           "tracks_at": state.get("tracks_at"), "refreshing": bool(state.get("refreshing")),
           "epg_url": cfg["public_url"].rstrip("/") + "/epg.xml",
           "range": f"{cfg['range_start']} to {cfg['range_end']}",
           "history": tracks.read_history()[:10], "page": cfg["page"]}
    try:
        out["streams"] = health.report()["counts"]
    except Exception:  # noqa
        out["streams"] = None
    try:
        _, plan = tracks.get_plan()
        out.update(day=plan["day"], tracks_total=plan["tracks_total"],
                   tracks_planned=plan["tracks_planned"], races_total=plan["races_total"],
                   capacity=plan["capacity"], warnings=plan["warnings"], skipped=plan["skipped"])
    except Exception as e:  # noqa
        out["plan_error"] = str(e)
    return out


def find_logo(key):
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        if (LOGOS / f"{key.lower()}{ext}").exists():
            return f"{key.lower()}{ext}"
    return None


def logo_for(ch):
    """Logo address for a channel: its own logo (outside file server, else this app's folder), else the generic logo."""
    return logos.logo_url_for(ch["code"] if ch["kind"] == "track" else "info") or logos.generic_url(ch.get("type"))


@app.get("/api/plan")
def api_plan():
    cfg, plan = tracks.get_plan()
    items = guide.public_channels(plan, cfg["public_url"], logo_for)
    for it in items:
        it["generic"] = logos.is_generic(it["logo"])
    return {"day": plan["day"], "channels": items}


@app.get("/api/guide/{cid}")
def api_guide(cid: str):
    cfg, plan = tracks.get_plan()
    ch = next((c for c in plan["channels"] if c["id"] == cid), None)
    if ch is None:
        return JSONResponse({"error": "no such channel in today's plan"}, status_code=404)

    def stamp(dt):
        return dt.strftime("%a ") + guide.clock(dt)

    return [{"start": stamp(p["start"]), "end": stamp(p["end"]), "title": p["title"],
             "sub": p["sub"], "desc": p["desc"]} for p in guide.programmes_for(plan, ch, cfg)]


@app.get("/epg.xml")
def epg_xml():
    cfg, plan = tracks.get_plan()
    if not plan["channels"]:
        return Response('<?xml version="1.0" encoding="UTF-8"?>\n<tv/>\n', media_type="application/xml")
    return Response(guide.build_xmltv(plan, cfg, cfg["public_url"], logo_for), media_type="application/xml")


@app.post("/api/tracks/refresh")
async def api_refresh_tracks():
    if state.get("refreshing"):
        return JSONResponse({"error": "A refresh is already running."}, status_code=409)
    state["refreshing"] = True
    try:
        return await tracks.refresh_tracks("manual")
    except Exception as e:  # noqa
        return JSONResponse({"error": str(e)}, status_code=502)
    finally:
        state["refreshing"] = False


# ---- logos ---------------------------------------------------------------------------------

@app.get("/api/tracks/known")
def api_known_tracks(scope: str = "channels"):
    """Every track seen so far with its logo status. scope: channels (tracks that get a channel), all, missing."""
    cfg = load_config()
    rows = logos.known_tracks(cfg, scope)
    _, plan = tracks.get_plan()
    in_plan = {c["code"].lower() for c in plan["channels"] if c["kind"] == "track"}
    for r in rows:                         # does this track actually have races on today's list?
        r["in_plan"] = r["code"].lower() in in_plan
    return {"tracks": rows, "generic_logo": logos.generic_url(), "generic_thoroughbred": logos.generic_url("thoroughbred"), "generic_harness": logos.generic_url("harness"), "logo_base_url": cfg["logo_base_url"], "checked": state.get("logo_checked"),
            "registry_total": len(logos.read_registry())}


@app.post("/api/tracks/pin")
async def api_track_pin(body: dict):
    """Add a track to (or remove it from) the hand-picked list that always gets a channel."""
    code = str(body.get("code") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,12}", code):
        return JSONResponse({"error": "That is not a track code."}, status_code=400)
    cfg = load_config()
    codes = [c for c in logos.pinned_codes(cfg)]
    if body.get("on"):
        codes = sorted(set(codes) | {code})
    else:
        codes = sorted(set(codes) - {code})
    save_config(always_include=",".join(codes))
    log(f"track {code} {'added to' if body.get('on') else 'removed from'} the hand-picked list")
    _, plan = tracks.get_plan()
    in_plan = code in {c["code"].lower() for c in plan["channels"] if c["kind"] == "track"}
    return {"ok": True, "always_include": ",".join(codes), "in_plan": in_plan}


@app.post("/api/logos/check")
async def api_logos_check():
    """Ask the logo file server which files exist (also run automatically after each track refresh)."""
    res = await logos.check_external(logos.all_keys())
    return res


@app.get("/api/tracks/known.csv")
def api_known_csv(scope: str = "all"):
    rows = logos.known_tracks(load_config(), scope)
    lines = ["code,name,type,country,gets_channel,logo_file_name,has_logo,last_seen"]
    for r in rows:
        name = '"' + (r["name"] or "").replace('"', '""') + '"'
        lines.append(f'{r["code"]},{name},{r["type"]},{r["country"]},{"yes" if r["gets_channel"] else "no"},'
                     f'{r["file"]},{"yes" if r["logo"] else "no"},{r["last_seen"]}')
    return Response("\n".join(lines) + "\n", media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=tracks.csv"})


@app.get("/logos/{name}")
def get_logo(name: str):
    p = LOGOS / Path(name).name
    if p.exists():
        return FileResponse(p)
    stem = Path(name).stem.lower()
    if Path(name).suffix.lower() == ".png" and stem in ("default", *logos.GENERIC_TYPES.values()):   # built-in generic logos
        return Response(logos.generic_png(stem), media_type="image/png", headers={"Cache-Control": "max-age=300"})
    return JSONResponse({"error": "not found"}, status_code=404)


@app.post("/api/logo/{key}")
async def upload_logo(key: str, file: UploadFile = File(...)):
    key = re.sub(r"[^a-z0-9_-]", "", key.lower())
    ext = Path(file.filename or "").suffix.lower()
    allowed = logos.FAV_EXTS if key == "favicon" else (".png", ".jpg", ".jpeg", ".webp")
    if not key or ext not in allowed:
        return JSONResponse({"error": "Use a " + ", ".join(allowed) + " file."}, status_code=400)
    data = await file.read()
    if len(data) > 3_000_000:
        return JSONResponse({"error": "File is over 3 MB."}, status_code=400)
    for old in LOGOS.glob(f"{key}.*"):
        old.unlink()
    (LOGOS / f"{key}{ext}").write_bytes(data)
    log(f"logo saved for {key}")
    state.pop("favicon", None)
    return {"saved": f"{key}{ext}"}


@app.get("/favicon.ico")
async def get_favicon():
    data, mime = await logos.favicon()
    return Response(data, media_type=mime, headers={"Cache-Control": "max-age=300"})


# ---- streams -------------------------------------------------------------------------------

@app.get("/api/resolve_track")
async def api_resolve_track(code: str, type: str = "Thoroughbred", force: bool = False, rendition: int = 0):
    try:
        e = await resolve_track(code, type, force, rendition)
        return {**e, "seconds_left": int(e["expires"] - time.time())}
    except Exception as ex:  # noqa
        return JSONResponse({"error": str(ex)}, status_code=502)


@app.get("/stream/Info/info")
async def stream_info():
    """The info channel: today's tracks and times as a simple picture."""
    return await info_response(lambda: tracks.get_plan()[1])


@app.get("/stream/{ttype}/{code}")
async def stream_track(request: Request, ttype: str, code: str, rendition: int = 0):
    """The address Dispatcharr and VLC play: MPEG-TS for one track. Watched until the player disconnects."""
    if not re.fullmatch(r"[A-Za-z]{1,20}", ttype) or not re.fullmatch(r"[A-Za-z0-9_-]{1,12}", code):
        return JSONResponse({"error": "not a track"}, status_code=404)
    return await streams.serve_track(request, code, ttype, rendition)


@app.get("/api/streams")
def api_streams():
    """Streams playing right now."""
    return {"streams": streams.active_list()}


@app.post("/api/streams/stop")
async def api_streams_stop(body: dict = None):
    """Stop one stream ({"id": 3}) or all of them ({})."""
    sid = (body or {}).get("id")
    n = streams.stop_streams(int(sid) if sid is not None else None)
    log(f"{n} stream(s) stopped from the page")
    return {"stopped": n}


@app.get("/api/health")
def api_health():
    try:
        return health.report()
    except Exception as e:  # noqa
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/health/run")
async def api_health_run(body: dict = None):
    """Check live feeds now (every live channel, or just {"code": ...} at any time). Runs in the background."""
    only = ((body or {}).get("code") or "").strip() or None
    if health._busy.locked():
        return {"started": False, "reason": "A check is already running."}
    state["health_running"] = True
    spawn(health.run(only=only, force_all=not only))
    return {"started": True}


@app.get("/api/gpu_test")
async def api_gpu_test():
    """Does the NVIDIA card work from inside this container? (Encodes two seconds of test picture.)"""
    return await gpu_test()


@app.get("/api/check_track")
async def api_check_track(code: str, type: str = "Thoroughbred", seconds: int = 8, rendition: int = 0, hd: int = 1):
    try:
        return await check_track_data(code, type, seconds, rendition, hd)
    except Exception as ex:  # noqa
        return JSONResponse({"error": str(ex)}, status_code=502)


# ---- Dispatcharr -----------------------------------------------------------------------------

@app.post("/api/dispatcharr/test")
async def api_dispatcharr_test():
    res = await dispatcharr.test_connection(load_config())
    dispatcharr.record_status(res["ok"], "Connected" if res["ok"] else res.get("error", "Failed"), auto=False)
    log("Dispatcharr test: " + state["dispatcharr"]["message"])
    return res


@app.post("/api/dispatcharr/build")
async def api_dispatcharr_build(preview: bool = False, full: bool = False):
    """Replace the channels and guide in Dispatcharr with today's. ?preview=true changes nothing."""
    if state.get("syncing"):
        return JSONResponse({"error": "A Dispatcharr build is already running."}, status_code=409)
    state["syncing"] = True
    try:
        rep = await tracks.run_sync(preview=preview, reason="preview" if preview else "manual", logo_fn=logo_for, full=full)
        return rep
    finally:
        state["syncing"] = False


@app.post("/api/dispatcharr/logos")
async def api_dispatcharr_logos():
    """Put the current logos on the channels already in Dispatcharr (no rebuild)."""
    if state.get("syncing"):
        return JSONResponse({"error": "A Dispatcharr build is already running."}, status_code=409)
    state["syncing"] = True
    try:
        cfg, plan = tracks.get_plan()
        await logos.check_external(logos.all_keys(), cfg)
        return await dispatcharr.sync_logos(cfg, plan, logo_for)
    finally:
        state["syncing"] = False


@app.post("/api/dispatcharr/profile")
async def api_dispatcharr_profile():
    """Put the stream profile from Settings on every race channel this app made (no rebuild)."""
    if state.get("syncing"):
        return JSONResponse({"error": "A Dispatcharr build is already running."}, status_code=409)
    state["syncing"] = True
    try:
        return await dispatcharr.set_profile(load_config())
    finally:
        state["syncing"] = False


@app.post("/api/dispatcharr/clear")
async def api_dispatcharr_clear():
    """Remove only the channels and streams this app created."""
    if state.get("syncing"):
        return JSONResponse({"error": "A Dispatcharr build is already running."}, status_code=409)
    state["syncing"] = True
    try:
        rep = await dispatcharr.clear(load_config())
        state["sync"] = {"ok": rep["ok"], "at": now_local().strftime("%b %d, %I:%M %p").replace(" 0", " "),
                         "reason": "clear", "message": "; ".join(rep["steps"]) or rep.get("error", "")}
        return rep
    finally:
        state["syncing"] = False


# ---- troubleshooting ---------------------------------------------------------------------------

# ---- race board: preview and recording TwinSpires data for it -----------------------------------------------

@app.get("/api/info/preview.png")
def api_info_preview(page: int = 0):
    """A still of the info channel's page number `page` (0 = first), with the ticker text, as it looks now."""
    from datetime import datetime
    from app import slate
    live.want()
    _, plan = tracks.get_plan()
    now = datetime.now(ZoneInfo(plan["tz"]))
    slate.prefetch_logos(plan)
    n = slate.page_count(plan, now)
    return Response(slate.render_png(plan, page % n, now), media_type="image/png",
                    headers={"Cache-Control": "no-store", "X-Pages": str(n)})


@app.get("/api/info/pages")
def api_info_pages():
    from datetime import datetime
    from app import slate
    _, plan = tracks.get_plan()
    now = datetime.now(ZoneInfo(plan["tz"]))
    names = {"next": "Up next", "tracks": "Tracks today", "stakes": "Today's stakes", "end": "Racing complete"}
    seq = slate.sequence(plan, now)
    return {"pages": [names.get(k, k) + (f" {i + 1}" if sum(1 for x in seq if x[0] == k) > 1 else "") for k, i in seq]}


@app.post("/api/music/check")
async def api_music_check():
    """Can the race board's music be played? (Save the settings first.)"""
    from app import music
    return await music.check()


@app.get("/api/live")
def api_live():
    """What the race board's live data poller has (status, counts and a sample)."""
    return live.report()


@app.post("/api/discovery/start")
async def api_discovery_start(body: dict = None):
    from app import discovery
    return discovery.start(int((body or {}).get("minutes") or 15))


@app.post("/api/discovery/stop")
async def api_discovery_stop():
    from app import discovery
    return discovery.stop()


@app.get("/api/discovery")
def api_discovery():
    from app import discovery
    return discovery.status()


@app.get("/api/discovery/download")
def api_discovery_download():
    from app import discovery
    name = "twinspires-recording-" + now_local().strftime("%Y%m%d-%H%M") + ".zip"
    return Response(discovery.bundle(), media_type="application/zip",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/api/events")
def api_events():
    return list(EVENTS)[::-1][:150]


@app.get("/api/dispatcharr/calls")
def api_dispatcharr_calls():
    """Every request this app has sent to Dispatcharr since it started, newest first."""
    return {"count": len(CALLS), "note": "Empty means this app has not contacted Dispatcharr since it started.",
            "calls": list(CALLS)[::-1]}


@app.get("/api/debug_files")
def api_debug_files():
    return [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(DEBUG.iterdir()) if p.is_file()]


@app.get("/debug/{name}")
async def debug_file(name: str):
    p = DEBUG / Path(name).name
    return FileResponse(p) if p.exists() else JSONResponse({"error": "not found"}, status_code=404)


@app.get("/api/net_log")
def api_net_log(q: str = "", limit: int = 80):
    """Recent website API calls seen by the browser (values masked). q filters by text in the URL."""
    rows = [r for r in browser.NETLOG if q.lower() in r["url"].lower()] if q else list(browser.NETLOG)
    return rows[-limit:]


@app.get("/api/cred_check")
def api_cred_check():
    """Facts about the saved TwinSpires login, without revealing the password."""
    cfg = load_config()
    pw, user = cfg.get("password") or "", cfg.get("username") or ""
    return {"username": user, "username_length": len(user),
            "username_has_edge_space": user != user.strip(),
            "password_length": len(pw), "password_has_edge_space": pw != pw.strip(),
            "password_has_non_ascii": any(ord(c) > 126 for c in pw),
            "password_same_as_dispatcharr_password": bool(pw) and pw == (cfg.get("dispatcharr_pass") or "")}


@app.get("/api/lookup_diag")
async def api_lookup_diag(code: str = "del", type: str = "Thoroughbred"):
    """Run one stream lookup three ways and report what the browser holds, for troubleshooting."""
    out = {"signin_state": state.get("signin")}
    try:
        async with locked():
            p = await browser.worker_page()
            ctx = await browser.get_ctx()
            out["helper_page"] = p.url
            out["cookie_names"] = sorted({c["name"] for c in await ctx.cookies() if "twinspires" in c["domain"]})
            out["page_headers_seen"] = {"authorization": bool(state.get("auth_hdr")),
                                        "sessionid": bool(state.get("sessionid_hdr"))}
            url = browser.lookup_url(code, type)
            tests = {}

            async def run(name, make):
                try:
                    tests[name] = await make()
                except Exception as ex:  # noqa
                    tests[name] = f"error: {str(ex)[:200]}"

            async def normal():
                raw, _ = await browser.lookup_track(p, url)
                return raw[:220]

            async def without_account_headers():
                r = await p.evaluate(browser.FETCH_JS, [url, "GET"])
                return f"HTTP {r['status']}: {r['text'][:200]}"

            async def session_cookie_as_token():
                jwt, sid = await browser.cookie_value("JWT_Session"), await browser.cookie_value("SessionID")
                r = await p.evaluate(browser.LOOKUP_JS,
                                     [url, {"sessionid": sid or "", "Authorization": f"Bearer {jwt}"}, "Bearer"])
                return f"HTTP {r['status']}: {r['text'][:200]}"

            await run("normal (what streams use)", normal)
            await run("without account headers", without_account_headers)
            await run("session cookie as login token", session_cookie_as_token)
            out["lookups"] = tests
            try:
                await p.screenshot(path=str(DEBUG / "worker_page.png"))
            except Exception:  # noqa
                pass
    except Exception as ex:  # noqa
        out["error"] = str(ex)
    return out
