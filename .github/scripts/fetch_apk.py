#!/usr/bin/env python3
"""Download the app file before the patch agent starts.

The agent used to spend most of its window hunting mirrors: run 46587209375 spent the
whole run on recon and never fetched a file. Resolving an app file is deterministic, so
it happens here, once, and a run with no app file fails immediately instead of paying
for a 30-minute search that cannot succeed.

Resolution order:

  1. the issue's direct URL (when it has one), including an Uptodown app page, a
     GitHub release page and an F-Droid package page
  2. APKMirror  - versioned releases, so a pinned version is honoured
  3. Uptodown   - its app API by package id, latest or a pinned version
  4. APKPure    - its CDN endpoint by package id, latest build only
  5. F-Droid    - its package API, latest or a pinned version
  6. APKCombo   - its app page, latest or a pinned version

Identity is decided by the package inside the downloaded AndroidManifest.xml, never by
a display name: APKMirror matches names fuzzily (a search for "arducontroller" answers
with Facebook and CapCut), so every candidate is downloaded and rejected unless its
manifest names the requested package.

Cloudflare is handled the way the reference builders do it: curl_cffi impersonating
Chrome first (nullcpy/rvb), then plain curl with a browser UA, then the workflow's
cf_fetch.sh (FlareSolverr), which replays the cookies and UA that solved the challenge.

Exit status is 0 only when a verified app file and its base APK exist.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html as html_lib
import io
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CF_FETCH = Path(os.environ.get("CF_FETCH") or ROOT / "cf_fetch.sh")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
APKMIRROR = "https://www.apkmirror.com"
UPTODOWN = "https://en.uptodown.com"
UPTODOWN_API = "https://www.uptodown.app"
UPTODOWN_APP_UA = (
    "Dalvik/2.1.0 (Linux; U; Android 16; Pixel 8 Pro Build/BP4A.260205.001)"
)
UPTODOWN_CLIENT_VERSION = "739"
# Uptodown's Android client signs its auth call with this key; the reference builder
# (nullcpy/rvb, scripts/uptodown.py) resolves links through the same flow.
UPTODOWN_HMAC_KEY = b"MDGMXUMdvHJBG/vjdFgmqX6LUdy7ecfwvYNd0gyfOCs="
CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "cf-chl",
    "verify you are human",
    "enable javascript and cookies",
    "please wait... | cloudflare",
)
MAX_AM_APP_PAGES = 5
MAX_UPTODOWN_PAGES = 6


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"warning: {message}", flush=True)


class FetchError(Exception):
    """The network could not deliver a page or file."""


class SourceError(Exception):
    """A source answered but did not produce this app's file."""


# ---------------------------------------------------------------------------
# HTTP


def looks_blocked(text: str, status: int) -> bool:
    if status in (403, 503):
        return True
    head = (text or "")[:6000].lower()
    return any(marker in head for marker in CHALLENGE_MARKERS)


def remove_file(path: Path) -> None:
    """Unlink with a short retry: Windows briefly keeps a handle after curl exits."""
    for attempt in range(6):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.5)


def move_file(source: Path, dest: Path) -> None:
    for attempt in range(6):
        try:
            shutil.move(str(source), str(dest))
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.5)


def is_zip(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"PK"
    except OSError:
        return False


def looks_html(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            head = handle.read(512).lstrip().lower()
    except OSError:
        return False
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


class Fetcher:
    """One transport for every request, so Cloudflare handling lives in one place."""

    def __init__(self) -> None:
        self.session = None
        # A mirror's multi-step download (page -> button -> signed link) may hand out
        # session cookies on the first answer; plain curl needs a jar to replay them.
        self.cookie_jar = Path(tempfile.gettempdir()) / "fetch-apk-cookies.txt"
        try:
            from curl_cffi import requests as curl_requests

            self.session = curl_requests.Session(impersonate="chrome")
        except Exception:
            self.session = None

    # -- pages ---------------------------------------------------------------

    def text(self, url: str, referer: str = "") -> str:
        problems = []
        headers = {"Referer": referer} if referer else {}

        if self.session is not None:
            try:
                response = self.session.get(url, headers=headers, timeout=90)
                body = response.text or ""
                if response.status_code == 200 and not looks_blocked(body, 200):
                    return body
                problems.append(f"curl_cffi HTTP {response.status_code}")
            except Exception as exc:  # noqa: BLE001 - every transport failure is retried
                problems.append(f"curl_cffi: {exc}")

        body, status = self._curl_text(url, referer)
        if status == 0 and body and not looks_blocked(body, 200):
            return body
        problems.append("curl: blocked" if status == 0 else f"curl exit {status}")

        solved = self._solve_text(url)
        if solved is not None:
            return solved
        problems.append("no Cloudflare solver")

        raise FetchError(f"{url}: " + "; ".join(problems))

    def _curl_text(self, url: str, referer: str) -> tuple[str, int]:
        command = [
            "curl", "-fsSL", "--compressed", "--max-time", "120",
            "-A", UA, "-H", "Accept-Language: en-US,en;q=0.9",
            "-c", str(self.cookie_jar), "-b", str(self.cookie_jar),
        ]
        if referer:
            command += ["-H", f"Referer: {referer}"]
        command.append(url)
        try:
            result = subprocess.run(command, capture_output=True, timeout=150)
        except (OSError, subprocess.TimeoutExpired):
            return "", 1
        return result.stdout.decode("utf-8", "replace"), result.returncode

    def _solve_text(self, url: str) -> str | None:
        if not CF_FETCH.is_file():
            return None
        try:
            result = subprocess.run(
                ["bash", str(CF_FETCH), url, "-"],
                capture_output=True, timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        body = result.stdout.decode("utf-8", "replace")
        if result.returncode == 0 and body and not looks_blocked(body, 200):
            return body
        return None

    def solved_text(self, url: str) -> str:
        """The rendered page from the solver, for links a plain fetch cannot see."""
        body = self._solve_text(url)
        if body is None:
            raise FetchError(f"{url}: no Cloudflare solver produced the page")
        return body

    # -- files ---------------------------------------------------------------

    def download(self, url: str, dest: Path, referer: str = "") -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        problems = []
        headers = {"Referer": referer} if referer else {}

        if self.session is not None:
            remove_file(dest)
            try:
                response = self.session.get(
                    url, headers=headers, timeout=300, stream=True,
                )
                if response.status_code == 200:
                    with dest.open("wb") as handle:
                        for chunk in response.iter_content(1 << 20):
                            if chunk:
                                handle.write(chunk)
                    if is_zip(dest):
                        return
                    problems.append("curl_cffi: not a ZIP")
                else:
                    problems.append(f"curl_cffi HTTP {response.status_code}")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"curl_cffi: {exc}")

        remove_file(dest)
        command = [
            "curl", "-fL", "--compressed", "--max-time", "600", "--retry", "2",
            "-A", UA, "-c", str(self.cookie_jar), "-b", str(self.cookie_jar),
        ]
        if referer:
            command += ["-H", f"Referer: {referer}"]
        command += ["-o", str(dest), url]
        try:
            result = subprocess.run(command, timeout=650)
            if result.returncode == 0 and is_zip(dest):
                return
            problems.append(f"curl exit {result.returncode}")
        except (OSError, subprocess.TimeoutExpired):
            problems.append("curl did not finish")

        remove_file(dest)
        if CF_FETCH.is_file():
            try:
                result = subprocess.run(
                    ["bash", str(CF_FETCH), url, str(dest), referer],
                    timeout=900,
                )
                if result.returncode == 0 and is_zip(dest):
                    return
                problems.append("solver: not a ZIP")
            except (OSError, subprocess.TimeoutExpired):
                problems.append("solver did not finish")

        remove_file(dest)
        raise FetchError(f"{url}: " + "; ".join(problems))


# ---------------------------------------------------------------------------
# Package identity


def _utf8_length(data: bytes, offset: int) -> tuple[int, int]:
    first = data[offset]
    if first & 0x80:
        return ((first & 0x7F) << 8) | data[offset + 1], offset + 2
    return first, offset + 1


def _string_pool(data: bytes, offset: int, header_size: int) -> list[str]:
    count, _styles, flags, strings_start, _styles_start = struct.unpack_from(
        "<IIIII", data, offset + 8
    )
    utf8 = bool(flags & 0x100)
    index = offset + header_size
    pool: list[str] = []
    for position in range(count):
        start = struct.unpack_from("<I", data, index + 4 * position)[0]
        cursor = offset + strings_start + start
        if utf8:
            _, cursor = _utf8_length(data, cursor)
            length, cursor = _utf8_length(data, cursor)
            pool.append(data[cursor:cursor + length].decode("utf-8", "replace"))
        else:
            length = struct.unpack_from("<H", data, cursor)[0]
            cursor += 2
            if length & 0x8000:
                low = struct.unpack_from("<H", data, cursor)[0]
                cursor += 2
                length = ((length & 0x7FFF) << 16) | low
            pool.append(data[cursor:cursor + length * 2].decode("utf-16-le", "replace"))
    return pool


def parse_manifest(data: bytes) -> dict[str, str]:
    """Read package, versionName and versionCode from a binary AndroidManifest.xml."""
    if len(data) < 16:
        raise ValueError("manifest is too short")
    chunk_type, header_size, total = struct.unpack_from("<HHI", data, 0)
    if chunk_type != 0x0003:
        raise ValueError("not a binary XML document")

    strings: list[str] = []
    found: dict[str, str] = {}
    position = header_size or 8
    end = min(total, len(data))
    while position + 8 <= end:
        kind, chunk_header, chunk_size = struct.unpack_from("<HHI", data, position)
        if chunk_size < 8:
            break
        if kind == 0x0001:
            strings = _string_pool(data, position, chunk_header)
        elif kind == 0x0102 and strings:
            name_index = struct.unpack_from("<I", data, position + 20)[0]
            element = strings[name_index] if name_index < len(strings) else ""
            if element == "manifest":
                extension = position + (chunk_header if chunk_header >= 16 else 16)
                attr_start, attr_size, attr_count = struct.unpack_from(
                    "<HHH", data, extension + 8
                )
                cursor = extension + attr_start
                for _ in range(attr_count):
                    if cursor + 20 > len(data):
                        break
                    _ns, attr_name, raw_value = struct.unpack_from("<III", data, cursor)
                    _size, _res0, value_type, value_data = struct.unpack_from(
                        "<HBBI", data, cursor + 12
                    )
                    name = strings[attr_name] if attr_name < len(strings) else ""
                    if name == "package" and value_type == 0x03:
                        found["package"] = strings[value_data] if value_data < len(strings) else ""
                    elif name == "versionName" and value_type == 0x03:
                        found["versionName"] = (
                            strings[value_data] if value_data < len(strings) else ""
                        )
                    elif name == "versionName" and raw_value < len(strings):
                        found.setdefault("versionName", strings[raw_value])
                    elif name == "versionCode" and value_type in (0x10, 0x11):
                        found["versionCode"] = str(value_data)
                    cursor += attr_size or 20
                if found.get("package"):
                    return found
        position += chunk_size
    return found


def _aapt_identity(path: Path) -> dict[str, str]:
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    tools = []
    if sdk:
        build_tools = Path(sdk) / "build-tools"
        if build_tools.is_dir():
            tools = sorted(build_tools.glob("*/aapt"), reverse=True)
    tools.extend(Path(item) for item in ("aapt", "aapt2"))
    for tool in tools:
        try:
            result = subprocess.run(
                [str(tool), "dump", "badging", str(path)],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        found = {}
        match = re.search(r"package: name='([^']+)'", result.stdout)
        if match:
            found["package"] = match.group(1)
        match = re.search(r"versionName='([^']*)'", result.stdout)
        if match:
            found["versionName"] = match.group(1)
        match = re.search(r"versionCode='([^']*)'", result.stdout)
        if match:
            found["versionCode"] = match.group(1)
        if found.get("package"):
            return found
    return {}


def manifest_identity(path: Path) -> dict[str, str]:
    """Package and version of an APK, with two fallbacks for an unreadable manifest."""
    try:
        with zipfile.ZipFile(path) as archive:
            raw = archive.read("AndroidManifest.xml")
    except (KeyError, zipfile.BadZipFile, OSError) as exc:
        raise SourceError(f"no readable AndroidManifest.xml in {path.name}: {exc}") from exc
    try:
        found = parse_manifest(raw)
        if found.get("package"):
            return found
    except (ValueError, struct.error, IndexError):
        pass
    found = _aapt_identity(path)
    if found.get("package"):
        return found
    return {}


def verify_identity(path: Path, package: str, version: str) -> dict[str, str]:
    found = manifest_identity(path)
    detected = found.get("package", "")
    if not detected:
        with zipfile.ZipFile(path) as archive:
            raw = archive.read("AndroidManifest.xml")
        if package.encode("utf-16-le") in raw or package.encode("utf-8") in raw:
            warn(f"could not parse {path.name}'s manifest; matched the package string pool")
            return {"package": package, "versionName": "", "versionCode": ""}
        raise SourceError(f"{path.name} has no readable package; cannot prove it is {package}")
    if detected != package:
        raise SourceError(f"{path.name} is {detected}, not {package}")
    if version:
        wanted = normalise_version(version)
        actual = normalise_version(found.get("versionName", ""))
        if wanted and actual and not (actual == wanted or actual.startswith(wanted)):
            raise SourceError(
                f"{path.name} is version {found.get('versionName')}, not the requested {version}"
            )
    return found


# ---------------------------------------------------------------------------
# Helpers


def normalise_version(value: str) -> str:
    text = (value or "").strip().lower()
    if text.startswith("v") and text[1:2].isdigit():
        text = text[1:]
    return re.sub(r"[^a-z0-9]+", "", text)


def package_last_segment(package: str) -> str:
    parts = [part for part in package.split(".") if part]
    generic = {"android", "mobile", "apps", "app", "free", "play", "html", "index"}
    for part in reversed(parts):
        if part.lower() not in generic:
            return part
    return ""


def html_package(markup: str) -> str:
    match = re.search(r"play\.google\.com/store/apps/details\?id=([A-Za-z0-9_.]+)", markup)
    if match:
        return match.group(1)
    match = re.search(r'id=([A-Za-z0-9_.]+)"\s+class="accent_color', markup)
    return match.group(1) if match else ""


def clean_text(fragment: str) -> str:
    return html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment)).strip()


def minapi_rank(text: str) -> int:
    match = re.search(r"android\s*(\d+)(?:\.(\d+))?", (text or "").lower())
    if not match:
        return 999999
    return int(match.group(1)) * 100 + int(match.group(2) or 0)


# ---------------------------------------------------------------------------
# APKMirror


def am_search_app_pages(fetcher: Fetcher, query: str) -> list[str]:
    # No sortby/sort here: with those, APKMirror answers with its release feed and drops
    # the app-page rows. The plain search puts the app itself first ("CapCut - Video
    # Editor"), which is the page that carries every version.
    url = (
        f"{APKMIRROR}/?post_type=app_release&searchtype=app"
        f"&s={urllib.parse.quote_plus(query)}"
    )
    markup = fetcher.text(url)
    pages: list[str] = []
    for block in re.split(r'<div class="appRow"', markup)[1:]:
        match = re.search(r'href="(/apk/[^"/]+/[^"/]+/)"', block)
        if match:
            pages.append(match.group(1))
    # Release links name the app page as their first three path segments.
    for href in re.findall(r'href="(/apk/[^"#]+?-release/)"', markup):
        parts = [part for part in urllib.parse.urlsplit(href).path.split("/") if part]
        if len(parts) >= 3:
            pages.append("/" + "/".join(parts[:3]) + "/")
    return list(dict.fromkeys(pages))


def rank_app_pages(pages: list[str], query: str, package: str) -> list[str]:
    # When APKMirror has no match it answers with a "popular uploads" list instead of
    # saying so (a search for 'arducontroller' listed Facebook and CapCut). Only an app
    # page whose slug shares a word with the query or package is a candidate; otherwise
    # this search produced nothing and the next one runs.
    generic = {"android", "mobile", "apps", "app", "free", "play", "html", "index"}
    tokens = {
        word
        for word in re.findall(r"[a-z0-9]+", f"{query} {package}".lower())
        if len(word) >= 4 and word not in generic
    }
    if not tokens:
        return []

    scored = []
    for page in pages:
        words = set(re.findall(r"[a-z0-9]+", page.rsplit("/", 2)[-2].lower()))
        overlap = len(words & tokens)
        if overlap:
            scored.append((-overlap, page))
    return [page for _score, page in sorted(scored)]


def am_release_links(markup: str) -> list[str]:
    links = []
    for href in re.findall(r'href="((?:https?://www\.apkmirror\.com)?/apk/[^"#]+?-release/)"', markup):
        links.append(html_lib.unescape(href))
    return list(dict.fromkeys(links))


def am_pick_release(links: list[str], version: str) -> str:
    if not links:
        return ""
    if not version:
        # The app page lists versions oldest first.
        return links[-1]
    wanted = normalise_version(version)
    for link in reversed(links):
        segment = link.rstrip("/").rsplit("/", 1)[-1]
        if segment.endswith("-release"):
            segment = segment[: -len("-release")]
        # The version is the tail of the release slug (...-20-0-0-release); matching it
        # anywhere in the URL would let 1.20.0.0 answer for 20.0.0.
        if wanted and normalise_version(segment).endswith(wanted):
            return link
    return ""


def am_variants(markup: str) -> list[dict]:
    # APKMirror's variant rows carry `table-row headerFont` (the header row among them has
    # the column titles and no badge). Plain `table-row` is the app header and the sidebar
    # tables, which carry no variants.
    variants = []
    blocks = re.split(r'<div class="table-row headerFont"[^>]*>', markup)[1:]
    for index, block in enumerate(blocks):
        badge = re.search(r'class="[^"]*apkm-badge[^"]*"[^>]*>\s*([^<]+?)\s*<', block)
        kind = (badge.group(1).strip().upper() if badge else "")
        if kind not in ("APK", "BUNDLE"):
            continue
        href = re.search(r'href="(/apk/[^"]+-android-apk-download/)"', block)
        if not href:
            continue
        cells = re.findall(
            r'<div class="table-cell[^"]*"[^>]*>(.*?)</div>', block, re.DOTALL
        )
        arch = clean_text(cells[1]) if len(cells) > 1 else ""
        minimum = clean_text(cells[2]) if len(cells) > 2 else ""
        density = clean_text(cells[3]) if len(cells) > 3 else ""
        lowered = arch.lower()
        if "universal" in lowered or "noarch" in lowered:
            arch_rank = 0
        elif "arm64-v8a" in lowered:
            arch_rank = 1
        else:
            arch_rank = 2
        density_rank = 0 if density.lower() in ("nodpi", "anydpi", "") else 1
        variants.append(
            {
                "href": html_lib.unescape(href.group(1)),
                "kind": kind,
                "score": (
                    0 if kind == "APK" else 1,
                    arch_rank,
                    minapi_rank(minimum),
                    density_rank,
                    index,
                ),
            }
        )
    return variants


def am_download_page(markup: str, release_url: str) -> str:
    variants = am_variants(markup)
    if not variants:
        raise SourceError("the release page has no APK or BUNDLE variant")
    best = min(variants, key=lambda variant: variant["score"])
    log(
        f"apkmirror: variant {best['kind']} "
        f"({len(variants)} listed) for {release_url.rstrip('/').rsplit('/', 1)[-1]}"
    )
    return APKMIRROR + best["href"]


def am_file_link(fetcher: Fetcher, page_url: str) -> tuple[str, str]:
    """Open the button page and return (signed file link, referer)."""
    markup = fetcher.text(page_url)
    buttons = re.findall(
        r'<a[^>]*class="[^"]*downloadButton[^"]*"[^>]*href="([^"]+)"', markup
    )
    if not buttons:
        buttons = re.findall(
            r'<a[^>]*href="([^"]+)"[^>]*class="[^"]*downloadButton[^"]*"', markup
        )
    if not buttons:
        raise SourceError("the download page carries no download button")
    buttons = [html_lib.unescape(button) for button in buttons]
    # forcebaseapk is the single base APK; the other button is the split bundle.
    base = next((button for button in buttons if "forcebaseapk" in button), "")
    button = base or buttons[0]
    button_url = button if button.startswith("http") else APKMIRROR + button

    solved = fetcher.text(button_url, referer=page_url)
    match = re.search(r'id="download-link"[^>]*href="([^"]+)"', solved)
    if not match:
        match = re.search(r'href="([^"]+)"[^>]*id="download-link"', solved)
    if not match:
        raise SourceError("the signed download link was not on the page")
    link = html_lib.unescape(match.group(1))
    if not link.startswith("http"):
        link = APKMIRROR + link
    return link, button_url


def resolve_apkmirror(
    fetcher: Fetcher, package: str, name: str, version: str
) -> tuple[str, str, str]:
    queries = []
    for query in (name, package_last_segment(package)):
        if query and query not in queries:
            queries.append(query)

    problems = []
    for query in queries:
        try:
            pages = am_search_app_pages(fetcher, query)
        except FetchError as exc:
            problems.append(f"search '{query}': {exc}")
            continue
        ranked = rank_app_pages(pages, query, package)
        if not ranked:
            problems.append(f"search '{query}': no app page named like this app")
            continue
        log(f"apkmirror: search '{query}' matched {len(ranked)} app page(s)")

        for page in ranked[:MAX_AM_APP_PAGES]:
            try:
                app_markup = fetcher.text(APKMIRROR + page)
            except FetchError as exc:
                problems.append(f"{page}: {exc}")
                continue
            found = html_package(app_markup)
            if found and found != package:
                continue
            # Only this app page's own releases: the sidebar lists unrelated "popular"
            # apps, and their newest release is not a version of this app.
            releases = []
            for link in am_release_links(app_markup):
                normalized = link[len(APKMIRROR):] if link.startswith(APKMIRROR) else link
                if normalized.startswith(page):
                    releases.append(normalized)
            release = am_pick_release(releases, version)
            if not release:
                problems.append(
                    f"{page}: no release"
                    + (f" for version {version}" if version else "")
                )
                continue
            release_url = release if release.startswith("http") else APKMIRROR + release
            try:
                release_markup = fetcher.text(release_url)
                found = html_package(release_markup) or found
                if found and found != package:
                    problems.append(f"{release}: page is {found}, not {package}")
                    continue
                page_url = am_download_page(release_markup, release_url)
                link, referer = am_file_link(fetcher, page_url)
                return link, referer, release_url
            except (FetchError, SourceError) as exc:
                problems.append(f"{release}: {exc}")
    raise SourceError("; ".join(problems) or "no APKMirror result")


# ---------------------------------------------------------------------------
# APKPure


def resolve_apkpure(package: str, version: str) -> tuple[str, str, str]:
    if version:
        raise SourceError(
            "APKPure's CDN endpoint serves the latest build only; "
            "a pinned version needs an APKMirror release"
        )
    url = (
        "https://d.apkpure.com/b/APK/"
        f"{urllib.parse.quote(package)}?version=latest"
    )
    return url, "", "apkpure latest"


# ---------------------------------------------------------------------------
# Uptodown


def uptodown_page_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    for suffix in ("/versions", "/download", "/files"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    return cleaned


def is_uptodown_page(url: str) -> bool:
    """True for an Uptodown app page, which its API can turn into a download link."""
    try:
        parsed = urllib.parse.urlsplit(uptodown_page_url(url))
    except ValueError:
        return False
    host = parsed.netloc.lower()
    if host != "uptodown.com" and not host.endswith(".uptodown.com"):
        return False
    return parsed.path.rstrip("/").lower().endswith("/android")


def uptodown_app_id(markup: str) -> str:
    for pattern in (
        r'id="detail-app-name"[^>]*data-code="([0-9]+)"',
        r'data-app-id="([0-9]+)"',
        r'data-code="([0-9]+)"',
    ):
        match = re.search(pattern, markup)
        if match:
            return match.group(1)
    return ""


def uptodown_package(markup: str) -> str:
    match = re.search(
        r"Package Name\s*</th>\s*<td[^>]*>([^<]+)</td>", markup, re.IGNORECASE
    )
    if match:
        return html_lib.unescape(match.group(1)).strip()
    match = re.search(
        r"play\.google\.com/store/apps/details\?id=([A-Za-z0-9_.]+)", markup
    )
    return match.group(1) if match else ""


def uptodown_search_pages(fetcher: Fetcher, query: str) -> list[str]:
    url = f"{UPTODOWN}/android/search?query={urllib.parse.quote(query)}"
    markup = fetcher.text(url)
    pages: list[str] = []
    for match in re.finditer(
        r'<a[^>]+href="(https://[^"/]+\.uptodown\.com/android)"', markup
    ):
        page = uptodown_page_url(match.group(1))
        if page not in pages:
            pages.append(page)
    return pages


def api_json(
    url: str,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
) -> dict | list:
    """Small JSON APIs (Uptodown, F-Droid, GitHub) with retries and no browser."""
    body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    request_headers = dict(headers or {"User-Agent": UA, "Accept": "application/json"})
    problem = ""
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, data=body, headers=request_headers)
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - retry every transport/JSON failure
            problem = str(exc)
            # A missing package or release will not appear on a retry.
            if getattr(exc, "code", 0) in (401, 403, 404, 410):
                break
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise FetchError(f"{url}: {problem or 'no answer'}")


def uptodown_token() -> str:
    identifier = secrets.token_hex(8)
    stamp = str(int(time.time()))
    signature = hmac.new(
        UPTODOWN_HMAC_KEY, stamp.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    data = api_json(
        f"{UPTODOWN_API}/eapi/auth/token?identifier={identifier}",
        headers={
            "User-Agent": UPTODOWN_APP_UA,
            "Identificador": "Uptodown_Android",
            "Identificador-Version": UPTODOWN_CLIENT_VERSION,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        form={
            "identifier": identifier,
            "id_plataforma": "13",
            "lang": "en",
            "unixtime": stamp,
            "hmac": signature,
        },
    )
    token = str(data.get("token") or "")
    if not token:
        raise SourceError("Uptodown's auth call returned no token")
    return token


def uptodown_download_link(app_id: str, file_id: str) -> str:
    data = api_json(
        f"{UPTODOWN_API}/eapi/apps/{app_id}/file/{file_id}/downloadUrl",
        headers={
            "User-Agent": UPTODOWN_APP_UA,
            "Identificador": "Uptodown_Android",
            "Identificador-Version": UPTODOWN_CLIENT_VERSION,
            "Authorization": f"Bearer {uptodown_token()}",
        },
    )
    link = str((data.get("data") or {}).get("downloadURL") or "")
    if data.get("success") != 1 or not link:
        raise SourceError(f"Uptodown refused the download link: {data}")
    return link


def uptodown_versions(
    fetcher: Fetcher, page_url: str, app_id: str, version: str
) -> list[dict]:
    wanted = normalise_version(version) if version else ""
    items: list[dict] = []
    for page in range(1, 16):
        try:
            data = json.loads(fetcher.text(f"{page_url}/apps/{app_id}/versions/{page}"))
        except (FetchError, ValueError):
            break
        batch = data.get("data") or []
        if not batch:
            break
        for item in batch:
            listed = str(item.get("version") or "").strip()
            if not listed or not item.get("fileID"):
                continue
            if any(word in listed.lower() for word in ("beta", "alpha", "secondary")):
                continue
            items.append(item)
            actual = normalise_version(listed)
            if wanted and actual and actual.startswith(wanted):
                return items
        if not wanted:
            break
    return items


def resolve_uptodown_page(
    fetcher: Fetcher, package: str, version: str, page_url: str
) -> tuple[str, str, str]:
    page_url = uptodown_page_url(page_url)
    markup = fetcher.text(page_url)
    found = uptodown_package(markup)
    if not found:
        raise SourceError(f"{page_url}: no package name on the page")
    if found != package:
        raise SourceError(f"{page_url} is {found}, not {package}")
    app_id = uptodown_app_id(markup)
    if not app_id:
        raise SourceError(f"{page_url}: no app id on the page")

    items = uptodown_versions(fetcher, page_url, app_id, version)
    item = None
    if version:
        wanted = normalise_version(version)
        for candidate in items:
            actual = normalise_version(str(candidate.get("version") or ""))
            if actual and (actual == wanted or actual.startswith(wanted)):
                item = candidate
                break
    elif items:
        item = items[0]
    if item is None:
        wanted_text = f"version {version}" if version else "a downloadable version"
        raise SourceError(f"{page_url}: no {wanted_text}")

    kind = str(item.get("kindFile") or "file")
    log(f"uptodown: {page_url} -> {item.get('version')} ({kind})")
    link = uptodown_download_link(app_id, str(item["fileID"]))
    return link, page_url, f"{item.get('version')} {kind}"


def resolve_uptodown(
    fetcher: Fetcher, package: str, name: str, version: str
) -> tuple[str, str, str]:
    queries: list[str] = []
    for query in (package, name, package_last_segment(package)):
        if query and query not in queries:
            queries.append(query)

    problems: list[str] = []
    for query in queries:
        try:
            pages = uptodown_search_pages(fetcher, query)
        except FetchError as exc:
            problems.append(f"search '{query}': {exc}")
            continue
        if not pages:
            problems.append(f"search '{query}': no results")
            continue
        log(f"uptodown: search '{query}' matched {len(pages)} page(s)")
        for page in pages[:MAX_UPTODOWN_PAGES]:
            try:
                return resolve_uptodown_page(fetcher, package, version, page)
            except (FetchError, SourceError) as exc:
                problems.append(f"{page}: {exc}")
    raise SourceError("; ".join(problems) or "no Uptodown result")


# ---------------------------------------------------------------------------
# F-Droid

FDROID_API = "https://f-droid.org/api/v1/packages"
FDROID_REPO = "https://f-droid.org/repo"


def fdroid_page_package(url: str) -> str:
    try:
        parts = [part for part in urllib.parse.urlsplit(url).path.split("/") if part]
    except ValueError:
        return ""
    if "packages" not in parts:
        return ""
    index = parts.index("packages")
    if index + 1 >= len(parts):
        return ""
    package = parts[index + 1]
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", package):
        return ""
    return package


def is_fdroid_page(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = parsed.netloc.lower()
    return bool(fdroid_page_package(url)) and (
        host == "f-droid.org" or host.endswith(".f-droid.org")
    )


def resolve_fdroid(package: str, version: str) -> tuple[str, str, str]:
    data = api_json(
        f"{FDROID_API}/{urllib.parse.quote(package)}",
        {"User-Agent": UA, "Accept": "application/json"},
    )
    releases = data.get("packages") or []
    if not releases:
        raise SourceError(f"F-Droid lists no releases for {package}")

    chosen = None
    if version:
        wanted = normalise_version(version)
        for item in releases:
            name = str(item.get("versionName") or "")
            code = str(item.get("versionCode") or "")
            actual = normalise_version(name)
            if (wanted and actual and (actual == wanted or actual.startswith(wanted))) or (
                code and code == version
            ):
                chosen = item
                break
    else:
        suggested = data.get("suggestedVersionCode")
        chosen = next(
            (item for item in releases if item.get("versionCode") == suggested), None
        ) or releases[0]

    if chosen is None:
        raise SourceError(f"F-Droid has no release of {package} matching {version}")
    code = str(chosen.get("versionCode") or "")
    if not code:
        raise SourceError(f"F-Droid's {package} release has no version code")
    url = f"{FDROID_REPO}/{package}_{code}.apk"
    return url, "", f"{chosen.get('versionName') or code} F-Droid"


# ---------------------------------------------------------------------------
# GitHub releases

GITHUB_API = "https://api.github.com/repos"
BUNDLE_SUFFIXES = (".apk", ".apkm", ".xapk", ".apks")
MAX_GITHUB_RELEASE_PAGES = 5


def github_release_target(url: str) -> tuple[str, str, str] | None:
    """(owner, repo, tag) for a repository or release page, tag empty for latest."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner):
        return None
    if not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        return None
    if len(parts) == 2:
        return owner, repo, ""
    if parts[2] != "releases":
        return None
    if len(parts) == 3 or (len(parts) == 4 and parts[3] == "latest"):
        return owner, repo, ""
    if len(parts) == 5 and parts[3] == "tag":
        return owner, repo, urllib.parse.unquote(parts[4])
    return None


def is_github_release_page(url: str) -> bool:
    return github_release_target(url) is not None


def github_headers() -> dict[str, str]:
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def github_apk_assets(release: dict) -> list[dict]:
    return [
        asset
        for asset in release.get("assets") or []
        if str(asset.get("name") or "").lower().endswith(BUNDLE_SUFFIXES)
        and str(asset.get("browser_download_url") or "")
    ]


def github_release_by_tag(
    owner: str, repo: str, tag: str, headers: dict[str, str]
) -> dict | None:
    try:
        data = api_json(
            f"{GITHUB_API}/{owner}/{repo}/releases/tags/"
            f"{urllib.parse.quote(tag, safe='')}",
            headers,
        )
    except FetchError:
        return None
    return data if isinstance(data, dict) else None


def github_releases(owner: str, repo: str, headers: dict[str, str]) -> list[dict]:
    releases: list[dict] = []
    for page in range(1, MAX_GITHUB_RELEASE_PAGES + 1):
        data = api_json(
            f"{GITHUB_API}/{owner}/{repo}/releases?per_page=100&page={page}",
            headers,
        )
        if not isinstance(data, list) or not data:
            break
        releases.extend(
            item for item in data if isinstance(item, dict) and not item.get("draft")
        )
        if len(data) < 100:
            break
    return releases


def github_release_for_version(
    owner: str, repo: str, version: str, headers: dict[str, str]
) -> dict:
    """The release whose tag (or asset name) names this version, not merely latest."""
    wanted = normalise_version(version)
    if not wanted:
        raise SourceError(f"{owner}/{repo}: {version!r} is not a usable version")
    bare = version.strip().lstrip("vV")
    for guess in (f"v{bare}", bare):
        if not guess:
            continue
        release = github_release_by_tag(owner, repo, guess, headers)
        if release is None:
            continue
        if normalise_version(str(release.get("tag_name") or "")) == wanted:
            return release

    releases = github_releases(owner, repo, headers)
    if not releases:
        raise SourceError(f"{owner}/{repo} has no releases")

    for release in releases:
        if normalise_version(str(release.get("tag_name") or "")) == wanted:
            return release
    for release in releases:
        tag = normalise_version(str(release.get("tag_name") or ""))
        if wanted and tag.startswith(wanted):
            return release
    for release in releases:
        for asset in github_apk_assets(release):
            if wanted in normalise_version(str(asset.get("name") or "")):
                return release
    raise SourceError(f"{owner}/{repo} has no release matching version {version}")


def resolve_github(version: str, page_url: str) -> tuple[str, str, str]:
    target = github_release_target(page_url)
    if target is None:
        raise SourceError(f"{page_url} is not a GitHub repository or release page")
    owner, repo, tag = target
    headers = github_headers()

    if tag:
        data = api_json(
            f"{GITHUB_API}/{owner}/{repo}/releases/tags/"
            f"{urllib.parse.quote(tag, safe='')}",
            headers,
        )
    elif version:
        data = github_release_for_version(owner, repo, version, headers)
    else:
        data = api_json(f"{GITHUB_API}/{owner}/{repo}/releases/latest", headers)
    if not isinstance(data, dict):
        raise SourceError(f"{owner}/{repo}: GitHub returned an unexpected release")

    release_tag = str(data.get("tag_name") or tag)
    assets = github_apk_assets(data)
    if not assets:
        raise SourceError(
            f"{owner}/{repo}'s {release_tag or 'latest'} release has no APK asset"
        )

    # Prefer an asset that names the requested version when the release has one;
    # a release selected by its tag is authoritative even without it.
    wanted = normalise_version(version)
    if wanted:
        matching = [
            asset
            for asset in assets
            if wanted in normalise_version(str(asset.get("name") or ""))
        ]
        if matching:
            assets = matching

    def rank(asset: dict) -> tuple[int, int, str]:
        name = str(asset.get("name") or "")
        # A plain APK needs no extraction; bundles are handled just as well.
        return (0 if name.lower().endswith(".apk") else 1, len(name), name.lower())

    chosen = min(assets, key=rank)
    return (
        str(chosen["browser_download_url"]),
        "",
        f"{release_tag or 'latest'} {chosen.get('name')}",
    )


# ---------------------------------------------------------------------------
# APKCombo

APKCOMBO = "https://apkcombo.com"
APKCOMBO_RESERVED_SLUGS = {
    "search",
    "category",
    "articles",
    "about",
    "apk-downloader",
}


def apkcombo_page_package(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parsed.netloc.lower() not in ("apkcombo.com", "www.apkcombo.com"):
        return ""
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() in APKCOMBO_RESERVED_SLUGS:
        return ""
    package = parts[1]
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", package):
        return ""
    return package


def is_apkcombo_page(url: str) -> bool:
    return bool(apkcombo_page_package(url))


def apkcombo_page_base(url: str, package: str) -> str:
    if apkcombo_page_package(url) != package:
        return ""
    parts = [part for part in urllib.parse.urlsplit(url).path.split("/") if part]
    return f"{APKCOMBO}/{parts[0]}/{package}"


def apkcombo_decode_r2(url: str) -> str:
    query = urllib.parse.urlsplit(url).query
    token = urllib.parse.parse_qs(query).get("u", [""])[0]
    decoded = urllib.parse.unquote(token)
    parts = urllib.parse.urlsplit(decoded)
    if not parts.scheme or not parts.netloc:
        return ""
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            urllib.parse.quote(parts.path, safe="/"),
            urllib.parse.urlencode(pairs, doseq=True, safe="/:_-."),
            parts.fragment,
        )
    )


def apkcombo_download_link(markup: str) -> str:
    flat = markup.replace("\\/", "/").replace("\\u0026", "&")
    for match in re.finditer(
        r"https://apkcombo\.com/d\?u=[A-Za-z0-9_=+%./-]+|/r2\?u=[A-Za-z0-9_=+%./-]+",
        flat,
    ):
        link = html_lib.unescape(match.group(0))
        if link.startswith("/r2?"):
            decoded = apkcombo_decode_r2(link)
            if decoded:
                return decoded
        elif link.startswith("http"):
            return link
    match = re.search(r'"download_url"\s*:\s*"([^"]+)"', flat)
    if match:
        link = html_lib.unescape(match.group(1)).replace("\\/", "/")
        if link.startswith("http"):
            return link
    match = re.search(r'https://download\.apkcombo\.com/[^"\'<>\s]+', flat)
    return html_lib.unescape(match.group(0)) if match else ""


def resolve_apkcombo_page(
    fetcher: Fetcher, package: str, version: str, page_url: str
) -> tuple[str, str, str]:
    base = apkcombo_page_base(page_url, package)
    if not base:
        raise SourceError(f"{page_url} is not the APKCombo page for {package}")
    if version:
        safe_version = urllib.parse.quote(version.replace(" ", "-"), safe="._-")
        pages = [
            f"{base}/download/phone-{safe_version}-{extension}"
            for extension in ("apk", "xapk", "apks")
        ]
    else:
        pages = [f"{base}/download/apk"]

    problems: list[str] = []
    for url in pages:
        try:
            link = apkcombo_download_link(fetcher.text(url))
            if not link:
                # The variant links are rendered client-side, so a plain fetch can
                # return the page without them; let the solver run the page.
                link = apkcombo_download_link(fetcher.solved_text(url))
            if link:
                log(f"apkcombo: {url} -> file")
                return link, "", f"apkcombo {version or 'latest'}"
            problems.append(f"{url}: no download link on the page")
        except (FetchError, SourceError) as exc:
            problems.append(f"{url}: {exc}")
    raise SourceError("; ".join(problems) or "no APKCombo download link")


def resolve_apkcombo(
    fetcher: Fetcher, package: str, name: str, version: str
) -> tuple[str, str, str]:
    queries = [query for query in (package, name) if query]
    problems: list[str] = []
    seen: set[str] = set()
    for query in queries:
        try:
            markup = fetcher.text(f"{APKCOMBO}/?s={urllib.parse.quote(query)}")
        except FetchError as exc:
            problems.append(f"search '{query}': {exc}")
            continue
        pages: list[str] = []
        for match in re.finditer(
            r'href="(https://apkcombo\.com/[^"/]+/[^"/?#]+/)', markup
        ):
            base = apkcombo_page_base(match.group(1), package)
            if base and base not in pages:
                pages.append(base)
        if not pages:
            problems.append(f"search '{query}': no page for {package}")
            continue
        log(f"apkcombo: search '{query}' matched {len(pages)} page(s)")
        for base in pages[:3]:
            if base in seen:
                continue
            seen.add(base)
            try:
                return resolve_apkcombo_page(fetcher, package, version, base)
            except (FetchError, SourceError) as exc:
                problems.append(f"{base}: {exc}")
    raise SourceError("; ".join(problems) or "no APKCombo result")


# ---------------------------------------------------------------------------
# Direct URL


def resolve_direct(fetcher: Fetcher, url: str) -> tuple[str, str, str]:
    return url, "", "issue apk_url"


# ---------------------------------------------------------------------------
# Extraction


def find_base_module(archive: zipfile.ZipFile, names: list[str]) -> str:
    candidates = [name for name in names if name.lower().endswith(".apk")]
    if not candidates:
        raise SourceError("the bundle has no .apk module")

    def has_manifest(name: str) -> bool:
        try:
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as module:
                return "AndroidManifest.xml" in module.namelist()
        except (zipfile.BadZipFile, OSError):
            return False

    def preferred(name: str) -> int:
        base = Path(name).name.lower()
        if base in ("base.apk", "base-master.apk"):
            return 0
        if base.startswith("base-"):
            return 1
        return 2

    for name in sorted(candidates, key=lambda item: (preferred(item), -archive.getinfo(item).file_size)):
        if has_manifest(name):
            return name
    raise SourceError("the bundle has no module with an AndroidManifest.xml")


def extract_app_file(download: Path, out_dir: Path, url: str) -> dict[str, Path | str]:
    if not is_zip(download):
        raise SourceError("the download is not a ZIP/APK")

    for stale in list(out_dir.glob("app.apk")) + list(out_dir.glob("app.apkm")):
        remove_file(stale)
    for stale in list(out_dir.glob("app.xapk")) + list(out_dir.glob("app.apks")):
        remove_file(stale)
    remove_file(out_dir / "base.apk")

    try:
        archive = zipfile.ZipFile(download)
    except zipfile.BadZipFile as exc:
        raise SourceError(f"unreadable ZIP: {exc}") from exc

    module_name = ""
    with archive:
        names = archive.namelist()
        if "AndroidManifest.xml" in names:
            file_type = "APK"
            app_path = out_dir / "app.apk"
        else:
            if not any(name.lower().endswith(".apk") for name in names):
                raise SourceError("the archive has no root manifest and no .apk modules")
            if "toc.pb" in names:
                file_type = "APKS"
            elif "manifest.json" in names:
                file_type = "XAPK"
            elif "info.json" in names:
                file_type = "APKM"
            else:
                lowered = url.lower().split("?")[0]
                if lowered.endswith(".xapk"):
                    file_type = "XAPK"
                elif lowered.endswith(".apks"):
                    file_type = "APKS"
                else:
                    file_type = "APKM"
            app_path = out_dir / f"app.{file_type.lower()}"
            module_name = find_base_module(archive, names)
            # Copy the base module out while the archive is still open; the download is
            # moved only after it closes (Windows keeps its handle until then).
            with archive.open(module_name) as source, (out_dir / "base.apk").open("wb") as target:
                shutil.copyfileobj(source, target)

    move_file(download, app_path)
    if not module_name:
        shutil.copyfile(app_path, out_dir / "base.apk")

    base_path = out_dir / "base.apk"
    if not is_zip(base_path):
        raise SourceError("the extracted base APK is not a ZIP")
    return {"file_type": file_type, "app_path": app_path, "base_path": base_path}


# ---------------------------------------------------------------------------
# Main


def load_issue(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_issue(path: Path, meta: dict) -> None:
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def try_source(
    label: str,
    url: str,
    referer: str,
    fetcher: Fetcher,
    out_dir: Path,
    package: str,
    version: str,
) -> dict:
    download = out_dir / "app.download"
    remove_file(download)
    log(f"{label}: downloading {url}")
    fetcher.download(url, download, referer)
    try:
        extracted = extract_app_file(download, out_dir, url)
        identity = verify_identity(extracted["base_path"], package, version)
    except Exception as exc:
        remove_file(download)
        for pattern in ("app.apk", "app.apkm", "app.xapk", "app.apks", "base.apk"):
            remove_file(out_dir / pattern)
        raise SourceError(str(exc)) from exc

    size = Path(extracted["app_path"]).stat().st_size
    digest = hashlib.sha256()
    with Path(extracted["app_path"]).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    log(
        f"{label}: {identity.get('package')} {identity.get('versionName') or '?'} "
        f"({extracted['file_type']}, {size} bytes)"
    )
    return {
        "source": label,
        "url": url,
        "file_type": extracted["file_type"],
        "app_path": extracted["app_path"],
        "base_path": extracted["base_path"],
        "size": size,
        "sha256": digest.hexdigest(),
        "identity": identity,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    runner_temp = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    parser.add_argument(
        "--issue-json",
        default=os.environ.get("ISSUE_JSON") or str(Path(runner_temp) / "issue.json"),
    )
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--package", default="")
    parser.add_argument("--name", default="")
    parser.add_argument("--version", default="")
    parser.add_argument("--url", default="")
    parser.add_argument(
        "--source",
        default="",
        choices=(
            "",
            "direct",
            "apkmirror",
            "uptodown",
            "apkpure",
            "fdroid",
            "apkcombo",
            "github",
        ),
        help="try one source only (diagnostics)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="resolve the link but download nothing"
    )
    args = parser.parse_args()

    issue_path = Path(args.issue_json)
    meta = load_issue(issue_path)
    package = args.package or str(meta.get("package_name") or "").strip()
    name = args.name or str(meta.get("app_name") or "").strip()
    version = (
        args.version
        or str(meta.get("requested_version") or "").strip()
        or str(meta.get("apk_version") or "").strip()
    )
    if version.lower() in ("latest", "any", "newest", "none"):
        version = ""
    direct_url = args.url or str(meta.get("apk_url") or "").strip()

    if not re.match(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$", package):
        print(f"::error::fetch_apk: no valid package id (got {package!r})", flush=True)
        return 2

    if args.out_dir:
        out_dir = Path(args.out_dir)
    elif meta.get("apk_path"):
        out_dir = Path(str(meta["apk_path"])).parent
    else:
        out_dir = Path(runner_temp) / "input"
    out_dir.mkdir(parents=True, exist_ok=True)
    remove_file(out_dir / "app.download")

    log(f"package: {package}")
    log(f"version: {version or 'latest'}")
    log(f"out dir: {out_dir}")

    fetcher = Fetcher()
    if fetcher.session is None:
        warn("curl_cffi is not installed; plain curl and the solver handle Cloudflare")

    provided = ""
    if direct_url:
        if is_uptodown_page(direct_url):
            provided = "uptodown"
        elif is_github_release_page(direct_url):
            provided = "github"
        elif is_fdroid_page(direct_url):
            provided = "fdroid"
        elif is_apkcombo_page(direct_url):
            provided = "apkcombo"
        else:
            provided = "direct"

    plan = []
    if provided == "uptodown" and args.source in ("", "direct", "uptodown"):
        plan.append(
            (
                "uptodown page",
                lambda: resolve_uptodown_page(fetcher, package, version, direct_url),
            )
        )
    elif provided == "github" and args.source in ("", "direct", "github"):
        plan.append(
            ("github release", lambda: resolve_github(version, direct_url))
        )
    elif provided == "fdroid" and args.source in ("", "direct", "fdroid"):
        plan.append(("fdroid page", lambda: resolve_fdroid(package, version)))
    elif provided == "apkcombo" and args.source in ("", "direct", "apkcombo"):
        plan.append(
            (
                "apkcombo page",
                lambda: resolve_apkcombo_page(fetcher, package, version, direct_url),
            )
        )
    elif provided == "direct" and args.source in ("", "direct"):
        plan.append(("issue apk_url", lambda: resolve_direct(fetcher, direct_url)))
    if args.source in ("", "apkmirror"):
        plan.append(
            (
                "apkmirror",
                lambda: resolve_apkmirror(fetcher, package, name, version),
            )
        )
    if args.source in ("", "uptodown"):
        plan.append(
            ("uptodown", lambda: resolve_uptodown(fetcher, package, name, version))
        )
    if args.source in ("", "apkpure"):
        plan.append(("apkpure", lambda: resolve_apkpure(package, version)))
    if args.source in ("", "fdroid"):
        plan.append(("fdroid", lambda: resolve_fdroid(package, version)))
    if args.source in ("", "apkcombo"):
        plan.append(
            ("apkcombo", lambda: resolve_apkcombo(fetcher, package, name, version))
        )

    failures: list[str] = []
    for label, resolver in plan:
        try:
            url, referer, detail = resolver()
        except (FetchError, SourceError) as exc:
            failures.append(f"{label}: {exc}")
            warn(f"{label}: {exc}")
            continue

        if args.dry_run:
            log(f"{label}: would download {url} ({detail})")
            return 0
        try:
            result = try_source(
                label, url, referer, fetcher, out_dir, package, version
            )
        except (FetchError, SourceError) as exc:
            failures.append(f"{label}: {exc}")
            warn(f"{label}: {exc}")
            continue

        meta.update(
            {
                "package_name": package,
                "apk_url": result["url"],
                "apk_path": str(result["app_path"]),
                "base_apk_path": str(result["base_path"]),
                "file_type": result["file_type"],
                "apk_size": result["size"],
                "apk_sha256": result["sha256"],
                "apk_version": result["identity"].get("versionName")
                or result["identity"].get("versionCode", ""),
                "apk_source": result["source"],
            }
        )
        if issue_path.is_file():
            save_issue(issue_path, meta)
        log(f"app file: {result['app_path']}")
        log(f"base APK: {result['base_path']}")
        log(f"next: {ROOT / 'agent.sh'} decompile")
        return 0

    summary = (
        f"could not download {package} {version or '(latest)'} from an allowed source: "
        + " | ".join(failures)
    )
    # The failure comment on the issue reads this file, so the requester sees why.
    try:
        (issue_path.parent / "prepare-error.txt").write_text(
            "download failed: " + summary + "\n", encoding="utf-8"
        )
    except OSError:
        pass
    print("::error::fetch_apk: " + summary, flush=True)
    for pattern in ("app.apk", "app.apkm", "app.xapk", "app.apks", "base.apk", "app.download"):
        remove_file(out_dir / pattern)
    return 1


if __name__ == "__main__":
    sys.exit(main())
