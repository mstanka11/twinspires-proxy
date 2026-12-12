"""Turning a track code into a playable stream: lookup, HD rendition, and the supervised ffmpeg pass-through.

2.0.0: every stream a player tunes is a "session" that is watched:
- if the feed stalls or ends while someone is still watching, the app gets a fresh address and restarts it;
- when the player disconnects, ffmpeg (and so the connection to the video host) is stopped straight away;
- /api/streams lists what is playing, and any stream can be stopped from the Dashboard.
"""
import asyncio
import itertools
import json
import re
import time
from collections import Counter
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from app.browser import FETCH_JS_X, evaluate, lookup_url, lookup_with_heal, worker_page
from app.core import (DATA, DEBUG, FFMPEG_HEADERS, load_config, locked, log, racing_day, save_config,
                      spawn, state, ua, video_headers)

DEFAULT_STREAMAPI = "1.3.7.4"
_key_locks = {}


def _klock(key):
    """One lookup at a time per channel: a second tune waits for the first one's answer instead of racing it."""
    lk = _key_locks.get(key)
    if lk is None:
        lk = _key_locks[key] = asyncio.Lock()
    return lk


def _redact(text):
    return re.sub(r'("(?:hash|user|h|usr|tkhash|sech2?)"\s*:\s*")[^"]*', r"\1...", text)


async def _resolve(code, ttype, force=False, rendition=0, hd=1):
    """Stream address for a track from its code alone:
    TwinSpires lookup -> streamapi.php (hd=1/0) -> playlist -> stream address.
    Addresses last about 12 hours and are tied to this machine's public IP. Not cached here (see resolve_track).
    The browser is only held for the two calls that need it."""
    key = f"{ttype}/{code}" + (f"@{rendition}" if rendition else "") + ("" if hd else "#sd")
    cfg = load_config()
    ver = (cfg.get("streamapi_version") or DEFAULT_STREAMAPI).strip()
    async with locked():
        p = await worker_page()
        p, raw, lk = await lookup_with_heal(p, lookup_url(code, ttype), key)
        try:
            (DEBUG / f"track_{code}_lookup.json").write_text(_redact(raw))
        except Exception:  # noqa
            pass
        stream_list = lk.get("streams") or []
        providers = [x.get("provider") for x in stream_list]
        if not lk.get("hasStreams") or not stream_list:
            raise RuntimeError(f"{key}: no streams returned. hasStreams={lk.get('hasStreams')}, "
                               f"isAuthenticated={lk.get('isAuthenticated')}, reply={_redact(raw)[:300]}")
        hl = next((x for x in stream_list if x.get("provider") == "HL2S"), None)
        if not hl:
            raise RuntimeError(f"{key}: no HL2S provider; providers are {providers}")
        qs = urlencode({"t": hl["timestamp"], "stream": hl["stream"], "referer": hl["referer"],
                        "h": hl["hash"], "speed": hl.get("speed", "1800"), "hd": 1 if hd else 0,
                        "usr": hl["user"], "hasMSE": 1, "playWS": 1, "playWSHLS": 0,
                        "width": "100%", "height": "100%", "loc": "https://www.twinspires.com/"})
        api = f"https://stream.robertsstream.com/h2live/jsinjected/{ver}/streamapi.php?" + qs
        try:
            r2 = await evaluate(p, FETCH_JS_X, [api, "POST"], what="stream service call")
        except RuntimeError:
            raise
        except Exception as ex:  # noqa
            raise RuntimeError(f"{key}: streamapi call failed in browser (lookup was OK, "
                               f"stream={hl['stream']}): {str(ex)[:150]}")
    # ---- browser no longer needed from here on ----
    if r2["status"] != 200:
        if r2["status"] == 404 and ver != DEFAULT_STREAMAPI:
            save_config(streamapi_version="")          # a learned version stopped working: go back to the default
            log(f"stream service version {ver} answered 404; going back to {DEFAULT_STREAMAPI}")
        raise RuntimeError(f"streamapi HTTP {r2['status']} (version {ver}): {r2['text'][:200]}")
    try:
        data = json.loads(r2["text"])
        streams = data["formats"]["iosh2live"]["streams"]
    except Exception:  # noqa
        raise RuntimeError(f"streamapi gave no stream list: {r2['text'][:200]}")
    try:
        (DEBUG / f"track_{code}_streamapi.json").write_text(_redact(json.dumps(data, indent=2)))
    except Exception:  # noqa
        pass
    renditions = {int(k): v["source"] for k, v in streams.items()}
    best = rendition if rendition in renditions else max(renditions)
    playlist = renditions[best]
    async with httpx.AsyncClient(headers=video_headers(), timeout=20) as c:
        pr = await c.get(playlist)
        pr.raise_for_status()
    media = [ln.strip() for ln in pr.text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not media:
        raise RuntimeError(f"{key}: the video playlist lists no stream")
    if len(media) == 1 and not urlparse(media[0]).path.endswith(".m3u8"):
        stream_url, kind = urljoin(playlist, media[0]), "single"     # the usual case: one long-running stream.mp4
    else:
        stream_url, kind = playlist, "hls"                          # a normal HLS playlist: let ffmpeg follow it
    exp = int(parse_qs(urlparse(playlist).query).get("e", [0])[0]) or time.time() + 3600
    return {"stream_url": stream_url, "expires": exp, "kind": kind, "resolved_at": time.time(),
            "playlist_head": re.sub(r"(h|sech2?|tkhash|e)=[^&\s]+", r"\1=...", pr.text)[:700],
            "playlist_status": pr.status_code,
            "renditions": sorted(renditions), "chosen": best,
            "stream_name": hl["stream"], "providers": providers}


def _crop_args(entry, gpu):
    """Picture arguments for a feed whose black bars are being cut off: CPU (libx264) or the NVIDIA card (NVENC)."""
    vf = ["-vf", f"crop={entry['crop']},format=yuv420p"]
    if gpu:
        return vf + ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll", "-cq", "28", "-g", "50"]
    return vf + ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-crf", "26", "-g", "50",
                 "-threads", "2"]


async def _spawn(head, body, tag=""):
    cmd = head + body + ["-f", "mpegts", "pipe:1"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    proc.err_tail = []

    async def log_err():
        try:
            async for line in proc.stderr:
                text = line.decode(errors="ignore").strip()
                proc.err_tail = (proc.err_tail + [text])[-20:]
                print(f"ffmpeg{tag}:", text, flush=True)
        except Exception:  # noqa
            pass

    spawn(log_err())
    return proc


def gpu_visible():
    """Can this container see an NVIDIA card at all? (Without it every attempt fails, so do not try.)"""
    import os
    ok = os.path.exists("/dev/nvidiactl") or os.path.exists("/dev/nvidia0")
    if not ok and not state.get("gpu_warned"):
        state["gpu_warned"] = True
        log("'Use the NVIDIA card' is on, but this container cannot see an NVIDIA card; cropping on the CPU. "
            "Add the NVIDIA lines to the compose file, or untick the setting")
    return ok


def _kill(proc):
    if proc is not None and proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


# ---- music in the quiet parts of a race channel ----------------------------------------------------------

def _codes(text):
    return {c.strip().lower() for c in (text or "").split(",") if c.strip()}


def _no_audio_memo():
    m = state.get("no_audio") or {}
    if m.get("day") != racing_day().isoformat():
        m = {"day": racing_day().isoformat(), "keys": []}
        state["no_audio"] = m
    return m


def audio_mode(cfg, code, key):
    """How a race channel's sound is made: 'copy' (the track's own), 'duck' (the track's own, with music filling
    the quiet parts) or 'music' (music only: the feed has no sound, or the track is set to always play music)."""
    if not cfg.get("race_music") or (cfg.get("music_mode") or "off") == "off":
        return "copy"
    c = (code or "").lower()
    if c in _codes(cfg.get("race_music_never")):
        return "copy"
    if c in _codes(cfg.get("race_music_always")) or key in _no_audio_memo()["keys"]:
        return "music"
    return "duck"


def _audio_graph(mode, cfg):
    """Filter graph for the sound. 'duck': three gentle compressors in a row, each turning the music down while the
    track's own sound is above the threshold (one alone leaves the music faintly audible under a race call; three
    take it to silence, while crowd noise below the threshold leaves the music alone). The two are then summed."""
    vol = max(0, min(100, int(cfg.get("race_music_volume") or 0))) / 100
    thr = 10 ** (max(-70, min(-10, int(cfg.get("race_music_threshold") or -45))) / 20)
    fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    if mode == "music":
        return f"[1:a]{fmt},volume={vol:.2f}[aout]"
    comp = f"sidechaincompress=threshold={thr:.6f}:ratio=20:attack=10:release=1200"
    return (f"[1:a]{fmt},volume={vol:.2f}[m0];[0:a]{fmt},asplit=4[t][s0][s1][s2];"
            f"[m0][s0]{comp}[m1];[m1][s1]{comp}[m2];[m2][s2]{comp}[duck];"
            "[t][duck]amerge=inputs=2,pan=stereo|c0=c0+c2|c1=c1+c3[aout]")


async def _first_or_exit(proc, timeout):
    """First bytes of output, or b'' if ffmpeg ended (or sent nothing within the timeout)."""
    read = asyncio.ensure_future(proc.stdout.read(65536))
    done, _ = await asyncio.wait({read}, timeout=timeout)
    if read in done:
        return read.result()
    read.cancel()
    return b""


async def _start_ffmpeg(entry, cfg, tag="", code=None, key=None):
    """Start ffmpeg on a stream address. Returns (process, first bytes already read or b'', sound mode)."""
    from app import music
    head = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-rw_timeout", "15000000",                       # a connection that goes silent for 15 s is an error, not a hang
            "-user_agent", ua(), "-headers", FFMPEG_HEADERS, "-i", entry["stream_url"]]
    mode = audio_mode(cfg, code, key)
    music_in = await music.race_input(cfg) if mode != "copy" else None
    if mode != "copy" and not music_in:
        mode = "copy"                                       # music unavailable right now: the track's own sound
    crop = bool(entry.get("crop") and cfg.get("crop_borders", True))     # black bars baked into a standard picture
    gpu = crop and bool(cfg.get("crop_use_gpu")) and time.time() - state.get("gpu_failed", 0) > 600 and gpu_visible()

    def body(use_gpu, m):
        video = _crop_args(entry, use_gpu) if crop else ["-c:v", "copy"]
        if m == "copy":
            return video + ["-c:a", "copy"]
        return (music_in + ["-filter_complex", _audio_graph(m, cfg), "-map", "0:v", "-map", "[aout]"] + video
                + ["-c:a", "aac", "-b:a", "128k", "-ar", "48000"])

    async def start(m, use_gpu):
        args = body(use_gpu, m)
        if m != "copy":                                    # music is input 1: it must come after the track's input
            i = args.index("-filter_complex")
            return await _spawn(head + args[:i], args[i:], tag)
        return await _spawn(head, args, tag)

    if gpu:
        proc = await start(mode, True)
        slow = False
        try:
            first = await asyncio.wait_for(proc.stdout.read(65536), timeout=45)
        except asyncio.TimeoutError:
            first, slow = b"", True                         # still starting after 45 s: a slow feed, not a card problem
        if first:
            return proc, first, mode
        _kill(proc)
        await asyncio.sleep(0.2)
        if mode == "duck" and any("matches no streams" in x for x in getattr(proc, "err_tail", [])):
            _no_audio_memo()["keys"].append(key)            # the feed has no sound: music only from now on today
            log(f"stream {key}: the feed has no sound; playing music instead")
            mode = "music"
        elif not slow:                                      # the card did not start: use the CPU and do not retry for 10 minutes
            state["gpu_failed"] = time.time()
            print("NVIDIA encode did not start; using the CPU for cropped feeds for the next 10 minutes", flush=True)
    proc = await start(mode, False)
    if mode != "duck":
        return proc, b"", mode
    first = await _first_or_exit(proc, 8)
    if first:
        return proc, first, mode
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except asyncio.TimeoutError:
            return proc, b"", mode                         # still starting: let the stream loop carry on reading
    await asyncio.sleep(0.2)                               # let the last error lines arrive
    if any("matches no streams" in x for x in getattr(proc, "err_tail", [])):
        _no_audio_memo()["keys"].append(key)               # the feed has no sound: music only from now on today
        log(f"stream {key}: the feed has no sound; playing music instead")
        return await start("music", False), b"", "music"
    return proc, b"", mode


# ---- supervised stream sessions ---------------------------------------------------------------------

ACTIVE = {}
_ids = itertools.count(1)
MAX_RESTARTS = 6            # restarts allowed in RESTART_SPAN before the app gives up on a session
RESTART_SPAN = 600


def active_list():
    now = time.time()
    return [{"id": s["id"], "channel": s["key"], "code": s["code"], "type": s["type"], "client": s["client"],
             "state": s["state"], "quality": s["quality"], "started": s["started"], "seconds": round(now - s["started"]),
             "megabytes": round(s["bytes"] / 1e6, 1), "restarts": s["restarts"],
             "idle_seconds": round(now - s["last_data"]), "sound": s.get("sound", "track")} for s in ACTIVE.values()]


def active_for(key):
    """A session for this channel that is playing right now (data in the last 30 seconds), or None."""
    now = time.time()
    return next((s for s in ACTIVE.values() if s["key"] == key and s["state"] == "playing"
                 and now - s["last_data"] < 30), None)


def stop_streams(sid=None):
    """Stop one session (by id) or all of them. Returns how many were stopped."""
    n = 0
    for s in list(ACTIVE.values()):
        if sid is None or s["id"] == sid:
            s["stop"] = True
            s["state"] = "stopped from the page"
            _kill(s.get("proc"))
            n += 1
    return n


async def serve_track(request, code, ttype, rendition=0):
    """The address Dispatcharr and VLC play: MPEG-TS for one track, supervised until the player disconnects."""
    cfg = load_config()
    key = f"{ttype}/{code}" + (f"@{rendition}" if rendition else "")
    mx = int(cfg.get("max_streams") or 0)
    if mx and len(ACTIVE) >= mx:
        log(f"stream {key} refused: {len(ACTIVE)} streams already playing (limit {mx})")
        return JSONResponse({"error": f"Stream limit reached ({mx}). Stop a stream or raise the limit in Settings."},
                            status_code=503)
    t_req = time.time()
    try:
        entry = await resolve_track(code, ttype, rendition=rendition)
    except Exception as e:  # noqa
        print(f"stream {key} resolve failed:", e, flush=True)
        return JSONResponse({"error": str(e)}, status_code=502)
    t_ready = time.time() - t_req
    how = ("address ready from the warm-up" if entry.get("resolved_at", 0) < t_req
           else f"looked up now in {t_ready:.1f}s" + (
               " (incl. the HD check" + (" and border measurement" if entry.get("crop") else "") + ")" if entry.get("checked_now")
               else " (standard quality known from earlier today)" if entry.get("sd_fallback") else ""))
    sess = {"id": next(_ids), "key": key, "code": code, "type": ttype,
            "client": request.client.host if request.client else "", "started": time.time(), "bytes": 0,
            "restarts": 0, "last_data": time.time(), "state": "starting", "stop": False, "proc": None,
            "quality": "standard" if entry.get("sd_fallback") else "HD"}
    ACTIVE[sess["id"]] = sess
    stall = max(8, int(cfg.get("stream_stall_seconds") or 20))
    sess["t_req"] = t_req
    log(f"stream {key} started for {sess['client']} ({sess['quality']}{', cropped' if entry.get('crop') and cfg.get('crop_borders', True) else ''}): {how}")

    async def watch_client():
        """Stop the feed as soon as the player goes away, even if no data is flowing to notice it."""
        try:
            while not sess["stop"]:
                await asyncio.sleep(2)
                if await request.is_disconnected():
                    sess["stop"] = True
                    sess["state"] = "player disconnected"
                    _kill(sess.get("proc"))
                    return
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa
            pass

    watcher = spawn(watch_client())

    async def gen():
        nonlocal entry
        recent = []
        why_end = "player disconnected"
        try:
            while not sess["stop"]:
                proc, first, sound = await _start_ffmpeg(entry, cfg, f"[{code}]", code=code, key=key)
                sess["proc"] = proc
                sess["sound"] = {"copy": "track", "duck": "track + music fill", "music": "music"}[sound]
                got_any = bool(first)
                if first:
                    if not sess.get("first_logged"):
                        sess["first_logged"] = True
                        log(f"stream {key}: first video sent {time.time() - sess['t_req']:.1f}s after the player asked")
                    sess["bytes"] += len(first)
                    sess["last_data"] = time.time()
                    sess["state"] = "playing"
                    yield first
                reason = "feed ended"
                while not sess["stop"]:
                    try:
                        chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=stall if got_any else max(stall, 30))
                    except asyncio.TimeoutError:
                        reason = f"no video data for {stall if got_any else max(stall, 30)}s"
                        break
                    if not chunk:
                        break
                    if not got_any and not sess.get("first_logged"):
                        sess["first_logged"] = True
                        log(f"stream {key}: first video sent {time.time() - sess['t_req']:.1f}s after the player asked")
                    got_any = True
                    sess["bytes"] += len(chunk)
                    sess["last_data"] = time.time()
                    sess["state"] = "playing"
                    yield chunk
                _kill(proc)
                if sess["stop"]:
                    break
                now = time.time()
                recent = [t for t in recent if now - t < RESTART_SPAN] + [now]
                if len(recent) > MAX_RESTARTS:
                    why_end = f"gave up after {MAX_RESTARTS} restarts in {RESTART_SPAN // 60} minutes ({reason})"
                    break
                sess["restarts"] += 1
                sess["state"] = "reconnecting"
                log(f"stream {key}: {reason}; getting a fresh address and restarting (restart {sess['restarts']})")
                await asyncio.sleep(min(2 * len(recent), 10))
                if sess["stop"] or await request.is_disconnected():
                    break
                try:
                    entry = await resolve_track(code, ttype, force=True, rendition=rendition, learn=False)
                except Exception as e:  # noqa
                    log(f"stream {key}: fresh lookup failed ({str(e)[:120]}); retrying with the previous address")
        finally:
            if sess["state"] not in ("player disconnected", "stopped from the page"):
                sess["state"] = "ended"
            else:
                why_end = sess["state"]
            sess["stop"] = True
            _kill(sess.get("proc"))
            watcher.cancel()
            ACTIVE.pop(sess["id"], None)
            log(f"stream {key} stopped after {round((time.time() - sess['started']) / 60, 1)} min, "
                f"{round(sess['bytes'] / 1e6, 1)} MB, {sess['restarts']} restart(s): {why_end}")

    return StreamingResponse(gen(), media_type="video/mp2t", headers={"Cache-Control": "no-store"})


async def ffmpeg_response(entry):
    """Unsupervised pass-through (kept for older callers). Prefer serve_track."""
    proc, first, _ = await _start_ffmpeg(entry, load_config())

    async def gen():
        try:
            if first:
                yield first
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            _kill(proc)

    return StreamingResponse(gen(), media_type="video/mp2t")


async def gpu_test():
    """Encode two seconds of test picture on the NVIDIA card and say whether it worked."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x480:rate=25",
           "-vf", "format=yuv420p", "-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll", "-cq", "28", "-f", "null", "-"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        return {"ok": False, "message": "The test encode did not finish in 30 seconds."}
    text = err.decode(errors="ignore").strip()
    if proc.returncode == 0:
        state.pop("gpu_failed", None)
        return {"ok": True, "message": "The NVIDIA card encoded a test picture."}
    hint = ""
    if "Cannot load libcuda" in text or "libnvidia-encode" in text or "No NVENC capable devices" in text or "driver" in text.lower():
        hint = " The container cannot see the card: check the deploy / NVIDIA_DRIVER_CAPABILITIES lines in docker-compose.yml."
    elif "Unknown encoder" in text:
        hint = " This ffmpeg was built without NVENC."
    return {"ok": False, "message": (text[-300:] or f"ffmpeg exited with code {proc.returncode}") + hint}


TICKER_FILE = DATA / "ticker.txt"
TICKER_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _write_ticker(text):
    try:
        tmp = TICKER_FILE.with_suffix(".tmp")
        tmp.write_text(text + "     ·     ", encoding="utf-8")
        tmp.replace(TICKER_FILE)
    except Exception:  # noqa
        pass


def _info_filters():
    """Scale the board to 720p, run it at 25 frames a second, and draw the moving ticker text over the
    amber band (the dark LIVE box is drawn again on top so the text slides under it)."""
    from app import slate
    k = 720 / slate.H
    by, bh, lw = round(slate.TICKER_Y * k), round(slate.TICKER_H * k), round(slate.TICKER_LABEL_W * k)
    size = round(30 * k)
    return ",".join([
        "scale=1280:720:flags=bicubic:in_range=pc:out_range=tv", "fps=25", "format=yuv420p",
        f"drawtext=fontfile={TICKER_FONT}:textfile={TICKER_FILE}:reload=1:expansion=none:fontsize={size}"
        f":fontcolor=0x2A1E00:y={by}+({bh}-th)/2:x='w-mod(t*110+w-{lw},w-{lw}+tw)'",
        f"drawbox=x=0:y={by}:w={lw}:h={bh}:color=0x1F2937@1:t=fill",
        f"drawtext=fontfile={TICKER_FONT}:text=LIVE:fontsize={round(32 * k)}:fontcolor=0xF5B301"
        f":x=({lw}-tw)/2:y={by}+({bh}-th)/2",
    ])


async def info_response(plan_fn, page_seconds=None, fps=2):
    """The info channel: the race board (see slate.py), paged every few seconds, with the clock and
    countdowns kept current and a moving ticker along the bottom. No TwinSpires video is involved."""
    import time
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app import slate
    page_seconds = page_seconds or slate.PAGE_SECONDS
    state["info_viewers"] = state.get("info_viewers", 0) + 1      # live race data is polled while this is > 0
    plan0 = plan_fn()
    _write_ticker(slate.ticker_text(plan0, datetime.now(ZoneInfo(plan0["tz"]))))
    spawn(asyncio.to_thread(slate.prefetch_logos, plan0))       # track logos load in the background
    from app import music
    audio_in, audio_f, audio_what = await music.input_args()
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-fflags", "nobuffer", "-flags", "low_delay",
           "-probesize", "32", "-analyzeduration", "0",           # do not spend seconds studying the input
           "-thread_queue_size", "64", "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "pipe:0",
           *audio_in,
           "-map", "0:v", "-map", "1:a",
           "-vf", _info_filters(), "-af", audio_f,
           "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "50", "-b:v", "900k",
           "-maxrate", "1500k", "-bufsize", "1500k",
           "-c:a", "aac", "-b:a", "48k" if audio_what == "silence" else "128k", "-shortest",
           "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "-pat_period", "0.2",
           "-f", "mpegts", "pipe:1"]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    async def log_err():
        async for line in proc.stderr:
            print("ffmpeg(info):", line.decode(errors="ignore").strip(), flush=True)

    async def feed():
        cache = {}
        plan, plan_at = plan0, time.time()
        first_frame = True
        try:
            while proc.returncode is None:
                t = time.time()
                now = datetime.now(ZoneInfo(plan["tz"]))
                if t - plan_at > 30:
                    plan, plan_at = plan_fn(), t
                    now = datetime.now(ZoneInfo(plan["tz"]))
                    _write_ticker(slate.ticker_text(plan, now))
                    if int(t) % 1800 < 31:
                        spawn(asyncio.to_thread(slate.prefetch_logos, plan))
                page = int(t // page_seconds) % slate.page_count(plan, now)
                key = (page, int(t // 20))                  # redraw every 20 seconds (clock, countdowns)
                if key not in cache:
                    cache = {key: await asyncio.to_thread(slate.render_jpeg, plan, page, now)}
                burst = 6 if first_frame else 1
                first_frame = False
                for _ in range(burst):
                    proc.stdin.write(cache[key])
                    await proc.stdin.drain()
                await asyncio.sleep(1 / fps)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa
            print("info slate feed error:", e, flush=True)
        finally:
            try:
                proc.stdin.close()
            except Exception:  # noqa
                pass

    spawn(log_err())
    feed_task = spawn(feed())

    async def gen():
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            feed_task.cancel()
            state["info_viewers"] = max(0, state.get("info_viewers", 1) - 1)
            state["live_wanted_at"] = time.time()                # keep live data a few minutes after leaving
            if proc.returncode is None:
                proc.kill()

    return StreamingResponse(gen(), media_type="video/mp2t")


async def _has_data(url, seconds=8):
    """True when the video address starts sending data within a few seconds."""
    try:
        async with httpx.AsyncClient(headers=video_headers(), timeout=httpx.Timeout(15, read=seconds)) as c:
            async with c.stream("GET", url) as r:
                if r.status_code != 200:
                    return False
                async for chunk in r.aiter_bytes():
                    if chunk:
                        return True
    except Exception:  # noqa
        return False
    return False


NOHD_FILE = DATA / "no_hd.json"


def _memo():
    """Feeds found today to have no HD picture (and their border crop). Resets every day."""
    today = racing_day().isoformat()
    try:
        m = json.loads(NOHD_FILE.read_text())
        if m.get("day") == today:
            return m
    except Exception:  # noqa
        pass
    return {"day": today, "feeds": {}}


async def _detect_crop(url):
    """Look at a few seconds of the picture for black bars around it. Returns 'w:h:x:y' or None.
    Only bars that are the same on both sides count, so a dark scene cannot trick it into cropping."""
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-user_agent", ua(), "-headers", FFMPEG_HEADERS, "-t", "4",
           "-i", url, "-vf", "cropdetect=limit=24:round=2:reset=0", "-an", "-f", "null", "-"]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        return None
    text = err.decode(errors="ignore")
    size = re.search(r"Video:.*?[ ,](\d{3,5})x(\d{3,5})", text)
    found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", text)
    if not size or len(found) < 5:
        return None
    sw, sh = int(size.group(1)), int(size.group(2))
    w, h, x, y = map(int, Counter(found[len(found) // 2:]).most_common(1)[0][0])
    centred = abs(2 * x + w - sw) <= 4 and abs(2 * y + h - sh) <= 4
    if not centred or w < 160 or h < 120 or w * h >= 0.92 * sw * sh:
        return None
    return f"{w}:{h}:{x}:{y}"


async def resolve_track(code, ttype, force=False, rendition=0, learn=True):
    """Playable address for a track. Prefers the HD feed; when that sends nothing (some feeds, such as
    the Korean ones, only publish standard quality) it uses the standard feed, crops any black bars baked
    into that picture, and remembers for the rest of the day so later tunes start straight away.
    Only the final answer is cached, and only one lookup per channel runs at a time."""
    key = f"{ttype}/{code}" + (f"@{rendition}" if rendition else "")

    def fresh(c, recent_only):
        if not c or time.time() >= c["expires"] - 900:
            return False
        return not recent_only or time.time() - c.get("resolved_at", 0) < 15

    cached = state["cache"].get(key)
    if not force and fresh(cached, False):
        return cached
    async with _klock(key):
        cached = state["cache"].get(key)            # another caller may have just looked it up
        if fresh(cached, force):
            return cached
        entry = await _resolve_uncached(key, code, ttype, rendition, learn)
        state["cache"][key] = entry
        return entry


async def _resolve_uncached(key, code, ttype, rendition, learn):
    memo = _memo()
    known = memo["feeds"].get(key)
    if known is not None:                                  # HD already found silent today: skip the wait
        entry = await _resolve(code, ttype, rendition=rendition, hd=0)
        crop = known.get("crop")
        if crop is None and not known.get("crop_checked", True) and load_config().get("crop_borders", True):
            crop = await _detect_crop(entry["stream_url"])      # cropping was off when this was learned; look now
            known.update(crop=crop, crop_checked=True)
            _save_memo(memo)
        entry.update(sd_fallback=True, crop=crop)
        return entry
    entry = await _resolve(code, ttype, rendition=rendition, hd=1)
    if not await _has_data(entry["stream_url"]):
        try:
            sd = await _resolve(code, ttype, rendition=rendition, hd=0)
            if await _has_data(sd["stream_url"]):
                check_crop = load_config().get("crop_borders", True)      # no point measuring bars nobody will cut
                crop = await _detect_crop(sd["stream_url"]) if check_crop else None
                sd.update(sd_fallback=True, crop=crop, checked_now=True)
                print(f"{key}: HD feed sends no data, using standard quality"
                      + (f", cropping to {crop}" if crop else ""), flush=True)
                if learn:                                  # only learn "no HD" from a feed that is really on air
                    memo["feeds"][key] = {"crop": crop, "crop_checked": check_crop}
                    _save_memo(memo)
                entry = sd
        except Exception as ex:  # noqa
            print(f"{key}: standard-quality fallback failed: {str(ex)[:150]}", flush=True)
    return entry


def _save_memo(memo):
    try:
        tmp = NOHD_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(memo))
        tmp.replace(NOHD_FILE)
    except Exception:  # noqa
        pass


async def check_track_data(code, ttype, seconds=8, rendition=0, hd=1):
    """Fetch the resolved stream address directly and report what comes back, plus ffprobe's view."""
    entry = await _resolve(code, ttype, rendition=rendition, hd=hd)
    url = entry["stream_url"]
    out = {"hd": hd, "providers_offered": entry.get("providers"), "stream_name": entry["stream_name"], "chosen": entry["chosen"], "host": urlparse(url).netloc,
           "available_renditions": entry.get("renditions"), "crop_detected": entry.get("crop"),
           "segment_path": re.sub(r"(h|sech2?|tkhash|e)=[^&]+", r"\1=...", urlparse(url).path + ("?" + urlparse(url).query if urlparse(url).query else ""))[:300],
           "playlist_status": entry.get("playlist_status"), "playlist_head": entry.get("playlist_head")}
    got, first = 0, b""
    try:
        async with httpx.AsyncClient(headers=video_headers(), timeout=httpx.Timeout(15, read=seconds + 5)) as c:
            async with c.stream("GET", url) as r:
                out["status"] = r.status_code
                out["content_type"] = r.headers.get("content-type")
                t0 = time.time()
                async for chunk in r.aiter_bytes():
                    first = first or chunk[:16]
                    got += len(chunk)
                    if time.time() - t0 > seconds:
                        break
    except Exception as ex:  # noqa
        out["fetch_error"] = f"{type(ex).__name__}: {str(ex)[:200]}"
    out["bytes_received"] = got
    out["first_bytes_hex"] = first.hex()
    cmd = ["ffprobe", "-v", "warning", "-user_agent", ua(), "-headers", FFMPEG_HEADERS,
           "-show_entries", "stream=index,codec_type,codec_name,width,height", "-of", "json", url]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        o, e = await asyncio.wait_for(proc.communicate(), timeout=30)
        out["ffprobe"] = json.loads(o or b"{}")
        out["ffprobe_stderr"] = e.decode(errors="ignore")[-400:]
    except asyncio.TimeoutError:
        proc.kill()
        out["ffprobe"] = "timed out after 30s"
    return out
