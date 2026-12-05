#!/usr/bin/env bash
# install-hermes-hook.sh — propagate the Hermes TTS hook from the repo to the
# locations Hermes actually loads, stamping the repo path so the installed copy
# resolves the CANONICAL strip_markdown.py / chunks.py instead of guessing.
#
# Two execution surfaces, both stamped here:
#   gateway  agent:end      → ~/.hermes/hooks/afterwords-tts/handler.py
#   direct CLI post_llm_call → ~/.hermes/config.yaml (shell hook path, in repo)
#
# Idempotent. Backs up the previous handler. Does NOT restart the gateway
# (that is the owner's call) — it prints the command to run next.
#
# Usage: bash scripts/install-hermes-hook.sh [--dry-run]
set -uo pipefail

LOCAL_ONLY=false
[ "${1:-}" = "--local-only" ] && LOCAL_ONLY=true
DRY_RUN=false
[ "${1:-}" = "--dry-run" ] && DRY_RUN=true

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_ROOT/hermes/hooks/afterwords-tts/handler.py"
HOOK_DIR="${HERMES_HOME:-$HOME/.hermes}/hooks/afterwords-tts"
DST="$HOOK_DIR/handler.py"

# This repository's supported Python is the authority.  macOS' ambient
# /usr/bin/python3 can be older than the handler's syntax even when the project
# venv is healthy, so never silently use it ahead of the venv.
PYTHON_BIN="${AFTERWORDS_PYTHON:-$REPO_ROOT/.venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
    PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
fi
if [ -z "$PYTHON_BIN" ] || ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
    echo "ERROR: Afterwords requires Python 3.11+ (set AFTERWORDS_PYTHON or create .venv)" >&2
    exit 1
fi

for required in "$SRC" "$REPO_ROOT/strip_markdown.py" "$REPO_ROOT/chunks.py" "$REPO_ROOT/voice_resolution.py"; do
    if [ ! -f "$required" ]; then
        echo "ERROR: missing $required — is REPO_ROOT right? ($REPO_ROOT)" >&2
        exit 1
    fi
done

if $DRY_RUN; then
    echo "would install: $SRC"
    echo "           → $DST"
    echo "would stamp: _REPO_HINT = '$REPO_ROOT'"
    exit 0
fi

mkdir -p "$HOOK_DIR"
STAGE_DIR=$(mktemp -d "$HOOK_DIR/.afterwords-install.XXXXXX") || exit 1
ROLLBACK_DIR="$HOOK_DIR/.afterwords-rollback-$(date +%Y%m%d-%H%M%S)-$$"
RENDERED="$STAGE_DIR/handler.py"
RENDERED_MANIFEST="$STAGE_DIR/HOOK.yaml"
cleanup_stage() { rm -rf "$STAGE_DIR"; }
trap cleanup_stage EXIT

# Stamp the repo path into the installed copy so resolution never falls back to
# a stale ~/.claude/hooks helper.
"$PYTHON_BIN" - "$SRC" "$RENDERED" "$REPO_ROOT" "$LOCAL_ONLY" <<'PYEOF'
import re, sys
src_path, dst_path, repo, local_only = sys.argv[1:]
src = open(src_path).read()
stamped, count = re.subn(r'^_REPO_HINT = .*$', f'_REPO_HINT = {repo!r}', src, count=1, flags=re.M)
if count != 1:
    sys.exit(f"ERROR: could not stamp _REPO_HINT in {src_path}")
if f"_REPO_HINT = {repo!r}" not in stamped:
    sys.exit("ERROR: stamp verification failed")
if local_only == 'true':
    stamped, scope_count = re.subn(
        r'^LOCAL_PLATFORMS = \("cli", "local", ""\)$',
        'LOCAL_PLATFORMS = ("local",)', stamped, count=1, flags=re.M,
    )
    if scope_count != 1:
        sys.exit("ERROR: expected exactly one LOCAL_PLATFORMS scope declaration")
open(dst_path, 'w').write(stamped)
PYEOF
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "ERROR: stamping failed (rc=$rc); installed copy NOT replaced" >&2
    exit "$rc"
fi
cp "$REPO_ROOT/hermes/hooks/afterwords-tts/HOOK.yaml" "$RENDERED_MANIFEST" || exit 1

# Validate the private rendered copy before touching either live file.
"$PYTHON_BIN" - "$RENDERED" <<'PYEOF'
import importlib.util, pathlib, sys
path = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("aw_installed_check", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
report = mod._resolution_report()
print("resolved:  " + report)
if "MISSING" in report:
    sys.exit(f"ERROR: installed handler cannot resolve canonical helpers: {report}")
PYEOF
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "ERROR: rendered handler validation failed; live hook untouched" >&2
    exit "$rc"
fi

# Bind rollback to exact prior bytes, then replace both files.  If either
# replacement or installed readback fails, restore the complete prior set.
mkdir -m 700 "$ROLLBACK_DIR" || exit 1
HAD_HANDLER=0; HAD_MANIFEST=0
[ ! -f "$DST" ] || { cp -p "$DST" "$ROLLBACK_DIR/handler.py" || exit 1; HAD_HANDLER=1; }
[ ! -f "$HOOK_DIR/HOOK.yaml" ] || { cp -p "$HOOK_DIR/HOOK.yaml" "$ROLLBACK_DIR/HOOK.yaml" || exit 1; HAD_MANIFEST=1; }
rollback() {
    if [ "$HAD_HANDLER" = 1 ]; then cp -p "$ROLLBACK_DIR/handler.py" "$DST"; else rm -f "$DST"; fi
    if [ "$HAD_MANIFEST" = 1 ]; then cp -p "$ROLLBACK_DIR/HOOK.yaml" "$HOOK_DIR/HOOK.yaml"; else rm -f "$HOOK_DIR/HOOK.yaml"; fi
}
cp -p "$RENDERED" "$HOOK_DIR/.handler.py.new-$$" || { rollback; exit 1; }
cp -p "$RENDERED_MANIFEST" "$HOOK_DIR/.HOOK.yaml.new-$$" || { rm -f "$HOOK_DIR/.handler.py.new-$$"; rollback; exit 1; }
mv "$HOOK_DIR/.handler.py.new-$$" "$DST" || { rollback; exit 1; }
mv "$HOOK_DIR/.HOOK.yaml.new-$$" "$HOOK_DIR/HOOK.yaml" || { rollback; exit 1; }
rm -rf "$HOOK_DIR/__pycache__"

"$PYTHON_BIN" - "$DST" "$RENDERED" "$HOOK_DIR/HOOK.yaml" "$RENDERED_MANIFEST" <<'PYEOF'
import hashlib, importlib.util, pathlib, sys
installed, rendered, installed_manifest, rendered_manifest = map(pathlib.Path, sys.argv[1:])
digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
if digest(installed) != digest(rendered) or digest(installed_manifest) != digest(rendered_manifest):
    sys.exit("ERROR: installed hook readback hash mismatch")
spec = importlib.util.spec_from_file_location("aw_installed_readback", installed)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
report = mod._resolution_report()
print("resolved:  " + report)
if "MISSING" in report:
    sys.exit(f"ERROR: installed handler cannot resolve canonical helpers: {report}")
PYEOF
rc=$?
if [ "$rc" -ne 0 ]; then
    rollback
    echo "ERROR: installed validation failed; exact prior hook restored from $ROLLBACK_DIR" >&2
    exit "$rc"
fi
echo "installed: $DST"
echo "stamped:   _REPO_HINT = $REPO_ROOT"
echo "rollback:  $ROLLBACK_DIR"

echo
echo "Gateway loads this file at startup — restart to pick it up:"
echo "  hermes gateway restart"
echo
echo "Direct CLI uses the shell hook by path, so it needs no restart:"
echo "  $REPO_ROOT/scripts/afterwords-post-llm.sh"
