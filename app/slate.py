"""The info channel's pictures: a race board in a modern broadcast style, drawn with Pillow.

Pages (each shown for a few seconds, in this order):
  up next      the next races across every track, by minutes to post, with their channel numbers
  track board  one tile per track: channel (or Done), next race, a race-by-race progress strip
  stakes       today's stakes and graded races
  end of day   about an hour after the last race, until the next day's card is loaded

Rules: only races and tracks that can still be watched show a channel number. A finished race or a
finished track shows none.

Live data (odds, status, results, scratches) is optional: when app.core.state["live"] holds it, the pages
use it; otherwise they are drawn from the day's schedule alone. Shape of state["live"]:
  {"races": {"<Type>/<code>/<raceNumber>": {"status": "open|off|official", "mtp": int,
             "favorite": "#4 Silver Tide 2-1", "changes": ["Scratch #8"],
             "results": [{"pos": 1, "program": "6", "name": "Brave Lark", "win": "9.40", "place": "4.20",
                          "show": "3.10"}, ...], "exotics": "Exacta 6-3 $38.60"}},
   "at": epoch seconds}
"""
import io
import math
import time
from datetime import timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1920, 1080

# ---- colours ------------------------------------------------------------------------------------
BG = (11, 15, 20)
BAR = (18, 26, 36)
ROW_A, ROW_B = (19, 28, 39), (15, 22, 32)
LINE = (34, 48, 63)
TEXT, SUB, MUTED = (243, 245, 247), (201, 209, 217), (125, 138, 153)
AMBER, AMBER_DARK = (245, 179, 1), (42, 30, 0)
BLUE, RED, GREEN = (31, 111, 235), (217, 48, 37), (30, 142, 62)
DONE = (52, 64, 80)
WHITE = (255, 255, 255)

# ---- layout -------------------------------------------------------------------------------------
M = 36                       # outer margin
HEAD = 104                   # header bar height
TICKER_H = 76                # ticker band at the bottom (its moving text is drawn by ffmpeg)
TICKER_Y = H - TICKER_H
TICKER_LABEL_W = 220         # dark "LIVE" box at the left of the ticker
ROWS = 10                    # rows on an "up next" or "stakes" page
ROW_H = 74
LIST_Y = 170                 # first row
LEFT_W = 1236                # list panel width
RIGHT_X = M + LEFT_W + 28    # side panel
TILE_COLS, TILE_ROWS = 3, 4  # track board grid
PAGE_SECONDS = 12
END_AFTER = timedelta(minutes=60)   # end-of-day page this long after the last race

_FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
_fonts = {}


def font(size, bold=False, mono=False):
    key = (size, bold, mono)
    if key not in _fonts:
        name = ("DejaVuSansMono" if mono else "DejaVuSans") + ("-Bold" if bold else "") + ".ttf"
        try:
            _fonts[key] = ImageFont.truetype(_FONT_DIR + name, size)
        except OSError:
            try:
                _fonts[key] = ImageFont.truetype(name, size)
            except OSError:
                _fonts[key] = ImageFont.load_default()
    return _fonts[key]


def clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def fit(d, text, fnt, width):
    """Shorten text with an ellipsis so it never runs into the next column."""
    text = str(text or "")
    if d.textlength(text, font=fnt) <= width:
        return text
    while text and d.textlength(text + "…", font=fnt) > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _live():
    try:
        from app.core import state
        return (state.get("live") or {}).get("races") or {}
    except Exception:  # noqa
        return {}


def _lkey(ch, race):
    return f"{ch['type']}/{ch['code']}/{race.get('raceNumber')}"


# ---- track logos (the app's own: logo server or uploads; TwinSpires has none) ---------------------

_logo_cache = {}              # code -> (RGBA image or None, loaded at)
LOGO_KEEP = 30 * 60


def _load_logo(code):
    """Fetch and shrink one track's own logo. Generic logos are not used here (initials are drawn instead)."""
    from app import logos
    from app.core import LOGOS
    url = logos.logo_url_for(code)
    if not url or logos.is_generic(url):
        return None
    try:
        if url.startswith("/logos/"):
            data = (LOGOS / Path(url).name).read_bytes()
        else:
            import httpx
            r = httpx.get(url, timeout=5, follow_redirects=True)
            r.raise_for_status()
            data = r.content
        img = Image.open(io.BytesIO(data))
        img.load()
        img = img.convert("RGBA")
        img.thumbnail((256, 256))
        return img
    except Exception:  # noqa
        return None


def prefetch_logos(plan):
    """Load the logos of every track on today's board (run in a thread; drawing only reads the cache)."""
    for ch in plan["channels"]:
        if ch["kind"] != "track":
            continue
        code = ch["code"].lower()
        hit = _logo_cache.get(code)
        if hit and time.time() - hit[1] < LOGO_KEEP:
            continue
        _logo_cache[code] = (_load_logo(code), time.time())


def _logo_tile(d, ch, x, y, w, h):
    """Track logo on a light rounded tile, or the track code when it has no logo of its own."""
    img = (_logo_cache.get(ch["code"].lower()) or (None, 0))[0]
    if img is None:
        d.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=(38, 50, 66))
        code = ch["code"].upper()[:4]
        d.text((x + w // 2, y + h // 2), code, font=font(max(14, h // 3), True), fill=SUB, anchor="mm")
        return
    d.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=(236, 240, 245))
    pad = max(4, h // 10)
    bw, bh = w - 2 * pad, h - 2 * pad
    logo = img.copy()
    logo.thumbnail((bw, bh))
    canvas = d._image                                   # the picture this ImageDraw draws on
    canvas.paste(logo, (x + pad + (bw - logo.width) // 2, y + pad + (bh - logo.height) // 2), logo)


# ---- what is on today --------------------------------------------------------------------------

def _tracks(plan):
    return [c for c in plan["channels"] if c["kind"] == "track" and c["races"]]


def _race_label(race):
    """Short race description: 'Allowance $72K', 'Stakes · Gr. 3', 'Maiden SW $70K'."""
    from app.guide import RACE_TYPES, _race_kind
    kind = _race_kind(race) or RACE_TYPES.get((race.get("raceType") or "").upper(), "")
    if race.get("grade"):
        kind = f"{kind} · Gr. {race['grade']}" if kind else f"Grade {race['grade']}"
    return (kind.replace("Maiden Special Weight", "Maiden SW")
                .replace("Allowance Optional Claiming", "Alw Opt Clm")
                .replace("Starter Optional Claiming", "Starter Opt Clm"))


def _race_where(race):
    from app.guide import _nice
    return " · ".join(x for x in (_nice(race.get("distanceLong")), _nice(race.get("surfaceLabel")).lower()) if x)


def _is_stakes(race):
    return bool(race.get("grade")) or (race.get("raceType") or "").upper() in ("STK", "HCP", "DBY")


def _done(race, now, live):
    st = (live.get("status") or "").lower()
    if st in ("off", "official", "closed", "final", "results"):
        return True
    return race["_dt"] < now - timedelta(minutes=2) and st != "open"


def _upcoming(plan, now):
    """(channel, race) for every race still to run on a watchable channel, soonest first."""
    live = _live()
    out = []
    for ch in _tracks(plan):
        if ch.get("hidden"):
            continue
        for r in ch["races"]:
            if not _done(r, now, live.get(_lkey(ch, r), {})):
                out.append((ch, r))
    out.sort(key=lambda x: (x[1]["_dt"], x[0]["name"]))
    return out


def _track_state(ch, now):
    """('racing'|'before'|'done', next race or None, races done count)."""
    live = _live()
    done = [r for r in ch["races"] if _done(r, now, live.get(_lkey(ch, r), {}))]
    nxt = next((r for r in ch["races"] if r not in done), None)
    if nxt is None:
        return "done", None, len(done)
    return ("before" if not done else "racing"), nxt, len(done)


def day_over(plan, now):
    tr = _tracks(plan)
    if not tr:
        return False
    last = max(c["races"][-1]["_dt"] for c in tr)
    return now > last + END_AFTER


def sequence(plan, now):
    """The pages to show, in order."""
    if day_over(plan, now) or not _tracks(plan):
        return [("end", 0)]
    seq = [("next", 0)]
    if len(_upcoming(plan, now)) > ROWS:
        seq.append(("next", 1))
    n = len(_tracks(plan))
    seq += [("tracks", i) for i in range(max(1, math.ceil(n / (TILE_COLS * TILE_ROWS))))]
    if _stakes(plan):
        seq.append(("stakes", 0))
    return seq


def page_count(plan, now=None):
    return len(sequence(plan, now or plan["now"]))


# ---- shared pieces -----------------------------------------------------------------------------

def _header(d, title, subtitle, now):
    d.rectangle([0, 0, W, HEAD], fill=BAR)
    d.rectangle([M, 28, M + 8, HEAD - 28], fill=AMBER)
    d.text((M + 28, HEAD // 2), title, font=font(46, True), fill=TEXT, anchor="lm")
    tw = d.textlength(title, font=font(46, True))
    d.text((M + 28 + tw + 26, HEAD // 2 + 4), subtitle, font=font(26), fill=MUTED, anchor="lm")
    d.text((W - M, HEAD // 2 - 12), clock(now), font=font(46, True, True), fill=TEXT, anchor="rm")
    d.text((W - M, HEAD // 2 + 28), now.strftime("%a %b %d").replace(" 0", " "), font=font(22), fill=MUTED, anchor="rm")


def _ticker_band(d, preview_text=None):
    """Amber band and dark LIVE box. The moving text is drawn by ffmpeg on top (see streams.info_response);
    preview_text draws a still version for the page preview."""
    d.rectangle([0, TICKER_Y, W, H], fill=AMBER)
    d.rectangle([0, TICKER_Y, TICKER_LABEL_W, H], fill=(31, 41, 55))
    d.text((TICKER_LABEL_W // 2, TICKER_Y + TICKER_H // 2), "LIVE", font=font(32, True), fill=AMBER, anchor="mm")
    if preview_text:
        d.text((TICKER_LABEL_W + 24, TICKER_Y + TICKER_H // 2), fit(d, preview_text, font(30, True), W - TICKER_LABEL_W - 48),
               font=font(30, True), fill=AMBER_DARK, anchor="lm")


def _badge(d, x, y, w, h, label, fill=BLUE, colour=WHITE, size=30):
    d.rounded_rectangle([x, y, x + w, y + h], radius=8, fill=fill)
    d.text((x + w // 2, y + h // 2), str(label), font=font(size, True), fill=colour, anchor="mm")


def _mtp_pill(d, x, y, race, now, live):
    """Minutes-to-post box: green > 10, amber 5 to 10, red under 5; clock time when far away."""
    st = (live.get("status") or "").lower()
    mins = live.get("mtp")
    if mins is None:
        mins = math.ceil((race["_dt"] - now).total_seconds() / 60)
    w, h = 132, 48
    if st == "off":
        _badge(d, x, y, w, h, "OFF", RED, WHITE, 26)
    elif mins <= 0:
        _badge(d, x, y, w, h, "POST", RED, WHITE, 26)
    elif mins < 5:
        _badge(d, x, y, w, h, mins, RED, WHITE, 32)
    elif mins <= 10:
        _badge(d, x, y, w, h, mins, AMBER, AMBER_DARK, 32)
    elif mins <= 99:
        _badge(d, x, y, w, h, mins, GREEN, WHITE, 32)
    else:
        _badge(d, x, y, w, h, clock(race["_dt"]).replace(" PM", "p").replace(" AM", "a"), (38, 50, 66), SUB, 24)


# ---- page: up next -----------------------------------------------------------------------------

def _page_next(d, plan, page, pages, now, live_all):
    up = _upcoming(plan, now)
    rows = up[page * ROWS:(page + 1) * ROWS]
    _header(d, "Up next", f"across all tracks  ·  page {pages[0]} of {pages[1]}", now)
    x0 = M
    # column positions (fixed widths: nothing overlaps)
    c_badge, c_logo, c_track, c_race, c_mtp = x0 + 16, x0 + 152, x0 + 262, x0 + 750, x0 + LEFT_W - 16 - 132
    w_track, w_race = c_race - c_track - 24, c_mtp - c_race - 24
    hy = LIST_Y - 28
    for x, label in ((c_badge, "CH"), (c_track, "TRACK · RACE"), (c_race, "RACE"), (c_mtp + 66, "MTP")):
        d.text((x, hy), label, font=font(20, True), fill=MUTED, anchor="mm" if label == "MTP" else "lm")
    if not rows:
        d.text((x0 + LEFT_W // 2, LIST_Y + 200), "No more races today", font=font(40, True), fill=MUTED, anchor="mm")
    for i, (ch, r) in enumerate(rows):
        y = LIST_Y + i * ROW_H
        lv = live_all.get(_lkey(ch, r), {})
        d.rounded_rectangle([x0, y, x0 + LEFT_W, y + ROW_H - 6], radius=8, fill=ROW_A if i % 2 == 0 else ROW_B)
        _badge(d, c_badge, y + 8, 124, ROW_H - 22, ch["number"])
        _logo_tile(d, ch, c_logo, y + 6, 96, ROW_H - 18)
        d.text((c_track, y + 20), fit(d, f"{ch['name']} · R{r.get('raceNumber')}", font(30, True), w_track),
               font=font(30, True), fill=TEXT, anchor="lm")
        sub = " · ".join(([f"Fav {lv['favorite']}"] if lv.get("favorite") else []) + list(lv.get("changes") or []))
        if not sub:
            from app.guide import _nice
            name = _nice(r.get("raceName") or "")
            sub = name if name and not name.lower().startswith("race ") else f"Race {r.get('raceNumber')} of {len(ch['races'])}  ·  post {clock(r['_dt'])}"
        d.text((c_track, y + 49), fit(d, sub, font(22), w_track), font=font(22),
               fill=AMBER if lv.get("changes") else MUTED, anchor="lm")
        label = _race_label(r) or (ch["type"] if ch["type"] != "Thoroughbred" else "")
        d.text((c_race, y + 20), fit(d, label, font(26), w_race), font=font(26), fill=SUB, anchor="lm")
        d.text((c_race, y + 49), fit(d, _race_where(r), font(22), w_race), font=font(22), fill=MUTED, anchor="lm")
        _mtp_pill(d, c_mtp, y + 7, r, now, lv)
    # summary under the list
    sy = LIST_Y + ROWS * ROW_H + 8
    if sy + 70 < TICKER_Y - 10:
        tr = _tracks(plan)
        racing = sum(1 for c in tr if not c.get("hidden") and _track_state(c, now)[0] != "done")
        nxt_stk = next(((c, r) for c, r in up if _is_stakes(r)), None)
        d.rounded_rectangle([x0, sy, x0 + LEFT_W, TICKER_Y - 18], radius=8, fill=ROW_B)
        line = f"{racing} track{'s' if racing != 1 else ''} still racing  ·  {len(up)} races to go"
        if nxt_stk:
            line += f"  ·  next stakes: {nxt_stk[0]['name']} R{nxt_stk[1].get('raceNumber')} on {nxt_stk[0]['number']}"
        d.text((x0 + 20, (sy + TICKER_Y - 18) // 2), fit(d, line, font(26), LEFT_W - 40), font=font(26), fill=SUB, anchor="lm")
    _side_panel(d, plan, now, live_all)


def _side_panel(d, plan, now, live_all):
    """Right panel: latest official results when live data has them, otherwise races just run and tracks done."""
    x, y0, w, y1 = RIGHT_X, LIST_Y - 48, W - M - RIGHT_X, TICKER_Y - 18
    d.rounded_rectangle([x, y0, x + w, y1], radius=10, fill=BAR)
    px, y = x + 22, y0 + 22
    results = []
    for ch in _tracks(plan):
        for r in ch["races"]:
            lv = live_all.get(_lkey(ch, r), {})
            if lv.get("results"):
                results.append((r["_dt"], ch, r, lv))
    results.sort(key=lambda t: t[0], reverse=True)
    if results:
        d.text((px, y + 14), "Latest results", font=font(30, True), fill=AMBER, anchor="lm")
        y += 52
        for _, ch, r, lv in results:
            need = 34 + 30 * min(3, len(lv["results"])) + (28 if lv.get("exotics") else 0) + 22
            if y + need > y1 - 10:
                break
            d.text((px, y + 12), fit(d, f"{ch['name']} · R{r.get('raceNumber')}", font(24, True), w - 190), font=font(24, True), fill=TEXT, anchor="lm")
            d.text((x + w - 22, y + 12), (lv.get("status") or "Official").title(), font=font(20), fill=MUTED, anchor="rm")
            y += 34
            for res in lv["results"][:3]:
                pos = {1: "1st", 2: "2nd", 3: "3rd"}.get(res.get("pos"), str(res.get("pos")))
                d.text((px, y + 12), fit(d, f"{pos}  #{res.get('program', '')} {res.get('name', '')}", font(22), w - 170), font=font(22), fill=SUB, anchor="lm")
                pay = res.get("win") if res.get("pos") == 1 else res.get("place") if res.get("pos") == 2 else res.get("show")
                if pay:
                    d.text((x + w - 22, y + 12), f"${pay}", font=font(22, True, True), fill=TEXT, anchor="rm")
                y += 30
            if lv.get("exotics"):
                d.text((px, y + 10), fit(d, lv["exotics"], font(20), w - 44), font=font(20), fill=MUTED, anchor="lm")
                y += 28
            d.line([px, y + 8, x + w - 22, y + 8], fill=LINE, width=2)
            y += 22
        return
    # schedule only: races just run (no channel number: they are over) and tracks that are done
    d.text((px, y + 14), "Just run", font=font(30, True), fill=AMBER, anchor="lm")
    y += 56
    ran = []
    for ch in _tracks(plan):
        for r in ch["races"]:
            if now - timedelta(minutes=40) <= r["_dt"] <= now - timedelta(minutes=2):
                ran.append((r["_dt"], ch, r))
    ran.sort(key=lambda t: t[0], reverse=True)
    if not ran:
        d.text((px, y + 12), "No races in the last 40 minutes", font=font(22), fill=MUTED, anchor="lm")
        y += 40
    for dt, ch, r in ran[:6]:
        d.text((px, y + 12), fit(d, f"{ch['name']} · R{r.get('raceNumber')}", font(24, True), w - 170), font=font(24, True), fill=TEXT, anchor="lm")
        d.text((x + w - 22, y + 12), f"off {clock(dt)}", font=font(20), fill=MUTED, anchor="rm")
        y += 40
    done = [c for c in _tracks(plan) if _track_state(c, now)[0] == "done"]
    if done and y + 110 < y1:
        y += 14
        d.line([px, y, x + w - 22, y], fill=LINE, width=2)
        y += 22
        d.text((px, y + 12), "Racing complete", font=font(26, True), fill=MUTED, anchor="lm")
        y += 44
        for c in done:
            if y + 34 > y1 - 10:
                d.text((px, y + 12), f"and {len(done) - done.index(c)} more", font=font(20), fill=MUTED, anchor="lm")
                break
            d.text((px, y + 12), fit(d, f"{c['name']}  ·  {len(c['races'])} races", font(22), w - 44), font=font(22), fill=SUB, anchor="lm")
            y += 34


# ---- page: track boards ------------------------------------------------------------------------

def _page_tracks(d, plan, page, pages, now, live_all):
    order = {"racing": 0, "before": 1, "done": 2}
    tr = sorted(_tracks(plan), key=lambda c: (order[_track_state(c, now)[0]] + (3 if c.get("hidden") else 0),
                                              (_track_state(c, now)[1] or c["races"][-1])["_dt"], c["name"]))
    per = TILE_COLS * TILE_ROWS
    chunk = tr[page * per:(page + 1) * per]
    _header(d, "Tracks today", f"{len(tr)} tracks  ·  page {pages[0]} of {pages[1]}", now)
    gx, gy = 22, 18
    tw = (W - 2 * M - gx * (TILE_COLS - 1)) // TILE_COLS
    th = (TICKER_Y - HEAD - 36 - gy * (TILE_ROWS - 1)) // TILE_ROWS
    for i, ch in enumerate(chunk):
        row, col = divmod(i, TILE_COLS)
        x, y = M + col * (tw + gx), HEAD + 24 + row * (th + gy)
        st, nxt, n_done = _track_state(ch, now)
        d.rounded_rectangle([x, y, x + tw, y + th], radius=10, fill=ROW_A)
        if ch.get("hidden"):
            _badge(d, x + 16, y + 16, 124, 52, "No video", DONE, MUTED, 20)
        elif st == "done":
            _badge(d, x + 16, y + 16, 124, 52, "Done", DONE, MUTED, 24)
        else:
            _badge(d, x + 16, y + 16, 124, 52, ch["number"])
        lsz = 116
        _logo_tile(d, ch, x + tw - 16 - lsz, y + 14, lsz, 74)
        d.text((x + 158, y + 30), fit(d, ch["name"], font(28, True), tw - 174 - lsz - 12), font=font(28, True), fill=TEXT, anchor="lm")
        meta = " · ".join(v for v in (ch.get("country"), ch.get("type")) if v)
        d.text((x + 158, y + 60), fit(d, meta, font(20), tw - 174 - lsz - 12), font=font(20), fill=MUTED, anchor="lm")
        if st == "done":
            line, colour = f"Racing complete  ·  {len(ch['races'])} races", MUTED
        else:
            mins = math.ceil((nxt["_dt"] - now).total_seconds() / 60)
            when = f"in {mins} min" if 0 < mins <= 99 else ("post time" if mins <= 0 else clock(nxt["_dt"]))
            line = (f"First post {clock(nxt['_dt'])}" if st == "before" and mins > 99
                    else f"Next: R{nxt.get('raceNumber')} {clock(nxt['_dt'])}  ·  {when}")
            colour = RED if mins < 5 else AMBER if mins <= 10 else GREEN if st == "racing" else SUB
        d.text((x + 16, y + 100), fit(d, line, font(24, True), tw - 32), font=font(24, True), fill=colour, anchor="lm")
        # progress strip: one dot per race
        n = len(ch["races"])
        dot = min(26, max(12, (tw - 32) // max(n, 1) - 8))
        sx, sy = x + 16, y + th - 22 - dot
        for k, r in enumerate(ch["races"]):
            cx = sx + k * (dot + 8)
            if cx + dot > x + tw - 16:
                break
            box = [cx, sy, cx + dot, sy + dot]
            if k < n_done:
                d.ellipse(box, fill=DONE)
            elif nxt is not None and r is nxt:
                d.ellipse(box, fill=AMBER)
            else:
                d.ellipse(box, outline=MUTED, width=2)


# ---- page: stakes --------------------------------------------------------------------------------

def _stakes(plan):
    out = [(ch, r) for ch in _tracks(plan) for r in ch["races"] if _is_stakes(r)]
    out.sort(key=lambda x: x[1]["_dt"])
    return out


def _page_stakes(d, plan, now, live_all):
    allst = _stakes(plan)
    to_come = [x for x in allst if not _done(x[1], now, live_all.get(_lkey(*x), {}))]
    run = [x for x in allst if x not in to_come][::-1]           # most recent first
    rows = (to_come + run)[:ROWS]
    _header(d, "Today's stakes", f"{len(_stakes(plan))} stakes and graded races", now)
    x0 = M
    c_badge, c_logo, c_name, c_track, c_time = x0 + 16, x0 + 152, x0 + 262, x0 + 1020, W - M - 16
    hy = LIST_Y - 28
    for x, label, anchor in ((c_badge, "CH", "lm"), (c_name, "RACE", "lm"), (c_track, "TRACK", "lm"), (c_time, "POST", "rm")):
        d.text((x, hy), label, font=font(20, True), fill=MUTED, anchor=anchor)
    from app.guide import _nice
    for i, (ch, r) in enumerate(rows[:ROWS]):
        y = LIST_Y + i * ROW_H
        lv = live_all.get(_lkey(ch, r), {})
        over = _done(r, now, lv)
        d.rounded_rectangle([x0, y, W - M, y + ROW_H - 6], radius=8, fill=ROW_A if i % 2 == 0 else ROW_B)
        if over or ch.get("hidden"):
            _badge(d, c_badge, y + 8, 124, ROW_H - 22, "Run" if over else "—", DONE, MUTED, 24)
        else:
            _badge(d, c_badge, y + 8, 124, ROW_H - 22, ch["number"])
        _logo_tile(d, ch, c_logo, y + 6, 96, ROW_H - 18)
        name = _nice(r.get("raceName") or r.get("displayRaceName") or "") or _race_label(r)
        d.text((c_name, y + 20), fit(d, name, font(28, True), c_track - c_name - 24), font=font(28, True), fill=MUTED if over else TEXT, anchor="lm")
        purse = r.get("formattedPurse") or (f"${r['purse']:,}" if isinstance(r.get("purse"), (int, float)) else r.get("purse") or "")
        sub = " · ".join(x for x in (_race_label(r), _race_where(r), purse) if x)
        d.text((c_name, y + 49), fit(d, sub, font(22), c_track - c_name - 24), font=font(22), fill=MUTED, anchor="lm")
        d.text((c_track, y + 20), fit(d, ch["name"], font(26), c_time - c_track - 190), font=font(26), fill=SUB, anchor="lm")
        d.text((c_track, y + 49), f"Race {r.get('raceNumber')}", font=font(22), fill=MUTED, anchor="lm")
        win = lv.get("results", [{}])[0] if lv.get("results") else None
        right = (f"Won by #{win.get('program')} {win.get('name')}" if win else f"ran {clock(r['_dt'])}") if over else clock(r["_dt"])
        d.text((c_time, y + ROW_H // 2 - 3), fit(d, right, font(26, True), 300), font=font(26, True),
               fill=MUTED if over else TEXT, anchor="rm")


# ---- page: end of day --------------------------------------------------------------------------

def _page_end(d, plan, now):
    _header(d, "Racing complete", "", now)
    tr = _tracks(plan)
    races = sum(len(c["races"]) for c in tr)
    d.text((W // 2, H // 2 - 90), "That's all the racing for today", font=font(64, True), fill=TEXT, anchor="mm")
    d.text((W // 2, H // 2), f"{len(tr)} tracks  ·  {races} races", font=font(36), fill=SUB, anchor="mm")
    try:
        from app.core import load_config
        cfg = load_config()
        nxt = f"Tomorrow's card loads at {cfg.get('run_time', '06:00')}"
    except Exception:  # noqa
        nxt = "Tomorrow's card loads in the morning"
    d.text((W // 2, H // 2 + 70), nxt, font=font(30), fill=MUTED, anchor="mm")


# ---- ticker text -------------------------------------------------------------------------------

def ticker_text(plan, now):
    """One line for the moving ticker: live results and changes first (when known), then what is coming up."""
    live_all = _live()
    bits = []
    for ch in _tracks(plan):
        for r in ch["races"]:
            lv = live_all.get(_lkey(ch, r), {})
            if lv.get("results") and r["_dt"] > now - timedelta(minutes=30):
                w = lv["results"][0]
                bits.append((r["_dt"], f"{ch['name']} R{r.get('raceNumber')} official: #{w.get('program')} {w.get('name')}"
                                       + (f" ${w['win']}" if w.get("win") else "")))
            for c in lv.get("changes") or []:
                bits.append((r["_dt"], f"{ch['name']} R{r.get('raceNumber')}: {c}"))
    bits.sort(key=lambda b: b[0], reverse=True)
    parts = [b[1] for b in bits[:8]]
    for ch, r in _upcoming(plan, now)[:6]:
        parts.append(f"{ch['name']} R{r.get('raceNumber')} post {clock(r['_dt'])} on {ch['number']}")
    for ch, r in [x for x in _stakes(plan) if not _done(x[1], now, {})][:3]:
        from app.guide import _nice
        nm = _nice(r.get("raceName") or "") or "stakes"
        parts.append(f"Stakes: {nm} at {ch['name']} {clock(r['_dt'])} on {ch['number']}")
    for c in [c for c in _tracks(plan) if _track_state(c, now)[0] == "done"][-3:]:
        parts.append(f"{c['name']} racing complete")
    if day_over(plan, now) or not parts:
        return "Racing is complete for today.  ·  Race details for every channel are in the guide."
    return "     ·     ".join(parts)


# ---- drawing ------------------------------------------------------------------------------------

def render_page(plan, page, pages, now, preview=False):
    seq = sequence(plan, now)
    kind, idx = seq[page % len(seq)]
    same = [s for s in seq if s[0] == kind]
    pos = (same.index((kind, idx)) + 1, len(same))
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    live_all = _live()
    if kind == "next":
        _page_next(d, plan, idx, pos, now, live_all)
    elif kind == "tracks":
        _page_tracks(d, plan, idx, pos, now, live_all)
    elif kind == "stakes":
        _page_stakes(d, plan, now, live_all)
    else:
        _page_end(d, plan, now)
    _ticker_band(d, ticker_text(plan, now) if preview else None)
    return img


def render_png(plan, page, now=None, preview=True):
    now = now or plan["now"]
    buf = io.BytesIO()
    render_page(plan, page, None, now, preview=preview).save(buf, "PNG")
    return buf.getvalue()


def render_jpeg(plan, page, now=None):
    """The picture fed to the video encoder (the ticker's moving text is added by ffmpeg)."""
    now = now or plan["now"]
    buf = io.BytesIO()
    render_page(plan, page, None, now).save(buf, "JPEG", quality=90, subsampling=0)
    return buf.getvalue()
