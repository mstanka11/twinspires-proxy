"""Music for the race board (the info channel only): a live internet radio stream, or a folder of music files.

Used as the info channel's sound in place of silence. If the stream cannot be reached or the folder has no music,
the channel plays silence instead, so the race board always starts.
"""
import asyncio
import random
import time
from pathlib import Path

from app.core import load_config, log, state

EXTS = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav")
PLAYLIST_DIR = Path("/tmp/race-music")     # one playlist per stream start (several channels may play at once)
STREAM_OK_FOR = 10 * 60                 # trust a successful stream check this long
MAX_FILES = 3000


def music_files(folder):
    p = Path(folder or "")
    if not p.is_dir():
        return []
    files = [f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in EXTS]
    return sorted(files)[:MAX_FILES]


PLAYLIST_ENTRIES = 5000                 # the folder is repeated until the playlist is this long (days of music)


def _write_playlist(files, shuffle):
    """ffmpeg cannot loop this kind of playlist by itself, so the folder is written out many times over,
    reshuffled on every pass when shuffle is on. Returns the playlist's path (a new file each time, so a channel
    starting never reads a playlist another channel is writing)."""
    PLAYLIST_DIR.mkdir(parents=True, exist_ok=True)
    for old in PLAYLIST_DIR.glob("*.txt"):             # tidy up playlists older than a day
        try:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass
    path = PLAYLIST_DIR / f"{int(time.time() * 1000)}-{random.randint(0, 9999)}.txt"
    order = []
    while len(order) < max(PLAYLIST_ENTRIES, len(files)):
        batch = list(files)
        if shuffle:
            random.shuffle(batch)
        order += batch
    lines = ["ffconcat version 1.0"] + ["file '" + str(f).replace("'", "'\\''") + "'" for f in order]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


async def _probe(url, timeout=10):
    """True when ffmpeg can open the stream and finds sound in it."""
    cmd = ["ffprobe", "-v", "error", "-rw_timeout", "8000000", "-show_entries", "stream=codec_type,codec_name",
           "-of", "csv=p=0", url]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False, "the stream did not answer within 10 seconds"
    text = out.decode(errors="ignore")
    if proc.returncode == 0 and "audio" in text:
        codec = next((ln.split(",")[0] for ln in text.splitlines() if "audio" in ln), "")
        return True, f"stream OK ({codec})"
    return False, (err.decode(errors="ignore").strip().splitlines() or ["no sound found in the stream"])[-1][:200]


async def check(cfg=None):
    """Settings button and start-up check: can the chosen music be played? Returns {ok, detail}."""
    cfg = cfg or load_config()
    mode = cfg.get("music_mode") or "off"
    if mode == "stream":
        url = (cfg.get("music_url") or "").strip()
        if not url:
            return {"ok": False, "detail": "No stream address is set."}
        ok, detail = await _probe(url)
        state["music_stream_ok"] = (url, time.time()) if ok else None
        return {"ok": ok, "detail": detail}
    if mode == "folder":
        folder = cfg.get("music_folder") or ""
        if not Path(folder).is_dir():
            return {"ok": False, "detail": f"The folder {folder} does not exist inside the container."}
        n = len(music_files(folder))
        return {"ok": n > 0, "detail": f"{n} music file(s) found in {folder}" if n else f"No music files in {folder} "
                f"(looked for {', '.join(EXTS)})."}
    return {"ok": True, "detail": "Music is off."}


async def input_args(cfg=None):
    """(ffmpeg input arguments, audio filter, description) for the info channel's sound."""
    cfg = cfg or load_config()
    vol = max(0, min(100, int(cfg.get("music_volume") or 0))) / 100
    af = f"aresample=44100,aformat=channel_layouts=stereo,volume={vol:.2f}"
    silence = (["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"], "anull", "silence")
    mode = cfg.get("music_mode") or "off"
    if mode == "stream":
        url = (cfg.get("music_url") or "").strip()
        ok_at = state.get("music_stream_ok")
        if not (ok_at and ok_at[0] == url and time.time() - ok_at[1] < STREAM_OK_FOR):
            res = await check(cfg)
            if not res["ok"]:
                log(f"race board music: stream not used ({res['detail']}); playing silence")
                state["music_status"] = "Stream not reachable: " + res["detail"]
                return silence
        state["music_status"] = "Playing the live stream"
        return (["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10",
                 "-rw_timeout", "15000000", "-thread_queue_size", "512", "-i", url], af, "live stream")
    if mode == "folder":
        files = music_files(cfg.get("music_folder"))
        if not files:
            state["music_status"] = "No music files found"
            log(f"race board music: no music files in {cfg.get('music_folder')}; playing silence")
            return silence
        pl = _write_playlist(files, cfg.get("music_shuffle", True))
        state["music_status"] = f"Playing {len(files)} file(s) from the music folder"
        return (["-re", "-f", "concat", "-safe", "0", "-thread_queue_size", "512",
                 "-i", str(pl)], af, f"{len(files)} music files")
    state["music_status"] = "Off"
    return silence


async def race_input(cfg=None):
    """ffmpeg input arguments for music under a race channel (the same music as the race board), or None when
    music is off or cannot be played right now (the channel then keeps its own sound only)."""
    cfg = cfg or load_config()
    mode = cfg.get("music_mode") or "off"
    if mode == "stream":
        url = (cfg.get("music_url") or "").strip()
        ok_at = state.get("music_stream_ok")
        if not (ok_at and ok_at[0] == url and time.time() - ok_at[1] < STREAM_OK_FOR):
            if not (await check(cfg))["ok"]:
                return None
        return ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10",
                "-rw_timeout", "15000000", "-thread_queue_size", "512", "-i", url]
    if mode == "folder":
        files = music_files(cfg.get("music_folder"))
        if not files:
            return None
        return ["-re", "-f", "concat", "-safe", "0", "-thread_queue_size", "512",
                "-i", str(_write_playlist(files, cfg.get("music_shuffle", True)))]
    return None
