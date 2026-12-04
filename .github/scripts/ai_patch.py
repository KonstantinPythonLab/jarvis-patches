#!/usr/bin/env python3
"""Helpers for the AI patch workflow.

Subcommands:
  gate             Decide whether this run may start: synced community requests need approval.
  prepare          Parse the triggering issue, provide the APK URL and paths, and write the task file.
  validate         Reject changes outside the allowed patch source tree.
  verify           Optionally apply the built patch bundle to the APK with Morphe CLI.
  comment-success  Post the result comment and labels on the issue.
  comment-failure  Post a failure comment on the issue.
  close            Close an issue the user confirmed as working, retiring its mirrored request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

APP_FILE_TYPES = {".apk": "APK", ".apkm": "APKM", ".xapk": "XAPK", ".apks": "APKS"}
BUNDLE_TYPES = frozenset({"APKM", "XAPK", "APKS"})
# The crash Morphe CLI produces when it reads a split bundle as one monolithic APK:
# a NullPointerException on the missing root AndroidManifestBlock ("manifest" is null).
MANIFEST_NULL_RE = re.compile(
    r'AndroidManifestBlock|"manifest" is null|manifest is null',
    re.IGNORECASE,
)
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
WORKED_RE = re.compile(r"^/?(worked|fixed|solved)[.!]*$")
APPROVE_RE = re.compile(
    r"^/?(?:approve|approved)\s*:?\s*(https?://\S+)?$",
    re.IGNORECASE,
)

# What fetch_apk.py actually tries, in order: the issue's direct link, then
# APKMirror, Uptodown, APKPure, F-Droid and APKCombo. The failure comment offers
# these so a requester can fix the issue rather than guessing at unread mirrors.
DOWNLOAD_SOURCES = (
    "APKMirror",
    "Uptodown",
    "APKPure",
    "F-Droid",
    "APKCombo",
)
FEED_LABEL = "request-feed"
# The gate adds this label as soon as a run is approved, so the queue never starts a second
# run for the same app. See .github/workflows/ai-patch-queue.yml.
RUN_LABEL = "ai-patch-ran"
ALLOWED_PREFIXES = (
    "patches/src/main/kotlin/",
    "patches/src/main/resources/",
    "extensions/extension/src/main/java/",
    "extensions/extension/src/main/resources/",
)
FORBIDDEN_NAMES = {"AGENTS.md", "agent.md", "AGENT.md", "CLAUDE.md", ".codex", ".env"}
FORBIDDEN_SUFFIXES = (".key", ".jks", ".keystore", ".pem", ".p12")

TMP = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
ISSUE_JSON = TMP / "issue.json"
TASK_FILE = TMP / "task.md"
PREPARE_ERROR = TMP / "prepare-error.txt"
VERIFY_STATUS = TMP / "verify-status"
BRIEF_DIR = TMP / "brief"
PRIVATE_SCAN = TMP / "private-scan.md"

# The brief is resent with every model turn, so only rules that must always apply stay in
# the prompt. Everything here is lookup material: it moves to BRIEF_DIR and is read on
# demand. Headings are matched lowercased; anything unmatched stays in the prompt, so a
# brief edit can only add prompt text, never silently drop a rule.
BRIEF_REFERENCE_SECTIONS = {
    "repository map",
    "common patch patterns",
    "billing, ads, and protections",
    "framework notes",
    "smali quick reference",
    "obfuscation guide",
    "debugging fingerprints",
    "tools",
    "references",
}

REPO = os.environ.get("GITHUB_REPOSITORY", "")
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
RUN_ID = os.environ.get("GITHUB_RUN_ID", "")


def log(message: str) -> None:
    print(message, flush=True)


def die(message: str) -> None:
    print(f"::error::{message}", flush=True)
    raise SystemExit(1)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    log("+ " + " ".join(str(part) for part in cmd))
    return subprocess.run(cmd, **kwargs)


def gh(*args: str, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args],
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def gh_json(path: str):
    result = gh("api", path)
    return json.loads(result.stdout)


def write_output(key: str, value) -> None:
    destination = os.environ.get("GITHUB_OUTPUT")
    line = f"{key}={value}\n"
    if destination:
        with open(destination, "a", encoding="utf-8") as handle:
            handle.write(line)
    else:
        log(f"[output] {line.rstrip()}")


def truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n\n… (truncated)"


def read_text(path: Path, limit: int = 200_000) -> str:
    if not path.is_file():
        return ""
    data = path.read_text(encoding="utf-8", errors="replace")
    return truncate(data, limit)


def parse_form(body: str) -> dict[str, str]:
    """Split a GitHub issue-form body into `### Label` sections."""
    sections: dict[str, str] = {}
    label: str | None = None
    buffer: list[str] = []

    for line in body.splitlines():
        match = re.match(r"^###\s+(.+?)\s*$", line)
        if match:
            if label is not None:
                sections[label] = "\n".join(buffer).strip()
            label = match.group(1).strip()
            buffer = []
        elif label is not None:
            buffer.append(line)

    if label is not None:
        sections[label] = "\n".join(buffer).strip()
    return sections


FIELD_ALIASES = {
    "app_name": ("app name",),
    "package_name": ("package name",),
    "apk_url": (
        "direct app file download url",
        "direct apk download url",
        "apk download url",
        "app file download url",
        "apk url",
    ),
    "requested_version": ("app version",),
    "request": ("what should the patch do", "patch description", "description"),
}


def get_field(sections: dict[str, str], field: str) -> str:
    for label, value in sections.items():
        normalized = label.strip().lower()
        for alias in FIELD_ALIASES[field]:
            if normalized == alias or normalized.startswith(alias):
                value = value.strip()
                if value and value != "_No response_":
                    return value
    return ""


# A synced request's title is "<app> (<package>)" and its summary table has an App
# row; requests_sync.py writes those instead of the issue form's App name / Package
# name fields. Issues created before that change still use "[<id>] (<package>)".
FEED_TITLE_RE = re.compile(r"^(?:\[\d+\]\s*)?(.*?)\s*\(([^()\s]+)\)\s*$")
FEED_APP_ROW_RE = re.compile(r"(?m)^\|\s*App\s*\|\s*(.+?)\s*\|\s*$")


def feed_request_fields(issue: dict) -> tuple[str, str]:
    """Return (app name, package) from a synced request's title and summary table."""
    app_name = ""
    package = ""
    title_match = FEED_TITLE_RE.match((issue.get("title") or "").strip())
    if title_match:
        app_name = title_match.group(1).strip()
        package = title_match.group(2)

    app_row = FEED_APP_ROW_RE.search(issue.get("body") or "")
    if app_row:
        app_name = app_row.group(1)
        if package:
            app_name = re.sub(
                r"\s*\(`?" + re.escape(package) + r"`?\)\s*$", "", app_name
            )
        app_name = app_name.strip()
    return app_name, package


def fetch_comment_objects(issue_number: int) -> list[dict]:
    comments: list[dict] = []
    for page in range(1, 6):
        try:
            batch = gh_json(f"repos/{REPO}/issues/{issue_number}/comments?per_page=100&page={page}")
        except Exception:
            break
        if not batch:
            break
        comments.extend(batch)
        if len(batch) < 100:
            break
    return comments


def fetch_comments(issue_number: int) -> list[str]:
    rendered = []
    for comment in fetch_comment_objects(issue_number):
        body = (comment.get("body") or "").strip()
        if not body or "<!-- ai-patch-lock -->" in body:
            continue
        login = (comment.get("user") or {}).get("login", "unknown")
        association = comment.get("author_association", "NONE")
        rendered.append(f"**@{login}** ({association}):\n\n{truncate(body, 3000)}")
    return rendered[-20:]


def find_aapt() -> str | None:
    for env_name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_name)
        if not root:
            continue
        candidates = sorted(Path(root).glob("build-tools/*/aapt2"), reverse=True)
        if candidates:
            return str(candidates[0])

    for name in ("aapt2", "aapt"):
        found = shutil.which(name)
        if found:
            return found

    for root in (Path("/usr/local/lib/android/sdk"), Path("/opt/android-sdk")):
        if root.is_dir():
            candidates = sorted(root.glob("build-tools/*/aapt2"), reverse=True)
            if candidates:
                return str(candidates[0])
    return None


def apk_metadata(apk: Path) -> tuple[str, str]:
    aapt = find_aapt()
    if aapt:
        try:
            result = subprocess.run(
                [aapt, "dump", "badging", str(apk)],
                text=True,
                capture_output=True,
                timeout=120,
            )
            if result.returncode == 0:
                match = re.search(
                    r"package: name='([^']+)' versionCode='[^']*' versionName='([^']*)'",
                    result.stdout,
                )
                if match:
                    return match.group(1), match.group(2)
        except Exception as error:  # noqa: BLE001 - fall back to apktool
            log(f"aapt failed: {error}")

    if shutil.which("apktool"):
        decoded = TMP / "manifest-decode"
        shutil.rmtree(decoded, ignore_errors=True)
        try:
            subprocess.run(
                ["apktool", "d", "-s", "-f", "-o", str(decoded), str(apk)],
                text=True,
                capture_output=True,
                timeout=300,
                check=True,
            )
            manifest = (decoded / "AndroidManifest.xml").read_text(errors="replace")
            package = re.search(r'package="([^"]+)"', manifest)
            version = re.search(r'android:versionName="([^"]*)"', manifest)
            return (package.group(1) if package else "", version.group(1) if version else "")
        except Exception as error:  # noqa: BLE001 - metadata is best effort
            log(f"apktool metadata failed: {error}")

    log("::warning::Could not read APK package metadata; continuing without validation")
    return "", ""


def classify_app_file(path: Path) -> tuple[str, list[str]]:
    """Return (file_type, members) for a monolithic APK or an APK split bundle.

    A monolithic APK has AndroidManifest.xml at the archive root. A bundle
    (XAPK/APKM/APKS) has no root manifest and carries one .apk per module.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.namelist()
    except (zipfile.BadZipFile, OSError) as error:
        raise ValueError(f"{path.name} is not a readable ZIP/APK: {error}") from error

    if "AndroidManifest.xml" in members:
        return "APK", members

    modules = [member for member in members if member.lower().endswith(".apk")]
    if not modules:
        raise ValueError(
            f"{path.name} has no AndroidManifest.xml at the archive root and no .apk "
            "modules: it is not an APK or a supported XAPK/APKM/APKS bundle"
        )

    lowered = {member.lower() for member in members}
    if "toc.pb" in lowered or any(member.lower().startswith("splits/") for member in members):
        return "APKS", members
    if "manifest.json" in lowered:
        return "XAPK", members
    if "info.json" in lowered:
        return "APKM", members
    # A plain ZIP of .apk modules; Morphe CLI's APKM merge path handles it.
    return "APKM", members


def skip(reason: str) -> None:
    log(f"Skipping: {reason}")
    write_output("mode", "skip")
    write_output("should_run", "false")


def fail_prepare(message: str) -> None:
    PREPARE_ERROR.write_text(message + "\n", encoding="utf-8")
    die(message)


def fail_verify(message: str) -> None:
    VERIFY_STATUS.write_text(f"failed|{message}", encoding="utf-8")
    die(message)


def resolve_app_file(meta: dict) -> tuple[Path, str]:
    """Find the app file and give a split bundle a name Morphe CLI recognizes.

    prepare writes input/app.apk before the download step runs, and the workflow
    exports that path to later steps. When the download saves an XAPK under that
    name, the file looks monolithic but is a bundle: Morphe CLI merges splits by file
    extension only, so it reads the archive as one APK and fails on the missing root
    AndroidManifest.xml. Copy such a file to app.<bundle> and pass that instead.
    """
    candidates = [
        meta.get("apk_path", ""),
        os.environ.get("APK_PATH", ""),
        str(TMP / "input" / "app.apk"),
        *[str(TMP / "input" / f"app{suffix}") for suffix in (".xapk", ".apkm", ".apks")],
    ]
    apk: Path | None = None
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        try:
            if path.is_file() and path.stat().st_size:
                apk = path
                break
        except OSError:
            continue
    if apk is None:
        fail_verify(
            "APK not found at "
            + str(
                meta.get("apk_path")
                or os.environ.get("APK_PATH")
                or TMP / "input" / "app.apk"
            )
        )

    try:
        file_type, _members = classify_app_file(apk)
    except ValueError as error:
        fail_verify(str(error))

    expected_suffix = ".apk" if file_type == "APK" else "." + file_type.lower()
    if apk.suffix.lower() == expected_suffix:
        return apk, file_type

    fixed = apk.with_suffix(expected_suffix)
    try:
        shutil.copyfile(apk, fixed)
    except OSError as error:
        if file_type in BUNDLE_TYPES:
            reason = (
                f"Morphe CLI merges a bundle's splits by file extension, so rename it "
                f"to {fixed.name} or merge its modules into one APK first."
            )
        else:
            reason = "Pass it to Morphe CLI under a .apk name."
        fail_verify(
            f"{apk.name} is a {file_type} file but its name ends in "
            f"'{apk.suffix or '(none)'}', and copying it to {fixed.name} failed: {error}. "
            + reason
        )

    if file_type in BUNDLE_TYPES:
        log(
            f"{apk.name} is a {file_type} split bundle (no root AndroidManifest.xml); "
            f"passing it to Morphe CLI as {fixed.name} so it merges the modules"
        )
    else:
        log(f"{apk.name} is a monolithic APK; passing it to Morphe CLI as {fixed.name}")
    # Keep the recorded path current for the rest of this run.
    meta["apk_path"] = str(fixed)
    meta["file_type"] = file_type
    try:
        ISSUE_JSON.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except OSError:
        pass
    return fixed, file_type


def load_agent_brief() -> str:
    brief = os.environ.get("AGENT_BRIEF", "").strip()
    if brief:
        return brief

    local_brief = Path(".github/agent/AGENTS.md")
    in_ci = os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
    if local_brief.is_file() and not in_ci:
        return local_brief.read_text(encoding="utf-8")

    fail_prepare(
        "The AGENT_BRIEF repository secret is not set. Add the full AGENTS.md "
        "content as the AGENT_BRIEF secret before running the workflow."
    )
    return ""


def write_brief_library(brief: str) -> str:
    """Write the reference half of the brief to BRIEF_DIR and return the prompt half."""
    parts = re.split(r"(?m)^(?=## )", brief)
    inline_parts: list[str] = []
    reference: list[tuple[str, str]] = []
    for part in parts:
        lines = part.splitlines()
        heading = lines[0][3:].strip().lower() if lines and lines[0].startswith("## ") else ""
        if heading in BRIEF_REFERENCE_SECTIONS:
            reference.append((heading, part.rstrip() + "\n"))
        else:
            inline_parts.append(part)

    BRIEF_DIR.mkdir(parents=True, exist_ok=True)
    index = [
        "# Brief reference library",
        "",
        "Reference material only; the rules are already in the task prompt. These files sit",
        "next to this index. Open one when your current step needs it, and grep instead of",
        "printing it whole: whatever you print stays in the transcript and is resent on every",
        "later turn.",
        "",
    ]
    for number, (heading, text) in enumerate(reference, 1):
        slug = re.sub(r"[^a-z0-9]+", "-", heading).strip("-")
        path = BRIEF_DIR / f"{number:02d}-{slug}.md"
        path.write_text(text, encoding="utf-8")
        # A prose line, not a '###' subheading: the index has to say what the file is for.
        summary = next(
            (
                line.strip()
                for line in text.splitlines()[1:]
                if line.strip() and not line.lstrip().startswith("#") and len(line.strip()) > 25
            ),
            "",
        )
        index.append(f"- `{path.name}` - {heading}: {summary[:100]}")
    (BRIEF_DIR / "INDEX.md").write_text("\n".join(index) + "\n", encoding="utf-8")

    # The log sanitizer locates private text by these markers; the prompt no longer carries
    # the whole brief, so it reads this file instead.
    PRIVATE_SCAN.write_text(
        f"<!-- agent-brief:start -->\n{brief}\n<!-- agent-brief:end -->\n",
        encoding="utf-8",
    )

    inline = "".join(inline_parts).strip()
    moved_chars = sum(len(text) for _, text in reference)
    log(
        f"Brief split: prompt {len(inline)} chars, {len(reference)} reference files "
        f"({moved_chars} chars) in {BRIEF_DIR}"
    )
    return inline


def issue_from_event() -> tuple[dict, dict | None, str]:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    event: dict = {}
    if event_path and Path(event_path).is_file():
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))

    issue = event.get("issue")
    if issue is None:
        number = os.environ.get("ISSUE_NUMBER") or (event.get("inputs") or {}).get("issue_number")
        if not number:
            fail_prepare("No issue number was provided")
        issue = gh_json(f"repos/{REPO}/issues/{int(number)}")

    return event, issue, event_name


def find_approval(number: int) -> dict | None:
    """Return the newest maintainer `approve` comment, if there is one."""
    for comment in reversed(fetch_comment_objects(number)):
        user = comment.get("user") or {}
        login = user.get("login", "")
        if user.get("type") == "Bot" or login.endswith("[bot]"):
            continue
        if comment.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}:
            continue
        body = (comment.get("body") or "").strip()
        if not APPROVE_RE.match(body):
            continue
        match = re.search(r"https?://\S+", body)
        return {
            "id": comment.get("id"),
            "login": login,
            "url": match.group(0).rstrip(").,;") if match else "",
        }
    return None


def dispatched_approval(event_name: str, event: dict) -> dict | None:
    """Return the queue's approval of a dispatch, if this run is one.

    The queue workflow dispatches this workflow with `approved: true`. That dispatch runs a
    workflow committed on `dev`, which only a maintainer can change, so it stands in for the
    `approve` comment and the community request does not have to wait for one.
    """
    if event_name != "workflow_dispatch":
        return None
    approved = (event.get("inputs") or {}).get("approved")
    if str(approved).strip().lower() != "true":
        return None
    return {"id": None, "login": "workflow_dispatch", "url": ""}


def mark_ran(issue: dict) -> None:
    """Label the request as run so the queue moves on to the next app."""
    try:
        gh(
            "label",
            "create",
            RUN_LABEL,
            "--color",
            "6F42C1",
            "--description",
            "The AI patch queue already approved a run for this request",
            "--force",
            check=False,
        )
        result = gh(
            "issue", "edit", str(issue["number"]), "--add-label", RUN_LABEL, check=False
        )
        if result.returncode != 0:
            log(
                f"::warning::Could not mark issue #{issue['number']} as run: "
                f"{result.stderr.strip()}"
            )
    except Exception as error:  # noqa: BLE001 - the run can continue without it
        log(f"::warning::Could not mark issue #{issue['number']} as run: {error}")


def persist_apk_url(issue: dict, url: str) -> None:
    """Write an approval URL into the issue form so the request stays complete."""
    body = issue.get("body") or ""
    pattern = re.compile(r"(?ms)^###\s+App file download URL\s*$\n.*?(?=^###\s|\Z)")
    replacement = f"### App file download URL\n\n{url}\n\n"
    if pattern.search(body):
        updated = pattern.sub(lambda _: replacement, body, count=1)
    else:
        updated = body.rstrip() + "\n\n" + replacement
    if updated == body:
        return
    try:
        result = gh(
            "issue",
            "edit",
            str(issue["number"]),
            "--body-file",
            "-",
            input_text=updated,
            check=False,
        )
        if result.returncode != 0:
            log(
                f"::warning::Could not save the approved URL on issue "
                f"#{issue['number']}: {result.stderr.strip()}"
            )
    except Exception as error:  # noqa: BLE001 - the run can continue without it
        log(
            f"::warning::Could not save the approved URL on issue "
            f"#{issue['number']}: {error}"
        )


def is_close_comment(event: dict, event_name: str) -> bool:
    """A `worked` comment only closes an issue, so it never starts a billed run."""
    if event_name != "issue_comment":
        return False
    body = ((event.get("comment") or {}).get("body") or "").strip()
    return bool(WORKED_RE.fullmatch(re.sub(r"\s+", " ", body.lower())))


def offpeak_module():
    """The DeepSeek billing-window helper, or None when it is not alongside this file."""
    try:
        # Imported late: validate/verify run from a pinned copy of this file in runner temp,
        # and that copy ships without the other scripts.
        import offpeak  # noqa: PLC0415
    except ImportError:
        log("::warning::offpeak.py is missing; no DeepSeek billing-window check was made")
        return None
    return offpeak


def cmd_gate() -> None:
    """Skip the whole run for a community request until a maintainer approves it.

    A queued community request is also held while DeepSeek bills peak rates, before it is
    labelled: the request stays approved and unlabelled, so the queue starts it in the next
    off-peak window. A hand-created issue or a manual dispatch runs straight away, because
    nothing would pick it up again later.
    """
    event, issue, event_name = issue_from_event()
    labels = {label.get("name", "") for label in issue.get("labels") or []}

    if FEED_LABEL not in labels:
        write_output("run", "true")
        log("Not a synced community request; no approval is required.")
        return

    approval = find_approval(int(issue["number"])) or dispatched_approval(
        event_name, event
    )
    if not approval:
        write_output("run", "false")
        log("Community request is waiting for a maintainer `approve` comment; skipping the agent.")
        return

    if approval.get("url"):
        # Record the URL on the issue while this job still has issues: write. The agent
        # job is read-only, and later runs then see a complete request in the body.
        try:
            current = gh_json(f"repos/{REPO}/issues/{issue['number']}")
        except Exception as error:  # noqa: BLE001 - the run can continue without it
            log(f"::warning::Could not re-read issue #{issue['number']}: {error}")
            current = issue
        persist_apk_url(current, approval["url"])

    # Closing a confirmed issue costs nothing, so a `worked` comment is never deferred.
    if not is_close_comment(event, event_name):
        offpeak = offpeak_module()
        if offpeak is not None:
            status = offpeak.decide()
            log(offpeak.describe(status))
            offpeak.write_summary(status)
            if not status.allowed:
                write_output("run", "false")
                log(
                    "::notice::Holding this run for DeepSeek's off-peak window; the queue "
                    "starts it again in that window."
                )
                return

    write_output("run", "true")
    if approval.get("id") is None:
        log("Community request approved by the queue dispatch.")
    else:
        log(f"Community request approved by @{approval['login']}.")
    # A run for this request starts now, so the queue skips it from here on.
    mark_ran(issue)


def cmd_prepare() -> None:
    event, issue, event_name = issue_from_event()
    number = int(issue["number"])
    write_output("issue_number", number)

    if issue.get("state") == "closed":
        skip("issue is closed")
        return

    if issue.get("pull_request"):
        skip("this is a pull request, not an issue")
        return

    sections = parse_form(issue.get("body") or "")
    app_name = get_field(sections, "app_name")
    requested_package = get_field(sections, "package_name")
    apk_url = get_field(sections, "apk_url")
    requested_version = get_field(sections, "requested_version")
    request_text = get_field(sections, "request")

    labels = {label.get("name", "") for label in issue.get("labels") or []}
    is_feed_request = FEED_LABEL in labels
    approval = find_approval(number) if is_feed_request else None
    if is_feed_request:
        approval = approval or dispatched_approval(event_name, event)
    if is_feed_request and not approval:
        skip("community request has not been approved by a maintainer")
        return

    if is_feed_request and approval and approval.get("url"):
        # The gate job saves this URL on the issue, but the event payload for the approval
        # comment predates that edit, so use the comment's URL for this run.
        apk_url = approval["url"]

    # requests_sync.py renders a summary table and a "[<id>] (<package>)" title, not the
    # issue form, so a synced request has no App name or Package name section and used to
    # skip as incomplete even after a maintainer approved it (run 46815614228).
    if is_feed_request and not (app_name and requested_package):
        feed_app_name, feed_package = feed_request_fields(issue)
        app_name = app_name or feed_app_name
        requested_package = requested_package or feed_package
        if app_name and requested_package:
            log(
                "Community request resolved from the issue: "
                f"{app_name} ({requested_package})."
            )

    # The URL is optional on every request now: the "Download the app file" step
    # resolves the package on APKMirror/APKPure before the agent starts, and a
    # failure there fails the job instead of being discovered mid-run.
    if not apk_url:
        log("No app file URL on the issue; setup downloads it by package id.")

    if not (app_name and requested_package and request_text):
        skip("issue is not a complete patch request")
        return

    mode = "run"
    feedback = ""

    comment = event.get("comment")
    if event_name == "issue_comment":
        if not comment:
            skip("no comment in event payload")
            return

        user = comment.get("user") or {}
        login = user.get("login", "")
        if user.get("type") == "Bot" or login.endswith("[bot]"):
            skip("comment is from a bot")
            return

        association = comment.get("author_association", "NONE")
        is_maintainer = association in {"OWNER", "MEMBER", "COLLABORATOR"}
        is_author = login == (issue.get("user") or {}).get("login")
        if not (is_maintainer or is_author):
            skip("commenter is neither the issue author nor a maintainer")
            return

        body = (comment.get("body") or "").strip()
        normalized = re.sub(r"\s+", " ", body.lower())
        if WORKED_RE.fullmatch(normalized):
            mode = "close"
        elif is_feed_request and APPROVE_RE.match(body):
            # The approval is a gate, not feedback: its URL was already picked up above.
            log("Approval comment received; no extra feedback for the agent.")
        else:
            if len(body) < 10:
                skip("comment is too short to be actionable feedback")
                return
            feedback = body

    write_output("mode", mode)
    write_output("should_run", "true")

    if mode == "close":
        ISSUE_JSON.write_text(
            json.dumps(
                {
                    "issue_number": number,
                    "issue_url": issue.get("html_url", ""),
                    "title": issue.get("title", ""),
                    "author": (issue.get("user") or {}).get("login", ""),
                    "app_name": app_name,
                    "package_name": requested_package,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        log("Issue confirmed as working; the close step will run.")
        return

    if not PACKAGE_RE.match(requested_package):
        fail_prepare(f"`{requested_package}` is not a valid Android package name")

    apk_url = apk_url.strip()
    if apk_url:
        if not re.match(r"https?://", apk_url, re.IGNORECASE):
            fail_prepare("The app file URL must start with http:// or https://")

        if any(char.isspace() for char in apk_url):
            fail_prepare(
                "Provide exactly one direct download URL, with no spaces, notes or extra links."
            )

        try:
            parsed_url = urllib.parse.urlsplit(apk_url)
        except ValueError:
            parsed_url = None
        if parsed_url is None or not parsed_url.netloc:
            fail_prepare("The app file URL is not a valid http(s) URL.")

    write_output("app_name", app_name)
    write_output("package_name", requested_package)
    write_output("apk_url", apk_url)

    # Preparation only creates the paths. The workflow's "Download the app file" step
    # runs fetch_apk.py before the agent and fills them in (and rewrites issue.json).
    input_dir = TMP / "input"
    shutil.rmtree(input_dir, ignore_errors=True)
    input_dir.mkdir(parents=True, exist_ok=True)
    apk_path = input_dir / "app.apk"
    base_apk_path = input_dir / "base.apk"

    write_output("apk_version", requested_version)
    write_output("apk_path", apk_path)
    write_output("base_apk_path", base_apk_path)
    write_output("file_type", "UNKNOWN")

    meta = {
        "issue_number": number,
        "issue_url": issue.get("html_url", ""),
        "title": issue.get("title", ""),
        "author": (issue.get("user") or {}).get("login", ""),
        "app_name": app_name,
        "package_name": requested_package,
        "requested_package_name": requested_package,
        "apk_version": requested_version,
        "requested_version": requested_version,
        "apk_url": apk_url,
        "apk_path": str(apk_path),
        "base_apk_path": str(base_apk_path),
        "bundle_dir": "",
        "file_type": "UNKNOWN",
        "apk_sha256": "",
        "apk_size": 0,
        "request": request_text,
        "feedback": feedback,
    }
    ISSUE_JSON.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    inline_brief = write_brief_library(load_agent_brief())
    comments = fetch_comments(number)
    comments_text = "\n\n".join(comments) if comments else "No comments yet."

    reference_line = (
        "- Read-only example patches: `$EXAMPLE_PATCHES_DIR` (environment variable; the workflow "
        "clones them before you start, and it may be unset if the clone failed). They are grouped "
        "by app: use them to study layout, fingerprint style and compatibility declarations."
    )
    reference_matches = os.environ.get("REFERENCE_MATCHES", "").strip()
    if reference_matches:
        reference_line += (
            f"\n- Example patch directories matched to this issue's app, one path per line: "
            f"`{reference_matches}`. Read at least two of them before writing patch code."
        )

    decompiled_dir = TMP / "decompiled"
    apk_section = f"""## App file and workspace (already prepared)

Setup downloaded and verified the app file before you started. Do not search for,
download or replace it, and never patch a build from any other host.

- Real paths: `{ISSUE_JSON}` records `apk_path`, `base_apk_path` and `file_type`; run
  `agent.sh status` to print them. `{apk_path}` is the monolithic name; a split bundle
  is `{TMP / 'input' / 'app.xapk'}` (or `app.apkm`/`app.apks`)
- Base APK: `{base_apk_path}` - always a single APK, extracted from the bundle when the
  app ships one
- Package: `{requested_package}` - already checked against the downloaded manifest
- Decompiled tree: `{decompiled_dir}` - create it once with `agent.sh decompile`

`agent.sh decompile` runs `apktool d -f` into that tree; every later step reads from
there. Never decompile twice and never unpack to another directory. Before finishing,
update `{ISSUE_JSON}` with the detected `package_name`, `apk_version` and `file_type`.
Do not change `apk_url`.
"""

    task = f"""## Brief library (read the index once)

Your full run brief is on disk at `{BRIEF_DIR}`. The rules below always apply. The
reference sections are separate files listed one line each in `{BRIEF_DIR / 'INDEX.md'}`:
read that index now, then open a reference file only when your current step needs it.

{inline_brief}

---

# THIS RUN

## Issue #{number}: {meta['title']}

- URL: {meta['issue_url']}
- Author: @{meta['author']}

### Issue body

{issue.get('body') or ''}

### Comments so far

{comments_text}

{apk_section}

- Package declared in the issue: `{requested_package}`
- Requested version: `{requested_version or 'unknown'}`
- Use `apkFileType = ApkFileType.<detected>` in the `Compatibility` declaration.
- `{apk_path}` must exist and be the exact file Morphe CLI will patch.
- `{base_apk_path}` must be a valid APK used for analysis.

## Reference patches

{reference_line}

## The requested change

{request_text}

## Work order

1. Decompile once, as described above.
2. Create the patch sources before any deep analysis. This repository already
   contains complete patches under `patches/src/main/kotlin/app/template/patches/`
   (`aaad`, `protonvpn`, `monet`, `mindicator`, ...). Copy the closest one into a
   new folder for this app and adapt its package, `name`, `description` and
   `Compatibility` to the package in the issue. That compiling skeleton is your
   first deliverable: it gives the build something to work on while you fill in
   fingerprints and filters.
3. Only then read the decompiled tree to complete the patch.

## Budget

Create your first file within 10 minutes; the analysis allowance exists to fill
in a skeleton you already wrote, not to postpone it. Keep every tool's output
small (`rg -n -m 20`, `sed -n`, `wc -l`, `head -c 4000`); never `cat` a smali or
Java file, print a whole dex listing, or dump a full log. Two runs that analysed
for 30+ minutes without writing a file produced nothing (45306413889,
45314415820).

"""

    if feedback:
        task += f"""## Feedback to address in this run

The user replied after the previous attempt:

{feedback}

Fix or extend the existing patch work in this working tree instead of starting over, unless the
request needs a different approach.

"""

    task += """## Reminders

- The repository is checked out on the `dev` branch with no commits from you.
- Do not run git commands that change state; the workflow commits and pushes.
- The files under `$AGENT_BRIEF_DIR` are private: never copy them or their contents into the repository.
- Do not copy the reference example patches into the repository; only adapt patterns you need.
- There is no human in the loop: never ask a question, request confirmation, or wait for a reply.
- The app file and base APK are already downloaded and verified; never fetch another copy.
- If a build or Morphe CLI apply fails, fix the patch and retry on your own; do not stop to ask.
- Do not stop after a plan; make the changes, build, and apply them.
- Finish with a short summary of what you changed and how you verified it.
"""

    TASK_FILE.write_text(task, encoding="utf-8")
    log(f"Task written to {TASK_FILE} ({len(task)} chars)")


def changed_paths() -> list[str]:
    result = subprocess.run(
        ["git", "status", "--porcelain", "-z", "-uall"],
        capture_output=True,
        check=True,
    )
    entries = result.stdout.split(b"\0")
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        try:
            status = entry[:2].decode("ascii", errors="replace")
            path = entry[3:].decode("utf-8")
        except Exception:  # noqa: BLE001 - malformed porcelain entry
            continue
        paths.append(path)
        if "R" in status or "C" in status:
            index += 1  # skip the rename/copy source path
    return paths


def cmd_validate() -> None:
    base_commit_file = TMP / "base-commit"
    if base_commit_file.is_file():
        base_commit = base_commit_file.read_text(encoding="utf-8").strip()
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        ).stdout.strip()
        if base_commit and head != base_commit:
            die("The agent changed git history; commits, checkouts and resets are not allowed")

    paths = changed_paths()
    if not paths:
        die("The agent produced no changes")

    problems: list[str] = []
    total_bytes = 0
    kotlin_files = 0

    if len(paths) > 60:
        problems.append(f"too many changed files ({len(paths)}); decompiled output must stay out of the repo")

    for path in paths:
        normalized = path.replace("\\", "/")

        if normalized.endswith(".kt") and normalized.startswith("patches/src/main/kotlin/"):
            kotlin_files += 1

        if not normalized.startswith(ALLOWED_PREFIXES):
            problems.append(f"outside the allowed source tree: {normalized}")
            continue

        if normalized.startswith("patches/src/main/kotlin/") and not normalized.endswith(".kt"):
            problems.append(f"only .kt files are allowed in patches/src/main/kotlin: {normalized}")
            continue
        if normalized.startswith("extensions/extension/src/main/java/") and not normalized.endswith(".java"):
            problems.append(f"only .java files are allowed in extensions/extension/src/main/java: {normalized}")
            continue

        parts = Path(normalized).parts
        if any(part in FORBIDDEN_NAMES for part in parts):
            problems.append(f"forbidden file name: {normalized}")
            continue
        if normalized.lower().endswith(FORBIDDEN_SUFFIXES):
            problems.append(f"forbidden file type: {normalized}")
            continue

        target = Path(normalized)
        if target.is_symlink():
            problems.append(f"symbolic links are not allowed: {normalized}")
            continue
        if target.exists():
            size = target.stat().st_size
            if size > 1024 * 1024:
                problems.append(f"file is larger than 1 MB: {normalized}")
            total_bytes += size

    if total_bytes > 4 * 1024 * 1024:
        problems.append(f"total change size {total_bytes} exceeds 4 MB")

    if kotlin_files == 0:
        problems.append("no Kotlin patch source was added or changed")

    deleted = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=D"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.splitlines()
    for path in deleted:
        problems.append(f"deleting existing files is not allowed: {path.strip()}")

    if problems:
        for problem in problems:
            log(f"::error::{problem}")
        die("Generated changes failed validation")

    log("Changed files:")
    for path in paths:
        log(f"  {path}")
    run(["git", "diff", "--stat"], check=False)


def explain_cli_failure(name: str, apk: Path, file_type: str, output: str) -> str:
    """Turn Morphe CLI's stack trace into the reason a maintainer needs.

    A bundle read as a monolithic APK makes the CLI merge nothing and crash on the
    missing root AndroidManifest.xml (a NullPointerException inside arsclib).
    """
    null_manifest = bool(MANIFEST_NULL_RE.search(output))
    if file_type in BUNDLE_TYPES:
        suffix_ok = apk.suffix.lower() == "." + file_type.lower()
        if suffix_ok:
            message = (
                f"Morphe CLI could not apply `{name}` to `{apk.name}`, a {file_type} split "
                "bundle. The CLI merges its splits by file extension; if it still fails, "
                "merge the modules into one APK and patch that."
            )
        else:
            message = (
                f"Morphe CLI could not apply `{name}` to `{apk.name}`, which is a "
                f"{file_type} split bundle saved as a monolithic name. Morphe CLI merges "
                f"splits by file extension, so pass it as .{file_type.lower()} or merge "
                "its modules into one APK first."
            )
        if null_manifest:
            message += (
                ' It failed with "manifest" is null, which means the bundle was read as a '
                "single monolithic APK (it has no root AndroidManifest.xml)."
            )
        return message
    if null_manifest:
        return (
            f"Morphe CLI could not apply `{name}` to `{apk.name}`: it found no "
            "AndroidManifest.xml at the archive root, so the file is not a monolithic "
            "APK. If it is an XAPK/APKM/APKS bundle, keep the bundle extension or merge "
            "its modules into one APK first."
        )
    return f"Morphe CLI could not apply `{name}` to `{apk.name}`."


def cmd_verify() -> None:
    if not ISSUE_JSON.is_file():
        die("issue.json is missing; run prepare first")
    meta = json.loads(ISSUE_JSON.read_text(encoding="utf-8"))

    apk, file_type = resolve_app_file(meta)
    cli_value = os.environ.get("MORPHE_CLI", "").strip()
    cli = Path(cli_value) if cli_value else TMP / "morphe-cli.jar"

    mpp_files = sorted(
        Path("patches/build/libs").glob("patches-*.mpp"),
        key=lambda item: item.stat().st_mtime,
    )
    if not mpp_files:
        message = "No .mpp bundle was built"
        VERIFY_STATUS.write_text(f"failed|{message}", encoding="utf-8")
        die(message)
    mpp = mpp_files[-1].resolve()

    # This is the only verification skip: the CLI jar is genuinely absent. If it exists,
    # every problem below is a verification failure and must block publishing.
    if not cli.is_file():
        VERIFY_STATUS.write_text(
            "skipped|Morphe CLI was not available on the runner.",
            encoding="utf-8",
        )
        log("::warning::Morphe CLI is unavailable; skipping runtime verification")
        return

    list_path = Path("patches-list.json")
    backup = list_path.read_bytes() if list_path.is_file() else b""
    try:
        run(["./gradlew", ":patches:generatePatchesList", "--no-daemon"], check=True)
        data = json.loads(list_path.read_text(encoding="utf-8"))
    except (subprocess.CalledProcessError, OSError, ValueError) as error:
        message = f"Could not generate the patch index: {error}"
        VERIFY_STATUS.write_text(f"failed|{message}", encoding="utf-8")
        die(message)
    finally:
        if backup:
            list_path.write_bytes(backup)

    package_name = meta["package_name"]
    names: list[str] = []
    for patch in data.get("patches", []):
        for compatibility in patch.get("compatiblePackages") or []:
            if compatibility and compatibility.get("packageName") == package_name:
                if patch.get("name"):
                    names.append(patch["name"])
                break

    if not names:
        message = f"No built patch declares compatibility with `{package_name}`."
        VERIFY_STATUS.write_text(f"failed|{message}", encoding="utf-8")
        die(f"No patch in the bundle is compatible with {package_name}")

    workdir = TMP / "morphe-verify"
    workdir.mkdir(parents=True, exist_ok=True)
    log_path = TMP / "verify.log"

    failures: list[str] = []
    failure_detail = ""
    with log_path.open("w", encoding="utf-8") as log_handle:
        for name in names:
            log(f"Applying patch: {name}")
            log_handle.write(f"\n===== {name} =====\n")
            try:
                result = subprocess.run(
                    [
                        "java",
                        "-jar",
                        str(cli),
                        "patch",
                        "--patches",
                        str(mpp),
                        "--exclusive",
                        "-e",
                        name,
                        str(apk.resolve()),
                    ],
                    cwd=workdir,
                    text=True,
                    capture_output=True,
                )
            except OSError as error:
                failures.append(name)
                failure_detail = f"Could not start Morphe CLI for `{name}`: {error}"
                log_handle.write(f"Could not start Morphe CLI: {error}\n")
                log_handle.flush()
                log(f"::error::{failure_detail}")
                break

            log_handle.write(result.stdout)
            log_handle.write(result.stderr)
            log_handle.flush()
            if result.returncode != 0:
                failures.append(name)
                failure_detail = explain_cli_failure(
                    name, apk, file_type, (result.stdout or "") + (result.stderr or "")
                )
                log(f"::error::{failure_detail}")
                break
            log(f"Patch applied: {name}")

    if failures:
        message = failure_detail or "Morphe CLI could not apply: " + ", ".join(failures)
        VERIFY_STATUS.write_text(f"failed|{message}", encoding="utf-8")
        die(message)

    VERIFY_STATUS.write_text(
        f"verified|Patch bundle applied to {apk.name} with Morphe CLI.",
        encoding="utf-8",
    )
    log("Patch verification succeeded")


def ensure_label(name: str, color: str, description: str) -> None:
    subprocess.run(
        ["gh", "label", "create", name, "--color", color, "--description", description, "--force"],
        text=True,
        capture_output=True,
        check=False,
    )


def load_meta() -> dict:
    if ISSUE_JSON.is_file():
        return json.loads(ISSUE_JSON.read_text(encoding="utf-8"))
    return {
        "issue_number": int(os.environ.get("ISSUE_NUMBER", "0") or 0),
        "app_name": "this app",
        "package_name": "unknown",
    }


def run_url() -> str:
    if RUN_ID:
        return f"{SERVER}/{REPO}/actions/runs/{RUN_ID}"
    return f"{SERVER}/{REPO}/actions"


def verify_summary() -> str:
    raw = read_text(VERIFY_STATUS, 10_000)
    if not raw:
        return "ℹ️ Compiled successfully. Runtime verification did not run."
    status, _, detail = raw.partition("|")
    detail = detail.strip()
    if status == "verified":
        return f"✅ {detail}"
    if status == "skipped":
        return f"ℹ️ {detail}"
    return f"⚠️ {detail}"


def cmd_comment_success() -> None:
    meta = load_meta()
    number = int(meta["issue_number"])
    if not number:
        die("No issue number to comment on")

    sha_result = subprocess.run(["git", "rev-parse", "HEAD"], text=True, capture_output=True, check=True)
    sha = sha_result.stdout.strip()
    stat_result = subprocess.run(
        ["git", "show", "--stat", "--oneline", "--format=%s", "-1"],
        text=True,
        capture_output=True,
        check=False,
    )

    verify_line = verify_summary()
    verify_log = read_text(TMP / "verify.log", 4_000)
    # Deliberately avoid reposting model output: the agent sees private maintainer instructions.
    body = f"""## 🤖 AI patch run finished

**App:** {meta.get('app_name', 'unknown')} (`{meta.get('package_name', 'unknown')}`)
**Commit:** [`{sha[:7]}`]({SERVER}/{REPO}/commit/{sha})
**Patch bundle:** the newest `dev` pre-release on the [Releases page]({SERVER}/{REPO}/releases) is built from this commit.

### Verification

{verify_line}

<details><summary>Files changed</summary>

```text
{truncate(stat_result.stdout, 4_000)}
```

</details>
"""

    if verify_line.startswith("⚠️") and verify_log:
        body += f"""
<details><summary>Verification log</summary>

```text
{truncate(verify_log, 4_000)}
```

</details>
"""

    body += f"""
### How to test

1. Download the newest `dev` pre-release `.mpp` from the [Releases page]({SERVER}/{REPO}/releases).
2. Patch the APK with Morphe Manager or Morphe Desktop/CLI.
3. If the patch works, reply with exactly **`worked`** and this issue closes automatically.
4. If something is wrong or missing, reply with the details and the agent will try again.

<sub>Automated run: {run_url()}</sub>
"""

    ensure_label("ai-patch", "1D76DB", "Patch request handled by the AI agent")
    ensure_label("ai-patch-ready", "0E8A16", "The AI agent produced a patch to test")

    gh("issue", "comment", str(number), "--body-file", "-", input_text=body)
    gh("issue", "edit", str(number), "--add-label", "ai-patch,ai-patch-ready", check=False)
    log(f"Posted success comment on issue #{number}")


def cmd_comment_failure() -> None:
    meta = load_meta()
    number = int(meta["issue_number"] or os.environ.get("ISSUE_NUMBER", "0") or 0)
    if not number:
        log("No issue number available; skipping failure comment")
        return

    prepare_error = read_text(PREPARE_ERROR, 4_000)
    verify_raw = read_text(VERIFY_STATUS, 4_000)

    reason = prepare_error
    if not reason and verify_raw:
        status, _, detail = verify_raw.partition("|")
        if status == "failed":
            reason = detail.strip()

    download_problem = any(
        marker in prepare_error.lower()
        for marker in (
            "download failed",
            "could not download",
            "too small",
            "not a zip",
            "not a valid zip",
            "not an apk",
            "no readable package",
            "not the requested",
        )
    )
    hint = ""
    if download_problem:
        hint = (
            "\n\nThe setup step could not download the app file. It tries the issue's "
            "direct link first (an Uptodown app page, a GitHub release page or an "
            "F-Droid package page works too), then "
            f"{', '.join(DOWNLOAD_SOURCES[:-1])} and {DOWNLOAD_SOURCES[-1]}. APKPure "
            "serves only the latest build. Add a direct file link to the issue, then "
            "comment here to retry."
        )

    # Deliberately avoid reposting model output: the agent sees private maintainer instructions.
    body = f"""## 🤖 AI patch run failed

The agent could not produce a working patch for this issue.

{reason or 'See the run log for the failing step.'}{hint}

Reply with more details about the patch, or edit the issue's URL field and comment here to retry.
You can also re-run the workflow manually from the [Actions tab]({run_url()}).

<sub>Automated run: {run_url()}</sub>
"""

    ensure_label("ai-patch", "1D76DB", "Patch request handled by the AI agent")
    gh("issue", "comment", str(number), "--body-file", "-", input_text=body)
    gh("issue", "edit", str(number), "--add-label", "ai-patch", check=False)
    log(f"Posted failure comment on issue #{number}")


def cmd_close() -> None:
    meta = load_meta()
    number = int(meta["issue_number"])
    if not number:
        die("No issue number to close")

    ensure_label("ai-patch-worked", "6F42C1", "Patch confirmed working by the requester")
    ensure_label("request-retired", "6E7781", "Closed on purpose: the sync will not mirror this request again")
    gh(
        "issue",
        "comment",
        str(number),
        "--body",
        "✅ Confirmed working — closing this issue. The patch stays in the next `dev` pre-release.",
    )
    # Label before closing: the sync keeps a closed issue in its history unless it carries
    # request-retired, and would otherwise open a fresh issue for the same request.
    labelled = gh(
        "issue",
        "edit",
        str(number),
        "--add-label", "ai-patch-worked,request-retired",
        check=False,
    )
    if labelled.returncode != 0:
        log("::warning::Could not add request-retired; the request sync may reopen this request.")
    gh("issue", "close", str(number), "--reason", "completed")
    log(f"Closed issue #{number} and retired its request")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "gate",
            "prepare",
            "validate",
            "verify",
            "comment-success",
            "comment-failure",
            "close",
        ],
    )
    args = parser.parse_args()

    commands = {
        "gate": cmd_gate,
        "prepare": cmd_prepare,
        "validate": cmd_validate,
        "verify": cmd_verify,
        "comment-success": cmd_comment_success,
        "comment-failure": cmd_comment_failure,
        "close": cmd_close,
    }
    commands[args.command]()


if __name__ == "__main__":
    main()
