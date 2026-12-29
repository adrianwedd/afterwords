#!/usr/bin/env bash
# Drain the per-session Codex TTS queue and synthesize each item.
#
# Queue: directory of JSON files ($QUEUEDIR). Each file holds one item.
# Claiming: atomic mv to *.claimed prevents two workers racing on the same item.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

SESSION_ID="${CODEX_THREAD_ID:-global}"
QUEUEDIR="${AFTERWORDS_QUEUE_DIR:-/tmp/codex-tts-queue-${SESSION_ID}}"
PIDFILE="/tmp/codex-tts-worker-${SESSION_ID}.pid"
LOCKDIR="/tmp/codex-tts-worker-${SESSION_ID}.lock"
TTS_URL="http://127.0.0.1:7860/synthesize"
ARCHIVE_DIR="${AFTERWORDS_ARCHIVE_DIR:-$HOME/.codex/tts-archive}"
MAX_QUEUE=25
LAME_BIN="$(command -v lame 2>/dev/null || true)"
if [ -z "$LAME_BIN" ]; then
    for CANDIDATE in /opt/homebrew/bin/lame /usr/local/bin/lame; do
        if [ -x "$CANDIDATE" ]; then LAME_BIN="$CANDIDATE"; break; fi
    done
fi

MUTE_FILE="${AFTERWORDS_MUTE_FILE:-/tmp/afterwords-muted}"   # `afterwords mute` toggles this; skip local playback when present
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

mkdir -p "$ARCHIVE_DIR"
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

if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" != "1" ]; then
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
fi

while true; do
    # Coalesce backlog: keep only the newest pending item so TTS stays current.
    NEWEST=""
    if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" != "1" ]; then
    COUNT=0
    while IFS= read -r CAND; do
        COUNT=$((COUNT + 1))
        if [ -z "$NEWEST" ]; then
            NEWEST="$CAND"
        else
            rm -f "$CAND"
        fi
    done < <(ls -1t "$QUEUEDIR"/*.json 2>/dev/null)
    if [ "$COUNT" -gt "$MAX_QUEUE" ]; then
        EXTRA=0
        while IFS= read -r EXCESS; do
            EXTRA=$((EXTRA + 1))
            [ "$EXTRA" -gt "$MAX_QUEUE" ] && rm -f "$EXCESS"
        done < <(if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
            ls -1tr "$QUEUEDIR"/*.json 2>/dev/null
        else
            ls -1t "$QUEUEDIR"/*.json 2>/dev/null
        fi)
    fi

    fi

    # Claim the remaining (newest) item atomically via mv.
    ITEM=""
    if [ -n "$NEWEST" ] && [ -f "$NEWEST" ]; then
        CLAIMED="${NEWEST%.json}.claimed"
        if mv "$NEWEST" "$CLAIMED" 2>/dev/null; then
            ITEM="$CLAIMED"
        fi
    fi
    if [ -z "$ITEM" ]; then
        while IFS= read -r CANDIDATE; do
            CLAIMED="${CANDIDATE%.json}.claimed"
            if mv "$CANDIDATE" "$CLAIMED" 2>/dev/null; then
                ITEM="$CLAIMED"
                break
            fi
        done < <(if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
            ls -1tr "$QUEUEDIR"/*.json 2>/dev/null
        else
            ls -1t "$QUEUEDIR"/*.json 2>/dev/null
        fi)
    fi
    [ -z "$ITEM" ] && break
    ITEM_BASE="${ITEM%.claimed}"

    # Parse JSON item fields directly — avoids eval on queue content.
    PROJECT_DIR=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('project_dir',''))" "$ITEM" 2>/dev/null) || { rm -f "$ITEM"; continue; }
    AGENT=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('agent',''))" "$ITEM" 2>/dev/null) || true
    TEXT=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('text',''))" "$ITEM" 2>/dev/null) || { rm -f "$ITEM"; continue; }
    ATTEMPTS=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('attempts',0))" "$ITEM" 2>/dev/null) || true
    if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
        # Cap retries: a permanently failing event must not loop forever
        # (2026-10-10 wedge). 3 strikes -> park as .failed for inspection.
        if [ "${ATTEMPTS:-0}" -ge 3 ]; then
            echo "afterwords: parking codex TTS item as .failed after $ATTEMPTS attempts" >&2
            mv "$ITEM" "${ITEM_BASE}.failed" 2>/dev/null || rm -f "$ITEM"
            continue
        fi
        : # Otherwise receipt commits only after complete synthesis and archiving.
    else
        rm -f "$ITEM"
    fi
    [ -z "${TEXT:-}" ] && continue
    ATTEMPTS=${ATTEMPTS:-0}

    ENCODED=$(python3 -c "import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))" "$TEXT" 2>/dev/null) || continue
    STAMP=$(date +%Y%m%d-%H%M%S)-$$-$RANDOM

    # One resolver for Codex, AGy and every other durable queue producer.
    # In particular, `voice: none` is a successful silent completion, never a
    # request for a literal voice called "none".
    RESOLUTION=$(python3 "$REPO_DIR/voice_resolution.py" --profile "${AGENT:-default}" \
        --project "$PROJECT_DIR" --global-file "$HOME/.afterwords" --json 2>/dev/null) || RESOLUTION=""
    VOICE=$(printf '%s' "$RESOLUTION" | python3 -c \
        'import json,sys; print(json.load(sys.stdin).get("voice", ""))' 2>/dev/null) || VOICE=""
    SILENT=$(printf '%s' "$RESOLUTION" | python3 -c \
        'import json,sys; print("1" if json.load(sys.stdin).get("silent") else "0")' 2>/dev/null) || SILENT="0"
    if [ "$SILENT" = "1" ]; then
        if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
            mv "$ITEM" "${ITEM_BASE}.done" || exit 1
        fi
        continue
    fi

    if [ -z "$VOICE" ]; then
        VOICE=$(curl -s --max-time 2 "${TTS_URL%/synthesize}/health" 2>/dev/null \
            | python3 -c "import sys,json; print(json.load(sys.stdin).get('default_voice',''))" 2>/dev/null || true)
    fi

    # Never silently drop speech if another agent holds the play lock —
    # re-queue and retry after a brief backoff (capped to avoid wedged locks).
    if ! acquire_play_lock; then
        [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" != "1" ] || exit 1
        NEXT_ATTEMPTS=$((ATTEMPTS + 1))
        if [ "$NEXT_ATTEMPTS" -ge 3 ]; then
            echo "afterwords: dropping codex TTS item after $NEXT_ATTEMPTS lock waits" >&2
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
" "$PROJECT_DIR" "$AGENT" "$TEXT" "$NEXT_ATTEMPTS" > "${REQUEUE}.tmp" && mv "${REQUEUE}.tmp" "$REQUEUE"
        sleep 2
        continue
    fi
    CHUNK_SCRIPT="${REPO_DIR}/chunk_text.py"
    [ -f "$CHUNK_SCRIPT" ] || CHUNK_SCRIPT="$HOME/.claude/hooks/chunk-text.py"
    CHUNK_DIR="/tmp/codex-tts-chunks-${SESSION_ID}-$$"
    mkdir -p "$CHUNK_DIR"

    ARCHIVE_BASE="$ARCHIVE_DIR/${VOICE:-default}-${STAMP}"

    # Collect sentence-boundary chunks (Bash 3.2-compatible: no mapfile).
    NCHUNKS=0
    while IFS= read -r CHUNK; do
        [ -z "$CHUNK" ] && continue
        NCHUNKS=$((NCHUNKS + 1))
        printf '%s' "$CHUNK" > "${CHUNK_DIR}/${NCHUNKS}.txt"
    done < <([ -f "$CHUNK_SCRIPT" ] && python3 "$CHUNK_SCRIPT" <<< "$TEXT" 2>/dev/null \
             || printf '%s\n' "$TEXT")

    # Includes time queued behind another Metal request. A slow 400-character
    # chunk took 176 seconds on a busy M5. Keep a finite transport deadline.
    synth_chunk() {
        local out="$1" text="$2"
        if [ -n "${VOICE:-}" ]; then
            curl -s --max-time 240 -G                 --data-urlencode "text=${text}"                 --data-urlencode "voice=${VOICE}"                 -o "$out" "$TTS_URL" 2>/dev/null || true
        else
            curl -s --max-time 240 -G                 --data-urlencode "text=${text}"                 -o "$out" "$TTS_URL" 2>/dev/null || true
        fi
    }

    begin_playback() {
        [ "$PLAYBACK_ATTEMPTED" = "1" ] && return 0
        # Legacy per-session queues already removed the item after parsing;
        # there is no receipt to commit, so playback proceeds as before.
        if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" != "1" ]; then
            PLAYBACK_ATTEMPTED=1
            return 0
        fi
        # Commit the uncertain audio side effect before invoking afplay. If
        # the worker dies during playback, drain must not replay this event.
        if ! mv "$ITEM" "${ITEM_BASE}.playing"; then
            return 1
        fi
        ITEM="${ITEM_BASE}.playing"
        PLAYBACK_ATTEMPTED=1
    }

    PLAYBACK_OK=1
    ARCHIVE_OK=1
    DELIVERED_CHUNKS=0
    PLAYBACK_ATTEMPTED=0
    PREV_WAV=""
    PREV_TEXT=""
    PREV_ARCH=""
    SYNTH_PID=""
    CHUNK_I=1
    while [ "$CHUNK_I" -le "$NCHUNKS" ]; do
        CHUNK=$(cat "${CHUNK_DIR}/${CHUNK_I}.txt")
        CURR_WAV="${CHUNK_DIR}/${CHUNK_I}.wav"

        [ -n "$SYNTH_PID" ] && { wait "$SYNTH_PID"; SYNTH_PID=""; }

        # Start next synth in background — overlaps with playback of previous chunk.
        synth_chunk "$CURR_WAV" "$CHUNK" &
        SYNTH_PID=$!

        if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
            FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
            if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
                synth_chunk "$PREV_WAV" "$PREV_TEXT"
                FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
            fi
            if [ "$FILESIZE" -gt 1000 ]; then
                DELIVERED_CHUNKS=$((DELIVERED_CHUNKS + 1))
                if begin_playback; then
                    # afplay may return nonzero after audio has reached speakers.
                    [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null || PLAYBACK_OK=0
                else
                    PLAYBACK_OK=0
                fi
                if [ -n "$PREV_ARCH" ]; then
                    if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
                        if [ -n "$LAME_BIN" ]; then
                            "$LAME_BIN" --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null || ARCHIVE_OK=0
                        else
                            ARCHIVE_OK=0
                        fi
                        [ -s "$PREV_ARCH" ] || ARCHIVE_OK=0
                    else
                        (lame --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null; rm -f "$PREV_WAV") &
                    fi
                else
                    rm -f "$PREV_WAV"
                fi
            else
                PLAYBACK_OK=0
                rm -f "$PREV_WAV"
            fi
        fi

        PREV_WAV="$CURR_WAV"
        PREV_TEXT="$CHUNK"
        PREV_ARCH="${ARCHIVE_BASE}-c${CHUNK_I}.mp3"
        CHUNK_I=$((CHUNK_I + 1))
    done

    [ -n "$SYNTH_PID" ] && wait "$SYNTH_PID"
    if [ -n "$PREV_WAV" ] && [ -f "$PREV_WAV" ]; then
        FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
        if [ "$FILESIZE" -le 1000 ] && [ -n "$PREV_TEXT" ]; then
            synth_chunk "$PREV_WAV" "$PREV_TEXT"
            FILESIZE=$(stat -f%z "$PREV_WAV" 2>/dev/null || echo 0)
        fi
        if [ "$FILESIZE" -gt 1000 ]; then
            DELIVERED_CHUNKS=$((DELIVERED_CHUNKS + 1))
            if begin_playback; then
                [ -f "$MUTE_FILE" ] || afplay "$PREV_WAV" 2>/dev/null || PLAYBACK_OK=0
            else
                PLAYBACK_OK=0
            fi
            if [ -n "$PREV_ARCH" ]; then
                if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
                    if [ -n "$LAME_BIN" ]; then
                        "$LAME_BIN" --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null || ARCHIVE_OK=0
                    else
                        ARCHIVE_OK=0
                    fi
                    [ -s "$PREV_ARCH" ] || ARCHIVE_OK=0
                else
                    (lame --quiet -V 2 "$PREV_WAV" "$PREV_ARCH" 2>/dev/null; rm -f "$PREV_WAV") &
                fi
            else
                rm -f "$PREV_WAV"
            fi
        else
            PLAYBACK_OK=0
            rm -f "$PREV_WAV"
        fi
    fi

    wait 2>/dev/null || true
    rm -rf "$CHUNK_DIR"
    release_play_lock
    if [ "${AFTERWORDS_RELIABLE_QUEUE:-0}" = "1" ]; then
        # Once audio might have reached the speakers, never retry the event.
        # Archive failure is diagnostic; partial playback is terminal .failed.
        if [ "$PLAYBACK_OK" = "1" ] && [ "$NCHUNKS" -gt 0 ] && [ "$DELIVERED_CHUNKS" -eq "$NCHUNKS" ]; then
            [ "$ARCHIVE_OK" = "1" ] || echo "afterwords: speech played; MP3 archive incomplete for this item" >&2
            if [ "$ARCHIVE_OK" = "1" ]; then
                printf '%s\n' "$TEXT" > "${ARCHIVE_BASE}.txt.tmp" && \
                    mv "${ARCHIVE_BASE}.txt.tmp" "${ARCHIVE_BASE}.txt" || {
                        rm -f "${ARCHIVE_BASE}.txt.tmp"
                        echo "afterwords: completion sidecar publication failed" >&2
                        ARCHIVE_OK=0
                    }
            fi
            mv "$ITEM" "${ITEM_BASE}.done" || exit 1
        elif [ "$PLAYBACK_ATTEMPTED" = "1" ]; then
            echo "afterwords: partial Codex speech delivery; parked without replay" >&2
            mv "$ITEM" "${ITEM_BASE}.failed" || exit 1
        else
            # Persist the attempt count into the event so the retry cap can fire
            # (drain recovers .claimed -> .json, preserving this content).
            python3 -c "
import json, sys
p = sys.argv[1]
import os
original = os.stat(p)
try:
    d = json.load(open(p))
except Exception:
    sys.exit(0)
d['attempts'] = int(d.get('attempts', 0)) + 1
tmp = p + '.tmp'
json.dump(d, open(tmp, 'w'))
import os
os.replace(tmp, p)
os.utime(p, ns=(original.st_atime_ns, original.st_mtime_ns))
" "$ITEM" 2>/dev/null
            exit 1
        fi
    fi
done
