#!/usr/bin/env bash

set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)

if [ -z "${RUNNER_TEMP:-}" ]; then
    echo "agent.sh: RUNNER_TEMP is unset; the caller must pass the workflow's runner temp" >&2
    exit 1
fi
APK_PATH=${APK_PATH:-$RUNNER_TEMP/input/app.apk}
JOB_DIR="$RUNNER_TEMP/agent-job"
BASE_APK_PATH=${BASE_APK_PATH:-$RUNNER_TEMP/input/base.apk}
DECOMPILED_DIR=${DECOMPILED_DIR:-$RUNNER_TEMP/decompiled}
MORPHE_CLI=${MORPHE_CLI:-$RUNNER_TEMP/morphe-cli.jar}
ISSUE_JSON=${ISSUE_JSON:-$RUNNER_TEMP/issue.json}
CF_FETCH=${CF_FETCH:-$ROOT/.github/scripts/cf_fetch.sh}
PATCH_ROOT=${PATCH_ROOT:-$ROOT/patches/src/main/kotlin/app/template/patches}

AI_PATCH=${AI_PATCH:-$RUNNER_TEMP/ai_patch.py}
[ -f "$AI_PATCH" ] || AI_PATCH=$ROOT/.github/scripts/ai_patch.py

say() { printf '%s\n' "$*"; }
die() { printf 'agent.sh: %s\n' "$*" >&2; exit 1; }

issue_field() {
    python3 - "$ISSUE_JSON" "$1" <<'PY' 2>/dev/null || true
import json, sys
try:
    meta = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    meta = {}
value = meta.get(sys.argv[2])
print(value if value not in (None, "") else "")
PY
}

# The issue may already point at an app file, or a previous fetch may have left one in the
# input directory. Either is a valid reason not to treat a mirror search miss as fatal.
find_app_file() {
    local candidate
    for candidate in "$(issue_field apk_path)" "$RUNNER_TEMP/input/app.apk" \
                     "$RUNNER_TEMP/input/app.xapk" "$RUNNER_TEMP/input/app.apkm" \
                     "$RUNNER_TEMP/input/app.apks"; do
        [ -n "$candidate" ] || continue
        if [ -s "$candidate" ]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

# prepare records input/app.apk before the agent has downloaded anything, and the workflow
# exports that path to later steps. After a bundle fetch the real file is app.xapk (or
# .apkm/.apks), so prefer the path agent.sh recorded once that file exists.
recorded_apk=$(issue_field apk_path)
if [ -n "$recorded_apk" ] && [ -s "$recorded_apk" ]; then
    APK_PATH=$recorded_apk
fi

cmd_status() {
    say "== paths =="
    say "APK_URL=$(issue_field apk_url)"
    say "APK_PATH=$APK_PATH"
    say "BASE_APK_PATH=$BASE_APK_PATH"
    say "DECOMPILED_DIR=$DECOMPILED_DIR"
    say "MORPHE_CLI=$MORPHE_CLI"
    say "CF_FETCH=$CF_FETCH"
    say "FLARESOLVERR_URL=${FLARESOLVERR_URL:-unset}"
    say "CFB_URL=${CFB_URL:-unset}"
    say "EXAMPLE_PATCHES_DIR=${EXAMPLE_PATCHES_DIR:-unset}"
    say "REFERENCE_MATCHES=${REFERENCE_MATCHES:-unset}"
    say "WORKSPACE=$ROOT"

    say "== issue =="
    python3 - "$ISSUE_JSON" <<'PY' 2>/dev/null || say "issue.json missing at $ISSUE_JSON"
import json, sys
try:
    meta = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as exc:
    raise SystemExit("issue.json unreadable: %s" % exc)
for key in ("app_name", "package_name", "apk_version", "requested_version", "apk_url",
            "file_type", "request"):
    print("%s: %s" % (key, meta.get(key) or "-"))
PY

    say "== state =="
    for pair in "app file:$APK_PATH" "base apk:$BASE_APK_PATH" "decompiled:$DECOMPILED_DIR/apktool.yml" \
                "morphe cli:$MORPHE_CLI"; do
        label=${pair%%:*}
        path=${pair#*:}
        if [ -e "$path" ]; then
            say "$label: present ($path)"
        else
            say "$label: missing ($path)"
        fi
    done
    say "patch dirs: $(ls -1 "$PATCH_ROOT" 2>/dev/null | tr '\n' ' ')"
}

# The workflow creates a placeholder patch skeleton before the model starts. `snapshot`
# records the paths and hashes that exist then, so `changed` can tell a real patch from that
# untouched scaffold and `progress` can stop a run that cannot produce anything.
cmd_snapshot() {
    cd "$ROOT" || die "cannot enter $ROOT"
    list=$RUNNER_TEMP/scaffold-files.txt
    hashes=$RUNNER_TEMP/scaffold-hashes.txt
    git status --porcelain -uall 2>/dev/null | sed 's/^...//' | sort > "$list"
    : > "$hashes"
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        [ -f "$path" ] || continue
        # Normalise the separator: GNU sha256sum uses two spaces, MSYS uses " *".
        digest=$(sha256sum "$path" 2>/dev/null | cut -d' ' -f1)
        [ -n "$digest" ] && printf '%s  %s\n' "$digest" "$path" >> "$hashes"
    done < "$list"
    say "snapshot: $(wc -l < "$list" | tr -d ' ') pre-agent path(s)"
}

cmd_changed() {
    cd "$ROOT" || die "cannot enter $ROOT"
    list=$RUNNER_TEMP/scaffold-files.txt
    hashes=$RUNNER_TEMP/scaffold-hashes.txt
    changed=$(git status --porcelain -uall 2>/dev/null | sed 's/^...//' | sort)
    [ -n "$changed" ] || return 1
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        # A new path, or a scaffold file whose content differs from the snapshot, is real
        # work; scaffold files that still match are the workflow's own placeholders.
        if [ ! -f "$list" ] || ! grep -Fxq "$path" "$list"; then
            say "changed: $path"
            return 0
        fi
        old=$(grep -F "  $path" "$hashes" 2>/dev/null | head -n 1 | cut -d' ' -f1)
        new=$(sha256sum "$path" 2>/dev/null | cut -d' ' -f1)
        if [ -z "$old" ] || [ "$old" != "$new" ]; then
            say "changed scaffold: $path"
            return 0
        fi
    done <<< "$changed"
    return 1
}

cmd_progress() {
    app=$(find_app_file) || app=""
    if [ -z "$app" ]; then
        say "blocked|no APK was downloaded"
        return 4
    fi

    if ! cmd_changed >/dev/null 2>&1; then
        say "blocked|the only changed files are the prepare scaffold"
        return 5
    fi

    say "ready|$app"
    return 0
}

cmd_decompile() {
    [ -s "$BASE_APK_PATH" ] || die "no base APK at $BASE_APK_PATH; the workflow downloads it before the agent starts"
    if [ -f "$DECOMPILED_DIR/apktool.yml" ]; then
        say "already decompiled: $DECOMPILED_DIR"
        return 0
    fi
    command -v apktool >/dev/null 2>&1 || die "apktool is not on PATH"
    mkdir -p "$(dirname "$DECOMPILED_DIR")" || die "cannot create $(dirname "$DECOMPILED_DIR")"
    say "decompiling $BASE_APK_PATH -> $DECOMPILED_DIR (once)"
    apktool d -f -o "$DECOMPILED_DIR" "$BASE_APK_PATH" || die "apktool failed"
    say "decompiled: $DECOMPILED_DIR"
}

cmd_refs() {
    say "EXAMPLE_PATCHES_DIR=${EXAMPLE_PATCHES_DIR:-unset}"
    say "REFERENCE_MATCHES=${REFERENCE_MATCHES:-unset}"
    if [ -n "${REFERENCE_MATCHES:-}" ] && [ -f "$REFERENCE_MATCHES" ]; then
        say "== reference paths for this app =="
        sed -n '1,12p' "$REFERENCE_MATCHES"
    fi
    if [ -n "${EXAMPLE_PATCHES_DIR:-}" ] && [ -d "$EXAMPLE_PATCHES_DIR" ]; then
        say "== example patch owners =="
        ls -1 "$EXAMPLE_PATCHES_DIR" 2>/dev/null | head -n 12
    fi
    say "== this repo's patches =="
    ls -1 "$PATCH_ROOT" 2>/dev/null
}

cmd_skeleton() {
    slug=${1:-}
    mkdir -p "$PATCH_ROOT" || die "cannot create $PATCH_ROOT"
    python3 - "$slug" "$ISSUE_JSON" "$PATCH_ROOT" <<'PY'
import json, os, re, sys

slug, issue_path, patch_root = sys.argv[1:4]
try:
    meta = json.load(open(issue_path, encoding="utf-8"))
except Exception:
    meta = {}

package = (meta.get("package_name") or "").strip()
if not package:
    raise SystemExit("no package_name in %s; run: agent.sh status" % issue_path)

app = (meta.get("app_name") or slug or "App").strip()
if not slug:
    slug = re.sub(r"[^a-z0-9]+", "", app.lower()) or "app"
    slug = slug if slug[0].isalpha() else "app" + slug
words = re.findall(r"[A-Za-z0-9]+", app) or ["App"]
base = "".join(word[:1].upper() + word[1:] for word in words)
if base.lower().endswith("patch"):
    base = base[:-5] or "App"
camel = base[:1].lower() + base[1:]
constant = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_") or "APP"

file_type = (meta.get("file_type") or "APK").upper()
if file_type not in ("APK", "APKM", "XAPK", "APKS"):
    file_type = "APK"
request = (meta.get("request") or "Add support for %s." % app).strip()


def kotlin(value):
    """One-line Kotlin string literal: drop what would need escaping."""
    return re.sub(r'[$`\\"]', "", value).replace("\r", " ").replace("\n", " ").strip()


target = os.path.join(patch_root, slug)
if os.path.isdir(target):
    raise SystemExit("patch directory already exists: %s" % target)
os.makedirs(target)

patch_file = os.path.join(target, base + "Patch.kt")
with open(patch_file, "w", encoding="utf-8", newline="\n") as handle:
    handle.write(
        """package app.template.patches.{slug}

import app.morphe.patcher.extensions.InstructionExtensions.addInstructions
import app.morphe.patcher.patch.ApkFileType
import app.morphe.patcher.patch.AppTarget
import app.morphe.patcher.patch.Compatibility
import app.morphe.patcher.patch.patch

/**
 * PLACEHOLDER: this skeleton compiles but does nothing useful yet. Replace the placeholder
 * fingerprint in Fingerprints.kt with a real one found in the decompiled tree, then replace
 * the body below with the change that file needs.
 */
val COMPATIBILITY_{constant} = Compatibility(
    name = "{app}",
    packageName = "{package}",
    apkFileType = ApkFileType.{file_type},
    appIconColor = 0xFF0045,
    targets = listOf(AppTarget(version = null))
)

@Suppress("unused")
val {val_name} = patch(
    name = "{app}",
    description = "{request}",
    default = true
) {{
    compatibleWith(COMPATIBILITY_{constant})

    execute {{
        EntryPointFingerprint.method.addInstructions(0, "return-void")
    }}
}}
""".format(
            slug=slug, constant=constant, app=kotlin(app), package=kotlin(package),
            file_type=file_type, request=kotlin(request), val_name=camel + "Patch",
        )
    )

fingerprint_file = os.path.join(target, "Fingerprints.kt")
descriptor = "L" + package.replace(".", "/") + "/MainActivity;"
with open(fingerprint_file, "w", encoding="utf-8", newline="\n") as handle:
    handle.write(
        """package app.template.patches.{slug}

import app.morphe.patcher.Fingerprint

/**
 * PLACEHOLDER: this fingerprint does not describe the app yet and Morphe CLI will refuse to
 * apply the patch until it does. Find the real class and method in the decompiled tree, then
 * replace definingClass, name, returnType and parameters with what you found.
 */
internal object EntryPointFingerprint : Fingerprint(
    definingClass = "{descriptor}",
    name = "onCreate",
    returnType = "V",
    parameters = listOf("Landroid/os/Bundle;")
)
""".format(slug=slug, descriptor=descriptor)
    )

print("created %s" % target)
print("  %s" % patch_file)
print("  %s" % fingerprint_file)
PY
}

# Codex's shell tool kills a command after 10 s unless the model passes timeout_ms, and a
# weak model forgets. Codex has no config key for that default (0.94 has only the hardcoded
# DEFAULT_EXEC_COMMAND_TIMEOUT_MS), so every slow phase is detached here and the shell
# timeout can no longer destroy work: if the call dies, `agent.sh wait` collects the result.
job_pid() { cat "$JOB_DIR/pid" 2>/dev/null; }
job_running() { pid=$(job_pid); [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; }

start_job() { # subcommand and its arguments
    mkdir -p "$JOB_DIR" || die "cannot create $JOB_DIR"
    if job_running; then
        say "a phase is still running; run 'agent.sh wait' before starting another"
        return 1
    fi
    rm -f "$JOB_DIR/out" "$JOB_DIR/rc" "$JOB_DIR/pid"
    cat > "$JOB_DIR/worker.sh" <<'SH'
#!/usr/bin/env bash
out=$1; rc=$2; shift 2
AGENT_BG_CHILD=1 "$@" >"$out" 2>&1
echo $? >"$rc"
SH
    chmod +x "$JOB_DIR/worker.sh" 2>/dev/null || true
    if command -v setsid >/dev/null 2>&1; then
        setsid "$JOB_DIR/worker.sh" "$JOB_DIR/out" "$JOB_DIR/rc" bash "$0" "$@" >/dev/null 2>&1 &
    else
        nohup "$JOB_DIR/worker.sh" "$JOB_DIR/out" "$JOB_DIR/rc" bash "$0" "$@" >/dev/null 2>&1 &
    fi
    echo $! > "$JOB_DIR/pid"
    say "started job $! in the background; it survives the shell timeout"
}

report_job() {
    [ -f "$JOB_DIR/out" ] && { echo "--- output ---"; tail -n 300 "$JOB_DIR/out" || true; }
    rc=$(cat "$JOB_DIR/rc" 2>/dev/null || echo 1)
    say "exit code: $rc"
    rm -f "$JOB_DIR/pid"
    return "$rc"
}

wait_job() { # seconds to wait; 0 waits until the phase ends
    limit=${1:-8}
    if [ ! -f "$JOB_DIR/pid" ]; then
        say "no background phase is running"
        return 0
    fi
    start=$(date +%s)
    while job_running; do
        if [ "$limit" -gt 0 ] && [ $(( $(date +%s) - start )) -ge "$limit" ]; then
            say "still running after ${limit}s; run 'agent.sh wait' again"
            tail -n 10 "$JOB_DIR/out" 2>/dev/null || true
            return 0
        fi
        sleep 1
    done
    report_job
}

run_job() {
    start_job "$@" || return 1
    wait_job 0
}

cmd_build() {
    cd "$ROOT" || die "cannot enter $ROOT"
    ./gradlew :patches:buildAndroid --no-daemon --console=plain
}

cmd_apply() {
    [ -s "$BASE_APK_PATH" ] || die "no base APK at $BASE_APK_PATH; the workflow downloads it before the agent starts"
    cd "$ROOT" || die "cannot enter $ROOT"
    say "building the patch bundle"
    ./gradlew :patches:buildAndroid --no-daemon --console=plain || die "build failed; fix the error above"
    say "applying the built bundle with Morphe CLI (the workflow's own check)"
    python3 "$AI_PATCH" verify
}

case "${1:-}" in
    status|"") cmd_status ;;
    wait) shift; wait_job "${1:-8}" ;;
    # Slow phases run detached so a 10 s shell kill cannot throw the work away.
    decompile|build|apply)
        cmd=$1; shift
        if [ "${AGENT_BG_CHILD:-0}" = "1" ]; then
            "cmd_$cmd" "$@"
        else
            run_job "$cmd" "$@"
        fi
        ;;
    refs) cmd_refs ;;
    skeleton) shift; cmd_skeleton "$@" ;;
    snapshot) cmd_snapshot ;;
    changed) cmd_changed ;;
    progress) cmd_progress ;;
    *)
        say "usage: agent.sh status|decompile|refs|skeleton [slug]|snapshot|changed|progress|build|apply|wait [seconds]"
        exit 2
        ;;
esac
