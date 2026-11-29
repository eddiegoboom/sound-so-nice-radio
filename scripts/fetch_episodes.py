#!/usr/bin/env python3
"""Scrape the CFRU archive folder and write public/episodes.json.

Standard library only. Run by the GitHub Action on a schedule, or by hand:

    python scripts/fetch_episodes.py

The episode list is never lost: if the archive can't be read, the existing episodes.json keeps its
episodes and only records whether the archive's files still seem to be reachable ("up" or "down"),
which the site uses to show a maintenance notice. episodes.json is only rewritten when the episodes
or that status actually change, so repeated runs don't create noise.

Exit codes:
  0  archive read, list is current
  2  archive could not be read AND its files look unreachable (status "down"); old list kept
  3  archive listing could not be read but files still respond (status "up"); old list kept
  1  nothing usable at all (no archive and no existing list); nothing written
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ARCHIVE_URL = "https://archive.cfru.ca/show/name/Sound%20So%20Nice/"
OUT_FILE = Path(os.environ.get("EPISODES_OUT") or Path(__file__).resolve().parent.parent / "public" / "episodes.json")
ATTEMPTS = 3          # tries to read the folder listing
TIMEOUT = 20          # seconds per try
WAIT = (8, 16)        # pause before the 2nd and 3rd try

# e.g. "Sound So Nice-CFRU933.20261121.210000EST.mp3"
NAME_RE = re.compile(r"\.(\d{8})\.(\d{6})([A-Za-z]{2,5})\.mp3$", re.IGNORECASE)
# One listing row: link, size, modified date ("2026-Nov-21 22:00")
ROW_RE = re.compile(
    r'<tr><td><a href="([^"]+\.mp3)"[^>]*>.*?</a></td>'
    r"<td>\s*([^<]*?)\s*</td><td>\s*([^<]*?)\s*</td>",
    re.IGNORECASE | re.DOTALL,
)


def fetch(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": "SoundSoNiceSiteBuild/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_listing():
    """The folder page, retried a couple of times. Returns (text, None) or (None, last error)."""
    last = None
    for n in range(ATTEMPTS):
        try:
            return fetch(ARCHIVE_URL), None
        except Exception as exc:  # network error, HTTP error, timeout...
            last = exc
            print(f"WARN: attempt {n + 1}/{ATTEMPTS} reading {ARCHIVE_URL} failed: {exc}", file=sys.stderr)
            if n < ATTEMPTS - 1:
                time.sleep(WAIT[min(n, len(WAIT) - 1)])
    return None, last


def files_reachable(url):
    """True if an actual mp3 can be fetched (first byte only). Used when the folder listing fails."""
    for _ in range(2):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "SoundSoNiceSiteBuild/1.0", "Range": "bytes=0-0"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status in (200, 206):
                    return True
        except Exception as exc:
            print(f"WARN: probe of {url} failed: {exc}", file=sys.stderr)
            time.sleep(3)
    return False


def parse_modified(text):
    try:
        return datetime.strptime(text, "%Y-%b-%d %H:%M")
    except ValueError:
        return None


def parse_episodes(page):
    episodes = []
    seen_ids = set()
    for href, size, modified in ROW_RE.findall(page):
        filename = urllib.parse.unquote(html.unescape(href))
        if "/" in filename:
            continue
        m = NAME_RE.search(filename)
        if m:
            d, t, tz = m.group(1), m.group(2), m.group(3).upper()
            date = f"{d[0:4]}-{d[4:6]}-{d[6:8]}"
            hhmm = f"{t[0:2]}:{t[2:4]}"
        else:
            # Unexpected filename: fall back to the listing's modified time
            mod = parse_modified(modified)
            if not mod:
                print(f"WARN: skipping {filename!r} (no date found)", file=sys.stderr)
                continue
            print(f"WARN: {filename!r} has no date in its name; using modified time", file=sys.stderr)
            date, hhmm, tz = mod.strftime("%Y-%m-%d"), mod.strftime("%H:%M"), ""
        base_id = f"{date.replace('-', '')}-{hhmm.replace(':', '')}"
        ep_id, n = base_id, 2
        while ep_id in seen_ids:  # two files with the same date+time
            ep_id, n = f"{base_id}-{n}", n + 1
        seen_ids.add(ep_id)
        episodes.append(
            {
                "id": ep_id,
                "file": filename,
                "url": ARCHIVE_URL + urllib.parse.quote(filename),
                "date": date,
                "time": hhmm,
                "tz": tz,
                "size": size,
            }
        )
    episodes.sort(key=lambda e: (e["date"], e["time"], e["id"]), reverse=True)
    return episodes


def load_existing():
    try:
        return json.loads(OUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_if_changed(old, episodes, status):
    """Write episodes.json only if the episodes or the archive status differ from what is on disk."""
    old_eps = (old or {}).get("episodes")
    old_status = ((old or {}).get("archive") or {}).get("status")
    if old is not None and old_eps == episodes and old_status == status:
        print(f"No change ({len(episodes)} episodes, archive {status}); episodes.json left as is")
        return
    payload = {
        "generated": now_iso(),
        "source": ARCHIVE_URL,
        "archive": {"status": status, "since": now_iso() if status != old_status else ((old or {}).get("archive") or {}).get("since", now_iso())},
        "episodes": episodes,
    }
    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(episodes)} episodes to {OUT_FILE} (archive {status})")


def main():
    old = load_existing()
    page, err = fetch_listing()

    if page is not None:
        episodes = parse_episodes(page)
        if not episodes:
            print("ERROR: the archive page loaded but no episodes were found; keeping the existing list", file=sys.stderr)
            return 3 if old and old.get("episodes") else 1
        write_if_changed(old, episodes, "up")
        return 0

    print(f"ERROR: could not read {ARCHIVE_URL}: {err}", file=sys.stderr)
    known = (old or {}).get("episodes") or []
    if not known:
        return 1  # nothing to fall back on

    # Keep every episode we already know about. Just record whether the files themselves still respond.
    up = files_reachable(known[0]["url"])
    write_if_changed(old, known, "up" if up else "down")
    return 3 if up else 2


if __name__ == "__main__":
    sys.exit(main())
