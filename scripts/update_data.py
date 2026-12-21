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
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data.json"
PATTERN = re.compile(r"(\d{1,2}(?:\s+\d{1,2}){5})\s*\+\s*(\d{1,2})")
# Transient upstream failures (e.g. hkmark6.net HTTP 522 on 2026-12-21
# ~02:06/03:00 HKT) should not turn the scheduled run red or touch
# data.json. Retry a few times; if the upstream is still down, keep
# the existing data.json and let the next scheduled run try again.
RETRY_DELAYS = (5, 15, 30)  # seconds between attempts; 4 attempts total


class UpstreamUnavailable(Exception):
    """Upstream returned 5xx / timed out after all retries."""


def fetch_html(url: str) -> str:
    last_error: Exception | None = None
    for attempt, delay in enumerate((0, *RETRY_DELAYS), 1):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(
            url, headers={"User-Agent": "mark6-public-updater/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code < 500:  # 4xx will not fix itself; fail loudly
                raise
            last_error = e
        except (urllib.error.URLError, TimeoutError) as e:
            last_error = e
        print(f"attempt {attempt} failed for {url}: {last_error}", file=sys.stderr)
    raise UpstreamUnavailable(f"{url}: {last_error}")


def fetch(year: int) -> list[dict]:
    url = f"https://www.hkmark6.net/en-US/history/{year}"
    html = fetch_html(url)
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
        except UpstreamUnavailable as e:
            # Upstream down after retries: keep existing data.json
            # untouched and exit cleanly; next scheduled run retries.
            # Parse/validation errors below still fail loudly.
            print(f"upstream unavailable, keeping existing data.json: {e}",
                  file=sys.stderr)
            return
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
