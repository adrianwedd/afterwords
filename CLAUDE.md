# CLAUDE.md

@AGENTS.md

AGENTS.md, imported above, is the single description of this repository: commands, architecture, integrations, backends and constraints. Make shared changes there. This file holds only what applies to Claude Code.

## Claude Code speech

`setup.sh --integrations` registers one command for both Stop and SubagentStop in `~/.claude/settings.json`. It runs `claude-tts-hook.sh` from the managed runtime, `~/Library/Application Support/Afterwords/watchers/runtime/`. The path through the source is:

1. `.claude/hooks/claude-tts-hook.sh` receives the hook payload.
2. `claude_session_hook.py` matches the reply to its transcript UUID. Without a match it publishes nothing. It skips the built-in subagents (Explore, Plan, general-purpose).
3. `watcher/queue.py` publishes the event to the durable queue under `~/Library/Application Support/Afterwords/watchers/queues/claude/`.
4. `watcher/drain.py` runs `.claude/hooks/codex-tts-worker.sh`, the playback worker shared by the managed integrations. It archives Claude replies to `~/.claude/tts-archive/`.

The managed runtime is a copy of these files. Editing the source changes nothing live until the runtime is staged again with `afterwords watchers stage all`. `afterwords integrations` reports whether the hooks are registered and whether the source matches the installed runtime.

**Do not change the legacy hook to fix Claude Code speech.** `~/.claude/hooks/tts-hook.sh`, `~/.claude/hooks/tts-worker.sh` and `/tmp/claude-tts-queue/` are the old path. `setup.sh` still installs the scripts because the Gemini CLI and Cursor adapters use that worker and queue. Claude Code uses them only on an old install that has not been registered again.
