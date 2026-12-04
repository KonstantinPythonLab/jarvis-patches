#!/usr/bin/env python3
"""Mirror the Morphe community request board into GitHub issues.

New requests come from the full board API
(https://morphe-patches.software/api/requests), which has every request and its
creation time. The RSS feed (requests.xml) is capped at the 50 most recent items, so
it is used only for update events: the patch text, the last-activity date and the
request link. Every request becomes one issue labelled `request-feed`; later runs
find the issue through the `<!-- morphe-request: request-N -->` marker and update it
instead of opening a duplicate.

The API also says which apps the board has rejected out of hand (its `closed` list),
which requests carry a paid bounty (`paid`), and whose patch solved a request
(`solvedBy`). Rejected and already solved requests never get an issue; a tracked
issue for any of those is closed with the board's reason, and bounties get the
`bounty` label.

The feed also publishes completion events as `request-N-done` ("Has patches now: App"):
they close the tracked issue in the same way a solved request does, which matters
because the API can keep such a request at `status: open` long after it was patched.
The API's `doneAt` carries the same signal without the feed, so it closes the issue too.

New issues only cover requests the site itself shows: app requests need 5 votes (10
when paid) and an app the patch catalogue does not already cover, patch requests need
3 votes and must not be one the site already considers answered (a patch that covers
that category, or a `latest-version` request for an app whose version is unknown or
was updated in the last 90 days). Tracked issues keep updating whatever their votes do.

The feed is optional: when it is unreachable or its XML is malformed the run warns and
continues from the API, and a malformed API entry is skipped instead of failing the run.

An issue created here is inert: `.github/workflows/ai-patch.yml` only starts the
patch agent after a maintainer comments `approve` (optionally `approve <url>`).

Nothing is capped: every untracked request becomes an issue in the same run, so the first
sync creates the whole backlog. The API keeps every request, so anything missed is picked
up by the next run.

The run also rewrites requests-ranking.md, the open requests sorted by votes, which
.github/workflows/ai-patch-queue.yml reads to pick the next app to patch.

Usage:
  python3 .github/scripts/requests_sync.py [--dry-run] [--feed URL]
      [--existing-file PATH] [--no-api] [--close-exists] [--ranking PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

FEED_URL = "https://morphe-patches.software/requests.xml"
API_URL = "https://morphe-patches.software/api/requests"
CATALOG_URL = "https://morphe-patches.software/data/apps.json"
LABEL = "request-feed"
BOUNTY_LABEL = "bounty"
# Closing a mirrored issue with this label retires the request: no new issue is opened for it.
RETIRED_LABEL = "request-retired"
# A request gets this label when an AI patch run is approved for it. The ranking reports
# it so the queue moves down the vote order instead of running an app twice.
RUN_LABEL = "ai-patch-ran"
RANKING_PATH = "requests-ranking.md"
RANKING_START = "<!-- AI_PATCH_RANKING_START -->"
RANKING_END = "<!-- AI_PATCH_RANKING_END -->"
RANKING_HEADER = """# Community request ranking

Every open request mirrored from
[morphe-patches.software](https://morphe-patches.software/requests), highest votes
first. `.github/workflows/requests-sync.yml` regenerates this file on every board update,
and `.github/workflows/ai-patch-queue.yml` starts the AI patch agent for the
highest-voted request that has not run yet. A request is marked `ran` as soon as a run is
approved for it, so an app runs once even when it loses votes afterwards: the queue skips
it and moves down the list, and it starts nothing while an agent run is active.
"""

# The board's own thresholds (window.REQUEST_RULES on the requests page).
MIN_APP_VOTES = 5
MIN_PAID_APP_VOTES = 10
MIN_PATCH_VOTES = 3

# A patch title matching one of these already answers the request's category.
COVERED_BY = {
    "remove-ads": r"^(hide|remove|block)\b.*\bads$",
    "premium": r"unlock",
    "unlimited-currency": (
        r"\b(unlimited|infinite)\b.*"
        r"\b(coins?|gems?|currency|money|cash|gold|diamonds?|resources)\b"
    ),
    "free-purchases": r"\bfree\b.*\b(in-?app purchases?|iap|store|shop|purchases?)\b",
    "read-receipts": r"\b(read receipts?|typing indicator|typing status|seen status)\b",
    "clean-links": r"\b(sanitiz|clean|strip)\w*\b.*\b(links?|urls?)\b",
    "hide-sponsored": r"\b(hide|remove|block)\b.*\b(sponsored|promoted)\b",
}

# 90 days, the window the site treats as a current release (7776e6 ms).
VERSION_MAX_AGE_MS = 7776 * 1000 * 1000
USER_AGENT = "MorphePatchesRequestsSync/1.0 (+https://github.com/jarvismorphe/jarvis-patches)"

MARKER_RE = re.compile(r"<!--\s*morphe-request:\s*(request-\d+)\s*-->" )
# Request ids folded into an open issue for the same package instead of getting their own issue.
MERGED_RE = re.compile(r"<!--\s*morphe-also:\s*(request-\d+)\s*-->" )
STATE_RE = re.compile(r"<!--\s*morphe-request-state:.*?-->")
SUMMARY_RE = re.compile(
    r"<!--\s*morphe-request-summary\s*-->.*?<!--\s*/morphe-request-summary\s*-->",
    re.DOTALL,
)

# Why the board refuses an app outright; `closed[].reason` is one of these slugs.
REJECT_REASON_TEXT = {
    "server": "the feature it needs lives on the vendor's server",
    "protection": "its protection is outside what a patch can cover",
}

# The board API replaces the RSS title with a category slug for patch requests. The feed
# carries the exact wording and wins whenever it has the request; this is the fallback for
# requests that only the API has.
CATEGORY_TEXT = {
    "background": "Background play",
    "theme": "Themes and colours",
    "premium": "Unlock premium features",
    "remove-ads": "Remove ads",
    "download": "Enable downloads",
    "latest-version": "Support the latest version",
    "hide-upsells": "Hide premium upsells",
    "hide-ai": "Hide AI features",
    "privacy": "Improve privacy",
    "no-updates": "Disable update checks",
}


# App names are not ASCII (for example "UOSOŚ"). GitHub runners are UTF-8, but a local
# Windows shell defaults to cp1252, where printing one would abort the sync.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    """Workflow warning annotation; annotations have to stay on one line."""
    log("::warning::" + " ".join(str(message).split()))


def fetch(url: str, timeout: int = 60) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def node_text(item: ET.Element, tag: str) -> str:
    found = item.find(tag)
    return (found.text or "").strip() if found is not None else ""


def parse_item(item: ET.Element) -> dict | None:
    guid = node_text(item, "guid")
    match = re.fullmatch(r"request-(\d+)(-done)?", guid)
    if not match:
        warn(f"Ignoring feed item with unexpected guid: {guid!r}")
        return None
    done = bool(match.group(2))

    title = node_text(item, "title")
    link = node_text(item, "link")
    description = node_text(item, "description")

    try:
        updated = parsedate_to_datetime(node_text(item, "pubDate"))
    except (TypeError, ValueError, OverflowError):
        updated = None
    if updated is not None and updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    if updated is not None:
        updated = updated.astimezone(timezone.utc)

    package = ""
    votes = 0
    description_match = re.match(
        r"^\s*([A-Za-z][A-Za-z0-9_.]*)\s*[\u00b7\u2022]\s*(\d+)\s+votes?",
        description,
    )
    if description_match:
        package = description_match.group(1)
        votes = int(description_match.group(2))
    else:
        votes_match = re.search(r"(\d+)\s+votes?", description)
        if votes_match:
            votes = int(votes_match.group(1))
    if not package:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        package = (query.get("app") or [""])[0].strip()

    kind = "request"
    app = title
    request_text = title
    patched_by = ""
    if done:
        done_match = re.match(r"^Has patches now:\s*(.+)$", title, re.IGNORECASE)
        by_match = re.search(r"patched by\s+(.+)$", description, re.IGNORECASE)
        kind = "done"
        app = done_match.group(1).strip() if done_match else app
        request_text = ""
        patched_by = by_match.group(1).strip() if by_match else ""
    patch_match = None if done else re.match(r"^Patch request:\s*(.+)$", title, re.IGNORECASE)
    if patch_match:
        rest = patch_match.group(1).strip()
        kind = "patch"
        if " for " in rest:
            request_text, app = rest.rsplit(" for ", 1)
            request_text = request_text.strip()
            app = app.strip()
        else:
            request_text = rest
    elif not done:
        app_match = re.match(r"^App request:\s*(.+)$", title, re.IGNORECASE)
        if app_match:
            kind = "app"
            app = app_match.group(1).strip()
            request_text = f"Add support for {app}."

    return {
        "guid": f"request-{match.group(1)}",
        "id": int(match.group(1)),
        "done": done,
        "patched_by": patched_by,
        "title": title,
        "link": link,
        "package": package,
        "votes": votes,
        "kind": kind,
        "app": app,
        "request_text": request_text,
        "updated": updated,
        "updated_iso": (
            updated.strftime("%Y-%m-%dT%H:%M:%SZ") if updated is not None else ""
        ),
    }


def parse_feed(data: bytes) -> list[dict]:
    root = ET.fromstring(data)
    items = []
    for item in root.iter("item"):
        parsed = parse_item(item)
        if parsed is not None:
            items.append(parsed)
    return items


def load_feed(url: str) -> list[dict]:
    """Fetch and parse update events, treating the feed as optional."""
    try:
        return parse_feed(fetch(url))
    except ET.ParseError as error:
        warn(f"Could not parse {url} as RSS; continuing with the board API: {error}")
    except Exception as error:  # noqa: BLE001 - the API can still run without the feed
        warn(f"Could not read {url}; continuing with the board API: {error}")
    return []


def kind_label(item: dict) -> str:
    return {"app": "App request", "patch": "Patch request"}.get(
        item["kind"], "Request"
    )


def issue_title(item: dict) -> str:
    """The app name then the package, such as `Poweramp (com.maxmpz.audioplayer)`."""
    app = (item.get("app") or "").strip() or "Unknown app"
    package = (item.get("package") or "").strip()
    title = f"{app} ({package})" if package else app
    return title if len(title) <= 240 else title[:237].rstrip() + "..."


def state_line(item: dict) -> str:
    return (
        f"<!-- morphe-request-state: pubdate={item['updated_iso']} "
        f"votes={item['votes']} -->"
    )


def table_cell(value: str) -> str:
    return str(value).replace("|", "\\|")


def utc_label(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value is not None else "unknown"


def solved_by_text(entries: list[dict]) -> str:
    """Render the board's `solvedBy` list as one table cell."""
    parts = []
    for entry in entries:
        author = table_cell(entry["author"])
        if entry["url"]:
            author += f" ([{table_cell(entry['repo'])}]({entry['url']}))"
        if entry["patches"]:
            author += f" \u2014 {table_cell(', '.join(entry['patches']))}"
        parts.append(author)
    return "; ".join(parts)


def summary_block(item: dict) -> str:
    rows = [
        ("Type", kind_label(item)),
        ("App", f"{table_cell(item['app'])} (`{table_cell(item['package'])}`)"),
        ("Votes", str(item["votes"])),
    ]
    if item.get("status"):
        rows.append(
            (
                "Board status",
                "patch exists" if item["status"] == "exists" else item["status"],
            )
        )
    if item.get("paid"):
        rows.append(("Bounty", "the board records a paid bounty for this request"))
    if item.get("solved_by"):
        rows.append(("Solved by", solved_by_text(item["solved_by"])))
    if item.get("created") is not None:
        rows.append(("Created", utc_label(item["created"])))
    rows.append(("Last activity", utc_label(item.get("updated"))))
    rows.append(("Source", f"[{item['id']}]({item['link']})"))
    body = "\n".join(f"| {name} | {value} |" for name, value in rows)
    return f"""<!-- morphe-request-summary -->
| | |
| --- | --- |
{body}
<!-- /morphe-request-summary -->"""


def clean_request_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    text = text.replace("<!--", "&lt;!--")
    # Keep request text from creating a new issue-form section.
    return re.sub(r"(?m)^(#{1,6})\s", r"\\\1 ", text)


def render_body(item: dict) -> str:
    return f"""<!-- morphe-request: {item['guid']} -->
{state_line(item)}

## Community request {item['id']}

{summary_block(item)}
### App file download URL
_No response_

### App version (optional)
_No response_

### What should the patch do?
{clean_request_text(item['request_text'])}
"""


def update_body(body: str, item: dict) -> str:
    """Refresh the machine state and visible summary, leaving the form fields alone."""
    updated = STATE_RE.sub(lambda _: state_line(item), body, count=1)
    updated = SUMMARY_RE.sub(lambda _: summary_block(item), updated, count=1)
    return updated


def category_text(category: str, app: str) -> str:
    if not category:
        return f"Add support for {app}."
    return CATEGORY_TEXT.get(category, f"Category: {category.replace('-', ' ')}.")


def solved_by_entries(value: object) -> list[dict]:
    """Normalise `solvedBy` ([[author, "github=owner/repo", [patch titles]], ...])."""
    entries: list[dict] = []
    if not isinstance(value, list):
        return entries
    for entry in value:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        author = str(entry[0] or "").strip()
        source = str(entry[1] or "").strip()
        titles = entry[2] if len(entry) > 2 and isinstance(entry[2], list) else []
        patches = [str(title).strip() for title in titles if str(title).strip()]
        repo = source.split("=", 1)[1].strip() if "=" in source else source
        entries.append(
            {
                "author": author or repo or "unknown",
                "repo": repo,
                "url": f"https://github.com/{repo}" if "/" in repo else "",
                "patches": patches,
            }
        )
    return entries


def patch_catalogue() -> dict[str, dict]:
    """The site's patched apps, from its /data/apps.json catalogue, keyed by package."""
    try:
        data = json.loads(fetch(CATALOG_URL).decode("utf-8"))
    except Exception as error:  # noqa: BLE001 - the mirror can still run without it
        warn(f"Could not read {CATALOG_URL}; treating no app as patched: {error}")
        return {}
    if isinstance(data, dict):
        return {
            str(package): entry if isinstance(entry, dict) else {}
            for package, entry in data.items()
        }
    if isinstance(data, list):
        return {
            str(entry["pkg"]): entry
            for entry in data
            if isinstance(entry, dict) and entry.get("pkg")
        }
    warn(f"{CATALOG_URL} did not return a package map; treating no app as patched.")
    return {}


def recent_version(info: dict) -> bool:
    """The catalogue knows a release of this app from the last 90 days."""
    if info.get("a"):
        return True
    version = info.get("v")
    if isinstance(version, bool) or not isinstance(version, (int, float)):
        return False
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    return now_ms - version < VERSION_MAX_AGE_MS


def patch_request_block(item: dict, catalogue: dict[str, dict]) -> str | None:
    """Why the board hides this patch request, or None when it lists it."""
    info = catalogue.get(item["package"]) or {}
    if item["category"] == "latest-version":
        if recent_version(info):
            return "the app shipped a version in the last 90 days"
        if isinstance(info.get("v"), bool) or not isinstance(info.get("v"), (int, float)):
            return "the app's version is unknown"
        return None
    pattern = COVERED_BY.get(item["category"])
    if pattern:
        titles = [str(title).strip() for title in info.get("p") or []]
        if any(re.search(pattern, title, re.IGNORECASE) for title in titles):
            return "an existing patch already covers this category"
    return None


def site_visible(item: dict, catalogue: dict[str, dict]) -> bool:
    """True when the board would list this request for a visitor.

    The site's apps tab hides requests under the vote floor and any app the catalogue
    already patches; its patches tab applies the vote floor and its category rules, but
    not the app check, because adding a patch to an app that already has one is exactly
    what those requests ask for.
    """
    if item.get("kind") == "patch":
        return (
            item["votes"] >= MIN_PATCH_VOTES
            and patch_request_block(item, catalogue) is None
        )
    if item["package"] in catalogue:
        return False
    floor = MIN_PAID_APP_VOTES if item.get("paid") else MIN_APP_VOTES
    return item["votes"] >= floor


def api_timestamp(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_api_request(request: object) -> dict | None:
    """Turn one board API entry into a sync item, or None when it is unusable."""
    if not isinstance(request, dict):
        warn(f"Skipping board API entry that is not an object: {request!r:.120}")
        return None
    try:
        request_id = int(request["id"])
        app = str(request.get("name") or "").strip()
        package = str(request.get("pkg") or "").strip()
        votes = int(request.get("votes") or 0)
    except (KeyError, TypeError, ValueError):
        warn(f"Skipping malformed board API entry: {request!r:.120}")
        return None
    if not package or not app:
        warn(f"Skipping board API entry {request_id} without an app or package.")
        return None

    created = api_timestamp(request.get("created"))
    category = str(request.get("category") or "").strip()
    guid = f"request-{request_id}"
    return {
        "guid": guid,
        "id": request_id,
        "app": app,
        "package": package,
        "votes": votes,
        "created": created,
        "category": category,
        "status": str(request.get("status") or ""),
        "kind": "patch" if category else "app",
        "request_text": category_text(category, app),
        "updated": created,
        "link": f"https://morphe-patches.software/requests?app={package}",
        "paid": bool(request.get("paid")),
        "done_at": api_timestamp(request.get("doneAt")),
        "solved_by": solved_by_entries(request.get("solvedBy")),
    }


def parse_closed_entries(data: object) -> dict[str, dict]:
    """Return the board's rejected apps keyed by package."""
    raw = data if isinstance(data, list) else []
    rejected: dict[str, dict] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        package = str(entry.get("pkg") or "").strip()
        if package:
            rejected[package] = entry
    return rejected


def api_requests() -> tuple[dict[str, dict], dict[str, dict]]:
    """Return every board request by guid, plus the apps the board has rejected."""
    try:
        data = json.loads(fetch(API_URL).decode("utf-8"))
    except Exception as error:  # noqa: BLE001 - the feed can still run without it
        warn(f"Could not read {API_URL}: {error}")
        return {}, {}

    raw_requests = data.get("requests") if isinstance(data, dict) else None
    if not isinstance(raw_requests, list):
        warn(f"{API_URL} did not return a list of requests; continuing without it.")
        return {}, {}

    rejected = parse_closed_entries(data.get("closed") if isinstance(data, dict) else None)

    requests: dict[str, dict] = {}
    skipped = 0
    for request in raw_requests:
        item = parse_api_request(request)
        if item is None:
            skipped += 1
            continue
        requests[item["guid"]] = item
    if skipped:
        warn(f"Skipped {skipped} unusable board API entr{'y' if skipped == 1 else 'ies'}.")
    return requests, rejected


def merge_items(api: dict[str, dict], feed: dict[str, dict]) -> dict[str, dict]:
    """Join the API's full request list with the feed's update events."""
    merged = {guid: dict(item) for guid, item in api.items()}
    for guid, event in feed.items():
        item = merged.get(guid)
        if item is None:
            item = {
                "guid": guid,
                "id": event["id"],
                "app": event["app"],
                "package": event["package"],
                "votes": event["votes"],
                "created": None,
                "category": "",
                "status": "",
                "kind": event["kind"],
                "request_text": event["request_text"],
                "updated": event["updated"],
                "link": event["link"],
                "paid": False,
                "done_at": None,
                "solved_by": [],
                "done": event.get("done", False),
                "patched_by": event.get("patched_by", ""),
            }
        elif event.get("done"):
            # "Has patches now: App" is an event about the app, not the request text, so it
            # must not rewrite the issue's title or body; it only settles the request.
            item["done"] = True
            if event.get("patched_by"):
                item["patched_by"] = event["patched_by"]
            item["updated"] = max(
                (value for value in (item.get("updated"), event["updated"]) if value is not None),
                default=None,
            )
            item["link"] = event["link"] or item["link"]
        else:
            # The feed is the update event: its title carries the exact patch text and its
            # pubDate is the site's last-activity time. Identity fields stay from the API.
            if event["app"]:
                item["app"] = event["app"]
            if event["package"]:
                item["package"] = event["package"]
            item["kind"] = event["kind"]
            item["request_text"] = event["request_text"]
            item["updated"] = event["updated"] or item.get("created")
            item["link"] = event["link"] or item["link"]
        merged[guid] = item

    for item in merged.values():
        if not item.get("link"):
            item["link"] = (
                f"https://morphe-patches.software/requests?app={item['package']}"
            )
        item.setdefault("category", "")
        item.setdefault("status", "")
        item.setdefault("created", None)
        item.setdefault("paid", False)
        item.setdefault("done_at", None)
        item.setdefault("solved_by", [])
        item.setdefault("done", False)
        item.setdefault("patched_by", "")
        updated = item.get("updated")
        item["updated_iso"] = (
            updated.strftime("%Y-%m-%dT%H:%M:%SZ") if updated is not None else ""
        )
    return merged


def gh(*args: str, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
    )
    if check and result.returncode != 0:
        raise SystemExit(
            f"gh {' '.join(args)} failed with {result.returncode}: {result.stderr.strip()}"
        )
    return result


def ensure_label(name: str, color: str, description: str) -> None:
    gh(
        "label",
        "create",
        name,
        "--color",
        color,
        "--description",
        description,
        "--force",
        check=False,
    )


def ensure_labels() -> None:
    ensure_label(
        LABEL,
        "1D76DB",
        "Synced from morphe-patches.software/api/requests",
    )
    ensure_label(
        BOUNTY_LABEL,
        "FBCA04",
        "The Morphe board records a paid bounty for this request",
    )
    ensure_label(
        RETIRED_LABEL,
        "6E7781",
        "Closed on purpose: the sync will not mirror this request again",
    )


def list_tracked_issues() -> list[dict]:
    repo = os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO")
    if not repo:
        raise SystemExit("GITHUB_REPOSITORY or GH_REPO must be set to list tracked issues")
    # gh issue list stops at 1000; the tracked backlog grows by up to 50 a day, so page the
    # REST endpoint instead. --paginate applies --jq per page, one JSON object per line.
    result = gh(
        "api",
        "--paginate",
        f"repos/{repo}/issues?labels={LABEL}&state=all&per_page=100",
        "--jq",
        ".[] | {number,title,body,state,locked,labels:[.labels[].name]}",
    )
    issues = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            issues.append(json.loads(line))
        except ValueError as error:
            raise SystemExit(f"Could not parse gh api output: {error}")
    return issues


def create_issue(item: dict) -> None:
    args = [
        "issue",
        "create",
        "--title",
        issue_title(item),
        "--body-file",
        "-",
        "--label",
        LABEL,
    ]
    if item.get("paid"):
        args += ["--label", BOUNTY_LABEL]
    result = gh(*args, input_text=render_body(item))
    log(f"  created: {result.stdout.strip()}")
    match = re.search(r"/issues/(\d+)\s*$", result.stdout.strip())
    return int(match.group(1)) if match else None


def issue_package(issue: dict) -> str:
    """The package an open issue already covers, from its title or its summary row."""
    match = re.search(r"\(([^()]+)\)\s*$", issue.get("title") or "")
    if match:
        return match.group(1).strip()
    match = re.search(r"\| App \|[^|]*\(`([^`]+)`\)", issue.get("body") or "")
    return match.group(1).strip() if match else ""


def merge_comment(item: dict) -> str:
    lines = [
        f"**Also requested on the board:** [{item['id']}]({item['link']})",
        "",
        f"- Type: {kind_label(item)}",
        f"- Votes: {item['votes']}",
    ]
    if item["kind"] == "patch" and item.get("request_text"):
        lines.append(f"- Asked for: {clean_request_text(item['request_text'])}")
    lines += [
        "",
        f"Tracked here instead of a second issue: this repo patches `{item['package']}` "
        "once, whatever the request was called.",
    ]
    return "\n".join(lines)


def merge_into_issue(issue: dict, item: dict) -> None:
    """Fold a second board request for the same package into its open issue."""
    number = int(issue["number"])
    marker = f"<!-- morphe-also: {item['guid']} -->"
    body = (issue.get("body") or "").rstrip()
    gh(
        "issue",
        "edit",
        str(number),
        "--body-file",
        "-",
        input_text=f"{body}\n\n{marker}\n",
    )
    gh("issue", "comment", str(number), "--body", merge_comment(item))
    log(f"  merged {item['guid']} into #{number} (already open for {item['package']})")


def close_issue(number: int, comment: str) -> None:
    gh(
        "issue",
        "close",
        str(number),
        "--reason",
        "completed",
        "--comment",
        comment,
    )
    log(f"  closed: #{number}")


def board_resolution(item: dict, rejection: dict | None) -> tuple[str, str] | None:
    """Return (log reason, closing comment) when the board considers the request settled."""
    app, package = item["app"], item["package"]
    if rejection:
        reason = str(rejection.get("reason") or "rejected")
        why = REJECT_REASON_TEXT.get(reason, reason.replace("-", " "))
        return (
            f"the board rejected this app ({reason})",
            f"Closing automatically: the Morphe board does not accept requests for **{app}** "
            f"(`{package}`) because {why}.\n\n"
            "Reopen the issue if the board's decision changes.",
        )
    solved = item.get("solved_by") or []
    if solved:
        return (
            "the board records a solution",
            "Closing automatically: morphe-patches.software records this request as solved \u2014 "
            f"{solved_by_text(solved)}.\n\n"
            "Reopen the issue if that patch does not do what this request asks for.",
        )
    if item.get("done"):
        patched_by = (item.get("patched_by") or "").strip()
        who = f", patched by {patched_by}" if patched_by else ""
        return (
            "the board published a done event",
            f"Closing automatically: the Morphe board reported that **{app}** (`{package}`) "
            f"has patches now{who}.\n\n"
            "Reopen the issue if those patches do not do what this request asks for.",
        )
    # The board stamps doneAt when a request is answered but leaves `status` at open until
    # someone reviews it, so the date is a completion signal of its own.
    if item.get("done_at") is not None:
        return (
            "the board recorded a completion date",
            f"Closing automatically: morphe-patches.software records **{app}** (`{package}`) "
            f"as patched on {utc_label(item['done_at'])}, so this request is covered.\n\n"
            "Reopen the issue if those patches do not do what this request asks for.",
        )
    if (item.get("status") or "").strip().lower() == "exists":
        return (
            "the board says a patch already exists",
            f"Closing automatically: morphe-patches.software reports that **{app}** "
            f"(`{package}`) already has a patch, so this request is covered.\n\n"
            "Reopen the issue if the existing patch does not do what this request asks for.",
        )
    return None


def build_ranking(
    by_guid: dict[str, dict],
    merged: dict[str, dict],
    created: list[dict],
) -> list[tuple[int, str, str, int, bool]]:
    """Rank the open requests: (votes, app, package, issue number, ran)."""
    rows: list[tuple[int, str, str, int, bool]] = []
    for guid, issue in by_guid.items():
        marker = MARKER_RE.search(issue.get("body") or "")
        # A request folded into another issue is listed with that issue already.
        if not marker or marker.group(1) != guid:
            continue
        item = merged.get(guid)
        if item is None:
            continue
        rows.append(
            (
                item["votes"],
                item["app"],
                item["package"],
                int(issue["number"]),
                RUN_LABEL in (issue.get("labels") or []),
            )
        )
    for item in created:
        rows.append(
            (
                item["votes"],
                item["app"],
                item["package"],
                int(item["number"]),
                RUN_LABEL in (item.get("labels") or []),
            )
        )
    rows.sort(key=lambda row: (-row[0], row[1].lower(), row[2]))
    return rows


def write_ranking(rows: list[tuple[int, str, str, int, bool]], path: Path) -> None:
    """Replace the ranking table in `path`, keeping anything outside its markers."""
    table = [
        "| # | App | Package | Votes | Issue | AI patch |",
        "|---|---|---|---|---|---|",
    ]
    for index, (votes, app, package, number, ran) in enumerate(rows, start=1):
        table.append(
            f"| {index} | {table_cell(app)} | `{table_cell(package)}` | {votes} "
            f"| #{number} | {'ran' if ran else '—'} |"
        )
    section = "\n".join([RANKING_START, *table, RANKING_END])
    pattern = re.compile(
        re.escape(RANKING_START) + r".*?" + re.escape(RANKING_END), re.DOTALL
    )
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        updated = (
            pattern.sub(lambda _: section, text)
            if pattern.search(text)
            else text.rstrip() + "\n\n" + section + "\n"
        )
    else:
        updated = RANKING_HEADER.rstrip() + "\n\n" + section + "\n"
    if not path.is_file() or updated != path.read_text(encoding="utf-8"):
        path.write_text(updated, encoding="utf-8")


def update_issue(number: int, title: str, body: str) -> None:
    gh(
        "issue",
        "edit",
        str(number),
        "--title",
        title,
        "--body-file",
        "-",
        input_text=body,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feed", default=FEED_URL)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--existing-file",
        help="Read tracked issues from this JSON file instead of gh (for dry runs).",
    )
    parser.add_argument(
        "--no-api",
        action="store_true",
        help="Use only the RSS feed; do not backfill new requests from the board API.",
    )
    parser.add_argument(
        "--close-exists",
        action="store_true",
        help=(
            "Close tracked issues the board has settled: app rejected (closed), "
            "solved (solvedBy) or already patched (status=exists)."
        ),
    )
    parser.add_argument(
        "--ranking",
        default=RANKING_PATH,
        help="Write the vote-ordered open request list to this file.",
    )
    args = parser.parse_args()

    feed: dict[str, dict] = {}
    for event in load_feed(args.feed):
        # A request can appear as an update and as a done event; done settles the issue, so
        # it wins over the plain update.
        current = feed.get(event["guid"])
        if current is None or (event["done"] and not current["done"]):
            feed[event["guid"]] = event
    log(f"Feed contains {len(feed)} update events.")

    api, rejected = ({}, {}) if args.no_api else api_requests()
    if api:
        log(f"Board API contains {len(api)} requests.")
        if rejected:
            log(f"Board API rejects {len(rejected)} apps.")
    elif not args.no_api:
        warn("Board API unavailable; continuing with feed-only sync.")

    catalogue = patch_catalogue()
    if catalogue:
        log(f"Patch catalogue covers {len(catalogue)} packages.")

    merged = merge_items(api, feed)
    if not merged:
        log("No requests in the feed or the API; nothing to sync.")
        return

    if args.existing_file:
        existing = json.loads(Path(args.existing_file).read_text(encoding="utf-8"))
    elif args.dry_run:
        existing = []
        log("Dry run without --existing-file: assuming no tracked issues.")
    else:
        ensure_labels()
        existing = list_tracked_issues()

    # Only an open issue claims its request. A closed one is history: the mirror opens a fresh
    # issue for that request unless a maintainer retired it with RETIRED_LABEL, which is the
    # tombstone that keeps a deliberately closed request from coming back.
    by_guid: dict[str, dict] = {}
    open_by_package: dict[str, dict] = {}
    retired: set[str] = set()
    for issue in existing:
        # `gh api` returns REST's lowercase state, while fixtures and other callers use gh's
        # uppercase; normalise so the state comparisons below hold either way.
        issue["state"] = str(issue.get("state") or "").strip().upper()
        marker = MARKER_RE.search(issue.get("body") or "")
        if not marker:
            continue
        guid = marker.group(1)
        if issue.get("state") == "CLOSED":
            if RETIRED_LABEL in (issue.get("labels") or []):
                retired.add(guid)
            continue
        by_guid[guid] = issue
        # Request ids folded into this issue count as tracked, so a merged request is not
        # merged again on every hourly run.
        for also in MERGED_RE.findall(issue.get("body") or ""):
            by_guid.setdefault(also, issue)
        package = issue_package(issue)
        if package:
            open_by_package.setdefault(package, issue)

    log(
        f"Tracking {len(existing)} existing issues: {len(by_guid)} open, "
        f"{len(retired)} retired."
    )

    def updated_ts(item: dict) -> float:
        value = item.get("updated")
        return value.timestamp() if value is not None else 0.0

    def created_ts(item: dict) -> float:
        value = item.get("created")
        return value.timestamp() if value is not None else 0.0

    # The board settles a request in three ways: it rejects the app outright (`closed`), it
    # records who solved it (`solvedBy`), or it reports that a patch already exists
    # (`status=exists`). Any of those makes a tracked issue moot even if nobody here acted on
    # it. Locked issues are skipped: the agent locks an issue while it runs, and closing it
    # mid-run would pull it out from under the workflow. A closed issue simply stops matching
    # on later runs.
    closed_by_board = 0
    if args.close_exists:
        for guid in sorted(merged):
            item = merged[guid]
            issue = by_guid.get(guid)
            if issue is None or issue.get("state") == "CLOSED":
                continue
            resolution = board_resolution(item, rejected.get(item["package"]))
            if resolution is None:
                continue
            if issue.get("locked"):
                log(f"skip locked #{issue['number']} {guid}: a run is using it")
                continue
            log(f"close #{issue['number']} {guid}: {resolution[0]}")
            if not args.dry_run:
                close_issue(int(issue["number"]), resolution[1])
            # The snapshot is what the later passes read, so record the close here too.
            issue["state"] = "CLOSED"
            closed_by_board += 1

    # Bounties: the board flags paid requests, and the label has to follow that flag even
    # when the request never shows up in the feed.
    labelled = 0
    for guid, issue in by_guid.items():
        if issue.get("state") == "CLOSED":
            continue
        item = merged.get(guid)
        if item is None:
            continue
        wants_bounty = bool(item.get("paid"))
        if wants_bounty == (BOUNTY_LABEL in (issue.get("labels") or [])):
            continue
        verb = "add" if wants_bounty else "remove"
        log(f"{verb} {BOUNTY_LABEL} on #{issue['number']} {guid}")
        if not args.dry_run:
            gh(
                "issue",
                "edit",
                str(issue["number"]),
                "--add-label" if wants_bounty else "--remove-label",
                BOUNTY_LABEL,
            )
        labelled += 1

    created = updated = unchanged = skipped = skipped_resolved = skipped_hidden = 0
    created_items: list[dict] = []

    # Update events come only from the feed. The API is for discovering new requests, so a
    # vote change the site did not publish as a feed event does not rewrite every issue.
    updates = sorted(
        (merged[guid] for guid in feed if guid in by_guid),
        key=updated_ts,
        reverse=True,
    )
    for item in updates:
        issue = by_guid[item["guid"]]
        if issue.get("state") == "CLOSED":
            log(f"skip closed #{issue['number']} {item['guid']}")
            skipped += 1
            continue

        # A done event carries the app name, not the request text, so it never renames.
        title = issue.get("title") if item.get("done") else issue_title(item)
        body = update_body(issue.get("body") or "", item)
        if title == issue.get("title") and body == (issue.get("body") or ""):
            unchanged += 1
            continue

        log(
            f"update #{issue['number']} {item['guid']} votes={item['votes']} "
            f"({'title' if title != issue.get('title') else 'details'})"
        )
        if not args.dry_run:
            update_issue(int(issue["number"]), title, body)
        updated += 1

    merged_into_existing = 0
    # New requests: the feed's untracked update events first, then the newest requests the
    # feed never showed. The API retains everything, so a per-run cap only defers work.
    untracked_feed = sorted(
        (
            merged[guid]
            for guid in feed
            if guid not in by_guid and guid not in retired
        ),
        key=updated_ts,
        reverse=True,
    )
    untracked_api = sorted(
        (
            item
            for guid, item in merged.items()
            if guid not in by_guid and guid not in retired and guid not in feed
        ),
        key=created_ts,
        reverse=True,
    )
    new_items = untracked_feed + untracked_api

    for item in new_items:
        resolution = board_resolution(item, rejected.get(item["package"]))
        if resolution is not None:
            log(f"skip {item['guid']}: {resolution[0]}")
            skipped_resolved += 1
            continue
        if item.get("kind") == "patch" and item["votes"] >= MIN_PATCH_VOTES:
            block = patch_request_block(item, catalogue)
            if block is not None:
                log(f"skip {item['guid']}: {block}")
                skipped_hidden += 1
                continue
        if not site_visible(item, catalogue):
            skipped_hidden += 1
            continue
        # One open issue per package: the agent patches an app once, so a second request
        # for the same package joins the issue that is already open instead of cloning it.
        already_open = open_by_package.get(item["package"])
        if already_open is not None:
            log(
                f"merge {item['guid']}: {item['app']} ({item['package']}) "
                f"votes={item['votes']} -> #{already_open['number']}"
            )
            if not args.dry_run:
                merge_into_issue(already_open, item)
            merged_into_existing += 1
            continue
        log(
            f"create {item['guid']}: {item['app']} ({item['package']}) "
            f"votes={item['votes']}"
        )
        if not args.dry_run:
            number = create_issue(item)
            if number is not None:
                open_by_package[item["package"]] = {"number": number, "body": ""}
                created_items.append({**item, "number": number, "labels": []})
        created += 1

    log(
        f"Done: {created} created, {updated} updated, {unchanged} unchanged, "
        f"{closed_by_board} closed by the board, {labelled} relabelled for bounties, "
        f"{skipped_resolved} settled requests skipped, "
        f"{skipped_hidden} below the site's thresholds, "
        f"{merged_into_existing} merged into an open issue, "
        f"{skipped} closed requests skipped."
    )

    # The queue reads this ranking to start the next app: highest votes first, and only
    # requests whose issue is still open (a closed one never runs again).
    if not args.dry_run:
        try:
            rows = build_ranking(by_guid, merged, created_items)
            write_ranking(rows, Path(args.ranking))
            log(f"Ranked {len(rows)} open requests in {args.ranking}.")
        except OSError as error:
            warn(f"Could not write {args.ranking}: {error}")


if __name__ == "__main__":
    main()
