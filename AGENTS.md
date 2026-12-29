# AGENTS.md

This file provides guidance to every AI coding agent, including Codex CLI and Claude Code, when working with code in this repository.

## Project Overview

Afterwords is a local voice-cloning TTS server on Apple Silicon. The recommended cloning path is MLX-based **Qwen3-TTS 0.6B** (default); 1.7B loads via `--with-1.7b` for higher-fidelity clones. Other registered backends are available for experimentation but not endorsed for cloning fidelity. The server is a standalone HTTP API usable from any tool. When Claude Code is installed, a Stop hook automatically speaks every response.

**Platform:** Apple Silicon Mac only (M1+), 16 GB+ RAM (32 GB recommended), Python 3.11–3.14 for the locked baseline (newer Python requires experimental `--unlocked`), macOS (uses launchd, afplay).

## Commands

```bash
# Read-only checks, then bundled-voice baseline through the writable user CLI path
export PATH="$HOME/.local/bin:$PATH"
bash setup.sh --preflight --cli-dir "$HOME/.local/bin"
bash setup.sh --server-only --cli-dir "$HOME/.local/bin"

# Optional interactive integrations — only after baseline speech passes
bash setup.sh --integrations --cli-dir "$HOME/.local/bin"
afterwords integrations # inspect detected hooks, managed runtimes and watchers

# Server management (CLI — symlinked to PATH by setup.sh)
afterwords start       # start via launchd
afterwords stop        # stop server
afterwords restart     # restart
afterwords status      # health, PID, loaded voices
afterwords logs        # tail server log
afterwords voices      # list voices (--demo to play samples)
afterwords mute        # toggle TTS playback on/off (mute the Mac; synthesis continues)
afterwords clone       # clone a voice from YouTube
afterwords audit --archive  # check today's spoken clips against their text
afterwords uninstall   # remove service + optionally hooks

# Codex CLI speech (run inside the interactive Codex session)
bash setup-codex.sh
afterwords codex-hook start
afterwords codex-hook status
afterwords codex-hook stop

# Run server manually (without launchd)
source .venv/bin/activate
python server.py [--port 7860]

# Clone a new voice (standalone, or via CLI above)
bash clone-voice.sh
bash clone-voice.sh "https://youtube.com/watch?v=..." voicename 30

# Test endpoints
curl localhost:7860/health
curl "localhost:7860/synthesize?text=Hello&voice=galadriel" -o test.wav

# Run tests (no GPU required)
pip install -r requirements-dev.txt
pytest

# Run a single test
pytest tests/test_server.py::test_health_returns_ok

# Optional MFCC cloning-fidelity test. It skips itself while the server is up, because
# both would compete for the one Metal device. Stopping the live server needs the owner's OK.
afterwords stop
pytest -m integration tests/test_fidelity.py
afterwords start

# Reload voices without restarting (after editing voices/*.json or running clone-voice.sh)
afterwords reload
```

Verify changes with `pytest` (no GPU required). Run a single test with `pytest tests/test_server.py::test_health_returns_ok`.

**Note:** Homebrew Python minor-version upgrades (e.g. 3.14.3 → 3.14.4) break the `.venv` symlink. If you see `bad interpreter: .venv/bin/python3.14: no such file or directory`, run `bash setup.sh --server-only` to recreate the venv.

## Architecture

The authoritative configuration/prerequisite/acceptance matrix is [INTEGRATIONS.md](INTEGRATIONS.md).

The server (server.py) and voice cloning (clone-voice.sh) are fully independent of Claude Code. The Claude Code integration is an optional layer installed by `setup.sh --integrations` when Claude Code is detected. Seven agent integrations share the same play-lock infrastructure.

1. **server.py** — FastAPI/Uvicorn TTS server on `localhost:7860`. Registers backends via `backends.register_all()` and loads only Qwen 0.6B by default at startup, serializes all synthesis through `_synth_lock` (MLX Metal is not thread-safe across backends). Voice profiles pin to a backend via the `backend` JSON field; dispatch is `backend = backends.get(profile.backend); backend.synthesize(text, profile.prepared, lang)`. Voices are auto-discovered JSON profiles from `voices/`. Endpoints: `GET /health` (always; exposes `loaded_backends[*].supported_langs`), `GET /synthesize?text=...&voice=...&lang=en` (always), and `--allow-clone`-gated: `POST /synthesize` (JSON body), `POST /clone` (multipart upload), `DELETE /session/{id}`. Lang validation is per-backend; an unsupported lang raises `ValueError` mapped to HTTP 400 with `voice_backend` and `supported_langs`. Voice profiles can declare an optional `family` field; if a voice's backend doesn't support the requested lang, the server auto-routes to a same-family voice on a backend that does (lookup under `_model_lock`). Lock-acquisition order is invariant: `_synth_lock` → `_model_lock`.

2. **Claude Code hooks** — `setup.sh --integrations` points Stop and SubagentStop at the private managed runtime under `~/Library/Application Support/Afterwords/watchers/`. Transcript assistant UUIDs form stable event identities; the durable queue and shared playback worker archive to `~/.claude/tts-archive/`. `afterwords integrations` checks hook registration and source/runtime agreement.

3. **Codex CLI watcher** — `setup.sh --integrations` installs the login watcher when Codex is detected. It follows completed records across sessions, publishes stable event identities into the durable queue, and archives under `~/.codex/tts-archive/`. `afterwords watchers status codex` reports launchd and installed runtime state. Global and per-session watchers cannot own speech simultaneously.

4. **AGy (Antigravity CLI) hook** — `setup.sh --integrations` merges the managed runtime hook into `~/.gemini/config/hooks.json` under `"afterwords-tts"`, preserving unrelated hooks. It derives stable identity from the final transcript record and archives through the shared queue under `~/.claude/tts-archive/`.

5. **Gemini CLI hook** (`~/.claude/hooks/gemini-tts-hook.sh`, optional) — Gemini's `AfterAgent` payload uses `.prompt_response` rather than `.last_assistant_message`; this adapter normalises it and writes to the legacy queue `/tmp/claude-tts-queue/`, drained by `~/.claude/hooks/tts-worker.sh`. Only Gemini CLI and Cursor use that queue and worker; Claude Code uses the managed runtime (item 2). Wire-up: manually merge the snippet printed by `setup.sh --integrations` into `~/.gemini/settings.json`; setup installs the adapter but does not modify Gemini settings. Uses `gemini` as the agent key.

6. **OpenCode v2 watcher** — setup installs its login watcher when OpenCode is detected. It waits for completed assistant rows and uses the stable OpenCode message ID as the durable queue key; archives go under `~/.opencode/tts-archive/`.

7. **Cursor IDE hook** (`~/.claude/hooks/cursor-tts-hook.sh`, optional) — fires on Cursor 1.7+'s `afterAgentResponse` event. Wire-up: copy to `~/.claude/hooks/` and add to `~/.cursor/hooks.json`:
   ```json
   {"version":1,"hooks":{"afterAgentResponse":[{"command":"bash ~/.claude/hooks/cursor-tts-hook.sh","type":"command","timeout":10,"failClosed":false}]}}
   ```
   Uses the same legacy queue and worker as Gemini CLI, and `cursor` as the agent key. `bash setup.sh --integrations` installs it when Cursor is detected.

8. **Hermes Agent TTS** (`~/.hermes/hooks/afterwords-tts/` + `scripts/`) — separate setup; not changed by the coding-agent installer. Keep the live gateway untouched unless explicitly requested. (a) Shell hook (`afterwords-post-llm.sh`) fires on `post_llm_call`, strips markdown, chunks text (~400-char sentence boundaries), pipelines synthesis+playback, archives MP3+txt to `~/.hermes/tts-archive/`. (b) Native Python hook (`handler.py`) fires on `agent:end`, acquires the shared play lock, runs cancellable async `afplay`, and publishes its text completion sidecar only after every requested chunk has a valid archived MP3. Partial chunks remain forensic evidence without a completion sidecar and are not feed-eligible. (c) Command provider (`afterwords-tts-command.sh`) synthesizes the real output artifact synchronously. Complete chunk delivery returns zero; partial output is preserved with a nonzero exit; total failure removes the output.

9. **Voice profiles** (`voices/`) — Each voice is a `{name}-ref.wav` (15s reference clip, ~700KB) + `{name}.json` (metadata with transcript). Created by `clone-voice.sh` which downloads from YouTube, extracts a segment, denoises with noisereduce, and transcribes with faster-whisper.

**Splicing references for difficult voices:** When no single 15s window contains a clean solo vocal (background music, multiple speakers, crowd noise), do NOT blindly extract the longest segment or use `clone-voice.sh` in non-interactive batch mode. The correct approach is: (1) download the full clip as WAV, (2) run faster-whisper across the whole file to get timestamped segments, (3) use a spectral mid/high-ratio heuristic to flag music-contaminated windows (ratio < ~4.0 indicates music), (4) extract only the clean solo-speaker windows (manually verifying transcripts to exclude multiple actors), apply noisereduce per chunk, add 30ms fades, concatenate with 150ms silence gaps, (5) write the spliced WAV directly to `voices/{name}-ref.wav`, (6) set `reference_text` to only the words in the spliced audio. The `segment_start_s` field in the JSON should reflect the earliest source segment used.

> [!TIP]
> **Agent Splicing Tool:** Agents should use `python scripts/splice-voice.py --wav <file> --voice <name> --match "<unique substring>" --reject-music` to automate this workflow. The script runs whisper, keeps segments containing the literal `--match` substring, applies the spectral heuristic, performs noise reduction and fading, and updates every JSON profile whose `reference_audio` points at `{name}-ref.wav` (the profiles must exist first; overwriting a git-tracked reference requires `--force`). It cannot verify speakers — review the printed `[KEPT]` transcript lines to confirm they are all the target actor. When downloading source audio, prefer highly targeted YouTube queries (e.g., `"Character Name specific quote"`) over generic character names to avoid multi-actor scenes.

10. **Claude Code skill** (`skill/`) — A SKILL.md that enables natural-language TTS commands ("say this in picard's voice", "list voices", "set project voice"). Includes `scripts/speak.sh` helper for synthesis + playback.

**Play lock convention:** All seven agent integrations (Claude Code, Codex, AGy, Gemini CLI, OpenCode, Cursor, Hermes) share `/tmp/afterwords-play.lock` (mkdir for atomicity) and `/tmp/afterwords-play.pid` (a separate PID file, not inside the lock dir). Each worker acquires the lock before playing audio and releases after. Stale lock detection: if the PID file is empty (TOCTOU window between mkdir and PID write), implementations do a 50ms recheck before clearing — this mitigates but does not fully eliminate the TOCTOU window. The PID file must be at `/tmp/afterwords-play.pid`, NOT inside the lock directory. To clear a stuck lock: `rm -rf /tmp/afterwords-play.lock /tmp/afterwords-play.pid`.

**Mute convention:** `afterwords mute` toggles `/tmp/afterwords-muted`. Every **automatic** agent-response playback path guards `afplay` on this flag (`[ -f "$MUTE_FILE" ] || afplay …` in shell; `if not Path("/tmp/afterwords-muted").exists():` in `handler.py`) so muting silences the Mac while synthesis + archiving + feed delivery (Discord/Telegram) continue unaffected. Mute is intentionally scoped to the per-turn agent voice: **foreground, user-initiated** playback is exempt and still plays — `afterwords voices --demo`, the post-clone preview in `clone-voice.sh`, and the "say X in Y's voice" skill (`skill/scripts/speak.sh`) — because invoking them is an explicit request to hear audio. `tests/test_mute_guard.py` enforces this: it discovers every `afplay` site (no hand-maintained allowlist) and fails on a new unguarded one unless it is added to the test's `EXEMPT` set with a rationale.

**Per-project voice override:** A `.afterwords` file in any repo root sets the voice for that project. Two formats: a bare voice name (legacy), or an agent-to-voice mapping (`key: voice-name`, one per line) with `default:` as fallback. Supported agent keys:

| Key | Integration |
|-----|-------------|
| `default` | Fallback for all agents |
| `claude` | Claude Code main conversation (no `agent_type`); falls back to `default` |
| subagent type (e.g. `feature-dev:code-architect`) | Claude Code — reads `agent_type` from Stop event; built-in types (Explore, Plan, general-purpose) are silently skipped |
| `codex` | Codex CLI watcher |
| `opencode` | OpenCode watcher |
| `agy` | Antigravity CLI |
| `gemini` | Gemini CLI |
| `cursor` | Cursor IDE |
| `hermes` | Hermes Agent (also checks global `~/.afterwords`) |

Each hook falls back to `~/.afterwords` (global) before using the server's default voice.

Hermes identity must be exact, not inferred from activity order. The `agent:end`
hook uses the event's `session_id` to read that session's cwd. The native command
bridge exports its task-local Hermes session ID and runtime cwd to
`scripts/afterwords-project-voice.sh`; if neither exact identity nor an explicit
invocation cwd is available, the wrapper keeps the configured profile voice.
Never route from the globally newest lease or most recently active session: a
multiplexed gateway can run unrelated conversations concurrently.

The repo's own `.afterwords` is deliberately both git-tracked (it ships the default agent→voice mapping) and listed in `.gitignore` (so the entry documents intent, though gitignore does not silence tracked files). Local edits to it are personal preference: never commit `.afterwords` changes unless a task explicitly says so.

## When the owner says renders sound bad

Start with the newest clips in `~/.claude/tts-archive`, today's first: `afterwords audit --archive`. Compare each clip with the text it was meant to say. Then check the reference WAVs of the voices in those clips, and only those. The command does both. Do not start with old audits, older archive clips or a new benchmark. Widen the search only if the latest clips don't explain it.

The command measures; it does not listen. A clip can say every word and still sound unlike its reference, or carry noise that the recogniser ignores.

## Backends

Registry at `backends/__init__.py`; one Python file per backend implementing the `Backend` protocol (`load / validate_extras / prepare_voice / synthesize`).

| Name | Size | Sample rate | ref_text policy |
|------|------|-------------|-----------------|
| `qwen3-0.6b` | 0.6B | 24 kHz | REQUIRED |
| `qwen3-1.7b` | 1.7B | 24 kHz | REQUIRED |

Cloning fidelity (verified 2026-05-16 listen-test): Qwen3 0.6B is the primary endorsed cloning path; 1.7B adds fidelity at the cost of ~2 GB extra RAM. Chatterbox + VoxCPM failed listen-tests and were removed in commit f03e826. The registry still exposes 16 other backends for experimentation (fish-drama3, voxtral, openvoice-v2, f5-tts, cosyvoice2, gpt-sovits, xtts-v2, indextts-2, neutts-air, spark-tts, dia2, yourtts, firered-tts-2, sv2tts, mockingbird, soprotts); consult the README backend-status table for current verification state.

Each backend declares `supported_langs: tuple[str, ...]` for the BCP-47 codes it accepts. `Backend.synthesize` takes a required `lang: str` parameter and raises `ValueError` for unsupported codes — the server maps that to HTTP 400 with `voice_backend` + `supported_langs` in the body.

Adding a backend: create `backends/newmodel.py` implementing the Backend protocol, then add one line to `register_all()` in `backends/__init__.py`. The registry CLI (`python -m backends list | max-sample-rate | slug <name>`) is used by `clone-voice.sh` to stay backend-aware.

## Voice-family routing

Voice profiles can declare an optional `family: str` field (e.g. `"family": "picard"` on `picard.json`, `picard-qwen3-17b.json`, etc.). When a caller requests a lang the voice's backend doesn't support, the server auto-routes to a same-family voice on a backend that does. The lookup runs under `_model_lock` to avoid racing with `/reload` Phase 3. Tiebreaker is `(duration_s or 0, confidence or 0, name)` for deterministic selection across `/reload` cycles. Voices with `family=None` (most gallery voices, all session-cloned voices) are never routed and never used as routing targets.

## Hot-reload

The default loopback installer enables gallery reload with `--allow-reload`, independently of upload cloning. Set `ALLOW_RELOAD=false` in `~/.afterwords-server` to disable it when regenerating the plist. LAN binds omit gallery reload by default; enabling `--allow-reload` forces loopback, like `--allow-clone`.

`POST /reload` (enabled by `--allow-reload` or `--allow-clone`) re-walks `voices/*.json` in three phases:
1. Build new VoiceProfile per JSON on the dedicated MLX thread (`_run_in_ml_thread`, a single-worker executor) so `prepare_voice` Metal ops are serialized with in-flight synthesis without holding `_synth_lock` and blocking unrelated work. Track every profile's cleanup_paths + owns_temp_audio for rollback.
2. **Atomic abort** — if any profiles fail to build (errors collected across all profiles), delete every tracked temp file and return 500 with errors[]. VOICES is unchanged.
3. **Add-only commit** under `_model_lock`: `VOICES[name] = profile` for each successful build. Voices whose JSON disappeared from disk are NOT removed (use `DELETE /session/{id}` or restart).

`POST /reload?prune=true` (CLI: `afterwords reload --prune`) additionally evicts **gallery voices whose JSON has been deleted from disk**. Prune is scoped to file-originated voices — a voice is prunable iff `VoiceProfile.session_id is None` (every git-tracked gallery JSON omits `session_id`; `/clone` always sets it). Session-cloned voices are never pruned; remove them with `DELETE /session/{id}`. A JSON file that is present but unreadable still counts as on disk, so its voice is kept. The response includes `removed[]`. Default (`prune=false`) is unchanged add-only behavior.

CLI: `afterwords reload` curls the endpoint and pretty-prints the response.

## Key Constraints

- Qwen3 0.6B preloads at boot by default (~1.5 GB). Pass `--with-1.7b` to server.py to also load 1.7B (~3.5 GB total). Additional backends load only when explicitly selected with `AFTERWORDS_BACKENDS` (persisted in the launchd plist; `BACKENDS=` in `~/.afterwords-server` overrides selection when regenerating it). Designed for 32 GB unified memory; 16 GB works for the default 0.6B-only path.
- All synthesis is serialized through `_synth_lock` — MLX Metal is single-GPU, regardless of backend
- Voice reference files (`.wav`) and profiles (`.json`) are tracked in git — shipped with the repo for the demo site and default server voices
- `setup.sh` defaults to server-only; `--integrations` installs shared helpers for detected queue-based agents and registers Claude hooks only when Claude is selected
- `afterwords.sh` is a pure-bash CLI wrapper (no venv needed) symlinked into the selected `--cli-dir` (default `/usr/local/bin`) by setup.sh — handles start/stop/restart/status/logs/voices/clone/uninstall
- Shell scripts use macOS-specific tools throughout (afplay, mkdir-based locking, launchd)

STRATEGY.md lists what is irreversible here — check it before deploying, releasing, publishing, or deleting anything.
