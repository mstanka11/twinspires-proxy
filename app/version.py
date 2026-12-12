"""The app's version, read from CHANGELOG.md (the newest '## ' heading is the current release)."""
import re
from pathlib import Path

CHANGELOG = Path(__file__).parent / "CHANGELOG.md"


def releases():
    """[{'version', 'date', 'items': [...]}, ...] newest first."""
    try:
        text = CHANGELOG.read_text(encoding="utf-8")
    except OSError:
        return []
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"##\s+v?(\d+\.\d+\.\d+)\s*(?:[-–]\s*(\S.*))?$", line.strip())
        if m:
            cur = {"version": m.group(1), "date": (m.group(2) or "").strip(), "items": []}
            out.append(cur)
        elif cur is not None and line.lstrip().startswith("- "):
            cur["items"].append(line.lstrip()[2:].strip())
    return out


def info():
    rel = releases()
    return {"version": rel[0]["version"] if rel else "0.0.0", "date": rel[0]["date"] if rel else "", "releases": rel}


VERSION = info()["version"]
