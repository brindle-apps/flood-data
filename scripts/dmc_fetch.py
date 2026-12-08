#!/usr/bin/env python3
"""Fetch the latest DMC "Water Level & Rainfall" bulletin and write data/latest.json.

Source: https://www.dmc.gov.lk (Disaster Management Centre, Sri Lanka), report type 6.
The bulletin is a PDF table, one row per gauging station:

  River  Station  [unit]  Alert  Minor  Major  Level@t1  Level@t2  Remarks  Rising/Falling  Rain

Everything is converted to metres so the app has one unit.

Usage:
  python3 scripts/dmc_fetch.py                  # download latest, write data/latest.json
  python3 scripts/dmc_fetch.py --pdf file.pdf   # parse a local PDF
  python3 scripts/dmc_fetch.py --text file.txt  # parse already-extracted text (tests)
"""
import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

LIST_URL = ("https://www.dmc.gov.lk/index.php?option=com_dmcreports&view=reports"
            "&Itemid=277&report_type_id=6&lang=en")
BASE = "https://www.dmc.gov.lk"
LK = timezone(timedelta(hours=5, minutes=30))
FT = 0.3048
RIVER_END = {"ganga", "oya", "aru", "river", "ela"}

NUM = r"(-?\d+(?:\.\d+)?)"
ROW = re.compile(
    r"^(?P<name>.+?)\s+(?:(?P<unit>m|ft)\s+)?"
    rf"(?P<alert>{NUM})\s+(?P<minor>{NUM})\s+(?P<major>{NUM})\s+"
    rf"(?P<l1>{NUM}|-|--)\s+(?P<l2>{NUM}|-|--)"
    r"(?:\s+(?P<remarks>Normal|Alert|Minor|Major|Critical)\b)?"
    r"(?:\s+(?P<trend>Rising|Falling|Steady)\b)?"
    rf"(?:\s+(?P<rain>{NUM}|-|--))?\s*$",
    re.IGNORECASE,
)


UA = "Mozilla/5.0 (compatible; diya-alert/0.1; +https://github.com/brindle-apps/flood-data)"


def http_get(url: str) -> bytes:
    """Download with retries. dmc.gov.lk sometimes drops TLS connections, so after three
    Python attempts we fall back to curl (different TLS stack and HTTP/1.1 only)."""
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"urllib attempt {attempt + 1} failed: {e}", file=sys.stderr)
            time.sleep(3 * (attempt + 1))
    for extra in ([], ["--tlsv1.2", "--ciphers", "DEFAULT@SECLEVEL=0"]):
        cmd = ["curl", "-fsSL", "--http1.1", "--retry", "3", "--retry-delay", "3", "--max-time", "90",
               "-A", UA, *extra, url]
        res = subprocess.run(cmd, capture_output=True)
        if res.returncode == 0 and res.stdout:
            return res.stdout
        print(f"curl {' '.join(extra) or '(default)'} failed ({res.returncode}): {res.stderr.decode()[:200]}", file=sys.stderr)
    raise SystemExit(f"Could not download {url}: {last}")


def list_html() -> str:
    return http_get(LIST_URL).decode("utf-8", "replace")


def candidate_pdf_urls(html: str, limit: int = 10) -> list:
    """Newest-first PDF links on the list page. The page also carries other documents
    (e.g. 'Flood Warning for Deduru Oya'), so the caller tries each until one parses
    as a water-level table."""
    links = re.findall(r'href="([^"]*images/dmcreports/[^"]+\.pdf)"', html, re.IGNORECASE)
    if not links:
        raise SystemExit("No bulletin PDF link found on the DMC page")
    return [_abs(h) for h in links[:limit]]


def _abs(href: str) -> str:
    href = unescape(href).replace(" ", "%20")
    return href if href.startswith("http") else BASE + "/" + href.lstrip("/")


def _clean(cell: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", cell))).strip()


def list_entries(html: str) -> list:
    """Every table row of the list page that links to a PDF: title, date, time, pdf."""
    out = []
    for row in re.findall(r"<tr\b.*?</tr>", html, re.IGNORECASE | re.DOTALL):
        m = re.search(r'href="([^"]*images/dmcreports/[^"]+\.pdf)"', row, re.IGNORECASE)
        if not m:
            continue
        cells = [_clean(c) for c in re.findall(r"<t[dh]\b.*?>(.*?)</t[dh]>", row, re.IGNORECASE | re.DOTALL)]
        date = next((c for c in cells if re.fullmatch(r"\d{4}-\d{2}-\d{2}", c)), None)
        tm = next((c for c in cells if re.fullmatch(r"\d{1,2}:\d{2}", c)), None)
        title = next((c for c in cells if c and c != date and c != tm and not c.isdigit()
                      and not c.lower().startswith(("download", "view", "pdf"))), "")
        if date and title:
            out.append({"title": title, "date": date, "time": tm or "", "pdf": _abs(m[1])})
    return out


def warning_entries(entries: list, limit: int = 30) -> list:
    """Official flood / landslide warnings, newest first, as listed by the DMC."""
    w = [e for e in entries if "warning" in e["title"].lower()]
    return w[:limit]


LEVEL_RE = re.compile(r"colou?r\s*[-\u2013\u2014:]\s*([A-Za-z]+)", re.I)


def warning_level(text: str) -> str:
    """The colour the warning states ('amber', 'orange', 'red', ...), or '' when none is printed."""
    m = LEVEL_RE.search(text or "")
    return m.group(1).lower() if m else ""


def add_levels(items: list, old: list | None) -> list:
    """Read each warning's colour from its own PDF; reuse what is already known."""
    known = {o.get("pdf"): o.get("level", "") for o in (old or []) if o.get("level")}
    for it in items:
        if it["pdf"] in known:
            it["level"] = known[it["pdf"]]
            continue
        try:
            tmp = Path("/tmp/dmc_warning.pdf")
            tmp.write_bytes(http_get(it["pdf"]))
            it["level"] = warning_level(pdf_to_text(tmp))
        except BaseException as e:  # noqa: BLE001
            print(f"No level for {it['pdf']}: {e}", file=sys.stderr)
            it["level"] = ""
    return items


def pdf_to_text(pdf: Path) -> str:
    out = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True)
    return out.stdout


def split_name(name: str):
    """'Kelani Ganga   Hanwella' -> ('Kelani Ganga', 'Hanwella'). Works with or without wide gaps."""
    parts = [p.strip() for p in re.split(r"\s{2,}", name.strip()) if p.strip()]
    if len(parts) >= 2:
        return parts[0], " ".join(parts[1:])
    words = name.split()
    for i, w in enumerate(words[:-1]):
        if w.lower().strip("().") in RIVER_END:
            return " ".join(words[: i + 1]), " ".join(words[i + 1:])
    return (words[0], " ".join(words[1:])) if len(words) > 1 else (name, name)


def slug(*parts: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", " ".join(parts).lower()).strip("_")


def bulletin_time(text: str) -> datetime:
    """Header line looks like: 'DATE :  3-Dec-2026        TIME :  9:30 AM'."""
    d = re.search(r"DATE\s*:\s*(\d{1,2})[-\s]([A-Za-z]{3})[a-z]*[-\s](\d{4})", text)
    t = re.search(r"TIME\s*:\s*(\d{1,2}):(\d{2})\s*(AM|PM)", text, re.IGNORECASE)
    if not (d and t):
        return datetime.now(LK).replace(minute=0, second=0, microsecond=0)
    hour = int(t[1]) % 12 + (12 if t[3].upper() == "PM" else 0)
    day = datetime.strptime(f"{d[1]} {d[2].title()} {d[3]}", "%d %b %Y")
    return day.replace(hour=hour, minute=int(t[2]), tzinfo=LK)


def reading_hours(text: str, issued: datetime):
    """The header names the two reading columns on one line: '8:00 AM 9:00 AM'."""
    m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)\s+(\d{1,2}):(\d{2})\s*(AM|PM)", text, re.IGNORECASE)
    if not m:
        return [issued - timedelta(hours=1), issued]
    times = []
    for hh, mm, ap in ((m[1], m[2], m[3]), (m[4], m[5], m[6])):
        hour = int(hh) % 12 + (12 if ap.upper() == "PM" else 0)
        t = issued.replace(hour=hour, minute=int(mm), second=0, microsecond=0)
        if t > issued + timedelta(hours=1):  # e.g. a 00:30 bulletin quoting 11 PM readings
            t -= timedelta(days=1)
        times.append(t)
    return times


def num(v):
    return None if v is None or v in ("-", "--") else float(v)


BASIN = re.compile(r"^.*\(RB\s*\d+\)\s*")


def clean_river(r: str) -> str:
    return BASIN.sub("", r).strip() or r.strip()


def clean_station(st: str) -> str:
    return re.sub(r"\s*\(([^)]*)\)", r" - \1", st).strip(" -")


def indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def column_guess(lines):
    """Where the River and Station columns start, learned from ordinary rows."""
    rs, ss = [], []
    for raw in lines:
        m = ROW.match(raw.strip())
        if not m:
            continue
        parts = re.split(r"\s{2,}", raw.strip())
        if len(parts) >= 2 and m["unit"]:
            rs.append(indent(raw))
            ss.append(raw.index(parts[1], indent(raw) + len(parts[0])))
    if not rs:
        return 19, 43
    rs.sort(), ss.sort()
    return rs[len(rs) // 2], ss[len(ss) // 2]


def orphan_name(pending, river_col, station_col):
    """A row whose name wrapped over several lines: the numbers line has only the unit.
    The name pieces are the text lines just before it, placed by their column."""
    mid = (river_col + station_col) / 2
    river, station = [], []
    for raw in pending[-4:]:
        if indent(raw) <= river_col - 6:  # basin label column, e.g. 'Kuda Ganga (RB 05)'
            continue
        (river if indent(raw) < mid else station).append(raw.strip())
    return " ".join(river), " ".join(station)


def parse(text: str):
    issued = bulletin_time(text)
    t1, t2 = reading_hours(text, issued)
    lines = text.splitlines()
    river_col, station_col = column_guess(lines)
    stations, seen, pending = [], set(), []
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue
        m = ROW.match(line.strip())
        if not m:
            pending.append(line)
            continue
        name, unit = m["name"].strip(), (m["unit"] or "").lower()
        if name.lower() in ("m", "ft") and not unit:
            unit = name.lower()
            river, station = orphan_name(pending, river_col, station_col)
        else:
            river, station = split_name(name)
        pending = []
        river, station = clean_river(river), clean_station(station)
        if not river or not station:
            continue
        unit = unit or "m"
        k = FT if unit == "ft" else 1.0
        alert, minor, major = (float(m[x]) * k for x in ("alert", "minor", "major"))
        if not (alert <= minor <= major):
            continue  # not a station row
        key = slug(river, station)
        if key in seen:
            continue
        seen.add(key)
        l1, l2 = num(m["l1"]), num(m["l2"])
        readings = [
            {"time": t.isoformat(), "level": round(v * k, 3)}
            for t, v in ((t1, l1), (t2, l2)) if v is not None
        ]
        stations.append({
            "key": key,
            "river": river,
            "station": station,
            "unit": unit,
            "alert": round(alert, 3),
            "minor": round(minor, 3),
            "major": round(major, 3),
            "readings": readings,
            "remarks": (m["remarks"] or "").title() or None,
            "trend": (m["trend"] or "").title() or None,
            "rain24h": num(m["rain"]),
        })
    return {"source": "Disaster Management Centre, Sri Lanka (dmc.gov.lk)", "issued": issued.isoformat(), "stations": stations}


def write_warnings(html: str, out_path: str):
    items = warning_entries(list_entries(html))
    out = Path(out_path).with_name("warnings.json")
    old = json.loads(out.read_text()).get("items") if out.exists() else None
    if not items and old:
        return  # the page layout changed: keep the last good list
    items = add_levels(items, old)
    if items == old:
        return  # unchanged, or the page layout changed: keep the last good list
    out.write_text(json.dumps({"updated": datetime.now(LK).isoformat(), "items": items}, indent=1, ensure_ascii=False) + "\n")
    print(f"Wrote {out}: {len(items)} warnings")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf")
    ap.add_argument("--text")
    ap.add_argument("--out", default="data/latest.json")
    a = ap.parse_args()

    url = None
    data = None
    if a.text or a.pdf:
        text = Path(a.text).read_text() if a.text else pdf_to_text(Path(a.pdf))
        data = parse(text)
        if len(data["stations"]) < 10:
            sys.exit(f"Parsed only {len(data['stations'])} stations; refusing to publish.")
    else:
        html = list_html()
        write_warnings(html, a.out)
        for cand in candidate_pdf_urls(html):
            tmp = Path("/tmp/dmc_latest.pdf")
            try:
                tmp.write_bytes(http_get(cand))
                text = pdf_to_text(tmp)
                parsed = parse(text)
            except BaseException as e:  # noqa: BLE001  (SystemExit from http_get included)
                print(f"Skipping {cand}: {e}", file=sys.stderr)
                continue
            if len(parsed["stations"]) >= 10:
                url, data = cand, parsed
                break
            print(f"Skipping {cand}: not a water-level table ({len(parsed['stations'])} stations)", file=sys.stderr)
        if data is None:
            sys.exit("None of the newest DMC documents is a water-level bulletin; keeping the previous data.")

    # Keep the raw text next to the JSON so layout problems can be diagnosed without the PDF.
    raw = Path(a.out).with_name("last_bulletin.txt")
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(text)

    if url:
        data["pdf"] = url
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    new = json.dumps(data, indent=1, ensure_ascii=False) + "\n"
    old = out.read_text() if out.exists() else ""
    # Only the bulletin itself decides whether anything changed.
    if old and json.loads(old).get("issued") == data["issued"] and json.loads(old).get("stations") == data["stations"]:
        print("No change")
        return
    out.write_text(new)
    print(f"Wrote {out}: {len(data['stations'])} stations, issued {data['issued']}")


if __name__ == "__main__":
    main()
