"""Afterwords TTS hook for Hermes — auto-speaks agent responses.

Chunked pipelining: split text into ~400-char sentence chunks, then
synthesize chunk N+1 while playing chunk N for ~2s latency-to-first-audio.

Voice resolution priority (first match wins):
  1. Project .afterwords — agent key (hermes: voice) → default: fallback
  2. Global ~/.afterwords  — agent key → default: fallback → single voice
  3. Server default voice (from /health endpoint)

The .afterwords file supports two formats:
  Simple:   galadriel
  Mapping:  default: galadriel
            hermes: seven-of-nine

Requires Afterwords server running at http://127.0.0.1:7860
"""

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path

try:
    import aiohttp
except ModuleNotFoundError:  # only needed for the CLI/local synth+playback path
    aiohttp = None  # type: ignore[assignment]  # messaging-only installs return early

log = logging.getLogger("afterwords-tts")

# Afterwords server endpoint
AFTERWORDS_URL = "http://127.0.0.1:7860"
AFTERWORDS_HEALTH = f"{AFTERWORDS_URL}/health"
TTS_ENDPOINT = f"{AFTERWORDS_URL}/synthesize"

# Chunk size for TTS (characters per synthesis request).
# 400 keeps first-audio latency low while cutting seams vs 200.
CHUNK_CHARS = 400

# Stamped by the installer for paired direct-CLI / gateway installations.
LOCAL_PLATFORMS = ("cli", "local", "")

# Budget for one chunk's synthesis request. The server serialises synthesis
# (single-GPU), and the pipelined loop keeps a second request in flight while the
# current chunk plays, so a request can wait behind a full synthesis. Measured
# ~18s per 400-char chunk on a warm 0.6B model: the previous 30s total timeout
# expired for every chunk after the first and silently dropped most of a long
# reply. Override with AFTERWORDS_TTS_TIMEOUT (seconds).
TTS_REQUEST_TIMEOUT = float(os.environ.get("AFTERWORDS_TTS_TIMEOUT", "180"))

# Attempts per chunk before giving up (transient timeouts are the common case
# when the server is busy with another chunk).
_FETCH_ATTEMPTS = 3

# Canonical helper module filenames in the repo root. The gateway hook, the CLI
# shell hook and the Claude/Codex workers all load these — one implementation.
_STRIP_MODULE = "strip_markdown.py"
_CHUNK_MODULE = "chunks.py"
_VOICE_MODULE = "voice_resolution.py"

# Repo root for this deployment, stamped by scripts/install-hermes-hook.sh when
# handler.py is installed outside the repo (the gateway loads it from
# ~/.hermes/hooks/afterwords-tts/, where a walk-up cannot reach the checkout).
# Also settable via $AFTERWORDS_REPO.
_REPO_HINT = ""

# Agent name used for .afterwords mapping lookup
HERMES_AGENT = "hermes"

# Global fallback config (read from home dir)
GLOBAL_AFTERWORDS = Path.home() / ".afterwords"
MUTE_FILE = Path(os.environ.get("AFTERWORDS_MUTE_FILE", "/tmp/afterwords-muted"))
PLAY_LOCK = Path(os.environ.get("AFTERWORDS_PLAY_LOCK", "/tmp/afterwords-play.lock"))
PLAY_PID = Path(os.environ.get("AFTERWORDS_PLAY_PID", "/tmp/afterwords-play.pid"))
_EMPTY_LEASE_GRACE_SECONDS = 5.0

# Hermes' durable session record.  Gateway hooks carry the exact session id;
# this database is used only to map that identity to its declared cwd.  Never
# infer identity from the newest lease or most recently active session: a
# multiplexed gateway can run unrelated conversations concurrently.
# Explicit test/operator override only.  The normal state DB is derived at call
# time from Hermes' task-local profile scope; caching HERMES_HOME at import
# miscasts concurrent profiles served by one gateway process.
STATE_DB = Path(os.environ["AFTERWORDS_STATE_DB"]) if os.environ.get("AFTERWORDS_STATE_DB") else None


def _hermes_home() -> Path:
    """Return the active Hermes profile home for this task."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).expanduser()
    except (ImportError, RuntimeError, TypeError, ValueError):
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def _state_db() -> Path:
    return STATE_DB if STATE_DB is not None else _hermes_home() / "state.db"


def strip_markdown(text: str) -> str:
    """Strip markdown for TTS via the canonical repo implementation.

    The rules (including Hermes' model/tokens/cost footer) live in the repo-root
    `strip_markdown.py`. This function does not re-implement them; if the
    canonical module cannot be resolved it logs a warning and uses a minimal
    fallback, so the degradation is visible in the gateway log rather than
    silently changing what gets spoken.
    """
    fn, _ = _canonical("strip_markdown.py", "strip_markdown")
    if fn is not None:
        return fn(text, max_chars=None).strip()
    log.warning(
        "canonical strip_markdown.py unresolved (%s) — using minimal fallback; "
        "TTS will lack list/heading pause cues",
        _resolution_report(),
    )
    return _minimal_strip(text)


def _minimal_strip(text: str) -> str:
    """Last-resort strip for when the canonical module is unreachable."""
    text = re.sub(r'```[\s\S]*?```', '', text)
    text = re.sub(r'`([^`]+)`', r'\1', text)
    text = re.sub(r'^\s*([-*•]|\d+[.)])\s+', '', text, flags=re.M)
    text = re.sub(r'[a-z0-9._-]+\s*·.*$', '', text, flags=re.I)
    text = re.sub(r'\n{2,}', '. ', text)
    return re.sub(r'\s+', ' ', text).strip()


def _repo_root() -> Path | None:
    """Locate the afterwords repo root, or None if it isn't reachable.

    Resolution order:
      1. `$AFTERWORDS_REPO` — explicit override.
      2. `_REPO_HINT` — stamped into the installed copy by
         scripts/install-hermes-hook.sh, because the gateway loads this file from
         ~/.hermes/hooks/afterwords-tts/ where a walk-up cannot reach the repo.
      3. Walk up from this file for a directory holding BOTH canonical modules.
         When handler.py is symlinked into ~/.hermes/hooks/, `resolve()` lands in
         the repo and this finds it; it also finds it for any in-repo run.
         No hardcoded parents[n] index.
    """
    for override in (os.environ.get("AFTERWORDS_REPO", "").strip(), _REPO_HINT):
        if not override:
            continue
        candidate = Path(override).expanduser()
        if (candidate / _STRIP_MODULE).is_file() and (candidate / _CHUNK_MODULE).is_file():
            return candidate
        log.warning("repo hint %s has no %s/%s", override, _STRIP_MODULE, _CHUNK_MODULE)
    for directory in Path(__file__).resolve().parents:
        if (directory / _STRIP_MODULE).is_file() and (directory / _CHUNK_MODULE).is_file():
            return directory
    return None


def _candidates(filename: str) -> list[Path]:
    """Places to look for a canonical module, in priority order."""
    paths: list[Path] = []
    root = _repo_root()
    if root is not None:
        paths.append(root / filename)
    # setup.sh-installed helper locations (shim-backed after the 2026-09 fix, so
    # they resolve back to the repo rather than carrying their own rules).
    hooks = Path.home() / ".claude" / "hooks"
    paths.append(hooks / filename.replace("_", "-"))
    paths.append(hooks / filename)
    seen: set[Path] = set()
    return [p for p in paths if not (p in seen or seen.add(p))]


def _canonical(filename: str, attr: str):
    """Load a canonical helper. Returns (callable, source) or (None, reason)."""
    for path in _candidates(filename):
        if not path.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"aw_{attr}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception as exc:
            # Never swallow this: a silent fallback is how the gateway hook and
            # the shell hook drifted into different TTS semantics.
            log.warning("cannot load canonical %s at %s: %r", filename, path, exc)
            continue
        fn = getattr(mod, attr, None)
        if not callable(fn):
            log.warning("%s defines no callable %s", path, attr)
            continue
        # A file in the hooks dir that lacks max_chars is the pre-2026-09 legacy
        # copy: calling it would raise TypeError and demote every caller to the
        # fallback, which is the exact silent degradation this guards against.
        if path.parent == Path.home() / ".claude" / "hooks":
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):
                params = {}
            accepts_max = "max_chars" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if not accepts_max:
                log.warning(
                    "ignoring legacy %s at %s (no max_chars; run setup.sh to install the shim)",
                    filename, path,
                )
                continue
        return fn, str(path)
    return None, f"{filename} not found in {[str(p) for p in _candidates(filename)]}"


def _resolution_report() -> str:
    """Human-readable summary of which canonical helpers resolved, for logs/tests."""
    parts: list[str] = []
    for filename, attr in (
        (_STRIP_MODULE, "strip_markdown"),
        (_CHUNK_MODULE, "chunk_text"),
        (_VOICE_MODULE, "resolve"),
    ):
        fn, source = _canonical(filename, attr)
        parts.append(f"{filename}={'OK:' + source if fn is not None else 'MISSING (' + source + ')'}")
    return "; ".join(parts)


def chunk_text(text: str, max_chars: int | None = None) -> list[str]:
    """Split text into TTS chunks via the canonical repo implementation.

    Falls back to the local splitter only if the canonical module is
    unreachable, and logs that it did.
    """
    fn, _ = _canonical(_CHUNK_MODULE, "chunk_text")
    if fn is not None:
        return fn(text, max_chars=max_chars)
    log.warning(
        "canonical chunks.py unresolved (%s) — using local splitter",
        _resolution_report(),
    )
    return _local_chunk_text(text, max_chars or CHUNK_CHARS)


def _local_chunk_text(text: str, max_chars: int) -> list[str]:
    """Last-resort splitter for when the canonical module is unreachable."""
    if not text:
        return []

    sentences = re.split(r'(?<=[.!?…])\s+', text)
    sentences = [s.strip().replace('\n', ' ') for s in sentences if s.strip()]

    parts: list[str] = []
    for s in sentences:
        if len(s) > max_chars:
            while len(s) > max_chars:
                split_at = s.rfind(' ', 0, max_chars)
                if split_at == -1:
                    split_at = max_chars
                part = s[:split_at].strip()
                if part:
                    parts.append(part)
                s = s[split_at:].strip()
            if s:
                parts.append(s)
        else:
            parts.append(s)

    chunks: list[str] = []
    chunk = ''
    for part in parts:
        if chunk and len(chunk) + 1 + len(part) > max_chars:
            chunks.append(chunk)
            chunk = part
        elif chunk:
            chunk = chunk + ' ' + part
        else:
            chunk = part
    if chunk:
        chunks.append(chunk)

    return chunks


def _session_cwd(session_id: str) -> str:
    """Return the cwd for *session_id* (read-only, best effort).

    An absent or unknown identity deliberately yields no project.  The caller
    then uses the configured profile/global voice instead of borrowing another
    conversation's project.
    """
    state_db = _state_db()
    if not session_id or not state_db.is_file():
        return ""
    con = None
    try:
        con = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=0.5)
        row = con.execute(
            "select cwd from sessions where id = ? and cwd is not null and cwd <> ''",
            (session_id,),
        ).fetchone()
        return str(row[0]) if row and row[0] else ""
    except sqlite3.Error:
        return ""
    finally:
        if con is not None:
            # A lingering read transaction leaves the DB locked for the next
            # caller (the handler resolves twice per reply: log line + voice).
            con.close()
    return ""


def _get_cwd(context: dict) -> str:
    """Resolve the exact working directory carried by this hook event."""
    return (
        context.get("cwd", "")
        or context.get("working_directory", "")
        or _session_cwd(str(context.get("session_id", "") or ""))
        or str(Path.home())
    )


def _project_dir(context: dict) -> str:
    """First candidate directory that actually carries a .afterwords file.

    A candidate is adopted only when the file exists, so a wrong guess (a "."
    cwd, a stale lease on another project) falls through instead of picking a
    stray voice. Per-project voice then behaves exactly as the operator
    configured it, and the global file stays the default-profile fallback.
    """
    # Only event-local values are authoritative under a multiplexed gateway.
    # Process-global TERMINAL_CWD and "most recent session" guesses can belong
    # to a different concurrent conversation and are intentionally excluded.
    candidates = (
        context.get("cwd", ""),
        context.get("working_directory", ""),
        _session_cwd(str(context.get("session_id", "") or "")),
    )
    for raw in candidates:
        if not raw:
            continue
        try:
            candidate = Path(raw).expanduser()
            if (candidate / ".afterwords").is_file():
                return str(candidate)
        except OSError:
            continue
    return ""


def _profile_name() -> str:
    """Runtime profile identity of the process serving this hook.

    Never derived from a directory guess: HERMES_HOME is the profile home the
    gateway was launched with, and the profile name is preserved verbatim so it
    can be reported separately from the organisational agent it maps to.
    """
    home = str(_hermes_home()).rstrip("/")
    if "/profiles/" in home:
        return home.rsplit("/", 1)[-1]
    return "default"


def resolve_voice(context: dict) -> dict:
    """Resolve voice via the canonical shared resolver (repo-root module).

    Returns the resolver's record: {profile, agent, voice, source, silent,
    reason}. A named agent (``ffai-*``) with no casting resolves UNRESOLVED and
    must not borrow the global default; the caller treats that as silence.
    """
    profile = str(context.get("profile", "") or "") or _profile_name()
    project = _project_dir(context)
    config = _hermes_home() / "config.yaml"
    fn, source = _canonical("voice_resolution.py", "resolve")
    if fn is None:
        # Never guess a voice when the shared resolver is unreachable: speaking
        # in another agent's voice is the defect this module exists to prevent.
        log.warning("canonical voice_resolution.py unresolved (%s) — not speaking", source)
        return {"profile": profile, "agent": profile, "voice": "", "source": "unresolved",
                "silent": False, "reason": f"resolver unresolved: {source}"}
    record = fn(profile=profile, project_dir=project, config_path=config)
    log.info("voice resolution: profile=%s agent=%s voice=%s source=%s silent=%s (%s)",
             record["profile"], record["agent"], record["voice"] or "-",
             record["source"], record["silent"], record["reason"])
    return record


def _read_afterwords(path: Path, agent: str) -> str | None:
    """Read an .afterwords file and resolve voice for the given agent."""
    if not path.is_file():
        return None
    try:
        content = path.read_text().strip()
    except OSError:
        return None
    if not content:
        return None

    lines = content.splitlines()
    # Mapping mode. Split on the final colon so keys may contain colons and
    # both `key: value` and `key:value` are accepted.
    has_mapping = any(":" in line and not line.strip().startswith("#") for line in lines)

    if has_mapping:
        fallback = None
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.rpartition(":")
            if not sep:
                continue
            key = key.strip()
            value = value.strip()
            if key == agent:
                return value
            if key == "default" and fallback is None:
                fallback = value
        return fallback

    # Simple mode: first non-empty, non-comment line
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            return line

    return None


async def handle(event_type: str, context: dict) -> None:
    """Handle agent:end event — speak the response with chunked pipelining.

    Only plays audio locally via afplay (CLI sessions).
    Messaging platforms (Telegram/Discord) are NOT sent audio — use the
    tts-audio-feed cron job or the command provider for that.
    """
    if event_type != "agent:end":
        return

    response = context.get("response", "")
    platform = context.get("platform", "")

    if not response:
        return

    log.info("Hook fired: platform=%s, cwd=%s, response_len=%d", platform, _get_cwd(context), len(response))

    # Local playback belongs to this machine's surfaces; messaging platforms
    # get voice notes per-response from the post_llm_call shell hook instead.
    if platform not in LOCAL_PLATFORMS:
        log.info("Skipping local playback for messaging platform %s", platform)
        return

        return

    # Native synth+playback needs aiohttp; messaging-only installs omit it. Bail
    # explicitly here rather than dereferencing None below and being rescued by
    # the broad health-check `except` (which would log a misleading "server not
    # reachable"). Everything past this point may use aiohttp.
    if aiohttp is None:
        log.info("aiohttp not installed — skipping local TTS (messaging-only install)")
        return

    # Hermes awaits agent:end handlers BEFORE it delivers the reply
    # (gateway/run_turn.py: _hmwa_post_turn_hooks, then _deliver_turn_response…),
    # so anything awaited here withholds the text.  Do the rest in a background
    # task and return at once; the module-level set keeps a strong reference so
    # the loop cannot garbage-collect the task mid-sentence.
    task = asyncio.create_task(_speak_reply(dict(context), response))
    _SPEAK_TASKS.add(task)
    task.add_done_callback(_speak_task_done)


_SPEAK_TASKS: set = set()
_SPEAK_TURN = asyncio.Lock()  # first come, first served, so replies keep their order


async def _speak_reply(context: dict, response: str) -> None:
    """Speak one reply, after any earlier replies have finished."""
    async with _SPEAK_TURN:
        await _speak_reply_now(context, response)


async def _speak_reply_now(context: dict, response: str) -> None:
    # Check server health
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(AFTERWORDS_HEALTH, timeout=aiohttp.ClientTimeout(total=2)) as resp:
                if resp.status != 200:
                    log.warning("Afterwords health check failed: HTTP %d", resp.status)
                    return
    except Exception as e:
        log.info("Afterwords server not reachable: %s", e)
        return

    # Resolve voice via the canonical shared resolver
    resolution = resolve_voice(context)
    if resolution["silent"]:
        log.info("voice=none for profile=%s — synthesising nothing", resolution["profile"])
        return
    voice = resolution["voice"] or None
    if not voice and resolution["profile"].startswith("ffai-"):
        log.warning("unresolved casting for named agent %s (%s) — not speaking",
                    resolution["profile"], resolution["reason"])
        return

    # Prepare text
    clean_text = strip_markdown(response)
    if not clean_text:
        return

    # CLI/local sessions: chunked pipelined playback via afplay
    chunks = chunk_text(clean_text)
    if not chunks:
        return

    log.info("Speaking: voice=%s, chunks=%d, total_chars=%d", voice, len(chunks), len(clean_text))
    await _speak_chunked(chunks, voice)


def _speak_task_done(task) -> None:
    _SPEAK_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("Background speech failed: %r", exc)


def _read_pid(pid_file: Path) -> int | None:
    """Read PID from pid_file. Returns None if missing, empty, or non-integer."""
    try:
        return int(pid_file.read_text().strip().split(maxsplit=1)[0])
    except (ValueError, OSError):
        return None


def _pid_alive(pid: int) -> bool:
    """Return True if process pid exists and is alive.

    os.kill(pid, 0) returns None on success — do NOT test its return value.
    Use try/except: no exception means alive; ProcessLookupError means dead.
    """
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists under a different user — treat as alive
    except OSError:
        return False


async def _speak_chunked(chunks: list[str], voice: str | None = None) -> None:
    """Async chunked TTS: synthesize chunk N+1 while playing chunk N.

    Acquires the same /tmp/afterwords-play.lock as Claude/Codex/AGy workers
    so we don't overlap with other agents' audio playback.
    """
    lock_dir = PLAY_LOCK
    pid_file = PLAY_PID
    waited = 0
    owned_identity: tuple[int, int] | None = None
    owner_record = ""
    while True:
        try:
            lock_dir.mkdir()
        except FileExistsError:
            # Read holder PID; if empty/missing, do 50ms TOCTOU recheck.
            try:
                observed = lock_dir.stat()
                observed_identity = (observed.st_dev, observed.st_ino)
                observed_record = pid_file.read_text().strip() if pid_file.exists() else ""
            except OSError:
                continue
            holder_pid = _read_pid(pid_file)
            if holder_pid is None:
                await asyncio.sleep(0.05)
                holder_pid = _read_pid(pid_file)

            if holder_pid is not None and _pid_alive(holder_pid):
                # Lock holder is alive — wait for it.
                waited += 1
                if waited > 200:  # ~60s at 0.3s intervals
                    log.info("Gave up waiting for play lock after %d checks", waited)
                    return
                await asyncio.sleep(0.3)
                continue

            if holder_pid is None and time.time() - observed.st_mtime < _EMPTY_LEASE_GRACE_SECONDS:
                # Do not reap a new owner that was descheduled between mkdir
                # and PID publication. Old empty leases remain recoverable.
                waited += 1
                if waited > 200:
                    log.info("Gave up waiting for empty play lock after %d checks", waited)
                    return
                await asyncio.sleep(0.3)
                continue

            # Stale lock (dead or no PID) — clear and retry.
            try:
                current = lock_dir.stat()
                current_record = pid_file.read_text().strip() if pid_file.exists() else ""
                if ((current.st_dev, current.st_ino) == observed_identity
                        and current_record == observed_record):
                    pid_file.unlink(missing_ok=True)
                    lock_dir.rmdir()
            except OSError:
                pass
            continue
        owned = lock_dir.stat()
        owned_identity = (owned.st_dev, owned.st_ino)
        break  # Lock acquired

    owner_record = f"{os.getpid()} {os.getpid()}:{uuid.uuid4().hex}"
    try:
        pid_file.write_text(owner_record)
    except BaseException:
        try:
            current = lock_dir.stat()
            if (current.st_dev, current.st_ino) == owned_identity:
                lock_dir.rmdir()
        except OSError:
            pass
        raise
    try:
        await _speak_chunked_inner(chunks, voice, session_pool=None)
    finally:
        try:
            current = lock_dir.stat()
            current_record = pid_file.read_text().strip()
            if ((current.st_dev, current.st_ino) == owned_identity
                    and current_record == owner_record):
                pid_file.unlink(missing_ok=True)
                lock_dir.rmdir()
        except OSError:
            pass


async def _speak_chunked_inner(chunks: list[str], voice: str | None = None, session_pool=None) -> None:
    """Synthesize/play all chunks; publish completion only after full archival."""
    tag = uuid.uuid4().hex[:8]
    archive_dir = _hermes_home() / "tts-archive"
    # Second-resolution names collided under concurrent same-voice turns.
    # A random publication identity keeps every completion set disjoint even
    # when no stable event id is supplied by the upstream hook payload.
    stamp = f"{voice or 'default'}-{_ts()}-{tag}"
    archive_base = archive_dir / stamp
    archive_tasks: list[asyncio.Task] = []
    synth_tasks: set[asyncio.Task] = set()
    complete = True
    archived = 0
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        async with aiohttp.ClientSession() as session:
            prev_task: asyncio.Task | None = None

            for i, chunk in enumerate(chunks):
                # Build URL
                encoded = urllib.parse.quote(chunk)
                url = f"{TTS_ENDPOINT}?text={encoded}"
                if voice:
                    url += f"&voice={urllib.parse.quote(voice)}"

                # Start synthesizing current chunk
                curr_task = asyncio.create_task(_fetch_audio(session, url))
                synth_tasks.add(curr_task)

                # Wait for previous synthesis + play it
                if prev_task is not None:
                    wav_bytes = await prev_task
                    synth_tasks.discard(prev_task)
                    prev_task = None

                    if wav_bytes and len(wav_bytes) > 1000:
                        # Write to temp file
                        wav_path = Path(f"/tmp/hermes-hook-tts-{tag}-{i-1}.wav")
                        wav_path.write_bytes(wav_bytes)

                        # Play first; archive in a thread so lame never delays
                        # the next synth kickoff. Playback itself must also stay
                        # OFF this thread: this coroutine runs on the host's
                        # event loop, and afplay blocks until the audio ends, so
                        # an inline call freezes the whole gateway (keepalive
                        # pongs included) for the length of the clip.
                        try:
                            await _play(wav_path)
                        except asyncio.CancelledError:
                            wav_path.unlink(missing_ok=True)
                            raise

                        # Keep a reference: an un-referenced task can be garbage
                        # collected mid-flight, dropping the archived MP3. Gathered
                        # before the lock is released (see `finally` below).
                        archive_tasks.append(
                            asyncio.create_task(
                                asyncio.to_thread(
                                    _archive_wav_and_cleanup,
                                    wav_path,
                                    f"{stamp}-c{i-1}.mp3",
                                    archive_dir,
                                )
                            )
                        )
                    else:
                        complete = False

                prev_task = curr_task

            # Play the last chunk
            if prev_task is not None:
                wav_bytes = await prev_task
                synth_tasks.discard(prev_task)
                if wav_bytes and len(wav_bytes) > 1000:
                    wav_path = Path(f"/tmp/hermes-hook-tts-{tag}-last.wav")
                    wav_path.write_bytes(wav_bytes)

                    try:
                        await _play(wav_path)
                    except asyncio.CancelledError:
                        wav_path.unlink(missing_ok=True)
                        raise

                    if await asyncio.to_thread(
                        _archive_wav_and_cleanup,
                        wav_path,
                        f"{stamp}-c{len(chunks)-1}.mp3",
                        archive_dir,
                    ):
                        archived += 1
                    else:
                        complete = False
                else:
                    complete = False

    except asyncio.CancelledError:
        raise
    except Exception as e:
        # Fail silently — TTS is a nice-to-have
        complete = False
        log.warning("TTS playback error: %s", e)
    finally:
        # Cancellation or an exception must not strand an in-flight request on
        # the single-GPU server after this turn has relinquished ownership.
        for task in synth_tasks:
            task.cancel()
        if synth_tasks:
            await asyncio.gather(*synth_tasks, return_exceptions=True)
        # Let in-flight archive jobs finish before the loop can tear down.
        if archive_tasks:
            results = await asyncio.gather(*archive_tasks, return_exceptions=True)
            archived += sum(result is True for result in results)
            if any(result is not True for result in results):
                complete = False

    # The sidecar is the completion marker consumed by downstream archive
    # tooling. Publish it atomically only when every requested chunk has a
    # durable audio artifact; partial chunks remain evidence but are never
    # represented as a complete reply.
    if complete and archived == len(chunks):
        sidecar = archive_base.with_suffix(".txt")
        tmp = sidecar.with_suffix(".txt.tmp")
        try:
            tmp.write_text("\n".join(chunks))
            os.replace(tmp, sidecar)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            log.warning("TTS completion sidecar failed: %s", exc)


def _ts() -> str:
    """ISO-like timestamp for archive filenames: YYYYMMDD-HHMMSS."""
    from datetime import datetime
    return datetime.now().strftime("%Y%m%d-%H%M%S")


async def _play(wav_path: Path) -> None:
    """Play one chunk to completion WITHOUT holding the host's event loop.

    ``afplay`` runs for the length of the audio, and this coroutine is awaited
    on the gateway's loop (``HookRegistry.emit`` awaits handlers inline). Inline,
    a 25 s clip freezes the whole gateway for 25 s: every websocket keepalive
    ping goes unanswered, so a client with the library's default 20 s ping
    timeout drops a perfectly healthy connection with
    ``sent 1011 (internal error) keepalive ping timeout`` -- and the subagent
    monitor, status polling and every other RPC stall behind the audio.
    An owned asynchronous subprocess keeps the loop schedulable and lets
    cancellation stop playback before the shared lease is released.
    """
    # Keep the policy next to the side effect.  Besides making every caller
    # safe, this closes the race where mute could be toggled after a caller's
    # check but before afplay starts.
    if not MUTE_FILE.exists():
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "afplay", str(wav_path),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await process.wait()
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            raise
        except Exception as exc:  # playback is a nice-to-have; never fail the turn
            log.warning("TTS playback failed: %s", exc)


def _archive_wav_and_cleanup(wav_path: Path, mp3_name: str, archive_dir: Path) -> bool:
    try:
        return _archive_wav(wav_path, mp3_name, archive_dir)
    finally:
        wav_path.unlink(missing_ok=True)


def _archive_wav(wav_path: Path, mp3_name: str, archive_dir: Path) -> bool:
    """Convert WAV to MP3 in archive dir. Best-effort — never raises."""
    try:
        mp3_path = archive_dir / mp3_name
        result = subprocess.call(
            ["lame", "--quiet", "-V", "2", str(wav_path), str(mp3_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result == 0 and mp3_path.is_file() and mp3_path.stat().st_size > 0
    except Exception:
        return False


async def _fetch_audio(session, url: str) -> bytes | None:
    """Fetch audio bytes from the TTS endpoint; retries transient failures.

    The timeout must cover SYNTHESIS, not just network latency, and synthesis is
    serialised server-side (MLX/Metal is single-GPU): the pipelined loop keeps a
    second request in flight while the first chunk plays, so a request can sit
    behind another full synthesis. Measured at ~18s per 400-char chunk, a 30s
    total timeout expired for every chunk after the first and silently dropped
    most of a long reply. Chunk synthesis also costs bytes, so allow up to
    TTS_REQUEST_TIMEOUT for the whole response, with the connect phase bounded
    separately so an unreachable server still fails fast.
    """
    timeout = aiohttp.ClientTimeout(total=TTS_REQUEST_TIMEOUT, connect=5, sock_read=TTS_REQUEST_TIMEOUT)
    last_reason = "ok"
    for attempt in range(_FETCH_ATTEMPTS):
        try:
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    last_reason = f"HTTP {resp.status}"
                    log.warning("TTS synthesis failed: HTTP %d", resp.status)
                else:
                    data = await resp.read()
                    if data and len(data) > 1000:
                        return data
                    last_reason = f"short audio ({0 if not data else len(data)} bytes)"
                    log.warning("TTS synthesis returned short audio (%s bytes)", last_reason)
        except asyncio.TimeoutError:
            last_reason = f"timed out after {TTS_REQUEST_TIMEOUT:.0f}s"
            log.warning(
                "TTS synthesis timed out after %.0fs (attempt %d/%d) — server may be "
                "busy synthesizing another chunk",
                TTS_REQUEST_TIMEOUT, attempt + 1, _FETCH_ATTEMPTS,
            )
        except Exception as e:
            last_reason = repr(e)
            log.warning("TTS fetch error: %s", e)
        if attempt < _FETCH_ATTEMPTS - 1:
            await asyncio.sleep(0.5 * (attempt + 1))
    log.warning(
        "TTS chunk permanently failed after %d attempts: %s", _FETCH_ATTEMPTS, last_reason
    )
    return None
