#!/usr/bin/env bash
# Fetch a Cloudflare-protected page or file the way the reference APK builder
# (FiorenMas/Revanced-And-Revanced-Extended-Non-Root) does.
#
#   cf_fetch.sh URL OUTPUT [REFERER]
#     OUTPUT   file to write, or "-" to print a solved page to stdout
#     REFERER  optional Referer header; some mirrors' download links require it
#
# Order: FlareSolverr ($FLARESOLVERR_URL, default http://127.0.0.1:8191), then
# CloudflareBypassForScraping ($CFB_URL, default http://127.0.0.1:8000), then a plain curl for
# hosts that are not challenged at all.
#
# A cf_clearance cookie only passes together with the User-Agent that solved it (and from the
# IP that solved it), so both are cached per host under $CF_FETCH_CACHE and replayed on every
# follow-up request. Fetching with a default UA after a successful solve is what gets the
# challenge page back. When a download returns HTML instead of a ZIP, the solve is refreshed
# and the download retried up to $CF_FETCH_TRIES times (default 3).
set -uo pipefail

URL=${1:-}
OUT=${2:-}
REFERER=${3:-}
if [ -z "$URL" ] || [ -z "$OUT" ]; then
  echo "usage: $0 URL OUTPUT [REFERER]   (OUTPUT '-' prints a solved page)" >&2
  exit 2
fi

FS_URL=${FLARESOLVERR_URL:-http://127.0.0.1:8191}
CFB_URL=${CFB_URL:-http://127.0.0.1:8000}
TRIES=${CF_FETCH_TRIES:-3}
CACHE=${CF_FETCH_CACHE:-${TMPDIR:-/tmp}/cf-fetch-cache}
HOST=$(python3 -c 'import re,sys,urllib.parse
h = urllib.parse.urlsplit(sys.argv[1]).netloc or "unknown"
print(re.sub(r"[^A-Za-z0-9._-]", "_", h))' "$URL")
STATE="$CACHE/$HOST"
DEFAULT_UA='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$CACHE" 2>/dev/null || true

UA=""
COOKIES=""
log() { printf '[cf_fetch] %s\n' "$*" >&2; }

load_state() {
  COOKIES=""
  UA=""
  [ -s "$STATE.cookie" ] && COOKIES=$(cat "$STATE.cookie")
  [ -s "$STATE.ua" ] && UA=$(cat "$STATE.ua")
  # cf_clearance is short-lived; older state is a guess, not a shortcut.
  if [ -n "$COOKIES" ] && [ -s "$STATE.ts" ]; then
    if [ $(( $(date +%s) - $(cat "$STATE.ts") )) -gt 600 ]; then
      COOKIES=""
      UA=""
    fi
  fi
}

save_state() {
  cp "$TMP/state.cookie" "$STATE.cookie" 2>/dev/null || true
  cp "$TMP/state.ua" "$STATE.ua" 2>/dev/null || true
  date +%s > "$STATE.ts" 2>/dev/null || true
}

# FlareSolverr 3.x answers {"status":"ok","solution":{"response":...,"cookies":[...],
# "userAgent":...}}; a failed solve is {"status":"error","message":...} with no solution.
fs_solve() {
  local url=$1 body="$TMP/fs.json"
  if ! curl -sS --max-time 150 -X POST "$FS_URL/v1" -H 'Content-Type: application/json' \
      -d "$(python3 -c 'import json,sys; print(json.dumps({"cmd": "request.get", "url": sys.argv[1], "maxTimeout": 120000}))' "$url")" \
      -o "$body" 2>"$TMP/fs.err"; then
    log "FlareSolverr unreachable: $(tr -d '\n' < "$TMP/fs.err" 2>/dev/null)"
    return 1
  fi
  python3 - "$body" "$TMP/page.html" "$TMP/state" <<'PY'
import json
import sys

body, html_path, state = sys.argv[1:4]
try:
    with open(body, encoding="utf-8", errors="replace") as fh:
        data = json.load(fh)
except Exception as exc:
    sys.stderr.write("FlareSolverr sent no JSON: %s\n" % exc)
    sys.exit(1)
if data.get("status") != "ok":
    sys.stderr.write("FlareSolverr: %s\n" % (data.get("message") or data.get("status") or "no status"))
    sys.exit(1)
sol = data.get("solution") or {}
html = sol.get("response") or ""
if not html:
    sys.stderr.write("FlareSolverr returned an empty page\n")
    sys.exit(1)
with open(html_path, "w", encoding="utf-8", errors="replace") as fh:
    fh.write(html)
pairs = []
for cookie in sol.get("cookies") or []:
    name = str(cookie.get("name") or "").strip()
    value = str(cookie.get("value") or "").replace("\t", " ").replace("\n", " ").strip()
    if name:
        pairs.append("%s=%s" % (name, value))
with open(state + ".cookie", "w", encoding="utf-8") as fh:
    fh.write("; ".join(pairs))
with open(state + ".ua", "w", encoding="utf-8") as fh:
    fh.write(str(sol.get("userAgent") or ""))
PY
}

# CloudflareBypassForScraping: GET /html?url=... returns the page and hands back the cookies
# and UA it used as x-cf-bypasser-* response headers.
cfb_solve() {
  local url=$1 code
  code=$(curl -sS --max-time 150 -G --data-urlencode "url=$url" -D "$TMP/cfb.headers" \
           -o "$TMP/page.html" -w '%{http_code}' "$CFB_URL/html" 2>"$TMP/cfb.err") || code=""
  if [ "$code" != "200" ] || [ ! -s "$TMP/page.html" ]; then
    log "CloudflareBypassForScraping failed (HTTP ${code:-none}): $(tr -d '\n' < "$TMP/cfb.err" 2>/dev/null)"
    return 1
  fi
  python3 - "$TMP/cfb.headers" "$TMP/state" <<'PY'
import sys

headers, state = sys.argv[1:3]
cookies = ua = ""
with open(headers, encoding="utf-8", errors="replace") as fh:
    for line in fh:
        name, _, value = line.partition(":")
        key = name.strip().lower()
        if key == "x-cf-bypasser-cookies":
            cookies = value.strip()
        elif key == "x-cf-bypasser-user-agent":
            ua = value.strip()
if not ua:
    sys.stderr.write("CloudflareBypassForScraping returned no user-agent header\n")
    sys.exit(1)
with open(state + ".cookie", "w", encoding="utf-8") as fh:
    fh.write(cookies)
with open(state + ".ua", "w", encoding="utf-8") as fh:
    fh.write(ua)
PY
}

solve() {
  local url=$1
  rm -f "$TMP/state.cookie" "$TMP/state.ua"
  if fs_solve "$url"; then
    log "solved by FlareSolverr"
  elif cfb_solve "$url"; then
    log "solved by CloudflareBypassForScraping"
  else
    log "no solver could fetch $url"
    return 1
  fi
  COOKIES=$(cat "$TMP/state.cookie" 2>/dev/null || true)
  UA=$(cat "$TMP/state.ua" 2>/dev/null || true)
  save_state
}

fetch() {
  local url=$1 out=$2
  local args=(-fsSL --compressed --max-time 300 --retry 2
    -A "${UA:-$DEFAULT_UA}"
    -H 'Accept: */*'
    -H 'Accept-Language: en-US,en;q=0.9')
  [ -n "$COOKIES" ] && args+=(-H "Cookie: $COOKIES")
  [ -n "$REFERER" ] && args+=(-H "Referer: $REFERER")
  curl "${args[@]}" -o "$out" "$url"
}

is_archive() {
  [ -s "$1" ] || return 1
  local magic
  magic=$(head -c 4 "$1" | od -An -tx1 | tr -d ' \n')
  [ "$magic" = "504b0304" ] || [ "$magic" = "504b0506" ]
}

looks_blocked() {
  [ -s "$1" ] || return 0
  head -c 4096 "$1" | grep -qiE 'just a moment|cf-chl|attention required|enable javascript and cookies'
}

case "$OUT" in
  -)
    # A page is the solve itself: FlareSolverr already rendered it, no second request needed.
    if solve "$URL"; then
      cat "$TMP/page.html"
      exit 0
    fi
    if fetch "$URL" "$TMP/plain" && ! looks_blocked "$TMP/plain"; then
      cat "$TMP/plain"
      exit 0
    fi
    log "could not fetch $URL"
    exit 1
    ;;
esac

case "$OUT" in
  *.apk|*.apkm|*.apks|*.xapk|*.zip) want_zip=1 ;;
  *) want_zip=0 ;;
esac

for attempt in $(seq 1 "$TRIES"); do
  load_state
  [ -n "$COOKIES" ] || solve "$URL"
  load_state
  if fetch "$URL" "$TMP/out"; then
    if [ "$want_zip" -eq 1 ]; then
      if is_archive "$TMP/out"; then
        mv "$TMP/out" "$OUT"
        log "wrote $OUT ($(wc -c < "$OUT") bytes)"
        exit 0
      fi
      log "attempt $attempt/$TRIES: got HTML, not a ZIP; refreshing the solve"
    elif ! looks_blocked "$TMP/out"; then
      mv "$TMP/out" "$OUT"
      log "wrote $OUT ($(wc -c < "$OUT") bytes)"
      exit 0
    else
      log "attempt $attempt/$TRIES: got a challenge page; refreshing the solve"
    fi
  else
    log "attempt $attempt/$TRIES: download failed"
  fi
  rm -f "$STATE.cookie" "$STATE.ua" "$STATE.ts"
  [ "$attempt" -lt "$TRIES" ] && sleep 5
done

log "could not download $URL"
exit 1
