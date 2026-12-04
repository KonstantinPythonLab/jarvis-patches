#!/usr/bin/env python3
"""Start the AI patch agent for the highest-voted request that has not run yet.

`.github/scripts/requests_sync.py` rewrites `requests-ranking.md` on every board update,
the open requests highest votes first. This reads that ranking and starts `ai-patch.yml`
for the first request whose issue does not carry `ai-patch-ran`; the gate adds that label
when it approves the run, so every app runs once, in vote order. A request that was
already run loses position without running twice, and while a run is queued or in progress
nothing new starts. Maintainer `approve` runs are untouched and mark their request as ran
too, so the queue skips that app.

Usage:
  python3 .github/scripts/ai_patch_queue.py [--ranking PATH] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

WORKFLOW = "ai-patch.yml"
RANKING = "requests-ranking.md"
RUN_LABEL = "ai-patch-ran"
# `completed` is the only idle run status.
ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}
RANKING_START = "<!-- AI_PATCH_RANKING_START -->"
RANKING_END = "<!-- AI_PATCH_RANKING_END -->"
# One row of the ranking table, `| # | App | Package | Votes | Issue | AI patch |`.
ROW_RE = re.compile(
    r"^\|\s*\d+\s*\|.*?\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*#(\d+)\s*\|\s*(.*?)\s*\|\s*$"
)
# A request with any of these labels has had its run, or does not need one.
DONE_LABELS = {RUN_LABEL, "ai-patch-worked", "request-retired"}

REPO = os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO") or ""

# App names are not ASCII (for example "UOSOŚ"). GitHub runners are UTF-8, but a local
# Windows shell defaults to cp1252, where printing one would abort the queue.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def log(message: str) -> None:
    print(message, flush=True)


def summary(message: str) -> None:
    """Add a line to the job summary when Actions asks for one."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(message + "\n")
    except OSError:
        pass


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["gh", *args], text=True, encoding="utf-8", capture_output=True
    )
    if check and result.returncode != 0:
        raise SystemExit(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def active_runs() -> list[dict]:
    """The AI patch runs that are queued or running right now."""
    result = gh(
        "run",
        "list",
        "--workflow",
        WORKFLOW,
        "--limit",
        "20",
        "--json",
        "status,databaseId",
    )
    return [
        run for run in json.loads(result.stdout or "[]") if run.get("status") in ACTIVE
    ]


def read_ranking(path: Path) -> list[dict]:
    """The ranking rows in file order, highest votes first."""
    if not path.is_file():
        raise SystemExit(f"{path} is missing; the requests sync writes it")
    text = path.read_text(encoding="utf-8")
    start = text.find(RANKING_START)
    end = text.find(RANKING_END, start + 1)
    if start < 0 or end < 0:
        raise SystemExit(f"{path} has no ranking markers; the requests sync writes them")
    rows = []
    for line in text[start:end].splitlines():
        match = ROW_RE.match(line)
        if match is None:
            continue
        rows.append(
            {
                "package": match.group(1),
                "votes": int(match.group(2)),
                "number": int(match.group(3)),
                "state": match.group(4).strip().lower(),
            }
        )
    return rows


def still_needed(number: int) -> bool:
    """True when the request's issue is still open and has not run."""
    result = gh("api", f"repos/{REPO}/issues/{number}", check=False)
    if result.returncode != 0:
        # An issue deleted by hand never needs a run.
        return False
    issue = json.loads(result.stdout)
    labels = {label.get("name", "") for label in issue.get("labels") or []}
    return issue.get("state") == "open" and not (labels & DONE_LABELS)


def start(number: int) -> None:
    """Dispatch the AI patch workflow; its gate marks the request as run."""
    gh(
        "workflow",
        "run",
        WORKFLOW,
        "--ref",
        "dev",
        "-f",
        f"issue_number={number}",
        "-f",
        "approved=true",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ranking", default=RANKING)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    runs = active_runs()
    if runs:
        log(f"An AI patch run is already {runs[0]['status']}; nothing new is queued.")
        summary("An AI patch run is active; the queue waits for it to finish.")
        return 0

    rows = read_ranking(Path(args.ranking))
    if not rows:
        log(f"{args.ranking} lists no open requests; nothing to queue.")
        summary("No open requests are ranked; nothing to queue.")
        return 0

    for position, row in enumerate(rows, start=1):
        if row["state"] == "ran":
            log(f"skip rank {position} (#{row['number']}): already ran")
            continue
        if not still_needed(row["number"]):
            log(f"skip rank {position} (#{row['number']}): closed or already ran")
            continue
        message = (
            f"rank {position}: {row['package']} (#{row['number']}, "
            f"{row['votes']} votes)"
        )
        if args.dry_run:
            log(f"would start {message}")
            return 0
        log(f"start {message}")
        start(row["number"])
        summary(
            f"Started the AI patch agent for {row['package']} "
            f"(#{row['number']}, {row['votes']} votes)."
        )
        return 0

    log("Every ranked request has already had an agent run.")
    summary("Every ranked request has already had an agent run; nothing to queue.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
