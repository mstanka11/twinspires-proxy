"""The info channel's picture: a dark, TV-sized listing of today's tracks that pages itself
when there are more tracks than fit on one screen. Pure drawing code (Pillow), no web or browser parts."""
import io
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

W, H = 1920, 1080
BG, PANEL, PANEL2, LINE = (14, 20, 36), (21, 30, 51), (26, 37, 64), (36, 50, 83)
TEXT, MUTED, ACCENT = (231, 236, 246), (139, 152, 182), (47, 107, 255)
GOOD, WARN = (47, 207, 122), (245, 165, 36)

COLS, ROWS = 2, 10
PER_PAGE = COLS * ROWS
TOP, BOTTOM, MARGIN, GAP = 190, 70, 60, 40
ROW_H = (H - TOP - BOTTOM) // ROWS

_FONT_DIRS = ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/", "")
_fonts = {}


def font(size, bold=False):
    key = (size, bold)
    if key not in _fonts:
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        for d in _FONT_DIRS:
            try:
                _fonts[key] = ImageFont.truetype(d + name, size)
                break
            except OSError:
                continue
        else:
            _fonts[key] = ImageFont.load_default()
    return _fonts[key]


def clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def fit(draw, text, fnt, width):
    """Shorten text with an ellipsis so it fits the width."""
    if draw.textlength(text, font=fnt) <= width:
        return text
    while text and draw.textlength(text + "...", font=fnt) > width:
        text = text[:-1]
    return text.rstrip() + "..."


def status_for(races, now):
    """(text, colour) describing where a track is in its racing day."""
    upcoming = next((r for r in races if r["_dt"] >= now), None)
    if upcoming is None:
        return "Racing complete", MUTED
    mins = int((upcoming["_dt"] - now).total_seconds() // 60)
    when = f"R{upcoming['raceNumber']} at {clock(upcoming['_dt'])}"
    if upcoming is races[0] and mins > 90:
        return f"First post {clock(upcoming['_dt'])}", MUTED
    if mins <= 15:
        return f"{when}  ({max(mins, 0)} min)", WARN
    return f"Next: {when}", GOOD


def _header(d, plan, tracks, page, pages, now):
    d.rectangle([0, 0, W, 150], fill=PANEL)
    d.line([0, 150, W, 150], fill=LINE, width=3)
    d.ellipse([MARGIN, 42, MARGIN + 66, 108], fill=ACCENT)
    d.text((MARGIN + 33, 75), "RC", font=font(28, True), fill=(255, 255, 255), anchor="mm")
    d.text((MARGIN + 100, 36), "HORSE RACING TODAY", font=font(58, True), fill=TEXT)
    day = plan["start"].strftime("%A, %B %d").replace(" 0", " ")
    d.text((MARGIN + 102, 104), f"{day}   |   {len(tracks)} tracks   |   {plan['races_total']} races",
           font=font(28), fill=MUTED)
    d.text((W - MARGIN, 48), clock(now), font=font(56, True), fill=TEXT, anchor="ra")
    d.text((W - MARGIN, 108), "Tune to the channel number shown", font=font(24), fill=MUTED, anchor="ra")


def render_page(plan, page, pages, now):
    tracks = [c for c in plan["channels"] if c["kind"] == "track" and not c.get("hidden")]
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    _header(d, plan, tracks, page, pages, now)
    col_w = (W - 2 * MARGIN - GAP * (COLS - 1)) // COLS
    chunk = tracks[page * PER_PAGE:(page + 1) * PER_PAGE]
    if not chunk:
        d.text((W // 2, H // 2), "No racing scheduled today", font=font(60, True), fill=MUTED, anchor="mm")
    for i, ch in enumerate(chunk):
        col, row = divmod(i, ROWS)
        x = MARGIN + col * (col_w + GAP)
        y = TOP + row * ROW_H
        d.rounded_rectangle([x, y + 4, x + col_w, y + ROW_H - 6], radius=14, fill=PANEL if row % 2 == 0 else PANEL2)
        d.rounded_rectangle([x + 14, y + 14, x + 14 + 112, y + ROW_H - 16], radius=10, fill=ACCENT)
        d.text((x + 14 + 56, y + ROW_H // 2 - 1), str(ch["number"]), font=font(34, True),
               fill=(255, 255, 255), anchor="mm")
        text_x, right = x + 146, x + col_w - 20
        d.text((text_x, y + 9), fit(d, ch["name"], font(32, True), right - text_x), font=font(32, True), fill=TEXT)
        status, colour = status_for(ch["races"], now)
        r = ch["races"]
        d.text((right, y + 49), status, font=font(23, True), fill=colour, anchor="ra")
        sw = d.textlength(status, font=font(23, True))
        sub = f"{clock(r[0]['_dt'])} - {clock(r[-1]['_dt'])}  |  {len(r)} races"
        d.text((text_x, y + 49), fit(d, sub, font(23), right - sw - 20 - text_x), font=font(23), fill=MUTED)
    # footer: page dots and a hint when there is more than one page
    if pages > 1:
        d.text((W // 2, H - 36), f"Page {page + 1} of {pages}", font=font(26), fill=MUTED, anchor="mm")
    d.text((W - MARGIN, H - 36), "Race details are in the guide", font=font(24), fill=MUTED, anchor="rm")
    return img


def page_count(plan):
    n = sum(1 for c in plan["channels"] if c["kind"] == "track" and not c.get("hidden"))
    return max(1, -(-n // PER_PAGE))


def render_png(plan, page, now=None):
    now = now or plan["now"]
    pages = page_count(plan)
    buf = io.BytesIO()
    render_page(plan, page % pages, pages, now).save(buf, "PNG", optimize=False)
    return buf.getvalue()


def render_jpeg(plan, page, now=None):
    """Same picture as render_png, as a JPEG: much faster for the video encoder to read."""
    now = now or plan["now"]
    pages = page_count(plan)
    buf = io.BytesIO()
    render_page(plan, page % pages, pages, now).save(buf, "JPEG", quality=92, subsampling=0)
    return buf.getvalue()
