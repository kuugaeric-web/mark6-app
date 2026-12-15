#!/usr/bin/env python3
"""Fetch Mark Six history from hkmark6.net and rebuild data.json.

Runs in GitHub Actions on a schedule. Fetches the current and previous
year history pages, parses every "n n n n n n + extra" result in page
order (newest first), assigns sequential draw ids, validates, and
writes data.json only if the parsed data passes sanity checks.
"""
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data.json"
PATTERN = re.compile(r"(\d{1,2}(?:\s+\d{1,2}){5})\s*\+\s*(\d{1,2})")


def fetch(year: int) -> list[dict]:
    url = f"https://www.hkmark6.net/en-US/history/{year}"
    req = urllib.request.Request(url, headers={"User-Agent": "mark6-public-updater/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", "replace")
    # Strip tags so results split across elements still match.
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    found = []
    for m in PATTERN.finditer(text):
        nums = [int(x) for x in m.group(1).split()]
        extra = int(m.group(2))
        if len(set(nums + [extra])) != 7:
            continue
        if not all(1 <= x <= 49 for x in nums + [extra]):
            continue
        found.append((nums, extra))
    if not found:
        raise SystemExit(f"No draws parsed for {year} from {url}")
    # Page lists newest first; reverse to chronological and number them.
    draws = []
    for i, (nums, extra) in enumerate(reversed(found), 1):
        draws.append({
            "id": f"{str(year)[2:]}/{i:03d}",
            "year": year,
            "draw": i,
            "numbers": nums,
            "extra": extra,
        })
    return draws


def main() -> None:
    now = datetime.now(timezone.utc)
    years = [now.year - 1, now.year]
    draws: list[dict] = []
    for y in years:
        try:
            draws.extend(fetch(y))
        except Exception as e:  # previous year may not exist early on
            if y == now.year:
                raise
            print(f"skip {y}: {e}", file=sys.stderr)
    if len(draws) < 100:
        raise SystemExit(f"Only {len(draws)} draws parsed; refusing to overwrite")
    # Sanity: ids unique and chronological within each year.
    ids = [d["id"] for d in draws]
    if len(set(ids)) != len(ids):
        raise SystemExit("Duplicate draw ids parsed; refusing to overwrite")
    # Keep at most the latest 400 draws (plenty for 100-draw windows).
    draws = draws[-400:]
    data = {
        "updated_to": draws[-1]["id"],
        "source": "hkmark6.net history pages (compiled from HKJC announcements); HKJC prevails if different",
        "draws": draws,
    }
    new = json.dumps(data, ensure_ascii=False, indent=1)
    old = OUT.read_text() if OUT.exists() else ""
    if new == old:
        print(f"No change; latest {draws[-1]['id']}")
        return
    OUT.write_text(new)
    print(f"Updated to {draws[-1]['id']} ({len(draws)} draws)")


if __name__ == "__main__":
    main()
