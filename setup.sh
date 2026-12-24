#!/usr/bin/env bash
#
# Afterwords — local voice-cloning TTS server
#
# Zero-shot voice cloning via Qwen3-TTS on Apple Silicon.
# Works standalone as an HTTP API, or integrates with Claude Code
# for automatic text-to-speech on every response.
#
# Requirements: Apple Silicon Mac (M1+), 16 GB+ RAM (32 GB recommended), Python 3.11–3.14 (locked baseline)
# Usage: bash setup.sh              # bundled-voice server only
#        bash setup.sh --server-only # server + voices only, no hooks
#
set -euo pipefail

# ── Flags ─────────────────────────────────────────────────────────
SERVER_ONLY=true
CLONING=false
PREFLIGHT=false
UNLOCKED=false
CLI_DIR="/usr/local/bin"
CLI_DIR_EXPLICIT=false
while [ "$#" -gt 0 ]; do
    arg="$1"
    case "$arg" in
        --server-only) SERVER_ONLY=true ;;
        --integrations) SERVER_ONLY=false ;;
        --cloning) CLONING=true ;;
        --unlocked) UNLOCKED=true ;;
        --preflight) PREFLIGHT=true ;;
        --cli-dir)
            [ "$#" -ge 2 ] || { echo "--cli-dir requires an absolute directory" >&2; exit 2; }
            CLI_DIR="$2"; CLI_DIR_EXPLICIT=true; shift ;;
        --cli-dir=*) CLI_DIR="${arg#*=}"; CLI_DIR_EXPLICIT=true ;;
        --help|-h)
            echo "Usage: bash setup.sh [--server-only] [--preflight] [--cloning] [--integrations] [--cli-dir DIR] [--unlocked]"
            echo "Default: bundled-voice server only, no integration or cloning tools."
            exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
    shift
done
case "$CLI_DIR" in
    /*) ;;
    *) echo "--cli-dir requires an absolute directory" >&2; exit 2 ;;
esac

# ── Colours & output helpers ────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[0;33m'
CYAN='\033[0;36m'; DIM='\033[2m'; BOLD='\033[1m'; NC='\033[0m'

info()  { echo -e "  ${CYAN}▸${NC} $*"; }
ok()    { echo -e "  ${GREEN}✓${NC} $*"; }
warn()  { echo -e "  ${YELLOW}⚠${NC} $*"; }
fail()  { echo -e "  ${RED}✗${NC} $*"; exit 1; }
ask()   { echo -en "  ${BOLD}$*${NC} "; }
step()  { echo; echo -e "${BOLD}$1${NC}  ${DIM}$2${NC}"; }
rule()  { echo -e "${DIM}  ─────────────────────────────────────────${NC}"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Temp file cleanup on any exit
TMPFILES=()
cleanup() { [ ${#TMPFILES[@]} -gt 0 ] && rm -rf "${TMPFILES[@]}" 2>/dev/null; true; }
trap cleanup EXIT

# ── Timing ─────────────────────────────────────────────────────────
_T0=$(date +%s)

# ── Step 0: Preflight checks ──────────────────────────────────────
echo
echo -e "  ${BOLD}afterwords${NC}  ${DIM}— local voice-cloning TTS server${NC}"
rule

# Apple Silicon check (allow Rosetta — MLX still works via arm64 Python)
ARCH=$(sysctl -n machdep.cpu.brand_string 2>/dev/null || uname -m)
if [[ "$ARCH" != *"Apple"* && "$(uname -m)" != "arm64" ]]; then
    fail "This requires Apple Silicon (M1/M2/M3/M4). Detected: ${ARCH}"
fi
ok "Apple Silicon detected"

# RAM check
RAM_BYTES=$(sysctl -n hw.memsize 2>/dev/null || echo 0)
if ! [[ "$RAM_BYTES" =~ ^[0-9]+$ ]]; then
    warn "Could not detect RAM size. Proceeding anyway."
    RAM_GB="?"
else
    RAM_GB=$((RAM_BYTES / 1073741824))
    if [[ "$RAM_GB" -lt 16 ]]; then
        fail "Need 16 GB+ RAM. Detected: ${RAM_GB} GB"
    fi
    if [[ "$RAM_GB" -lt 32 ]]; then
        warn "${RAM_GB} GB RAM — 32 GB recommended for best results"
    fi
fi
ok "${RAM_GB} GB RAM"

# Python check (locked baseline: 3.11–3.14; newer versions are experimental)
if ! command -v python3 &>/dev/null; then
    fail "Python 3 not found. Install: brew install python"
fi
PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
PY_OK=$(python3 -c 'import sys; unlocked = sys.argv[1] == "true"; print(int(sys.version_info[:2] >= (3, 11) and (unlocked or sys.version_info[:2] <= (3, 14))))' "$UNLOCKED")
if [[ "$PY_OK" != "1" ]]; then
    fail "Locked baseline requires Python 3.11–3.14. Detected: ${PY_VER}. Python 3.15+ requires experimental --unlocked; Python below 3.11 is unsupported."
fi
ok "Python ${PY_VER}"

PY_ARCH=$(python3 -c 'import platform; print(platform.machine())')
[ "$PY_ARCH" = "arm64" ] || fail "Selected Python must be ARM-native; detected ${PY_ARCH}"
[ -n "$(find voices -maxdepth 1 -name '*-ref.wav' -print -quit)" ] || fail "Bundled voices missing; restore the repository voice files before setup."
# The read-only preflight ends before dependency installation or filesystem writes.
if $PREFLIGHT; then
    python3 "$SCRIPT_DIR/scripts/setup-preflight.py" "$SCRIPT_DIR" "$CLI_DIR" "$CLI_DIR_EXPLICIT" "$UNLOCKED"
    exit $?
fi

python3 "$SCRIPT_DIR/scripts/setup-preflight.py" "$SCRIPT_DIR" "$CLI_DIR" "$CLI_DIR_EXPLICIT" "$UNLOCKED" || fail "Preflight failed"

if ! $SERVER_ONLY || $CLONING; then
# ffmpeg check
if ! command -v ffmpeg &>/dev/null; then
    warn "ffmpeg not found — installing via Homebrew..."
    command -v brew &>/dev/null || fail "ffmpeg required. Install Homebrew first: https://brew.sh"
    brew install ffmpeg
fi
ok "ffmpeg"

# jq check
if ! command -v jq &>/dev/null; then
    warn "jq not found — installing via Homebrew..."
    command -v brew &>/dev/null || fail "jq required. Install Homebrew first: https://brew.sh"
    brew install jq
fi
ok "jq"

if $CLONING; then
# yt-dlp check
if ! command -v yt-dlp &>/dev/null; then
    if command -v brew &>/dev/null; then
        warn "yt-dlp not found — installing via Homebrew..."
        brew install yt-dlp
    else
        warn "yt-dlp not found — installing via pip..."
        pip3 install --user yt-dlp 2>/dev/null || pip3 install yt-dlp
    fi
fi
ok "yt-dlp"
fi

# lame check (optional — for MP3 archiving)
if ! command -v lame &>/dev/null; then
    if command -v brew &>/dev/null; then
        warn "lame not found — installing via Homebrew (for MP3 archiving)..."
        brew install lame
    else
        warn "lame not found. Spoken responses won't be archived as MP3."
    fi
fi

fi

# ── Claude Code detection ────────────────────────────────────────
HAS_CLAUDE=false
if $SERVER_ONLY; then
    info "Server-only mode — skipping Claude Code integration"
elif command -v claude &>/dev/null; then
    HAS_CLAUDE=true
    ok "Claude Code detected"
else
    echo
    echo -e "  ${BOLD}Claude Code not found.${NC}"
    echo -e "  Afterwords works best with Claude Code — it speaks every response."
    echo -e "  Without it, you get a standalone TTS API at localhost:7860."
    echo
    ask "Install Claude Code? [Y/n]:"
    read -r INSTALL_CLAUDE
    INSTALL_CLAUDE="${INSTALL_CLAUDE:-Y}"
    if [[ "$INSTALL_CLAUDE" =~ ^[Yy] ]]; then
        # Need Node.js / npm
        if ! command -v npm &>/dev/null; then
            if command -v brew &>/dev/null; then
                info "Installing Node.js via Homebrew..."
                brew install node
            else
                warn "npm not found and Homebrew not available."
                warn "Install Node.js from https://nodejs.org then re-run setup."
                info "Continuing in server-only mode."
            fi
        fi
        if command -v npm &>/dev/null; then
            info "Installing Claude Code..."
            if npm install -g @anthropic-ai/claude-code 2>&1 | tail -3; then
                if command -v claude &>/dev/null; then
                    HAS_CLAUDE=true
                    ok "Claude Code installed"
                else
                    warn "Claude Code installed but 'claude' not on PATH."
                    warn "You may need to restart your terminal. Continuing in server-only mode."
                fi
            else
                warn "Claude Code installation failed. Continuing in server-only mode."
            fi
        fi
    else
        info "Skipping Claude Code — setting up server only"
    fi
fi

if $HAS_CLAUDE; then
    TOTAL_STEPS=5
else
    TOTAL_STEPS=4
fi
STEP=0

next_step() { STEP=$((STEP + 1)); step "${STEP}/${TOTAL_STEPS}" "$1"; }

next_step "Python environment"
if [ -d ".venv" ]; then
    # Verify venv is functional
    if ! ".venv/bin/python3" -c "pass" 2>/dev/null; then
        warn "Existing .venv is broken — rebuilding..."
        rm -rf .venv
        python3 -m venv .venv
        ok "Rebuilt .venv"
    else
        ok ".venv exists and works"
    fi
else
    python3 -m venv .venv
    ok "Created .venv"
fi

source .venv/bin/activate
VENV_ARCH=$(python3 -c 'import platform; print(platform.machine())')
[ "$VENV_ARCH" = "arm64" ] || fail "Existing venv Python is not ARM-native (${VENV_ARCH}); recreate it with native Python before setup."
pip install --quiet --upgrade pip
VENV_VERSION=$(python3 -c 'import sys; print(f"{sys.version_info.major}{sys.version_info.minor}")')
BASELINE_LOCK="requirements-macos-arm64-py${VENV_VERSION}.lock"
if $UNLOCKED; then
    warn "Experimental unlocked dependency resolution; reproducibility is not guaranteed"
    pip install --quiet -r requirements.txt
elif [ -f "$BASELINE_LOCK" ]; then
    pip install --quiet --require-hashes -r "$BASELINE_LOCK"
else
    fail "No baseline dependency lock for this Python version. Use Python 3.11–3.14 or explicitly choose --unlocked."
fi
if $CLONING; then
    pip install --quiet -r requirements-clone.txt
fi
ok "Python packages installed"
echo

next_step "Voice source"
mkdir -p voices

if [ -z "$(find voices -maxdepth 1 -name '*-ref.wav' -print -quit 2>/dev/null)" ]; then
    info "No voice profiles found. Let's create one."
    echo
    echo -e "  You need a ${BOLD}YouTube URL${NC} with someone speaking."
    echo -e "  The setup will extract a 15-second clip for voice cloning."
    echo -e "  ${YELLOW}Tips:${NC} Choose a clip with clear speech, minimal background noise,"
    echo -e "  and one speaker. Interviews and monologues work best."
    echo
    ask "YouTube URL:"
    read -r YT_URL
    [ -z "$YT_URL" ] && fail "No URL provided"

    TMP_DL_DIR=$(mktemp -d)
    TMP_SRC="$TMP_DL_DIR/source.wav"
    TMPFILES+=("$TMP_DL_DIR")

    info "Downloading audio..."
    if ! yt-dlp -x --audio-format wav -o "$TMP_DL_DIR/source.%(ext)s" "$YT_URL" 2>&1 | tail -5; then
        fail "Download failed. Check the URL and try again."
    fi
    # yt-dlp may leave intermediate files; find the final wav
    [ -f "$TMP_SRC" ] || TMP_SRC=$(find "$TMP_DL_DIR" -name '*.wav' -print -quit)
    [ -f "$TMP_SRC" ] || fail "Download produced no audio file. Check the URL."

    DURATION=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$TMP_SRC" 2>/dev/null | cut -d. -f1)
    [[ "$DURATION" =~ ^[0-9]+$ ]] || DURATION="unknown"
    if [[ "$DURATION" == "unknown" ]]; then
        info "Clip duration: unknown"
    else
        info "Clip duration: ${DURATION}s"
    fi
    echo
    echo -e "  We need a ${BOLD}15-second${NC} segment with clear speech from one person."
    ask "Start time in seconds (default: 0):"
    read -r START_S
    START_S="${START_S:-0}"
    # Sanitise: must be a number
    [[ "$START_S" =~ ^[0-9]+$ ]] || fail "Start time must be a number"

    ask "Voice name (letters, numbers, hyphens only — e.g., galadriel, sam):"
    read -r VOICE_NAME
    VOICE_NAME="${VOICE_NAME:-default}"
    # Sanitise: alphanumeric and hyphens only, no path traversal
    VOICE_NAME=$(echo "$VOICE_NAME" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]//g')
    [ -z "$VOICE_NAME" ] && VOICE_NAME="voice"

    TMP_SEG="/tmp/voice-setup-segment-$$.wav"
    TMPFILES+=("$TMP_SEG")

    info "Extracting reference (${START_S}s → $((START_S+15))s)..."
    ffmpeg -y -i "$TMP_SRC" -ss "$START_S" -t 15 -ar 24000 -ac 1 "$TMP_SEG" 2>/dev/null

    info "Denoising..."
    python3 - "$TMP_SEG" "voices/${VOICE_NAME}-ref.wav" <<'PYEOF'
import sys, soundfile as sf, noisereduce as nr, numpy as np
data, sr = sf.read(sys.argv[1])
reduced = nr.reduce_noise(y=data, sr=sr, stationary=True, prop_decrease=0.7)
peak = np.max(np.abs(reduced))
if peak > 0:
    reduced = reduced * (0.9 / peak)
sf.write(sys.argv[2], reduced, sr, subtype="PCM_16")
print(f"  {len(reduced)/sr:.1f}s saved")
PYEOF
    ok "Reference audio ready"

    info "Transcribing with Whisper..."
    REF_TEXT=$(python3 - "voices/${VOICE_NAME}-ref.wav" <<'PYEOF'
import sys
from faster_whisper import WhisperModel
model = WhisperModel("base.en", compute_type="int8")
segments, _ = model.transcribe(sys.argv[1])
print(" ".join(seg.text.strip() for seg in segments))
PYEOF
    ) || fail "Transcription failed. Is faster-whisper installed?"

    echo
    echo -e "  ${BOLD}Transcript:${NC}"
    echo -e "  ${CYAN}${REF_TEXT}${NC}"
    echo
    echo -e "  ${YELLOW}Important:${NC} Verify this matches exactly what you hear."
    ask "Press Enter to accept, or type a corrected transcript:"
    read -r CORRECTED
    [ -n "$CORRECTED" ] && REF_TEXT="$CORRECTED"

    # Save profile using Python for safe JSON serialisation (no shell interpolation)
    python3 - "$VOICE_NAME" "$YT_URL" "$REF_TEXT" "$START_S" <<'PYEOF'
import json, sys
name, url, text, start = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
with open(f"voices/{name}.json", "w") as f:
    json.dump({"name": name, "source_url": url, "reference_audio": f"{name}-ref.wav",
               "reference_text": text, "segment_start_s": start}, f, indent=2)
PYEOF
    ok "Voice profile saved: voices/${VOICE_NAME}.json"
else
    ok "Voice profiles found:"
    for f in voices/*.json; do
        [ -f "$f" ] || continue
        name=$(python3 -c "import json,sys; f=open(sys.argv[1]); print(json.load(f)['name']); f.close()" "$f" 2>/dev/null || basename "$f" .json)
        echo -e "    ${CYAN}${name}${NC}"
    done
fi
echo

next_step "Server check"
VOICE_FILES=$(ls voices/*-ref.wav 2>/dev/null | wc -l | tr -d ' ')
ok "${VOICE_FILES} voice file(s) in voices/"
[ -f server.py ] || fail "Server entrypoint missing: server.py"
ok "Server entrypoint found"
echo

HAS_CURSOR=false
if [ -d "/Applications/Cursor.app" ] || command -v cursor &>/dev/null || [ -d "$HOME/.cursor" ]; then
    HAS_CURSOR=true
fi
HAS_CODEX=false
command -v codex &>/dev/null && HAS_CODEX=true
HAS_OPENCODE=false
if command -v opencode &>/dev/null || [ -f "$HOME/.local/share/opencode/opencode.db" ]; then
    HAS_OPENCODE=true
fi

# Prepare the private runtime used by durable Claude/AGY hooks and desktop
# watchers before any external config points at it. The explicit file list in
# watcher/manage.py keeps this runtime isolated from repo scratch and evidence.
if ! $SERVER_ONLY && { $HAS_CLAUDE || $HAS_CURSOR || command -v gemini &>/dev/null \
        || command -v agy &>/dev/null || $HAS_CODEX || $HAS_OPENCODE; }; then
    info "Preparing managed agent integration runtime..."
    if $HAS_CODEX && $HAS_OPENCODE; then
        "$SCRIPT_DIR/.venv/bin/python3" "$SCRIPT_DIR/watcher/manage.py" install all \
            || fail "Could not install the Codex and OpenCode watchers."
    elif $HAS_CODEX; then
        "$SCRIPT_DIR/.venv/bin/python3" "$SCRIPT_DIR/watcher/manage.py" install codex \
            || fail "Could not install the Codex watcher."
    elif $HAS_OPENCODE; then
        "$SCRIPT_DIR/.venv/bin/python3" "$SCRIPT_DIR/watcher/manage.py" install opencode \
            || fail "Could not install the OpenCode watcher."
    else
        "$SCRIPT_DIR/.venv/bin/python3" "$SCRIPT_DIR/watcher/manage.py" stage all \
            || fail "Could not prepare the managed agent integration runtime."
    fi
fi

# Shared hook installation (every queue-based integration needs these helpers).
if ! $SERVER_ONLY && { $HAS_CLAUDE || $HAS_CURSOR || command -v gemini &>/dev/null || command -v agy &>/dev/null; }; then
next_step "Claude & CLI hooks"

HOOKS_DIR="$HOME/.claude/hooks"
mkdir -p "$HOOKS_DIR"

# Back up existing hooks if present
for hookfile in strip-markdown.py chunk-text.py summarize-for-tts.py tts-hook.sh tts-worker.sh gemini-tts-hook.sh agy-tts-hook.sh agy-session-hook.py cursor-tts-hook.sh; do
    if [ -f "$HOOKS_DIR/$hookfile" ]; then
        cp "$HOOKS_DIR/$hookfile" "$HOOKS_DIR/$hookfile.bak"
    fi
done

# Strip-markdown helper. The canonical rules live in $SCRIPT_DIR/strip_markdown.py;
# the installed copy is a SHIM that resolves back there (so the rules can never
# drift between the repo and ~/.claude/hooks). Stamp the repo path into the shim.
cp "$SCRIPT_DIR/scripts/strip-markdown.py" "$HOOKS_DIR/strip-markdown.py"
python3 - "$HOOKS_DIR/strip-markdown.py" "$SCRIPT_DIR" <<'SHIMEOF'
import re, sys
path, repo = sys.argv[1], sys.argv[2]
src = open(path).read()
src = re.sub(r'^_REPO_HINT = .*$', f'_REPO_HINT = {repo!r}', src, count=1, flags=re.M)
open(path, 'w').write(src)
SHIMEOF
cp "$SCRIPT_DIR/summarize_for_tts.py" "$HOOKS_DIR/summarize-for-tts.py"

# Chunk-text helper (shim for the canonical $SCRIPT_DIR/chunks.py splitter)
cp "$SCRIPT_DIR/scripts/chunk-text.py" "$HOOKS_DIR/chunk-text.py"
python3 - "$HOOKS_DIR/chunk-text.py" "$SCRIPT_DIR" "$HOOKS_DIR/strip-markdown.py" <<'CHUNKEOF'
import re, sys
path, repo, strip_shim = sys.argv[1], sys.argv[2], sys.argv[3]
src = open(path).read()
src = re.sub(r'^_REPO_HINT = .*$', f'_REPO_HINT = {repo!r}', src, count=1, flags=re.M)
open(path, 'w').write(src)
# sanity: the installed shims must point at the repo, not carry their own rules
for p in (path, strip_shim):
    assert "_REPO_HINT = " + repr(repo) in open(p).read(), f"shim not stamped: {p}"
CHUNKEOF

# Copy CLI hook helper files if present
[ -f "$SCRIPT_DIR/agy_session_hook.py" ] && cp "$SCRIPT_DIR/agy_session_hook.py" "$HOOKS_DIR/agy-session-hook.py"
[ -f "$SCRIPT_DIR/.claude/hooks/gemini-tts-hook.sh" ] && cp "$SCRIPT_DIR/.claude/hooks/gemini-tts-hook.sh" "$HOOKS_DIR/gemini-tts-hook.sh" && chmod +x "$HOOKS_DIR/gemini-tts-hook.sh"
[ -f "$SCRIPT_DIR/.claude/hooks/agy-tts-hook.sh" ] && cp "$SCRIPT_DIR/.claude/hooks/agy-tts-hook.sh" "$HOOKS_DIR/agy-tts-hook.sh" && chmod +x "$HOOKS_DIR/agy-tts-hook.sh"
[ -f "$SCRIPT_DIR/.claude/hooks/cursor-tts-hook.sh" ] && cp "$SCRIPT_DIR/.claude/hooks/cursor-tts-hook.sh" "$HOOKS_DIR/cursor-tts-hook.sh" && chmod +x "$HOOKS_DIR/cursor-tts-hook.sh"


# TTS hook (fires on Stop event)
cat > "$HOOKS_DIR/tts-hook.sh" <<'HOOKEOF'
#!/usr/bin/env bash
# Queue Claude's last response for TTS.
QUEUEDIR="/tmp/claude-tts-queue"
WORKER_PID="/tmp/claude-tts-worker.pid"
WORKER="$HOME/.claude/hooks/tts-worker.sh"

# Read stdin once (hook payload JSON)
INPUT=$(cat)

TEXT=$(printf '%s' "$INPUT" | jq -r '.last_assistant_message // empty' 2>/dev/null \
    | STRIP_MARKDOWN_MAX_CHARS=0 python3 "$HOME/.claude/hooks/strip-markdown.py" 2>/dev/null)
[ -z "$TEXT" ] && exit 0

# Agent type (empty for main conversation, e.g. "clara-oswald" for subagents)
AGENT=$(printf '%s' "$INPUT" | jq -r '.agent_type // empty' 2>/dev/null)

# Skip built-in subagent types (their output goes to the parent, not the user)
case "$AGENT" in
    Explore|Plan|general-purpose) exit 0 ;;
esac

if [ -L "$QUEUEDIR" ]; then
  echo "afterwords: $QUEUEDIR is a symlink — refusing to use it" >&2
  exit 1
fi
mkdir -p "$QUEUEDIR"
chmod 700 "$QUEUEDIR" 2>/dev/null || true
if [ ! -d "$QUEUEDIR" ] || [ "$(stat -f%u "$QUEUEDIR" 2>/dev/null)" != "$(id -u)" ]; then
  echo "afterwords: $QUEUEDIR is not a directory we own — refusing to use it" >&2
  exit 1
fi
ITEM="${QUEUEDIR}/$(date +%s%N 2>/dev/null || date +%s)-${RANDOM}.json"
ITEM_TMP="${ITEM}.tmp"
python3 -c "
import json, sys
print(json.dumps({'project_dir': sys.argv[1], 'agent': sys.argv[2], 'text': sys.argv[3]}))
" "$PWD" "$AGENT" "$TEXT" > "$ITEM_TMP" && mv "$ITEM_TMP" "$ITEM"

if [ -f "$WORKER_PID" ]; then
    EXISTING=$(cat "$WORKER_PID" 2>/dev/null)
    if [ -n "$EXISTING" ] && kill -0 "$EXISTING" 2>/dev/null; then
        exit 0
    fi
    rm -f "$WORKER_PID"
fi

nohup bash "$WORKER" >/dev/null 2>&1 &
HOOKEOF
chmod +x "$HOOKS_DIR/tts-hook.sh"

# TTS worker (processes queue)
cat > "$HOOKS_DIR/tts-worker.sh" <<'WORKEREOF'
#!/usr/bin/env bash
set -uo pipefail

QUEUEDIR="/tmp/claude-tts-queue"
PIDFILE="/tmp/claude-tts-worker.pid"
LOCKDIR="/tmp/claude-tts-worker.lock"
TTS_URL="http://127.0.0.1:7860/synthesize"
ARCHIVE_DIR="$HOME/.claude/tts-archive"
MAX_QUEUE=25

mkdir -p "$ARCHIVE_DIR"

PLAY_LOCK="/tmp/afterwords-play.lock"
PLAY_PID="/tmp/afterwords-play.pid"
MUTE_FILE="/tmp/afterwords-muted"
PLAY_TOKEN=""
PLAY_ID=""
play_lock_stat() {
    local bsd_format="$1" gnu_format="$2" value
    if value=$(stat -f "$bsd_format" "$PLAY_LOCK" 2>/dev/null); then printf '%s\n' "$value"; return; fi
    if value=$(stat -c "$gnu_format" "$PLAY_LOCK" 2>/dev/null); then printf '%s\n' "$value"; return; fi
    return 1
}
play_lock_id() { play_lock_stat '%d:%i' '%d:%i' || true; }
play_lock_mtime() { play_lock_stat '%m' '%Y' || echo 0; }
empty_play_lock_is_stale() {
    local modified now
    modified=$(play_lock_mtime); now=$(date +%s)
    case "$modified" in ''|*[!0-9]*) return 1 ;; esac
    [ $((now - modified)) -ge 5 ]
}
acquire_play_lock() {
    local w=0
    while ! mkdir "$PLAY_LOCK" 2>/dev/null; do
        local observed record h current; observed=$(play_lock_id); record=$(cat "$PLAY_PID" 2>/dev/null || true); h=${record%% *}
        if [ -z "$h" ]; then sleep 0.05; record=$(cat "$PLAY_PID" 2>/dev/null || true); h=${record%% *}; fi
        current=$(play_lock_id)
        if { { [ -z "$h" ] && empty_play_lock_is_stale; } || \
             { [ -n "$h" ] && ! kill -0 "$h" 2>/dev/null; }; } && [ -n "$observed" ] && \
           [ "$current" = "$observed" ] && [ "$(cat "$PLAY_PID" 2>/dev/null || true)" = "$record" ]; then
            rm -f "$PLAY_PID"; rmdir "$PLAY_LOCK" 2>/dev/null || true
        else
            sleep 0.3; w=$((w+1)); [ "$w" -gt 200 ] && return 1
        fi
    done
    PLAY_ID=$(play_lock_id)
    PLAY_TOKEN="$$ $$:$RANDOM:$(date +%s%N 2>/dev/null || date +%s)"
    if ! printf '%s\n' "$PLAY_TOKEN" > "$PLAY_PID"; then
        [ "$(play_lock_id)" = "$PLAY_ID" ] && rmdir "$PLAY_LOCK" 2>/dev/null || true
        PLAY_TOKEN=""; PLAY_ID=""
        return 1
    fi
}
release_play_lock() {
    [ -n "$PLAY_TOKEN" ] && [ "$(play_lock_id)" = "$PLAY_ID" ] && \
        [ "$(cat "$PLAY_PID" 2>/dev/null || true)" = "$PLAY_TOKEN" ] || return 0
    rm -f "$PLAY_PID"; rmdir "$PLAY_LOCK" 2>/dev/null || true
    PLAY_TOKEN=""; PLAY_ID=""
}

if ! mkdir "$LOCKDIR" 2>/dev/null; then
    if [ -f "$PIDFILE" ]; then
        HOLDER=$(cat "$PIDFILE" 2>/dev/null)
        if [ -n "$HOLDER" ] && kill -0 "$HOLDER" 2>/dev/null; then
            exit 0
        fi
        rm -rf "$LOCKDIR"
        mkdir "$LOCKDIR" 2>/dev/null || exit 0
    else
        exit 0
    fi
fi

echo $$ > "$PIDFILE"
trap 'rm -f "$PIDFILE"; rm -rf "$LOCKDIR"' EXIT

if [ -L "$QUEUEDIR" ]; then
  echo "afterwords: $QUEUEDIR is a symlink — refusing to use it" >&2
  exit 1
fi
mkdir -p "$QUEUEDIR"
chmod 700 "$QUEUEDIR" 2>/dev/null || true
if [ ! -d "$QUEUEDIR" ] || [ "$(stat -f%u "$QUEUEDIR" 2>/dev/null)" != "$(id -u)" ]; then
  echo "afterwords: $QUEUEDIR is not a directory we own — refusing to use it" >&2
  exit 1
fi

while true; do
    # Keep only the newest MAX_QUEUE items, then drain oldest-first (FIFO).
    # Coalescing to a single turn silently discarded both the audio AND the
    # archive record of every other pending reply, and `ls -1t` cannot order
    # items written within the same second, so it could keep the wrong one.
    COUNT=0
    while IFS= read -r EXCESS; do
        COUNT=$((COUNT + 1))
        [ "$COUNT" -gt "$MAX_QUEUE" ] && rm -f "$EXCESS"
    done < <(ls -1t "$QUEUEDIR"/*.json 2>/dev/null)

    # Claim oldest unclaimed item atomically via mv.
    ITEM=""
    while IFS= read -r CANDIDATE; do
        CLAIMED="${CANDIDATE%.json}.claimed"
        if mv "$CANDIDATE" "$CLAIMED" 2>/dev/null; then
            ITEM="$CLAIMED"
            break
        fi
    # Oldest first: -t sorts newest-first, so reverse it. `tail -r` is BSD/macOS;
    # the sort fallback compares full paths, which is close enough for a tie.
    done < <(ls -1t "$QUEUEDIR"/*.json 2>/dev/null | tail -r 2>/dev/null || ls -1 "$QUEUEDIR"/*.json 2>/dev/null | sort)
    [ -z "$ITEM" ] && break

    ITEM_EVAL=$(python3 -c "
import json, sys, shlex
d = json.load(open(sys.argv[1]))
print('PROJECT_DIR=' + shlex.quote(d.get('project_dir','')))
print('AGENT=' + shlex.quote(d.get('agent','')))
print('LINE=' + shlex.quote(d.get('text','')))
print('ATTEMPTS=' + shlex.quote(str(d.get('attempts', 0))))
" "$ITEM" 2>/dev/null) || { rm -f "$ITEM"; continue; }
    eval "$ITEM_EVAL"
    rm -f "$ITEM"
    [ -z "${LINE:-}" ] && continue
    ATTEMPTS=${ATTEMPTS:-0}

    STAMP=$(date +%Y%m%d-%H%M%S)-$$-$RANDOM

    # Resolve voice: .afterwords mapping → .afterwords single → server default
    VOICE=""
    AW_FILE=""
    if [ -n "$PROJECT_DIR" ] && [ -f "$PROJECT_DIR/.afterwords" ]; then
        AW_FILE="$PROJECT_DIR/.afterwords"
    elif [ -f "$HOME/.afterwords" ]; then
        AW_FILE="$HOME/.afterwords"
    fi

    if [ -n "$AW_FILE" ]; then
        if grep -q ':' "$AW_FILE" 2>/dev/null; then
            # Mapping mode. Split on the final colon so keys may contain colons.
            # A main Claude conversation carries no agent_type: it looks up the
            # `claude` key, then falls back to `default` like every other agent.
            VOICE=$(awk -v agent="${AGENT:-claude}" '
                function trim(s) { gsub(/^[[:space:]]+|[[:space:]]+$/, "", s); return s }
                /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
                {
                    pos = 0
                    for (i = 1; i <= length($0); i++) {
                        if (substr($0, i, 1) == ":") pos = i
                    }
                    if (!pos) next
                    key = trim(substr($0, 1, pos - 1))
                    val = trim(substr($0, pos + 1))
                    if (agent != "" && key == agent) { print val; found = 1; exit }
                    if (key == "default" && fallback == "") fallback = val
                }
                END { if (!found && fallback != "") print fallback }
            ' "$AW_FILE" 2>/dev/null)
        else
            # Legacy mode: first non-empty line is the voice name
            VOICE=$(head -1 "$AW_FILE" 2>/dev/null | tr -d '[:space:]')
        fi
    fi
    if [ -z "$VOICE" ]; then
        VOICE=$(curl -s --max-time 2 "${TTS_URL%/synthesize}/health" 2>/dev/null \
            | python3 -c "import sys,json; print(json.load(sys.stdin).get('default_voice',''))" 2>/dev/null || true)
    fi

    # `voice: none` is a declaration (a functional role with no persona): do
    # not synthesise, do not archive, do not play. Never demote it to the
    # server default -- an unvoiced role speaking in someone else's voice is
    # the identity defect this guard exists to prevent.
    case "${VOICE:-}" in
        none|NONE) rm -f "$ITEM"; continue ;;
    esac
    # Voice is passed via curl --data-urlencode (no pre-encoding needed).
    :

    # Archive base; the text sidecar is written AFTER the optional
    # summarization step so it holds the text actually synthesized
    # (README "sidecar .txt files contain the exact text spoken", and
    # scripts/audit-archive.py compares this file against the audio).
    ARCHIVE_BASE="$ARCHIVE_DIR/${VOICE:-default}-${STAMP}"

    # Optional: compress long agent replies before TTS.
    # Run even when no .afterwords exists so SPEAK_MODE=summarize in
    # ~/.afterwords-server still applies.
    SPEAK_LINE="$LINE"
    SUMMARIZE_SCRIPT="$HOME/.claude/hooks/summarize-for-tts.py"
    if [ -f "$SUMMARIZE_SCRIPT" ]; then
        if [ -n "${AW_FILE:-}" ]; then
            SUMMARIZED=$(printf '%s' "$LINE" | python3 "$SUMMARIZE_SCRIPT" --agent "${AGENT:-claude}" --afterwords "$AW_FILE" 2>/dev/null || true)
        else
            SUMMARIZED=$(printf '%s' "$LINE" | python3 "$SUMMARIZE_SCRIPT" --agent "${AGENT:-claude}" 2>/dev/null || true)
        fi
        [ -n "$SUMMARIZED" ] && SPEAK_LINE="$SUMMARIZED"
    fi

    # Sidecar == spoken text (written once; chunk audio archived per-chunk below).
    printf '%s\n' "$SPEAK_LINE" > "${ARCHIVE_BASE}.txt"

    # Never silently drop speech if another agent holds the play lock —
    # re-queue and retry after a brief backoff (capped to avoid wedged locks).
    if ! acquire_play_lock; then
        NEXT_ATTEMPTS=$((ATTEMPTS + 1))
        if [ "$NEXT_ATTEMPTS" -ge 3 ]; then
            echo "afterwords: dropping TTS item after $NEXT_ATTEMPTS lock waits" >&2
            continue
        fi
        REQUEUE="${QUEUEDIR}/$(date +%s%N 2>/dev/null || date +%s)-requeue-${RANDOM}.json"
        python3 -c "
import json, sys
print(json.dumps({
    'project_dir': sys.argv[1],
    'agent': sys.argv[2],
    'text': sys.argv[3],
    'attempts': int(sys.argv[4]),
}))
" "$PROJECT_DIR" "$AGENT" "$LINE" "$NEXT_ATTEMPTS" > "${REQUEUE}.tmp" && mv "${REQUEUE}.tmp" "$REQUEUE"
        sleep 2
        continue
    fi
    # Split into sentence-boundary chunks and pipeline: synth-N → play-N → synth-N+1.
    # Latency-to-first-audio drops from ~30s (full blob) to ~2s (first chunk).
    CHUNK_SCRIPT="$HOME/.claude/hooks/chunk-text.py"
    CHUNK_DIR="/tmp/claude-tts-chunks-$$"
    mkdir -p "$CHUNK_DIR"

    # Collect chunks into numbered text files (Bash 3.2-compatible; no mapfile).
    NCHUNKS=0
    while IFS= read -r CHUNK; do
        [ -z "$CHUNK" ] && continue
        NCHUNKS=$((NCHUNKS + 1))
        printf '%s' "$CHUNK" > "${CHUNK_DIR}/${NCHUNKS}.txt"
    done < <([ -f "$CHUNK_SCRIPT" ] && python3 "$CHUNK_SCRIPT" <<< "$SPEAK_LINE" 2>/dev/null \
             || printf '%s\n' "$SPEAK_LINE")

    # curl --data-urlencode avoids a python3 quote process per chunk.
    synth_chunk() {
        local out="$1" text="$2"
        if [ -n "${VOICE:-}" ]; then
            curl -s --max-time 60 -G                 --data-urlencode "text=${text}"                 --data-urlencode "voice=${VOICE}"                 -o "$out" "$TTS_URL" 2>/dev/null || true
        else
            curl -s --max-time 60 -G                 --data-urlencode "text=${text}"                 -o "$out" "$TTS_URL" 2>/dev/null || true
        fi
    }

    PREV_WAV=""
    PREV_TEXT=""
    PREV_ARCH=""
    SYNTH_PID=""
    CHUNK_I=1
    while [ "$CHUNK_I" -le "$NCHUNKS" ]; do
        CHUNK=$(cat "${CHUNK_DIR}/${CHUNK_I}.txt")
        CURR_WAV="${CHUNK_DIR}/${CHUNK_I}.wav"

        # Wait for previous synth to finish (so PREV_WAV is fully written).
        [ -n "$SYNTH_PID" ] && { wait "$SYNTH_PID"; SYNTH_PID=""; }

        # Start current synth in background BEFORE playing previous chunk —
        # this is the overlap: synth(N+1) runs while afplay plays chunk(N).
        synth_chunk "$CURR_WAV" "$CHUNK" &
        SYNTH_PID=$!

        if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
            FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
            # One sync retry on empty/short audio — silent skips sound like dropouts.
            if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
                synth_chunk "$PREV_WAV" "$PREV_TEXT"
                FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
            fi
            if [ "$FILESIZE" -gt 1000 ]; then
                # Play first; archive after so lame never delays the ear.
                [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null
                if [ -n "$PREV_ARCH" ]; then
                    (lame --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null; rm -f "$PREV_WAV") &
                else
                    rm -f "$PREV_WAV"
                fi
            else
                rm -f "$PREV_WAV"
            fi
        fi

        PREV_WAV="$CURR_WAV"
        PREV_TEXT="$CHUNK"
        PREV_ARCH="${ARCHIVE_BASE}-c${CHUNK_I}.mp3"
        CHUNK_I=$((CHUNK_I + 1))
    done

    # Play the last chunk.
    [ -n "$SYNTH_PID" ] && wait "$SYNTH_PID"
    if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
        FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
        if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
            synth_chunk "$PREV_WAV" "$PREV_TEXT"
            FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
        fi
        if [ "$FILESIZE" -gt 1000 ]; then
            [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null
            if [ -n "$PREV_ARCH" ]; then
                (lame --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null; rm -f "$PREV_WAV") &
            else
                rm -f "$PREV_WAV"
            fi
        else
            rm -f "$PREV_WAV"
        fi
    fi

    wait 2>/dev/null || true
    release_play_lock
    rm -rf "$CHUNK_DIR"
done

WORKEREOF
chmod +x "$HOOKS_DIR/tts-worker.sh"

ok "Hook scripts installed (backups saved as *.bak)"

# Wire into Claude Code settings only when that integration was selected.
if $HAS_CLAUDE; then
SETTINGS="$HOME/.claude/settings.json"
mkdir -p "$HOME/.claude"

HOOK_CMD="AFTERWORDS_PYTHON=\"$SCRIPT_DIR/.venv/bin/python3\" bash \"$HOME/Library/Application Support/Afterwords/watchers/runtime/.claude/hooks/claude-tts-hook.sh\""

# Parse actual managed/legacy targets, preserving unrelated hook owners.
[ -f "$SETTINGS" ] || printf '{}\n' > "$SETTINGS"
python3 "$SCRIPT_DIR/scripts/register-integrations.py" claude \
    --settings "$SETTINGS" --home "$HOME" --repo "$SCRIPT_DIR" --command "$HOOK_CMD" \
    || fail "Could not update managed Claude hooks."
ok "managed Afterwords hooks configured for Stop and SubagentStop"
echo
fi  # end Claude settings block
fi  # end shared hooks block

next_step "Auto-start service"

PLIST_NAME="com.afterwords.tts-server"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_NAME}.plist"
VENV_PYTHON="${SCRIPT_DIR}/.venv/bin/python3"
AFTERWORDS_SERVER_CONFIG="$HOME/.afterwords-server"

# ── Resolve plist settings BEFORE opening the output file ─────────────
# Two traps here, both real bugs once fixed:
#  1. `{ ... } > "$PLIST_PATH"` truncates the file the instant the redirect
#     opens, so any read of $PLIST_PATH from inside the block (the --host
#     fallback below) sees an empty file and always fails. Resolution must
#     happen first.
#  2. This script runs under `set -euo pipefail`, so a `grep` that matches
#     nothing (the common case: no HOST= line yet) makes the pipeline exit
#     non-zero and aborts setup.sh mid-write, leaving a truncated plist.
#     Every substitution therefore ends in `|| true`.
SETUP_HOST="$(grep '^HOST=' "$AFTERWORDS_SERVER_CONFIG" 2>/dev/null | head -1 | cut -d= -f2- || true)"
SETUP_BIND_PUBLIC="$(grep '^BIND_PUBLIC=' "$AFTERWORDS_SERVER_CONFIG" 2>/dev/null | head -1 | cut -d= -f2- || true)"

# Fall back to a pre-existing plist (one hand-edited before HOST/BIND_PUBLIC
# existed in the config), so re-running setup.sh never clobbers a live LAN bind.
if [ -z "$SETUP_HOST" ] && [ -f "$PLIST_PATH" ]; then
    SETUP_HOST="$(python3 -c "
import plistlib, sys
try:
    args = plistlib.load(open(sys.argv[1], 'rb')).get('ProgramArguments', [])
except Exception:
    sys.exit(0)
if '--host' in args and args.index('--host') + 1 < len(args):
    print(args[args.index('--host') + 1])
" "$PLIST_PATH" 2>/dev/null || true)"
fi

# Reject an unsafe HOST before interpolating it into XML, mirroring
# afterwords.sh's is_valid_bind_address. A value carrying XML metacharacters
# (e.g. from a hand-edited ~/.afterwords-server) otherwise emits a plist that
# plutil rejects and launchd cannot load — breaking the whole install. Leading
# `-` is rejected too: argparse would read it as an option, not --host's value.
case "$SETUP_HOST" in
    "") ;;
    -*)  echo "  ⚠ ignoring unsafe HOST=${SETUP_HOST} (leading '-'); using loopback" >&2
         SETUP_HOST="" ;;
    *[!A-Za-z0-9.:_%-]*)
         echo "  ⚠ ignoring unsafe HOST=${SETUP_HOST} in ${AFTERWORDS_SERVER_CONFIG}; using loopback" >&2
         SETUP_HOST="" ;;
esac

# An explicit BIND_PUBLIC key (true OR false) is authoritative; only when the
# key is absent do we inherit --bind-public from the live plist. This matches
# afterwords.sh's write_plist(), which is the whole point — the two generators
# must not disagree about the bind.
if [ -z "$SETUP_BIND_PUBLIC" ] && [ -n "$SETUP_HOST" ] \
   && grep -q -- "--bind-public" "$PLIST_PATH" 2>/dev/null; then
    SETUP_BIND_PUBLIC="true"
fi
# --bind-public without --host is meaningless (and would be silently ignored);
# don't emit a flag that has no effect.
if [ -z "$SETUP_HOST" ] && [ "$SETUP_BIND_PUBLIC" = "true" ]; then
    SETUP_BIND_PUBLIC=""
fi

PLIST_ARGS=(--path "$PLIST_PATH" --repo "$SCRIPT_DIR" --host "$SETUP_HOST")
[ "$SETUP_BIND_PUBLIC" = "true" ] && PLIST_ARGS+=(--bind-public)
if grep -q '^WITH_17B=true' "$AFTERWORDS_SERVER_CONFIG" 2>/dev/null; then
    PLIST_ARGS+=(--with-1.7b)
fi
SETUP_BACKENDS="$(grep '^BACKENDS=' "$AFTERWORDS_SERVER_CONFIG" 2>/dev/null | head -1 | cut -d= -f2- || true)"
PLIST_ARGS+=(--backends "${SETUP_BACKENDS:-${AFTERWORDS_BACKENDS:-}}")
SETUP_RELOAD="$(grep '^ALLOW_RELOAD=' "$AFTERWORDS_SERVER_CONFIG" 2>/dev/null | head -1 | cut -d= -f2- || true)"
PLIST_ARGS+=(--gallery-reload "${SETUP_RELOAD:-auto}")
python3 "$SCRIPT_DIR/scripts/write-server-plist.py" "${PLIST_ARGS[@]}"

launchctl unload "$PLIST_PATH" 2>/dev/null || true
launchctl load "$PLIST_PATH"
ok "TTS server will auto-start on login"

# Install CLI to PATH
CLI_SCRIPT="${SCRIPT_DIR}/afterwords.sh"
CLI_LINK="${CLI_DIR%/}/afterwords"
if [ -f "$CLI_SCRIPT" ]; then
    if $CLI_DIR_EXPLICIT; then
        mkdir -p "$CLI_DIR" || fail "Cannot create CLI directory: $CLI_DIR"
    else
        mkdir -p "$CLI_DIR" 2>/dev/null || sudo mkdir -p "$CLI_DIR"
    fi
    if [ -L "$CLI_LINK" ] && [ "$(readlink "$CLI_LINK")" = "$CLI_SCRIPT" ]; then
        ok "CLI already on PATH: ${CYAN}afterwords${NC}"
    else
        info "Adding ${CYAN}afterwords${NC} command to PATH..."
        if ln -sf "$CLI_SCRIPT" "$CLI_LINK" 2>/dev/null; then
            ok "CLI installed: ${CYAN}afterwords${NC}"
        elif ! $CLI_DIR_EXPLICIT && sudo ln -sf "$CLI_SCRIPT" "$CLI_LINK" 2>/dev/null; then
            ok "CLI installed: ${CYAN}afterwords${NC} (sudo)"
        else
            warn "Could not symlink to ${CLI_LINK}"
            info "Add manually: ${DIM}ln -s ${CLI_SCRIPT} ${CLI_LINK}${NC}"
        fi
    fi
fi
[ "$(command -v afterwords || true)" = "$CLI_LINK" ] || fail "CLI is not available at ${CLI_LINK} on PATH; add ${CLI_DIR} to PATH and rerun setup."
echo

# ── Verify ────────────────────────────────────────────────────────
printf "  ${CYAN}▸${NC} Waiting for server to be ready"
SERVER_OK=false
for i in $(seq 1 60); do
    if curl -s --max-time 2 http://127.0.0.1:7860/health | python3 -c 'import json,sys; h=json.load(sys.stdin); sys.exit(not (h.get("service") == "afterwords" and h.get("ready") is True))'  &>/dev/null; then
        SERVER_OK=true
        break
    fi
    printf "."
    sleep 1
done
echo

_ELAPSED=$(( $(date +%s) - _T0 ))
echo
if $SERVER_OK; then
    VERIFY_WAV=$(mktemp -t afterwords-acceptance).wav
    TMPFILES+=("$VERIFY_WAV" "${VERIFY_WAV%.wav}")
    curl --fail --silent --show-error --max-time 120 --get \
        --data-urlencode 'text=Afterwords is ready to speak.' \
        http://127.0.0.1:7860/synthesize -o "$VERIFY_WAV" || fail "Acceptance synthesis failed"
    python3 "$SCRIPT_DIR/scripts/validate-wav.py" "$VERIFY_WAV" || fail "Acceptance synthesis returned invalid audio"
    echo -e "  ${GREEN}${BOLD}✓ afterwords is running${NC}  ${DIM}(setup took ${_ELAPSED}s)${NC}"
else
    echo -e "  ${YELLOW}${BOLD}⚠ server still starting${NC}  ${DIM}(${_ELAPSED}s — model may be downloading)${NC}"
    echo
    echo -e "  ${DIM}Check:${NC} afterwords status"
    echo -e "  ${DIM}Logs: ${NC} afterwords logs"
    fail "Installation has not passed synthesis acceptance; check logs and rerun after resolving startup."
fi
echo
rule
echo
echo -e "  ${BOLD}Quick reference${NC}"
echo
echo -e "    ${CYAN}afterwords status${NC}          server state, voices, backends"
echo -e "    ${CYAN}afterwords logs${NC}            tail server log"
echo -e "    ${CYAN}afterwords voices${NC}          list cloned voices"
echo -e "    ${CYAN}afterwords clone${NC}           clone a new voice from YouTube"
echo -e "    ${CYAN}afterwords start / stop${NC}    start or stop the server"
echo
if $HAS_CLAUDE; then
    echo -e "  ${BOLD}Claude Code is wired up${NC} — every response will be spoken."
    echo -e "  Pair with ${CYAN}/voice${NC} (hold Space to dictate) for full voice conversations."
    echo
    echo -e "    ${DIM}per-project voice:${NC}  echo \"snape\" > .afterwords"
    echo -e "    ${DIM}audio archive:${NC}      ls ~/.claude/tts-archive/"
else
    echo -e "  ${BOLD}TTS API is ready${NC} at ${CYAN}http://localhost:7860${NC}"
    echo
    echo -e "    ${DIM}curl \"localhost:7860/synthesize?text=Hello&voice=galadriel\" -o out.wav${NC}"
    echo -e "    ${DIM}afplay out.wav${NC}"
    echo
    echo -e "  Add any AI agent integration later by re-running ${CYAN}bash setup.sh --integrations${NC}"
fi
echo
rule
echo
echo -e "  ${BOLD}${DIM}Share this prompt to set up afterwords hands-free:${NC}"
echo
echo -e "  ${DIM}┌────────────────────────────────────────────────────────────────────────┐${NC}"
echo -e "  ${DIM}│${NC} Clone https://github.com/adrianwedd/afterwords and run bash setup.sh.   ${DIM}│${NC}"
echo -e "  ${DIM}│${NC} Run preflight, install bundled voices, then verify synthesized speech. ${DIM}│${NC}"
echo -e "  ${DIM}└────────────────────────────────────────────────────────────────────────┘${NC}"

# ── Codex CLI discovery (managed login watcher) ─────────────────
if ! $SERVER_ONLY && $HAS_CODEX; then
    echo
    rule
    echo
    echo -e "  ${BOLD}Codex CLI detected.${NC}"
    echo -e "  The managed login watcher is installed for Codex. Verify it with:"
    echo -e "    ${CYAN}afterwords watchers status codex${NC}"
    # Validate Codex-specific dependency: ripgrep
    if ! command -v rg &>/dev/null; then
        echo
        warn "ripgrep (rg) not found — required by the Codex watcher. Install via ${CYAN}brew install ripgrep${NC}."
    fi
fi

if ! $SERVER_ONLY && $HAS_OPENCODE; then
    echo
    echo -e "  ${BOLD}OpenCode detected.${NC} The managed login watcher is installed."
    echo -e "    ${CYAN}afterwords watchers status opencode${NC}"
fi

# ── Gemini CLI discovery (manual config; gemini hooks migrate is buggy) ────
if ! $SERVER_ONLY && command -v gemini &>/dev/null; then
    GEMINI_HOOK_DEST="$HOME/.claude/hooks/gemini-tts-hook.sh"
    GEMINI_SETTINGS="$HOME/.gemini/settings.json"
    echo
    rule
    echo
    echo -e "  ${BOLD}Gemini CLI detected.${NC}"
    if [ ! -f "$GEMINI_HOOK_DEST" ]; then
        cp "$SCRIPT_DIR/.claude/hooks/gemini-tts-hook.sh" "$GEMINI_HOOK_DEST" 2>/dev/null && \
            chmod +x "$GEMINI_HOOK_DEST" 2>/dev/null
        ok "installed gemini-tts-hook.sh adapter to ~/.claude/hooks/"
    fi
    echo
    echo -e "  Gemini's hook payload differs from Claude's, and ${CYAN}gemini hooks migrate${NC} has a"
    echo -e "  silent-write bug when run from \$HOME. Add this snippet to ${DIM}${GEMINI_SETTINGS}${NC}"
    echo -e "  manually (merging with any existing keys):"
    echo
    cat <<'GEMINI_SNIPPET'
    {
      "hooks": {
        "AfterAgent": [
          {
            "hooks": [
              {
                "type": "command",
                "command": "bash ~/.claude/hooks/gemini-tts-hook.sh",
                "timeout": 120000
              }
            ]
          }
        ]
      }
    }
GEMINI_SNIPPET
    echo
    echo -e "  Test: ${CYAN}gemini -p \"say hi\"${NC} — should speak the response via afterwords."
fi

# ── Antigravity CLI discovery (agy) ──────────────────────────────────────
if ! $SERVER_ONLY && command -v agy &>/dev/null; then
    AGY_CONFIG_DIR="$HOME/.gemini/config"
    AGY_HOOKS_FILE="$AGY_CONFIG_DIR/hooks.json"
    AGY_HOOK_CMD="AFTERWORDS_PYTHON=\"$SCRIPT_DIR/.venv/bin/python3\" bash \"$HOME/Library/Application Support/Afterwords/watchers/runtime/.claude/hooks/agy-tts-hook.sh\""
    echo
    rule
    echo
    echo -e "  ${BOLD}Antigravity CLI (agy) detected.${NC}"
    # Merge the Afterwords Stop hook without discarding unrelated hook owners.
    mkdir -p "$AGY_CONFIG_DIR"
    [ -f "$AGY_HOOKS_FILE" ] || printf '{}\n' > "$AGY_HOOKS_FILE"
    python3 "$SCRIPT_DIR/scripts/register-integrations.py" agy \
        --settings "$AGY_HOOKS_FILE" --home "$HOME" --repo "$SCRIPT_DIR" --command "$AGY_HOOK_CMD" \
        || fail "Could not update managed Antigravity hooks."
    ok "managed Afterwords hook configured for Antigravity Stop"
    echo
    echo -e "  Test: ${CYAN}agy --print \"say hi\"${NC} — should speak the response via afterwords."
fi

# ── Cursor IDE discovery ──────────────────────────────────────────────────
if ! $SERVER_ONLY && $HAS_CURSOR; then
    CURSOR_HOOK_SRC="$SCRIPT_DIR/.claude/hooks/cursor-tts-hook.sh"
    CURSOR_HOOK_DEST="$HOME/.claude/hooks/cursor-tts-hook.sh"
    CURSOR_HOOKS_FILE="$HOME/.cursor/hooks.json"
    echo
    rule
    echo
    echo -e "  ${BOLD}Cursor IDE detected.${NC}"

    if [ -f "$CURSOR_HOOK_SRC" ]; then
        cp "$CURSOR_HOOK_SRC" "$CURSOR_HOOK_DEST" 2>/dev/null && \
            chmod +x "$CURSOR_HOOK_DEST" 2>/dev/null
        ok "installed cursor-tts-hook.sh to ~/.claude/hooks/"
    fi

    HOOK_ENTRY='{"command":"bash ~/.claude/hooks/cursor-tts-hook.sh","type":"command","timeout":10,"failClosed":false}'
    if [ -f "$CURSOR_HOOKS_FILE" ]; then
        if jq -e '.hooks.afterAgentResponse[]? | select(.command == "bash ~/.claude/hooks/cursor-tts-hook.sh")' "$CURSOR_HOOKS_FILE" &>/dev/null; then
            ok "Afterwords hook already registered in ~/.cursor/hooks.json"
        else
            info "Registering Afterwords hook in ~/.cursor/hooks.json..."
            jq --argjson entry "$HOOK_ENTRY" \
                '.hooks.afterAgentResponse = ((.hooks.afterAgentResponse // []) + [$entry]) | .version = (.version // 1)' \
                "$CURSOR_HOOKS_FILE" > "${CURSOR_HOOKS_FILE}.tmp" && \
                mv "${CURSOR_HOOKS_FILE}.tmp" "$CURSOR_HOOKS_FILE"
            ok "registered Afterwords hook in ~/.cursor/hooks.json"
        fi
    else
        mkdir -p "$(dirname "$CURSOR_HOOKS_FILE")"
        printf '{"version":1,"hooks":{"afterAgentResponse":[%s]}}\n' "$HOOK_ENTRY" > "$CURSOR_HOOKS_FILE"
        ok "created ~/.cursor/hooks.json with Afterwords hook"
    fi
    echo
    echo -e "  Voice per project: add a ${DIM}.afterwords${NC} file at the repo root, e.g.:"
    echo -e "    ${DIM}cursor: lister${NC}"
    echo -e "  Then ${CYAN}afterwords reload${NC} after adding new voices."
    echo
    echo -e "  Test: open Cursor agent, ask anything — afterwords should speak the response."
fi

# ── Afterwords menubar app (optional) ────────────────────────────────────
if ! $SERVER_ONLY && [ ! -d "/Applications/Afterwords.app" ]; then
    echo
    rule
    echo
    echo -e "  ${BOLD}Afterwords menubar app${NC}  ${DIM}— optional${NC}"
    echo -e "  A macOS status-bar app that shows server state, voices, and playback."
    echo

    AFTERWORDS_APP_REPO="$HOME/repos/afterwords-app"
    if [ -d "$AFTERWORDS_APP_REPO" ]; then
        ask "Build and install Afterwords.app from ${DIM}${AFTERWORDS_APP_REPO}${NC}? [y/N]:"
        read -r BUILD_APP
        if [[ "$BUILD_APP" =~ ^[Yy] ]]; then
            if command -v xcodegen &>/dev/null; then
                info "Building Afterwords.app…"
                if (cd "$AFTERWORDS_APP_REPO" && make build 2>&1 | tail -5); then
                    BUILT_APP="$AFTERWORDS_APP_REPO/build/DerivedData/Build/Products/Debug/Afterwords.app"
                    [ ! -d "$BUILT_APP" ] && BUILT_APP="$AFTERWORDS_APP_REPO/build/DerivedData/Build/Products/Release/Afterwords.app"
                    if [ -d "$BUILT_APP" ]; then
                        cp -r "$BUILT_APP" /Applications/Afterwords.app
                        ok "Afterwords.app installed to /Applications/"
                        open /Applications/Afterwords.app
                    else
                        warn "Build finished but Afterwords.app not found in expected location."
                    fi
                else
                    warn "Build failed — check Xcode project setup."
                fi
            else
                warn "xcodegen not found. Install: ${CYAN}brew install xcodegen${NC}, then run ${CYAN}make build${NC} in ${AFTERWORDS_APP_REPO}."
            fi
        else
            info "Skipping app install — get it later: https://github.com/adrianwedd/afterwords-app"
        fi
    else
        echo -e "  Get it from: ${CYAN}https://github.com/adrianwedd/afterwords-app${NC}"
        echo -e "  ${DIM}git clone https://github.com/adrianwedd/afterwords-app.git ~/repos/afterwords-app${NC}"
        echo -e "  ${DIM}cd ~/repos/afterwords-app && make build${NC}"
    fi
fi

if ! $SERVER_ONLY; then
    echo
    rule
    echo
    echo -e "  ${BOLD}Integration installation check${NC}"
    if afterwords integrations; then
        ok "detected integration configuration is present"
    else
        warn "an installed integration needs attention; run afterwords integrations"
    fi
fi


echo
