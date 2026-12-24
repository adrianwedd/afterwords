# Hermes Agent TTS Integration — Afterwords

Hermes speaks every response aloud via Afterwords TTS. Two hook systems
cover all session types; voice is resolved per-project or globally.

---

## Architecture

```
                    ┌──────────────────────────────────────────────┐
                    │              Hermes Agent                     │
                    │                                               │
  Direct CLI ──────│ post_llm_call (shell hook)                    │
  sessions          │   → afterwords-post-llm.sh                   │
                    │     → strip-markdown.py → chunk-text.py      │
                    │     → curl /synthesize (pipelined) → afplay  │
                    │                                               │
  Local/gateway ───│ agent:end (native hook)                       │
  CLI contexts      │   → handler.py (async)                       │
                    │     → strip_markdown() → chunk_text()        │
                    │     → aiohttp /synthesize (pipelined) → afplay│
                    └──────────────────────────────────────────────┘
```

Both paths resolve voice from `.afterwords` files, then hit
`http://127.0.0.1:7860/synthesize?text=…&voice=…`.

---

## 1. Shell Hook — `post_llm_call`

Fires during direct CLI sessions (the `hermes` command in a terminal).

**Config** (`~/.hermes/config.yaml`):

```yaml
hooks:
  post_llm_call:
  - command: bash /Users/adrian/repos/afterwords/scripts/afterwords-post-llm.sh
    timeout: 60
hooks_auto_accept: true
```

**Script** (`afterwords/scripts/afterwords-post-llm.sh`):

- Reads JSON payload from stdin (`assistant_response`, `cwd`, `platform`)
- Strips markdown (via `strip-markdown.py`), splits into ~400-char sentence chunks
  (via `chunk-text.py`)
- Checks Afterwords server health (`/health`)
- Resolves voice from `.afterwords` files
- **Pipelined playback**: synthesize chunk N+1 in background while
  `afplay` plays chunk N, then trim leading silence with `ffmpeg`
- Exits silently if the server is down

**Payload** (from Hermes shell hooks system):

```json
{
  "hook_event_name": "post_llm_call",
  "session_id": "...",
  "cwd": "/Users/adrian/repos/afterwords",
  "extra": {
    "assistant_response": "Hello! How can I help?",
    "platform": "cli"
  }
}
```

---

## 2. Native Hook — `agent:end`

Fires via Hermes's Python hook system. The installed handler currently
speaks only `cli`, `local`, or empty platform contexts and skips messaging
platforms to avoid double-notification; messaging audio is handled by the
command TTS provider.

**Location**: `~/.hermes/hooks/afterwords-tts/`

```
afterwords-tts/
├── HOOK.yaml        # name, description, events
└── handler.py       # async def handle(event_type, context)
```

**HOOK.yaml**:

```yaml
name: afterwords-tts
description: Auto-speak Hermes agent responses via local Afterwords TTS server
events:
  - agent:end
```

**handler.py** key behaviours:

- Async — uses `aiohttp` to call the Afterwords server
- Filters: only speaks for `cli`, `local`, or empty platform (avoids
  double-notification on Telegram/Discord)
- Strips markdown (built-in), truncates to 1000 chars, then splits into
  ~400-char sentence chunks (`chunk_text()`)
- **Pipelined playback**: synthesizes chunk N+1 via aiohttp while playing
  chunk N via `afplay`; trims leading silence with `ffmpeg`; overlaps
  synthesis and playback for ~2s latency-to-first-audio
- Resolves voice from `.afterwords` files (project then global)
- Writes WAV to `/tmp/`, cleans up after playback
- Fail-silent: errors log to `afterwords-tts` logger but never crash the hook

**Context** (from Hermes at `agent:end`):

```python
{
    "platform": "local",       # Platform enum value
    "user_id": "...",
    "chat_id": "...",
    "session_id": "...",
    "message": "...",           # User's message (truncated)
    "cwd": "",                 # From TERMINAL_CWD env var
    "response": "Agent response text..."  # handler strips/truncates to 1000 chars
}
```

---

## 3. Voice Resolution

Priority (first match wins):

| Priority | Source | Lookup order within file |
|----------|--------|--------------------------|
| 1 | Project `.afterwords` | agent key → `default:` fallback |
| 2 | Global `~/.afterwords` | agent key → `default:` fallback → single voice |
| 3 | Server default | `galadriel` (from `/health` endpoint) |

**`~/.afterwords` (global fallback):**

```
# Global Afterwords voice config
default: galadriel
hermes: data
```

**Project `.afterwords` example (afterwords repo):**

```
default: galadriel
hermes: data
codex: seven-of-nine
agy: samantha
gemini: marla
feature-dev:code-reviewer: spock
feature-dev:code-architect: picard
feature-dev:code-explorer: attenborough
superpowers:code-reviewer: spock
natalie-ws25: vixen
```

Parsers split on the last `:` so keys may contain colons and both
`key: value` and `key:value` are accepted.

**Config-level voice** (`~/.hermes/config.yaml`):

```yaml
tts:
  provider: afterwords
  edge:
    voice: en-US-AriaNeural
```

The `provider: afterwords` tells the built-in Hermes TTS command system
to delegate to `scripts/afterwords-tts-command.sh`. This is separate from
the hooks — it handles explicit `/speak` commands or the `tts` tool, not
auto-speak on every response.

---

## 4. Command Provider

`afterwords/scripts/afterwords-tts-command.sh` — called by Hermes's command TTS provider system
for explicit `/voice tts` calls, the `text_to_speech` tool, and messaging-platform audio delivery.

Usage:

```bash
bash afterwords-tts-command.sh <input_path> <output_path> <voice>
```

**CLI mode (default when `$HERMES_SESSION_PLATFORM` is unset/`cli`/`local`):**
- Produces the real output WAV synchronously; the caller waits for artifact delivery
- Pipelines synthesis and local playback as chunks become available
- Acquires shared play lock (`/tmp/afterwords-play.lock`) to coordinate with other agents

**Messaging-platform mode (Telegram, Discord, etc.):**
- Runs synchronously; produces the real audio file for attachment delivery

Both paths:
- Use repository strip/chunk helpers when available (see the script for fallback behavior)
- Voice is the serving profile's `tts.providers.afterwords.voice`, passed as `{voice}` — the one
  authoritative setting per profile. There is **no fallback**: an empty `{voice}` exits 2 naming the
  profile, and an unknown voice surfaces the server's HTTP 400. (`.afterwords` files only steer the
  local-playback hooks, never this provider.) Each Hermes profile that speaks must set its own:
  ```yaml
  tts:
    provider: afterwords
    providers:
      afterwords:
        type: command
        command: 'bash ~/repos/afterwords/scripts/afterwords-tts-command.sh {input_path} {output_path} {voice}'
        output_format: wav
        voice: seydoux          # this profile's voice
        voice_compatible: true
  ```
- The profile comes from `$HERMES_HOME` (`~/.hermes` → `default`, `~/.hermes/profiles/<name>` → `<name>`).
  Every request appends `profile= voice= platform= sha= outcome=` to `$HERMES_HOME/logs/afterwords-command.log`.
- Delivery is classified once: a turn inside a gateway process (`_HERMES_GATEWAY=1`, inherited by the
  command) or with a messaging `HERMES_SESSION_PLATFORM` is a **gateway delivery** (synchronous
  artifact, no local playback); only a direct CLI turn plays locally. The gateway clears
  `HERMES_SESSION_PLATFORM` before answering voice-message input, so the marker is what keeps those
  replies from being treated as CLI.
- Archive MP3 + text sidecar (best-effort) into the serving profile's scope: CLI turns to
  `$HERMES_HOME/tts-archive/`; messaging turns (already delivered by that profile's own bot) to
  `$HERMES_HOME/tts-archive/gateway-delivered/`, which `tts-feed-send.py` does not relay. Only
  default-profile CLI speech reaches `~/.hermes/tts-archive/`, the directory the feed relays with the
  default profile's bot.
- Exit zero only on complete speech delivery. The CLI preserves surviving chunks on partial failure and exits nonzero; total failure removes the output artifact. Local playback is separate from artifact delivery.

---

## 5. Afterwords Server

Managed by launchd, auto-starts on login.

```bash
afterwords start     # start via launchd
afterwords stop      # stop server
afterwords restart   # restart
afterwords status     # health, PID, loaded voices
afterwords voices     # list available voices (--demo to play samples)
afterwords reload     # rescan voices/ without restart
```

- Endpoint: `http://127.0.0.1:7860`
- Default voice: `galadriel`
- Primary backend: `qwen3-0.6b` (shipped gallery profiles target 0.6B; use `afterwords voices` for the live list); 1.7B loadable via `--with-1.7b` (ships no pre-built profiles)
- All synthesis serialised through `_synth_lock` (single Metal GPU)

---

## 6. TTS Audio Delivery (external sends)

Afterwords can deliver synthesized audio to messaging platforms (Telegram, Discord) in addition to local playback. Delivery has one owner per direction, durable per-target state, and **nothing leaves the machine unless you opt in**. Remote APIs expose no idempotency key, so a timed-out attempt is held for explicit reconciliation rather than falsely claimed as exactly-once.

### Opt-in: the `send_to:` directive

External delivery from the **outbound/CLI path** is OFF by default. Merely having a `.afterwords` file (a local-playback voice config most repos carry) is **not** consent to broadcast responses. Enable it explicitly, resolved in priority order:

1. **Env** `AFTERWORDS_SEND_TO` — comma-separated, e.g. `AFTERWORDS_SEND_TO="telegram,discord"`.
2. **Project** `$PWD/.afterwords` — a `send_to:` line, e.g. `send_to: discord`.
3. **Home** `$HOME/.afterwords` — a `send_to:` line.

First source that resolves wins (env beats project beats home). Only `telegram` and `discord` are accepted; unknown tokens are ignored. Default (no env, no `send_to:` line anywhere) is the empty set: **no external send**.

Example `.afterwords`:

```
default: picard
send_to: telegram, discord
```

### Split-ownership model

- **Inbound / gateway path** (a remote user messaged the bot via Telegram/Discord). Hermes gateway voice mode owns synthesis and replies to the originating chat. The Afterwords shell hook exits for messaging platforms, preventing duplicate notes, wrong-bot delivery, or a second send to the home channel.
- **Outbound / local path** (a local CLI, desktop, or agent session). The appropriate hook or watcher plays audio locally and archives completed synthesis. The **feed watcher** (`tts-feed-send.py`) is the only Afterwords component that may relay those archive items externally; it sends to a configured platform home channel and is gated by `send_to:`.

### Archive + seen-state layout

| Path | Role |
|------|------|
| `~/.hermes/tts-archive/` | Completed local Hermes MP3 chunks + response `.txt` sidecar — watched |
| `~/.claude/tts-archive/` | Claude Code chunked MP3s (`<stem>-c1.mp3`…) + `.txt` sidecar — watched |
| `~/.hermes/audio_cache/` | `MEDIA:`-allowed delivery dir (MP3 for Discord, OGG/Opus for Telegram) |
| `~/.hermes/tts-feed-seen.json` | JSON array of seen markers — prevents re-sends |
| `~/.hermes/tts-feed-attempts.json` | Byte-bound per-target attempt journal written before egress |

Seen markers: current Hermes response groups are keyed by `hermes:<base-stem>` (chunk suffix `-c\d+` stripped); standalone legacy Hermes files retain bare-filename markers. Claude responses are keyed by `claude:<base-stem>`.

### Running the feed

`scripts/launchd/com.afterwords.tts-feed.plist.template` runs `scripts/run-tts-feed.sh`,
which picks a working Python itself. Fill in `__REPO__` and `__HOME__`, save it in
`~/Library/LaunchAgents/`, and load it with `launchctl bootstrap gui/$(id -u) <file>`.
The job sends nothing until you add a `send_to:` line to `~/.afterwords`. It does not run in
a project folder, so a project's `.afterwords` does not affect it. Before the first load, run
`<repo>/scripts/run-tts-feed.sh --once --dry-run` from your home folder: it should list only
replies you want sent. `afterwords status` reports a feed job that is failing or not loaded.

### Delivery ownership and de-duplication

Gateway replies never enter the Afterwords feed lane. Local completed response groups enter it once, under a logical group marker, and per-target success markers prevent a confirmed delivery from being repeated. In-flight attempts are hash-bound and held for reconciliation when remote acceptance is ambiguous.

> `--dry-run` previews delivery without sending and without mutating `tts-feed-seen.json`. When `send_to` is empty, the watcher still marks files seen (so they don't accumulate) and prints `[skip] <name> (no send_to configured)`.

The feed first persists a per-target attempt journal containing the exact
delivery-media and source-object hashes, then an in-flight marker, before
egress. It atomically replaces that state with a success marker after confirmed
CLI acceptance. A recovered in-flight marker
without success is held for operator reconciliation rather than automatically
retried: the remote service may have accepted a send whose local command timed
out. Backlog disposition is separately explicit, quiescence-gated, byte-bound
to original archive objects and reversible from its private receipt; it never
deletes or rewrites the source audio or transcript.

After checking the remote service, resolve an indeterminate marker with
`--resolve-indeterminate SUCCESS_MARKER --resolution delivered|retry --receipt
PRIVATE_PATH`. This is a non-sending transition bound to the frozen attempt
journal rather than freshly discovered archive bytes; choose
`retry` only after confirming non-delivery.

---

## 7. File Locations

| File | Purpose |
|------|---------|
| `~/.hermes/config.yaml` | Shell hook config, TTS provider, auto-accept |
| `~/.hermes/hooks/afterwords-tts/HOOK.yaml` | Native hook manifest |
| `~/.hermes/hooks/afterwords-tts/handler.py` | Native hook handler (async, chunked) |
| `~/.hermes/tts-archive/` | MP3 + text sidecar archive (native hook + command provider; shell hook is playback-only) |
| `afterwords/hermes/hooks/afterwords-tts/handler.py` | Native hook source — copied to `~/.hermes/hooks/afterwords-tts/` |
| `afterwords/hermes/hooks/afterwords-tts/HOOK.yaml` | Native hook manifest source |
| `afterwords/scripts/afterwords-post-llm.sh` | Shell hook script (chunked pipeline) |
| `afterwords/scripts/afterwords-tts-command.sh` | Command provider (async CLI / sync messaging) |
| `afterwords/scripts/tts-feed-send.py` | Feed watcher — delivers archived audio to home channel (gated by `send_to:`) |
| `afterwords/scripts/chunk-text.py` | Sentence-boundary text chunker |
| `afterwords/scripts/strip-markdown.py` | Markdown stripper for TTS |
| `~/.afterwords` | Global voice config |
| `<project>/.afterwords` | Per-project voice config |
| `afterwords/voices/` | Voice profiles (JSON + reference WAV) |

---

## 8. Troubleshooting

| Symptom | Check |
|---------|-------|
| No voice on CLI | `afterwords status` — is server running? |
| No voice on Telegram | Check Hermes TTS provider config (`tts.provider: afterwords`) and platform delivery; the native hook intentionally skips messaging platforms |
| Wrong voice | Hermes TTS (tool, `/voice`, voice-input replies): the profile's `tts.providers.afterwords.voice`; check `$HERMES_HOME/logs/afterwords-command.log`. Local hooks: project `.afterwords` then `~/.afterwords` — first match wins |
| Hook not loading | Ensure `HOOK.yaml` + `handler.py` in `~/.hermes/hooks/afterwords-tts/` |
| Native hook not updated | Restart gateway: `kill $(pgrep -f 'hermes.*gateway.*run')` then reconnect — hooks load at startup |
| Audio plays but first chunk delayed | Old un-chunked hook — both `afterwords-post-llm.sh` and `handler.py` should split text into ~400-char chunks |
| Shell hook blocked | `hermes hooks list` — should show `✓ allowed`. Set `hooks_auto_accept: true` |
| Speech runs in the background | Both hooks return before playback, so the reply text is not held back and long speech is not cut off by Hermes's hook timeout. Set `AFTERWORDS_HOOK_FOREGROUND=1` to make the shell hook wait, for debugging |
| Server down silently | Both hooks exit silently when `/health` fails — check `afterwords status` |

## Paired Studio scopes

When direct CLI shell hooks and native gateway hooks are both installed, use
`env AFTERWORDS_SHELL_SCOPE=cli bash /path/to/afterwords/scripts/afterwords-post-llm.sh`
as the shell command, and install the native hook with
`bash scripts/install-hermes-hook.sh --local-only`. The shell owns `cli` turns;
the native hook owns `local` gateway turns. Hermes maps gateway local turns to
`cli` inside agent hooks; CLI-only shell scope also checks Hermes' `_HERMES_GATEWAY`
process marker to skip those turns. Other platforms are skipped, so this
configuration neither duplicates local speech nor sends external audio. The
installer installs both the manifest and stamped handler. The default installer
retains the documented CLI/local/empty native scope for standalone use.


## Native Hermes sentence playback

When Hermes native `/voice` consumes command-provider artifacts, install the
caller-scoped bridge in `hermes/patches/README.md`. Keep the command template
`bash /path/to/afterwords-tts-command.sh {input_path} {output_path} {voice}` and
set the explicit profile voice. The native caller identifies its own synthesis
calls; ordinary CLI tools retain provider playback. This is full-file synthesis
per sentence, overlapped by Hermes, not native model streaming.

Consumer-owned CLI archives go in the profile's `tts-archive/consumer-delivered`
subdirectory, outside the feed relay's top-level scan. Gateway contexts retain
their existing artifact-only routing and `gateway-delivered` archives. This
setting alone does not select a voice or change any profile configuration.


A repeatable native sentence smoke test is available as
`scripts/verify-hermes-sentence-route.py`. Run it using the installed Hermes
Python, with `HERMES_HOME` pointing to the existing profile, `--hermes-root`
pointing to its installed source, and `--out` a new private evidence directory.
It captures real command-TTS artifacts and native playback calls without speaker
playback, decodes Hermes' returned container, and records the unchanged config
hash. It does not exercise an agent reply or an independent legacy post-LLM
hook. Its process-only playback-owner override does not activate profile config.

## Migrating existing command-provider profiles

Every speaking profile must set `tts.providers.afterwords.voice` to its existing
selected voice. Keep `{voice}` as the third command argument, including routes
using `env AFTERWORDS_PORT=17862`. Missing voice exits 2; `.afterwords` and the
server default cannot supply this identity. Preserve reviewed private selections.
This does not migrate Qwen profiles into Fish aliases.

Playback ownership is per invocation. Ordinary CLI tools retain provider playback
even if a legacy profile command sets `AFTERWORDS_PLAYBACK_OWNER=hermes`. The native
consumer supplies `AFTERWORDS_TTS_CALLER=native`, then honours mute and the shared
lock at playback. Gateway replies retain native attachment ownership when the
platform marker is cleared. Explicit CLI/TUI/desktop session source overrides an
inherited gateway marker; an explicit messaging platform still takes precedence.
See [consumer bridge preparation](../hermes/patches/README.md).
