#!/usr/bin/env bash
# afterwords-post-llm.sh — Shell hook for Hermes post_llm_call
# Speaks the LLM response via Afterwords TTS with chunked pipelining:
#   1. Strip markdown, split into ~200-char sentence chunks
#   2. Synthesize chunk N+1 while playing chunk N (overlap)
#   3. Resolve voice from .afterwords files
#
# Payload JSON on stdin: {"hook_event_name":"post_llm_call","session_id":"...","cwd":"...","extra":{"assistant_response":"..."}}
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${AFTERWORDS_PORT:-7860}"
case "$PORT" in
    ''|*[!0-9]*) echo "Error: AFTERWORDS_PORT must be a local TCP port" >&2; exit 2 ;;
esac
if [ "${#PORT}" -gt 5 ] || (( 10#$PORT < 1 || 10#$PORT > 65535 )); then
    echo "Error: AFTERWORDS_PORT must be between 1 and 65535" >&2
    exit 2
fi
PORT=$((10#$PORT))
AFTERWORDS_URL="http://127.0.0.1:${PORT}"

MUTE_FILE="/tmp/afterwords-muted"   # `afterwords mute` toggles this; skip local playback when present
PLAY_LOCK="${AFTERWORDS_PLAY_LOCK:-/tmp/afterwords-play.lock}"
PLAY_PID="${AFTERWORDS_PLAY_PID:-/tmp/afterwords-play.pid}"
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
    PLAY_TOKEN="${PLAY_OWNER:-$$} $$:$RANDOM:$(date +%s%N 2>/dev/null || date +%s)"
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
AFTERWORDS_HEALTH="$AFTERWORDS_URL/health"
TTS_ENDPOINT="$AFTERWORDS_URL/synthesize"
CHUNK_CHARS=400

# Portable file size in bytes. `stat -f%z` is BSD (macOS) only and `stat -c%s` is
# GNU only, so neither alone is safe: without a fallback the size check below read
# 0 on Linux and every chunk was synthesized a second time.
file_size() {
    local n
    n=$(wc -c < "$1" 2>/dev/null | tr -d '[:space:]')
    case "$n" in
        ''|*[!0-9]*) echo 0 ;;
        *) echo "$n" ;;
    esac
}

# ── Read payload ──────────────────────────────────────────────────────────
PAYLOAD=$(cat)
# Native sentence/full-response playback owns this turn. Defer before any
# synthesis or archive work; older Hermes versions omit this optional field.
PLAYBACK_OWNER=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('tts_playback_owner') or d.get('extra', {}).get('tts_playback_owner', ''))
" 2>/dev/null || true)
[ "$PLAYBACK_OWNER" = "native" ] && exit 0
# Gateway emits flat: {"platform":"discord","response":"...","session_id":"..."}
# CLI emits nested: {"extra":{"assistant_response":"...","platform":"..."}}
TEXT=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
t = d.get('response', '') or d.get('extra', {}).get('assistant_response', '')
print(t)
" 2>/dev/null || true)
CWD=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('cwd', '') or d.get('extra', {}).get('cwd', ''))
" 2>/dev/null || true)
PLATFORM=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('platform', '') or d.get('extra', {}).get('platform', ''))
" 2>/dev/null || true)
SESSION_ID=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('session_id', '') or d.get('extra', {}).get('session_id', ''))
" 2>/dev/null || true)

# Direct CLI can share a config with a gateway native hook. Select the shell
# scope explicitly to avoid duplicate local playback or external delivery.
case "${AFTERWORDS_SHELL_SCOPE:-all}" in
    all) ;;
    cli)
        # Desktop now reports its own platform instead of cli. Both direct
        # CLI and desktop turns belong to this shell hook.
        case "$PLATFORM" in cli|desktop) ;; *) exit 0 ;; esac
        # Hermes maps gateway LOCAL to cli for agent hooks. Its process marker
        # distinguishes those turns from direct CLI, which owns shell speech.
        # The desktop app ALSO sets _HERMES_GATEWAY=1 on serve-spawned `hermes
        # chat` children (HERMES_SESSION_SOURCE=desktop), but those turns never
        # reach the gateway's agent:end native hooks (that path only runs inside
        # gateway run_turn), so skipping here left desktop turns permanently
        # silent. Speak them: only bare gateway-multiplexed CLI turns
        # (no session source) actually have the native hook as backup.
        if [ "${_HERMES_GATEWAY:-}" = "1" ] && [ "$PLATFORM" != "desktop" ]; then
            case "${HERMES_SESSION_SOURCE:-}" in cli|tui|desktop|oneshot) ;; *) exit 0 ;; esac
        fi
        ;;
    *) echo "afterwords: invalid AFTERWORDS_SHELL_SCOPE" >&2; exit 1 ;;
esac

PROFILE=$(printf '%s' "$PAYLOAD" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('profile', '') or d.get('extra', {}).get('profile', ''))
" 2>/dev/null || true)
# Payload profile is not always present on every fire type. HERMES_HOME
# follows the routed profile (agent/shell_hooks.py builds hook-child env from
# it), so an empty payload falls back to the profile the gateway launched with.
if [ -z "$PROFILE" ]; then
    PROFILE=$(python3 -c "
import os
home = os.environ.get('HERMES_HOME', '').rstrip('/')
if '/profiles/' in home:
    print(home.rsplit('/', 1)[-1])
" 2>/dev/null || true)
fi
# A cleared platform after gateway handling must not become local speech.
if [ "${_HERMES_GATEWAY:-}" = "1" ]; then
    case "${HERMES_SESSION_SOURCE:-}" in
        cli|tui|desktop|oneshot) ;;
        *) case "$PLATFORM" in ""|cli|local) exit 0 ;; esac ;;
    esac
fi
# ── Platform routing ──────────────────────────────────────────────────────
# CLI/local: play audio locally via afplay
# Messaging platforms: DELIVERED NATIVELY by the gateway's voice mode
#   (/voice tts per chat, persisted in $HERMES_HOME/gateway_voice_mode.json;
#   TTS provider = tts.providers.afterwords with voice_compatible: true).
# The hook must NOT also synthesize/send for chats on voice mode — that is
# the dual-send bug (2026-10-15): duplicate notes, wrong bot, wrong chat.
case "$PLATFORM" in
    telegram|discord) exit 0 ;;   # gateway voice mode owns delivery
    slack|signal|matrix|whatsapp|email|sms|feishu|wecom|yuanbao) exit 0 ;;
esac

[ -z "$TEXT" ] && exit 0

# ── Strip markdown ─────────────────────────────────────────────────────────
# Canonical helpers live in the repo root (strip_markdown.py, chunks.py). Every
# Hermes surface loads those, so the shell path cannot drift from the gateway
# hook. Resolution mirrors hermes/hooks/afterwords-tts/handler.py:
#   $AFTERWORDS_REPO → walk up for a dir holding both modules → ~/.claude/hooks
#     (shims there resolve back to the repo).
AFTERWORDS_REPO_ROOT=""
if [ -n "${AFTERWORDS_REPO:-}" ] && [ -f "$AFTERWORDS_REPO/strip_markdown.py" ] && [ -f "$AFTERWORDS_REPO/chunks.py" ]; then
    AFTERWORDS_REPO_ROOT="$AFTERWORDS_REPO"
else
    _probe="$SCRIPT_DIR"
    while [ -n "$_probe" ] && [ "$_probe" != "/" ]; do
        if [ -f "$_probe/strip_markdown.py" ] && [ -f "$_probe/chunks.py" ]; then
            AFTERWORDS_REPO_ROOT="$_probe"; break
        fi
        _probe=$(dirname "$_probe")
    done
fi

STRIP_SCRIPT=""
CHUNK_SCRIPT=""
if [ -n "$AFTERWORDS_REPO_ROOT" ]; then
    STRIP_SCRIPT="$AFTERWORDS_REPO_ROOT/strip_markdown.py"
    CHUNK_SCRIPT="$AFTERWORDS_REPO_ROOT/chunks.py"
fi
# Fall back to the setup.sh-installed helper dir (shims that resolve back to the
# repo). If neither resolves, the canonical modules are unreachable → log and
# skip rather than speaking with a different rule set.
if [ -z "$STRIP_SCRIPT" ] && [ -f "$HOME/.claude/hooks/strip-markdown.py" ]; then
    STRIP_SCRIPT="$HOME/.claude/hooks/strip-markdown.py"
fi
if [ -z "$CHUNK_SCRIPT" ] && [ -f "$HOME/.claude/hooks/chunk-text.py" ]; then
    CHUNK_SCRIPT="$HOME/.claude/hooks/chunk-text.py"
fi
HOOK_LOG="${TMPDIR:-/tmp}/afterwords-hermes-hook.log"
[ -f /tmp/aw-debug-on ] && exec 2>>/tmp/aw-hook-trace.log && set -x
if [ -z "$STRIP_SCRIPT" ] || [ -z "$CHUNK_SCRIPT" ]; then
    printf '%s strip/chunk helper unresolved (repo=%s) — skipping TTS\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" "${AFTERWORDS_REPO_ROOT:-none}" >> "$HOOK_LOG" 2>/dev/null || true
    exit 0
fi

CLEAN=$(printf '%s' "$TEXT" | python3 "$STRIP_SCRIPT" 2>>"$HOOK_LOG" || true)
if [ -z "$CLEAN" ]; then
    # Canonical stripper missing/failed → log it, do not silently substitute a
    # weaker stripper (that is how this path drifted from the gateway hook).
    printf '%s canonical strip failed (%s) — skipping TTS\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" "$STRIP_SCRIPT" >> "$HOOK_LOG" 2>/dev/null || true
    exit 0
fi

# ── Resolve voice ──────────────────────────────────────────────────────────
# ONE implementation, shared with the gateway hook: repo-root
# `voice_resolution.py`. It owns the precedence (project .afterwords agent key
# → profile config voice → global ~/.afterwords → [non-FFAI only] default:),
# the runtime-profile ↔ organisational-agent mapping, and the fail-closed rule
# for named agents. Do not re-derive any of that here.
#
# Exact session id → declared cwd, read-only. The payload `cwd` is Hermes'
# TERMINAL_CWD ('.' for a profile whose terminal.cwd is relative), so it is
# often the profile home rather than the project the work happened in.
session_cwd() {
    [ -n "${SESSION_ID:-}" ] || return 0
    local db="${HERMES_HOME:-$HOME/.hermes}/state.db"
    [ -f "$db" ] || return 0
    command -v sqlite3 >/dev/null 2>&1 || return 0
    local session_hex
    session_hex=$(printf '%s' "$SESSION_ID" | od -An -tx1 | tr -d ' \n')
    [ -n "$session_hex" ] || return 0
    sqlite3 -readonly "$db" \
        "select cwd from sessions where id = cast(X'$session_hex' as text) and cwd is not null and cwd <> '' limit 1" \
        2>/dev/null || true
}

# The project the turn actually ran in: an explicit payload cwd that carries a
# .afterwords, else the exact session's declared cwd if it carries one, else
# nothing (the resolver then uses profile/global casting).
project_dir() {
    local candidate="${CWD:-}"
    if [ -n "$candidate" ] && [ -f "${candidate}/.afterwords" ]; then
        printf '%s' "$candidate"
        return 0
    fi
    if [ -n "${SESSION_ID:-}" ]; then
        candidate="$(session_cwd)"
        if [ -n "$candidate" ] && [ -f "${candidate}/.afterwords" ]; then
            printf '%s' "$candidate"
            return 0
        fi
    fi
    return 0
}

# Same resolution as the strip/chunk helpers: repo copy first, then the
# setup.sh-installed shim dir. Never guess a voice without the canonical module.
VOICE_RESOLVER=""
if [ -n "$AFTERWORDS_REPO_ROOT" ] && [ -f "$AFTERWORDS_REPO_ROOT/voice_resolution.py" ]; then
    VOICE_RESOLVER="$AFTERWORDS_REPO_ROOT/voice_resolution.py"
elif [ -f "$HOME/.claude/hooks/voice_resolution.py" ]; then
    VOICE_RESOLVER="$HOME/.claude/hooks/voice_resolution.py"
fi
PROFILE_HOME="${HERMES_HOME:-$HOME/.hermes}"
VOICE_LOG="$PROFILE_HOME/logs/afterwords-voice.log"

if [ ! -f "$VOICE_RESOLVER" ]; then
    mkdir -p "$PROFILE_HOME/logs" 2>/dev/null || true
    printf '%s profile=%s outcome=skipped:resolver-missing path=%s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" "${PROFILE:-}" "$VOICE_RESOLVER" \
        >> "$VOICE_LOG" 2>/dev/null || true
    exit 0
fi

RESOLUTION=$(python3 "$VOICE_RESOLVER" --profile "${PROFILE:-}" \
    --project "$(project_dir)" --config "$PROFILE_HOME/config.yaml" --json 2>/dev/null || true)
VOICE=$(printf '%s' "$RESOLUTION" | python3 -c \
    "import sys, json; print(json.load(sys.stdin).get('voice', ''))" 2>/dev/null || true)
VOICE_SOURCE=$(printf '%s' "$RESOLUTION" | python3 -c \
    "import sys, json; print(json.load(sys.stdin).get('source', ''))" 2>/dev/null || true)
VOICE_SILENT=$(printf '%s' "$RESOLUTION" | python3 -c \
    "import sys, json; print('1' if json.load(sys.stdin).get('silent') else '')" 2>/dev/null || true)
VOICE_REASON=$(printf '%s' "$RESOLUTION" | python3 -c \
    "import sys, json; print(json.load(sys.stdin).get('reason', ''))" 2>/dev/null || true)

# An explicit AFTERWORDS_VOICE still wins for manual runs; it is never a
# fallback for an unresolved identity.
if [ -n "${AFTERWORDS_VOICE:-}" ]; then
    VOICE="$AFTERWORDS_VOICE"
    VOICE_SOURCE="env"
    VOICE_SILENT=""
    [ "$VOICE" = "none" ] && VOICE_SILENT=1
fi

# `voice: none` is a declaration (a functional role with no persona): synthesise
# nothing. Never demote it to the file's default voice.
if [ -n "$VOICE_SILENT" ] || [ "${VOICE:-}" = "none" ]; then
    mkdir -p "$PROFILE_HOME/logs" 2>/dev/null || true
    printf '%s profile=%s source=%s outcome=silent:voice-none reason=%s\n' \
        "$(date '+%Y-%m-%d %H:%M:%S')" "${PROFILE:-}" "${VOICE_SOURCE:-}" "$VOICE_REASON" \
        >> "$VOICE_LOG" 2>/dev/null || true
    exit 0
fi

# A named agent with no casting must not speak in somebody else's voice. Any
# other profile keeps the historical behaviour (server default) when nothing
# declares a voice.
if [ -z "$VOICE" ]; then
    mkdir -p "$PROFILE_HOME/logs" 2>/dev/null || true
    case "${PROFILE:-}" in
        ffai-*)
            printf '%s profile=%s source=%s outcome=skipped:unresolved reason=%s\n' \
                "$(date '+%Y-%m-%d %H:%M:%S')" "${PROFILE:-}" "${VOICE_SOURCE:-}" "$VOICE_REASON" \
                >> "$VOICE_LOG" 2>/dev/null || true
            exit 0
            ;;
        *)
            printf '%s profile=%s source=%s outcome=server-default reason=%s\n' \
                "$(date '+%Y-%m-%d %H:%M:%S')" "${PROFILE:-}" "${VOICE_SOURCE:-}" "$VOICE_REASON" \
                >> "$VOICE_LOG" 2>/dev/null || true
            ;;
    esac
fi

VOICE_PARAM=""
if [ -n "$VOICE" ]; then
    VOICE_ENC=$(python3 -c "import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))" "$VOICE" 2>/dev/null || echo "")
    [ -n "$VOICE_ENC" ] && VOICE_PARAM="&voice=${VOICE_ENC}"
fi

# ── CLI: Chunked pipeline: synth N+1 while playing N ────────────────────
# Hermes awaits shell hooks (proc.communicate on piped stdout/stderr, killed at
# the hook timeout), so running playback in the foreground held the turn —
# and its rendered output — until the audio finished, and truncated anything
# longer than the timeout. Everything above is fast; the pipeline below runs
# detached with stdio off Hermes' pipes so the hook returns immediately.
# AFTERWORDS_HOOK_FOREGROUND=1 keeps the old synchronous behaviour (tests, debugging).
speak_pipeline() {
# Wait for the previous reply, so replies are spoken in order and none gives up on the
# lock while an earlier one is still talking. The name check guards against a reused PID.
while [ -n "${PREVIOUS_SPEAKER:-}" ] && \
      ps -o command= -p "$PREVIOUS_SPEAKER" 2>/dev/null | grep -q 'afterwords-post-llm'; do
    sleep 0.2
done
curl -s --max-time 2 "$AFTERWORDS_HEALTH" > /dev/null 2>&1 || exit 0  # server not running
# $$ is still the hook script here, which exits while this plays. A lock with a dead
# owner looks stale and gets taken, so record this subshell. (macOS bash has no BASHPID.)
PLAY_OWNER=$(exec sh -c 'echo "$PPID"')
acquire_play_lock || exit 0
CHUNK_DIR=$(mktemp -d "/tmp/hermes-tts-chunks-XXXXXX")
trap 'rm -rf "$CHUNK_DIR"; release_play_lock' EXIT

# Split text into sentence-boundary chunks
CHUNKS=()
while IFS= read -r CHUNK; do
    [ -z "$CHUNK" ] && continue
    CHUNKS+=("$CHUNK")
done < <(printf '%s' "$CLEAN" | python3 "$CHUNK_SCRIPT" 2>>"$HOOK_LOG" || true)

NCHUNKS=${#CHUNKS[@]}
[ "$NCHUNKS" -eq 0 ] && exit 0

CURL_AUTH=()
if [ -n "$AFTERWORDS_REPO_ROOT" ] && [ -f "$AFTERWORDS_REPO_ROOT/expressive/auth.py" ]; then
    python3 "$AFTERWORDS_REPO_ROOT/expressive/auth.py" --port "$PORT" \
        --curl-headers "$CHUNK_DIR/auth.headers" || exit 2
    [ ! -f "$CHUNK_DIR/auth.headers" ] || CURL_AUTH=(-H "@$CHUNK_DIR/auth.headers")
fi

synth_chunk() {
    local out="$1" text="$2"
    # Timeout must cover SYNTHESIS, not just transfer. The server serialises
    # synthesis (single-GPU) and this loop keeps a second request in flight while
    # the current chunk plays, so a request can wait behind a full synthesis
    # (~18s per 400-char chunk measured). 60s was marginal; override with
    # AFTERWORDS_TTS_TIMEOUT (seconds).
    local t="${AFTERWORDS_TTS_TIMEOUT:-180}"
    if [ -n "${VOICE:-}" ]; then
        curl ${CURL_AUTH[@]+"${CURL_AUTH[@]}"} -s --max-time "$t" -G             --data-urlencode "text=${text}"             --data-urlencode "voice=${VOICE}"             -o "$out" "$TTS_ENDPOINT" 2>/dev/null || true
    else
        curl ${CURL_AUTH[@]+"${CURL_AUTH[@]}"} -s --max-time "$t" -G             --data-urlencode "text=${text}"             -o "$out" "$TTS_ENDPOINT" 2>/dev/null || true
    fi
}

PREV_WAV=""
PREV_TEXT=""
SYNTH_PID=""

for i in $(seq 1 "$NCHUNKS"); do
    CHUNK="${CHUNKS[$((i-1))]}"
    CURR_WAV="${CHUNK_DIR}/${i}.wav"

    # Wait for previous synth to finish so PREV_WAV is fully written
    [ -n "$SYNTH_PID" ] && { wait "$SYNTH_PID" 2>/dev/null; SYNTH_PID=""; }

    # Start current synth in background — overlaps with playback of previous chunk
    synth_chunk "$CURR_WAV" "$CHUNK" &
    SYNTH_PID=$!

    # Play previous chunk while current one synthesizes
    if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
        FILESIZE=$(file_size "$PREV_WAV")
        if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
            synth_chunk "$PREV_WAV" "$PREV_TEXT"
            FILESIZE=$(file_size "$PREV_WAV")
        fi
        if [ "$FILESIZE" -gt 1000 ]; then
            [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null
        fi
        rm -f "$PREV_WAV"
    fi

    PREV_WAV="$CURR_WAV"
    PREV_TEXT="$CHUNK"
done

# Wait for and play the last chunk
[ -n "$SYNTH_PID" ] && wait "$SYNTH_PID" 2>/dev/null
if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
    FILESIZE=$(file_size "$PREV_WAV")
    if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
        synth_chunk "$PREV_WAV" "$PREV_TEXT"
        FILESIZE=$(file_size "$PREV_WAV")
    fi
    if [ "$FILESIZE" -gt 1000 ]; then
        [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null
    fi
    rm -f "$PREV_WAV"
fi
}

if [ "${AFTERWORDS_HOOK_FOREGROUND:-}" = "1" ]; then
    ( speak_pipeline )
    exit $?
fi
LAST_SPEAKER="${PLAY_PID%.pid}-hermes-last.pid"
PREVIOUS_SPEAKER=$(cat "$LAST_SPEAKER" 2>/dev/null || true)
case "$PREVIOUS_SPEAKER" in *[!0-9]*) PREVIOUS_SPEAKER="" ;; esac
# Ignore HUP so closing the terminal mid-sentence doesn't orphan the play lock
# half-released; the pipeline's own EXIT trap still cleans up.
( trap '' HUP; speak_pipeline ) </dev/null >/dev/null 2>>"$HOOK_LOG" &
echo "$!" > "$LAST_SPEAKER"
disown 2>/dev/null || true
exit 0

# ── Outbound/CLI external delivery is owned by the feed watcher ─────────────
# Local sessions (no originating chat) do NOT send inline from this hook.
# tts-feed-send.py watches ~/.hermes/tts-archive + ~/.claude/tts-archive and
# delivers to the platform home channel, gated by an explicit `send_to:`
# opt-in (env AFTERWORDS_SEND_TO, or a send_to: line in .afterwords / ~/.afterwords).
# Merely having a .afterwords (a local-playback voice config) is NOT consent to
# broadcast externally. See docs/hermes-integration.md.
