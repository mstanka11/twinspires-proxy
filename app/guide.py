"""Channel plan and XMLTV guide builder.

Pure functions only: no browser, no web framework. Takes the day's track list
(the TwinSpires /adw/todays-tracks response) and the saved settings, and returns
which tracks get channels, their numbers, and the guide.
"""
import html
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.core import day_start_hour, racing_day


# ---------------------------------------------------------------- helpers

def clock(dt):
    """4:19 PM style time, no leading zero."""
    return dt.strftime("%I:%M %p").lstrip("0")


def _x(value):
    return html.escape(str(value), quote=True)


def _xt(dt):
    return dt.strftime("%Y%m%d%H%M%S %z")


def day_bounds(tz, day, hour=0):
    start = datetime(day.year, day.month, day.day, hour, tzinfo=tz)
    return start, start + timedelta(days=1)


def _races_in_day(track, tz, start, end):
    out = []
    for race in track.get("races") or []:
        stamp = race.get("postTimeStamp") if isinstance(race, dict) else None
        if not stamp:
            continue
        try:
            when = datetime.fromtimestamp(float(stamp) / 1000, tz)
        except (TypeError, ValueError, OverflowError, OSError):
            continue                                   # a race with a broken post time is left out, not the whole day
        if start <= when < end:
            out.append({**race, "_dt": when})
    out.sort(key=lambda r: r["_dt"])
    return out


# ---------------------------------------------------------------- channel plan

def build_plan(tracks, cfg, now=None):
    """Decide which tracks get channels today and what number each one gets."""
    tz = ZoneInfo(cfg["timezone"])
    now = now or datetime.now(tz)
    hour = day_start_hour(cfg)
    start, end = day_bounds(tz, racing_day(now, cfg), hour)

    allowed = {"Thoroughbred"}
    if cfg.get("include_harness"):
        allowed.add("Harness")
    countries = {c.strip().upper() for c in (cfg.get("countries") or "").split(",") if c.strip()}
    exclude = re.compile(cfg["exclude_regex"], re.I) if cfg.get("exclude_regex") else None

    warnings = []
    skipped = {"track type": 0, "country": 0, "excluded by name": 0, "no races today": 0}
    candidates = []
    pinned = {c.strip().lower() for c in (cfg.get("always_include") or "").split(",") if c.strip()}
    for track in tracks or []:
        if not isinstance(track, dict) or not track.get("brisCode") or not track.get("type"):
            continue                                   # an incomplete record never breaks the day's plan
        if (track.get("brisCode") or "").lower() in pinned:      # added by hand: skip the type/country/name filters
            races = _races_in_day(track, tz, start, end)
            if races:
                candidates.append((races[0]["_dt"], track.get("name") or track["brisCode"], track, races))
            else:
                skipped["no races today"] += 1
            continue
        if track.get("type") not in allowed:
            skipped["track type"] += 1
            continue
        if countries and (track.get("hostCountry") or "").upper() not in countries:
            skipped["country"] += 1
            continue
        if exclude and exclude.search(track.get("name") or ""):
            skipped["excluded by name"] += 1
            continue
        races = _races_in_day(track, tz, start, end)
        if not races:
            skipped["no races today"] += 1
            continue
        candidates.append((races[0]["_dt"], track.get("name") or track["brisCode"], track, races))
    candidates.sort(key=lambda c: (c[0], c[1].lower()))

    first_number = int(cfg["range_start"])
    last_number = int(cfg["range_end"])
    info = bool(cfg.get("info_channel"))
    slots = last_number - first_number + 1
    if slots < 1:
        warnings.append("The channel range is empty: the last number is below the first.")
        slots = 0
    capacity = max(0, slots - (1 if info else 0))

    chosen = candidates[:capacity]
    dropped = candidates[capacity:]
    if dropped and slots:
        names = ", ".join(c[1] for c in dropped[:8]) + (" and more" if len(dropped) > 8 else "")
        warnings.append(
            f"The range {first_number}-{last_number} fits {capacity} track channels. "
            f"{len(dropped)} tracks with the latest first race are left out: {names}.")
    chosen.sort(key=lambda c: c[1].lower())

    channels = []
    number = first_number
    if info and slots:
        channels.append({"kind": "info", "number": number, "id": "ts-info",
                         "name": cfg.get("info_name") or "Horse Racing Info",
                         "code": "info", "type": "", "country": "", "status": "", "races": []})
        number += 1
    for _first, name, track, races in chosen:
        code = track["brisCode"]
        ttype = track["type"]
        channels.append({
            "kind": "track", "number": number,
            "id": f"ts-{code}-{ttype}".lower(),
            "code": code, "type": ttype, "name": name,
            "country": track.get("hostCountry") or "",
            "status": track.get("status") or "",
            "races": races,
            "stream_path": f"/stream/{ttype}/{code}",
        })
        number += 1

    track_channels = [c for c in channels if c["kind"] == "track"]
    return {
        "day": start.date().isoformat(), "tz": cfg["timezone"], "start": start, "end": end,
        "channels": channels, "warnings": warnings, "skipped": skipped,
        "tracks_total": len(tracks or []), "tracks_planned": len(track_channels),
        "races_total": sum(len(c["races"]) for c in track_channels),
        "capacity": capacity, "now": now,
    }


def public_channels(plan, base_url, logo_fn):
    """JSON-safe view of the plan for the web page."""
    now = plan["now"]
    out = []
    track_channels = [c for c in plan["channels"] if c["kind"] == "track"]
    for ch in plan["channels"]:
        races = ch["races"]
        item = {"number": ch["number"], "id": ch["id"], "kind": ch["kind"], "name": ch["name"],
                "code": ch["code"], "type": ch["type"], "country": ch["country"],
                "status": ch["status"], "logo": logo_fn(ch)}
        if ch["kind"] == "info":
            item.update(races=plan["races_total"], first="", last="", next_up="",
                        stream_url="", note=f"{len(track_channels)} tracks listed")
        else:
            upcoming = next((r for r in races if r["_dt"] >= now), None)
            item.update(
                races=len(races), first=clock(races[0]["_dt"]), last=clock(races[-1]["_dt"]),
                next_up=(f"R{upcoming['raceNumber']} at {clock(upcoming['_dt'])}" if upcoming
                         else "racing complete"),
                stream_url=base_url.rstrip("/") + ch["stream_path"], note="")
        out.append(item)
    return out


# ---------------------------------------------------------------- programmes

RACE_TYPES = {"CLM": "Claiming", "MCL": "Maiden Claiming", "MSW": "Maiden Special Weight", "MDN": "Maiden",
              "ALW": "Allowance", "STR": "Starter Allowance", "AOC": "Allowance Optional Claiming",
              "OCL": "Optional Claiming", "SOC": "Starter Optional Claiming", "MOC": "Maiden Optional Claiming",
              "STK": "Stakes", "HCP": "Handicap", "DBY": "Derby"}
_FRACTIONS = (("1/2", "\u00bd"), ("1/4", "\u00bc"), ("3/4", "\u00be"))


def _nice(text):
    """Tidy TwinSpires wording: SHOUTING text becomes Title Case, 5 1/2 becomes 5\u00bd."""
    text = (text or "").strip()
    if text.isupper():
        text = text.title()
    for plain, frac in _FRACTIONS:
        text = re.sub(r"(\d) " + re.escape(plain), r"\1" + frac, text)
        text = text.replace(" " + plain, " " + frac) if text.startswith(plain) else text
    return text


def _race_kind(race):
    """Readable race type with its price when it has one: 'Claiming $7,500', 'Stakes', 'Maiden Special Weight'."""
    code = (race.get("raceType") or "").strip().upper()
    label = RACE_TYPES.get(code, "")
    shown = (race.get("displayRaceDescription") or "").strip()
    money = re.match(r"\$\s*([\d,.]+)\s*([KkMm]?)", shown)
    price = ""
    if money:
        num = money.group(1)
        price = "$" + (f"{int(num):,}" if num.isdigit() else num) + money.group(2).upper()
    if label:
        return f"{label} {price}".strip()
    return shown or code


def _race_description(race, track_name, number=None, total=None, post=None):
    lines = []
    head = f"Race {race.get('raceNumber')}"
    if number and total:
        head += f" of {total}"
    head += f" at {track_name}"
    if post:
        head += f", post time {post}"
    lines.append(head + ".")
    race_name = _nice(race.get("raceName") or race.get("displayRaceName"))
    if race_name and not re.fullmatch(r"(?i)race \d+", race_name):
        lines.append(race_name + (f" (Grade {race['grade']})" if race.get("grade") else "") + ".")
    facts = []
    where = " ".join(p for p in (_nice(race.get("distanceLong")), _nice(race.get("surfaceLabel")),
                                 _nice(race.get("gait"))) if p)
    if where:
        facts.append(where)
    kind = _race_kind(race)
    if kind:
        facts.append(kind)
    who = " ".join(p for p in (race.get("ageRestrictions"), race.get("sexRestrictions")) if p)
    if who:
        facts.append(who)
    purse = race.get("formattedPurse") or race.get("purse")
    if purse:
        facts.append(f"Purse {purse}")
    if facts:
        lines.append(" \u2022 ".join(facts))
    conditions = (race.get("raceConditions") or "").strip()
    if conditions:
        lines.append(conditions)
    wagers = (race.get("wagers") or "").strip()
    if wagers:
        lines.append("Wagers: " + wagers)
    return "\n".join(lines)[:1400]


def _filler(start, end, title, desc):
    return {"start": start, "end": end, "title": title, "sub": "", "desc": desc,
            "cats": ["Sports", "Horse racing"], "ep": ""}


def track_programmes(plan, ch, cfg):
    races = ch["races"]
    day_start, day_end = plan["start"], plan["end"]
    tail = timedelta(minutes=int(cfg.get("last_race_minutes") or 30))
    progs = []
    first = races[0]["_dt"]
    if first > day_start:
        progs.append(_filler(day_start, first, f"{ch['name']}: first post {clock(first)}",
                             f"Racing at {ch['name']} begins at {clock(first)}. "
                             f"{len(races)} races are scheduled today."))
    for i, race in enumerate(races):
        s = race["_dt"]
        nxt = races[i + 1]["_dt"] if i + 1 < len(races) else None
        e = nxt if nxt and (nxt - s) <= timedelta(minutes=90) else s + tail
        if nxt and e > nxt:
            e = nxt
        if e <= s:
            continue
        bits = [_race_kind(race) or race.get("raceType") or "", _nice(race.get("distanceLong")), _nice(race.get("surfaceLabel"))]
        sub = " \u2022 ".join(x for x in bits if x)
        progs.append({"start": s, "end": e, "title": f"{ch['name']} Race {race.get('raceNumber')}",
                      "sub": sub, "desc": _race_description(race, ch["name"], i + 1, len(races), clock(s)),
                      "cats": ["Sports", "Horse racing"], "ep": f"Race {race.get('raceNumber')}"})
    if progs and progs[-1]["end"] < day_end:
        progs.append(_filler(progs[-1]["end"], day_end, f"{ch['name']}: racing complete",
                             f"The last race of the day at {ch['name']} has been run."))
    return progs


def info_programmes(plan, ch, cfg):
    tracks = [c for c in plan["channels"] if c["kind"] == "track" and not c.get("hidden")]
    directory = "; ".join(f"{c['name']} ({c['number']})" for c in tracks)[:600]
    head = f"{len(tracks)} tracks and {plan['races_total']} races today."
    if directory:
        head += f" Channels: {directory}."
    progs = []
    s = plan["start"]
    while s < plan["end"]:
        e = min(s + timedelta(hours=1), plan["end"])
        rows = []
        for c in tracks:
            times = [r for r in c["races"] if s <= r["_dt"] < e]
            if times:
                rows.append(f"{c['name']} ({c['number']}): " +
                            ", ".join(f"R{r['raceNumber']} {clock(r['_dt'])}" for r in times))
        body = "\n".join(rows) if rows else "No races post this hour."
        progs.append({"start": s, "end": e, "title": "Today's racing",
                      "sub": f"{clock(s)} hour", "desc": head + "\n" + body,
                      "cats": ["Sports", "Horse racing"], "ep": ""})
        s = e
    return progs


def info_lines(plan):
    """Text for the info channel's picture: every track, its channel number and its racing hours."""
    tracks = [c for c in plan["channels"] if c["kind"] == "track" and not c.get("hidden")]
    lines = [f"HORSE RACING TODAY  -  {plan['start'].strftime('%A %B %d').replace(' 0', ' ')}",
             f"{len(tracks)} tracks, {plan['races_total']} races", ""]
    for c in tracks[:22]:
        r = c["races"]
        lines.append(f"{c['number']}   {c['name'][:28]:<28}  {clock(r[0]['_dt'])} - {clock(r[-1]['_dt'])}   {len(r)} races")
    if len(tracks) > 22:
        lines.append(f"... and {len(tracks) - 22} more. See the guide for every race.")
    return lines


def programmes_for(plan, ch, cfg):
    return info_programmes(plan, ch, cfg) if ch["kind"] == "info" else track_programmes(plan, ch, cfg)


# ---------------------------------------------------------------- XMLTV

def build_xmltv(plan, cfg, base_url, logo_fn):
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tv generator-info-name="twinspires-proxy">']
    for ch in plan["channels"]:
        out.append(f'  <channel id="{_x(ch["id"])}">')
        out.append(f'    <display-name>{_x(ch["name"])}</display-name>')
        out.append(f'    <display-name>{ch["number"]}</display-name>')
        logo = logo_fn(ch)
        if logo:
            out.append(f'    <icon src="{_x(logo if logo.startswith("http") else base_url.rstrip("/") + logo)}"/>')
        out.append("  </channel>")
    for ch in plan["channels"]:
        logo = logo_fn(ch)
        icon = logo if (logo or "").startswith("http") else (base_url.rstrip("/") + logo if logo else "")
        for p in programmes_for(plan, ch, cfg):
            out.append(f'  <programme start="{_xt(p["start"])}" stop="{_xt(p["end"])}" '
                       f'channel="{_x(ch["id"])}">')
            out.append(f'    <title lang="en">{_x(p["title"])}</title>')
            if p["sub"]:
                out.append(f'    <sub-title lang="en">{_x(p["sub"])}</sub-title>')
            if p["desc"]:
                out.append(f'    <desc lang="en">{_x(p["desc"])}</desc>')
            for cat in p["cats"]:
                out.append(f'    <category lang="en">{_x(cat)}</category>')
            if icon:                                   # program art: the channel's logo (the generic one if it has none)
                out.append(f'    <icon src="{_x(icon)}"/>')
            if p["ep"]:
                out.append(f'    <episode-num system="onscreen">{_x(p["ep"])}</episode-num>')
            out.append("  </programme>")
    out.append("</tv>")
    return "\n".join(out) + "\n"
