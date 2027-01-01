#!/usr/bin/env python3
"""Rebuild data.json: history numbers + HKJC official prize data.

History (current + previous year numbers) comes from hkmark6.net
because HKJC's public GraphQL only exposes recent draws. The latest
50 draws are then overlaid with HKJC official data (bet.hkjc.com's
own GraphQL endpoint info.cld.hkjc.com/graphql/base/, operation
marksixResult): draw date, totalInvestment, and per-division
dividend / winningUnit. Official numbers prevail on any mismatch.
If HKJC is unreachable, history is still written without the overlay
(prize fields keep whatever the previous data.json had for that id).
"""
import gzip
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



HKJC_GRAPHQL = "https://info.cld.hkjc.com/graphql/base/"
# Query document must match bet.hkjc.com's bundle verbatim: the endpoint
# allowlists operations and silently returns null for altered documents.
# Re-capture from bet.hkjc.com/static/js/main.*.js (search
# lotteryDrawsFragment) if HKJC changes the shape.
HKJC_QUERY = """
        fragment lotteryDrawsFragment on LotteryDraw {
    id
    year
    no
    openDate
    closeDate
    drawDate
    status
    snowballCode
    snowballName_en
    snowballName_ch
    lotteryPool {
      sell
      status
      totalInvestment
      jackpot
      unitBet
      estimatedPrize
      derivedFirstPrizeDiv
      lotteryPrizes {
        type
        winningUnit
        dividend
      }
    }
    drawResult {
      drawnNo
      xDrawnNo
    }
  }
        query marksixResult($lastNDraw: Int, $startDate: String, $endDate: String, $drawType: LotteryDrawType) {
            lotteryDraws(lastNDraw: $lastNDraw, startDate: $startDate, endDate: $endDate, drawType: $drawType) {
              ...lotteryDrawsFragment
            }
        }
    """


def fetch_hkjc_official(last_n: int = 50) -> dict[str, dict]:
    """Latest draws from HKJC official GraphQL, keyed by draw id.

    Returns {id: {date,totalInvestment,prizes,numbers,extra}}.
    winningUnit in the API is in tenths (5 means 0.5 unit).
    """
    payload = json.dumps({
        "query": HKJC_QUERY,
        "variables": {"lastNDraw": last_n},
        "operationName": "marksixResult",
    }).encode()
    last_error: Exception | None = None
    for attempt, delay in enumerate((0, *RETRY_DELAYS), 1):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(HKJC_GRAPHQL, data=payload, headers={
            "Content-Type": "application/json",
            "Origin": "https://bet.hkjc.com",
            "Referer": "https://bet.hkjc.com/en/marksix",
            "User-Agent": "Mozilla/5.0 mark6-public-updater/1.0",
            "Accept-Encoding": "gzip",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            body = json.loads(raw.decode("utf-8"))
            draws = (body.get("data") or {}).get("lotteryDraws")
            if not draws:
                raise ValueError(f"HKJC returned no draws: {str(body)[:200]}")
            out = {}
            for d in draws:
                if d.get("status") != "Result" or not d.get("drawResult"):
                    continue
                pool = d.get("lotteryPool") or {}
                prizes = [{
                    "type": int(p["type"]),
                    "dividend": int(p["dividend"] or 0),
                    "winningUnit": (p.get("winningUnit") or 0) / 10,
                } for p in pool.get("lotteryPrizes") or []]
                draw_id = f"{str(d['year'])[2:]}/{int(d['no']):03d}"
                out[draw_id] = {
                    "date": str(d.get("drawDate") or "")[:10],
                    "totalInvestment": int(pool.get("totalInvestment") or 0),
                    "prizes": prizes,
                    "numbers": [int(x) for x in d["drawResult"]["drawnNo"]],
                    "extra": int(d["drawResult"]["xDrawnNo"]),
                }
            if not out:
                raise ValueError("HKJC returned no completed draws")
            return out
        except Exception as e:  # retry transient + shape errors alike
            last_error = e
            print(f"HKJC attempt {attempt} failed: {e}", file=sys.stderr)
    raise UpstreamUnavailable(f"HKJC official: {last_error}")


# Upcoming draw: bet.hkjc.com's marksixDraw operation (no arguments)
# returns the latest completed draw plus the next Defined/StartSell
# draw. Verified 2026-12-21: 26/135, closeDate 2026-12-22T21:15+08:00,
# derivedFirstPrizeDiv 9000000 (estimatedPrize itself was empty).
HKJC_NEXT_QUERY = HKJC_QUERY.split("query marksixResult")[0] + """
        query marksixDraw {
            timeOffset {
                m6
                ts
            }
            lotteryDraws {
                ...lotteryDrawsFragment
            }
        }
    """


def fetch_hkjc_next() -> dict | None:
    """Next upcoming draw from HKJC official GraphQL, or None.

    Returns {id,date,closeDate,estimatedFirstPrize,jackpot,
    totalInvestment,status}. estimatedFirstPrize uses
    derivedFirstPrizeDiv (the figure HKJC shows as estimated first
    prize), falling back to estimatedPrize.
    """
    payload = json.dumps({
        "query": HKJC_NEXT_QUERY,
        "variables": {},
        "operationName": "marksixDraw",
    }).encode()
    last_error: Exception | None = None
    for attempt, delay in enumerate((0, *RETRY_DELAYS), 1):
        if delay:
            time.sleep(delay)
        req = urllib.request.Request(HKJC_GRAPHQL, data=payload, headers={
            "Content-Type": "application/json",
            "Origin": "https://bet.hkjc.com",
            "Referer": "https://bet.hkjc.com/en/marksix",
            "User-Agent": "Mozilla/5.0 mark6-public-updater/1.0",
            "Accept-Encoding": "gzip",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            body = json.loads(raw.decode("utf-8"))
            draws = (body.get("data") or {}).get("lotteryDraws")
            if not draws:
                raise ValueError(f"HKJC returned no draws: {str(body)[:200]}")
            upcoming = [d for d in draws if d.get("status") != "Result"
                        and (d.get("lotteryPool") or {}).get("sell")]
            if not upcoming:
                return None
            d = sorted(upcoming, key=lambda x: x.get("closeDate") or "")[0]
            pool = d.get("lotteryPool") or {}
            est = pool.get("derivedFirstPrizeDiv") or pool.get("estimatedPrize") or 0
            return {
                "id": f"{str(d['year'])[2:]}/{int(d['no']):03d}",
                "date": str(d.get("drawDate") or "")[:10],
                "closeDate": str(d.get("closeDate") or ""),
                "estimatedFirstPrize": int(est or 0),
                "jackpot": int(pool.get("jackpot") or 0),
                "totalInvestment": int(pool.get("totalInvestment") or 0),
                "status": d.get("status"),
            }
        except Exception as e:
            last_error = e
            print(f"HKJC next attempt {attempt} failed: {e}", file=sys.stderr)
    raise UpstreamUnavailable(f"HKJC next draw: {last_error}")


def main() -> None:
    now = datetime.now(timezone.utc)
    # Three years so the turn of the year does not drop a whole year
    # of history before the new year's page/results exist (2027-01-01
    # test with [2026, 2027] shrank 272 draws to 148).
    years = [now.year - 2, now.year - 1, now.year]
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
            # Current-year history page may not exist yet early in the
            # year (hkmark6.net 2027 page 404 on 2027-01-01, before
            # 27/001). Treat 404 as "no draws yet this year" and rely
            # on previous-year history + HKJC official overlay, which
            # appends new-year results once drawn. Other errors in
            # the current year still fail loudly.
            if y == now.year and not (
                    isinstance(e, urllib.error.HTTPError) and e.code == 404):
                raise
            print(f"skip {y}: {e}", file=sys.stderr)
    if len(draws) < 100:
        raise SystemExit(f"Only {len(draws)} draws parsed; refusing to overwrite")
    # Sanity: ids unique and chronological within each year.
    ids = [d["id"] for d in draws]
    if len(set(ids)) != len(ids):
        raise SystemExit("Duplicate draw ids parsed; refusing to overwrite")
    # Overlay HKJC official date / totalInvestment / prizes on recent
    # draws. Carry forward previously fetched official fields so a
    # transient HKJC outage does not blank prizes already published.
    previous = {}
    previous_next = None
    if OUT.exists():
        try:
            old_data = json.loads(OUT.read_text())
            previous = {d["id"]: d for d in old_data["draws"]}
            previous_next = old_data.get("next_draw")
        except Exception:
            previous = {}
    for d in draws:
        old = previous.get(d["id"]) or {}
        for field in ("date", "totalInvestment", "prizes"):
            if field in old:
                d[field] = old[field]
    try:
        official = fetch_hkjc_official(50)
    except UpstreamUnavailable as e:
        print(f"HKJC official unavailable, history only: {e}", file=sys.stderr)
        official = {}
    by_id = {d["id"]: d for d in draws}
    for draw_id, info in official.items():
        if draw_id in by_id:
            by_id[draw_id].update(info)  # official numbers prevail
        else:  # newer than history source: append from official alone
            year, no = draw_id.split("/")
            draws.append({"id": draw_id, "year": 2000 + int(year),
                          "draw": int(no), **info})
    draws.sort(key=lambda d: (d["year"], d["draw"]))
    # Guard against the history source listing the upcoming draw
    # before it is drawn (2026-12-26: hkmark6.net carried 26/137
    # repeating 26/136's numbers, and sequential numbering turned
    # that placeholder into a fake result, also wiping next_draw).
    # A draw is only a result once HKJC official confirms it with
    # status Result: never publish draws beyond the latest official
    # result. If HKJC is unreachable, drop trailing placeholder
    # draws that have no date/prizes and repeat the previous draw.
    if official:
        latest_official = max(
            (2000 + int(i.split("/")[0]), int(i.split("/")[1]))
            for i in official)
        kept = [d for d in draws
                if (d["year"], d["draw"]) <= latest_official]
        if len(kept) != len(draws):
            print(f"dropped unconfirmed future draw(s) beyond "
                  f"official latest: "
                  f"{[d['id'] for d in draws[len(kept):]]}",
                  file=sys.stderr)
        draws = kept
    else:
        while len(draws) >= 2:
            last, prev = draws[-1], draws[-2]
            if (not last.get("date") and not last.get("prizes")
                    and last["numbers"] == prev["numbers"]
                    and last["extra"] == prev["extra"]):
                print(f"dropped placeholder draw {last['id']} "
                      f"(repeats {prev['id']}, no date/prizes)",
                      file=sys.stderr)
                draws.pop()
            else:
                break
    # Next draw countdown data (official). On transient failure keep
    # the previous next_draw only while its close time is still ahead;
    # never publish a stale countdown or invented figures.
    try:
        next_draw = fetch_hkjc_next()
    except UpstreamUnavailable as e:
        print(f"HKJC next draw unavailable: {e}", file=sys.stderr)
        next_draw = None
    if not next_draw:
        # HKJC may return no sellable upcoming draw between draws
        # (status Defined, sell=false) or be transiently down.
        # Keep the previously published next draw while it is still
        # ahead, instead of blanking the homepage countdown.
        next_draw = previous_next
        if next_draw and (next_draw.get("closeDate") or "") <= datetime.now().astimezone().isoformat():
            next_draw = None
    if next_draw and next_draw["id"] <= draws[-1]["id"]:
        next_draw = None
    # Keep at most the latest 400 draws (plenty for 100-draw windows).
    draws = draws[-400:]
    data = {
        "updated_to": draws[-1]["id"],
        "source": "HKJC official GraphQL (info.cld.hkjc.com, marksixResult) for latest 50 draws date/totalInvestment/prizes and marksixDraw for next_draw; hkmark6.net history pages for older numbers; HKJC prevails if different",
        "next_draw": next_draw,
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
