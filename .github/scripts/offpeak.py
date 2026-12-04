#!/usr/bin/env python3
"""DeepSeek billing-window gate.

DeepSeek bills every request at one of two rates: peak, or off-peak at half the peak
rate. The AI patch pipeline only starts a run inside an off-peak window, so a full run is
billed at the cheaper rate.

Nothing here is configured by hand. Every run re-reads the rule from DeepSeek's own
pricing page ("Peak hours are 01:00 - 04:00 and 06:00 - 10:00 UTC, Monday through Friday,
excluding Chinese public holidays") and the Chinese holiday calendar from the public
holiday-cn dataset, so a change on either side is picked up without editing this file.
The constants below are only the fallback for a runner that cannot reach the network.

Every time in this module is UTC. GitHub Actions cron is UTC as well, so the schedules in
.github/workflows/ai-patch-queue.yml line up with these windows with no conversion.

Optional overrides, for an emergency only (nothing has to be set):
  DEEPSEEK_PEAK_HOURS           "01:00-04:00,06:00-10:00"
  DEEPSEEK_CN_HOLIDAYS          "2026-02-17,2026-02-18"
  DEEPSEEK_MIN_RUNWAY_MINUTES   minutes of off-peak that must remain to start a run

Usage:
  python3 .github/scripts/offpeak.py check [--github-output]
  python3 .github/scripts/offpeak.py check --now 2026-12-05T01:30:00Z
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Last known rule, used only when the pricing page cannot be read.
FALLBACK_PEAK_HOURS = "01:00-04:00,06:00-10:00"
FALLBACK_FIRST_WEEKDAY = 0  # Monday
FALLBACK_LAST_WEEKDAY = 4  # Friday
DEFAULT_MIN_RUNWAY_MINUTES = 60

PRICING_URL = "https://api-docs.deepseek.com/quick_start/pricing.md"
PRICING_HTML_URL = "https://api-docs.deepseek.com/quick_start/pricing"
HOLIDAY_URL = "https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json"
HTTP_TIMEOUT_SECONDS = 8
# Longest gap between peaks is a holiday week, and the search is minute by minute.
LOOKAHEAD_MINUTES = 15 * 24 * 60

WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
PEAK_SENTENCE_RE = re.compile(r"peak hours are\s+(.{0,320})", re.IGNORECASE | re.DOTALL)
WINDOW_RE = re.compile(r"(\d{1,2}:\d{2})\s*[-\u2013\u2014]\s*(\d{1,2}:\d{2})")
DAY_RANGE_RE = re.compile(
    r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s*"
    r"(?:through|to|until(?:\s+and\s+including)?|[-\u2013\u2014])\s*"
    r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)",
    re.IGNORECASE,
)


def _log(message: str) -> None:
    print(message, flush=True)


def _minutes(value: str) -> int:
    hour, _, minute = value.strip().partition(":")
    return int(hour) * 60 + int(minute or 0)


def parse_windows(spec: str) -> list[tuple[int, int]]:
    windows: list[tuple[int, int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        start, _, end = part.partition("-")
        if not end:
            raise ValueError(f"not an HH:MM-HH:MM window: {part!r}")
        windows.append((_minutes(start), _minutes(end)))
    return windows


def parse_peak_rule(text: str) -> tuple[list[tuple[int, int]], int, int] | None:
    """Read the peak windows and weekday range out of DeepSeek's pricing page."""
    match = PEAK_SENTENCE_RE.search(re.sub(r"\s+", " ", text))
    if match is None:
        return None
    sentence = match.group(1)
    windows = [(_minutes(start), _minutes(end)) for start, end in WINDOW_RE.findall(sentence)]
    if not windows:
        return None
    first, last = FALLBACK_FIRST_WEEKDAY, FALLBACK_LAST_WEEKDAY
    day_range = DAY_RANGE_RE.search(sentence)
    if day_range:
        first = WEEKDAYS[day_range.group(1).lower()]
        last = WEEKDAYS[day_range.group(2).lower()]
    return windows, first, last


def parse_holiday_calendar(text: str) -> set[str]:
    """The off days in a holiday-cn year file (`days` entries with isOffDay)."""
    data = json.loads(text)
    days = data.get("days") if isinstance(data, dict) else None
    if not isinstance(days, list):
        raise ValueError("holiday calendar has no `days` list")
    dates = set()
    for day in days:
        if not isinstance(day, dict) or not day.get("isOffDay"):
            continue
        value = str(day.get("date", "")).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            dates.add(value)
    return dates


def _get(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "morphe-ai-patch/offpeak"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return response.read().decode("utf-8", errors="replace")


@dataclass
class Rule:
    windows: list[tuple[int, int]]
    first_weekday: int
    last_weekday: int
    holidays: set[str]
    source: str


_RULE: Rule | None = None


def _holidays(moment: datetime) -> tuple[set[str], str]:
    spec = os.environ.get("DEEPSEEK_CN_HOLIDAYS", "").strip()
    if spec:
        dates = set()
        for part in spec.replace(" ", ",").split(","):
            part = part.strip()
            if not part:
                continue
            datetime.strptime(part, "%Y-%m-%d")  # raise on a bad date
            dates.add(datetime.strptime(part, "%Y-%m-%d").date().isoformat())
        return dates, "DEEPSEEK_CN_HOLIDAYS override"

    template = os.environ.get("DEEPSEEK_HOLIDAY_URL", "").strip() or HOLIDAY_URL
    # December also loads next year's file, which may not exist yet.
    years = [moment.year] + ([moment.year + 1] if moment.month == 12 else [])
    dates: set[str] = set()
    loaded: list[int] = []
    for year in years:
        try:
            dates |= parse_holiday_calendar(_get(template.format(year=year)))
            loaded.append(year)
        except Exception as error:  # noqa: BLE001 - the rule still works without it
            _log(f"No Chinese holiday calendar for {year}: {error}")
    if not loaded:
        return set(), "no holiday calendar (weekdays only)"
    return dates, f"holiday-cn {','.join(str(year) for year in loaded)}"


def load_rule(moment: datetime | None = None, force: bool = False) -> Rule:
    """The current rule: read from DeepSeek, or the last known one if unreachable."""
    global _RULE
    if _RULE is not None and not force:
        return _RULE

    moment = moment or datetime.now(timezone.utc)
    windows: list[tuple[int, int]] | None = None
    first, last = FALLBACK_FIRST_WEEKDAY, FALLBACK_LAST_WEEKDAY
    source = "fallback"

    spec = os.environ.get("DEEPSEEK_PEAK_HOURS", "").strip()
    if spec:
        windows = parse_windows(spec)
        source = "DEEPSEEK_PEAK_HOURS override"
    else:
        custom = os.environ.get("DEEPSEEK_PRICING_URL", "").strip()
        urls = [custom] if custom else [PRICING_URL, PRICING_HTML_URL]
        for url in urls:
            try:
                parsed = parse_peak_rule(_get(url))
            except Exception as error:  # noqa: BLE001 - try the next source
                _log(f"::warning::Could not read the peak rule from {url}: {error}")
                continue
            if parsed is None:
                _log(f"::warning::{url} no longer states the peak hours in the expected form")
                continue
            windows, first, last = parsed
            source = f"live from {url.split('/')[-1]}"
            break

    if windows is None:
        windows = parse_windows(FALLBACK_PEAK_HOURS)
        source = "fallback (pricing page unreachable)"

    holidays, holiday_source = _holidays(moment)
    _RULE = Rule(
        windows=windows,
        first_weekday=first,
        last_weekday=last,
        holidays=holidays,
        source=f"{source}; {holiday_source}",
    )
    return _RULE


def _floor_minute(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(second=0, microsecond=0)


def is_peak(moment: datetime, rule: Rule | None = None) -> bool:
    """True when DeepSeek bills this UTC minute at the peak rate."""
    rule = rule or load_rule(moment)
    moment = moment.astimezone(timezone.utc)
    if not (rule.first_weekday <= moment.weekday() <= rule.last_weekday):
        return False
    if moment.date().isoformat() in rule.holidays:
        return False
    minute = moment.hour * 60 + moment.minute
    return any(start <= minute < end for start, end in rule.windows)


def _step_until(moment: datetime, predicate) -> datetime | None:
    probe = _floor_minute(moment)
    for _ in range(LOOKAHEAD_MINUTES):
        if predicate(probe):
            return probe
        probe += timedelta(minutes=1)
    return None


def peak_end(moment: datetime, rule: Rule | None = None) -> datetime:
    """The first off-peak minute at or after `moment`."""
    rule = rule or load_rule(moment)
    found = _step_until(moment, lambda probe: not is_peak(probe, rule))
    return found or _floor_minute(moment)


def peak_start(moment: datetime, rule: Rule | None = None) -> datetime:
    """The first peak minute at or after `moment`."""
    rule = rule or load_rule(moment)
    found = _step_until(moment, lambda probe: is_peak(probe, rule))
    return found or _floor_minute(moment) + timedelta(days=7)


def offpeak_minutes_left(moment: datetime, rule: Rule | None = None) -> int:
    """Minutes of off-peak remaining before the next peak, 0 while already in peak."""
    rule = rule or load_rule(moment)
    moment = _floor_minute(moment)
    if is_peak(moment, rule):
        return 0
    return max(0, int((peak_start(moment, rule) - moment).total_seconds() // 60))


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def min_runway() -> int:
    raw = os.environ.get("DEEPSEEK_MIN_RUNWAY_MINUTES", "").strip()
    if not raw:
        return DEFAULT_MIN_RUNWAY_MINUTES
    return max(0, int(raw))


@dataclass
class Decision:
    allowed: bool
    peak: bool
    now: datetime
    resume_at: datetime
    runway_minutes: int
    min_runway_minutes: int
    reason: str
    rule_source: str


def decide(moment: datetime | None = None) -> Decision:
    moment = _floor_minute(moment or datetime.now(timezone.utc))
    rule = load_rule(moment)
    runway = min_runway()

    if is_peak(moment, rule):
        return Decision(
            allowed=False,
            peak=True,
            now=moment,
            resume_at=peak_end(moment, rule),
            runway_minutes=0,
            min_runway_minutes=runway,
            reason="DeepSeek is billing peak rates right now",
            rule_source=rule.source,
        )

    left = offpeak_minutes_left(moment, rule)
    if left < runway:
        start = peak_start(moment, rule)
        return Decision(
            allowed=False,
            peak=False,
            now=moment,
            resume_at=peak_end(start, rule),
            runway_minutes=left,
            min_runway_minutes=runway,
            reason=(
                f"only {left} min of off-peak remain, and a new run needs "
                f"{runway} min before the next peak starts"
            ),
            rule_source=rule.source,
        )

    return Decision(
        allowed=True,
        peak=False,
        now=moment,
        resume_at=peak_start(moment, rule),
        runway_minutes=left,
        min_runway_minutes=runway,
        reason=f"off-peak for the next {left} min",
        rule_source=rule.source,
    )


def describe(decision: Decision) -> str:
    rate = "peak" if decision.peak else "off-peak"
    if decision.allowed:
        return (
            f"{_stamp(decision.now)}: {rate} — the agent may start; "
            f"the next peak begins {_stamp(decision.resume_at)}."
        )
    return (
        f"{_stamp(decision.now)}: {rate} — the agent is deferred ({decision.reason}); "
        f"the next off-peak window starts {_stamp(decision.resume_at)}."
    )


def write_outputs(decision: Decision) -> None:
    lines = {
        "offpeak": "true" if decision.allowed else "false",
        "peak": "true" if decision.peak else "false",
        "now_utc": decision.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "resume_at": decision.resume_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "resume_at_label": _stamp(decision.resume_at),
        "runway_minutes": decision.runway_minutes,
        "min_runway_minutes": decision.min_runway_minutes,
        "rule_source": decision.rule_source,
        "reason": decision.reason,
    }
    destination = os.environ.get("GITHUB_OUTPUT")
    if destination:
        with open(destination, "a", encoding="utf-8") as handle:
            for key, value in lines.items():
                handle.write(f"{key}={value}\n")
    else:
        for key, value in lines.items():
            print(f"[output] {key}={value}")


def write_summary(decision: Decision) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    body = [
        "### DeepSeek billing window",
        "",
        f"- Now: **{_stamp(decision.now)}**",
        f"- Window: **{'peak' if decision.peak else 'off-peak'}**",
        f"- Agent may start: **{'yes' if decision.allowed else 'no'}**",
        f"- Off-peak remaining: **{decision.runway_minutes} min** "
        f"(a start needs {decision.min_runway_minutes} min)",
        f"- Rule: `{decision.rule_source}`",
    ]
    if decision.allowed:
        body.append(f"- Next peak starts: **{_stamp(decision.resume_at)}**")
    else:
        body.append(f"- Next off-peak window: **{_stamp(decision.resume_at)}**")
        body.append(
            "- The request stays approved and unlabelled; the queue retries it at the "
            "next off-peak check."
        )
    with open(path, "a", encoding="utf-8", errors="replace") as handle:
        handle.write("\n".join(body) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="check", choices=["check"])
    parser.add_argument("--github-output", action="store_true")
    parser.add_argument("--now", default="", help="Override the clock, ISO 8601 UTC")
    args = parser.parse_args()

    moment = None
    if args.now:
        moment = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)

    decision = decide(moment)
    print(describe(decision), flush=True)
    print(f"rule: {decision.rule_source}", flush=True)
    if args.github_output:
        write_outputs(decision)
    write_summary(decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
