"""Behavioral tests for native speech ownership in afterwords-post-llm.sh.

Runs the real hook script via subprocess with stubbed external binaries
(curl, lame, hermes, afplay, ffmpeg) on a prepended PATH. python3 stays real —
the script shells out to it for JSON parsing, hashing, and markdown stripping.
Tests use private playback/dedup paths and captured output.
CI-safe: no BSD-only tools in the tests themselves.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "afterwords-post-llm.sh"

# Stubs log every invocation as "<name> <argv>" to $STUB_LOG so tests can
# assert which external calls actually happened.
CURL_STUB = """#!/usr/bin/env bash
printf 'curl %s\\n' "$*" >> "$STUB_LOG"
# Two call shapes in the script:
#   health: curl -s --max-time 2 URL            -> just exit 0
#   synth:  curl -s -w %{http_code} -o FILE URL -> write FILE, print code
# CURL_SYNTH_CODE (default 200) simulates synthesis failures.
out=""
prev=""
for a in "$@"; do
  [ "$prev" = "-o" ] && out="$a"
  prev="$a"
done
if [ -n "$out" ]; then
  code="${CURL_SYNTH_CODE:-200}"
  [ "$code" = "200" ] && printf 'RIFF-fake-wav-payload' > "$out"
  printf '%s' "$code"
fi
exit 0
"""

NOOP_STUB = """#!/usr/bin/env bash
printf '{name} %s\\n' "$*" >> "$STUB_LOG"
exit 0
"""

# hermes stub can simulate a failed send via HERMES_EXIT
HERMES_STUB = """#!/usr/bin/env bash
printf 'hermes %s\\n' "$*" >> "$STUB_LOG"
exit "${HERMES_EXIT:-0}"
"""


@pytest.fixture
def hook_env(tmp_path):
    """Stub PATH + isolated HOME + empty cwd (no .afterwords lookups hit the repo)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "curl").write_text(CURL_STUB)
    (bindir / "hermes").write_text(HERMES_STUB)
    for name in ("lame", "afplay", "ffmpeg"):
        (bindir / name).write_text(NOOP_STUB.format(name=name))
    for stub in bindir.iterdir():
        stub.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "work"
    workdir.mkdir()
    log = tmp_path / "stub.log"

    # Private play lock: the real /tmp lock is held by live speech on dev
    # machines, and a CLI turn waits up to ~60s for it.
    hook = tmp_path / "afterwords-post-llm.sh"
    source = SCRIPT.read_text()
    for filename in ("afterwords-play.lock", "afterwords-play.pid", "afterwords-muted"):
        source = source.replace(f'"${{AFTERWORDS_{"PLAY_LOCK" if filename.endswith(".lock") else "PLAY_PID"}:-/tmp/{filename}}}"', shlex.quote(str(tmp_path / filename)))
        source = source.replace(f'"/tmp/{filename}"', shlex.quote(str(tmp_path / filename)))
    source = source.replace("/tmp/afterwords-dedup", str(tmp_path / "dedup"))
    hook.write_text(source)

    env = os.environ.copy()
    for key in ("_HERMES_GATEWAY", "HERMES_SESSION_SOURCE", "AFTERWORDS_TTS_CALLER"):
        env.pop(key, None)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = str(home)
    env["STUB_LOG"] = str(log)
    env["AFTERWORDS_REPO"] = str(REPO)
    env["_TEST_HOOK"] = str(hook)
    env["AFTERWORDS_HOOK_FOREGROUND"] = "1"

    yield env, log, workdir


def run_hook(env, workdir, text, platform="discord"):
    payload = json.dumps({"platform": platform, "response": text, "chat_id": "42"})
    return subprocess.run(
        ["bash", env["_TEST_HOOK"]],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        cwd=workdir,
        timeout=30,
    )


def synth_calls(log):
    """curl invocations that wrote a synth output file (-o); excludes the health check."""
    if not log.exists():
        return []
    return [
        line
        for line in log.read_text().splitlines()
        if line.startswith("curl") and " -o " in line
    ]


def unique_text():
    return f"dedup regression check {uuid.uuid4().hex}"








def test_cli_scope_skips_gateway_and_external_delivery(hook_env):
    env, log, workdir = hook_env
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    for platform in ("local", "discord", "telegram", ""):
        result = run_hook(env, workdir, unique_text(), platform=platform)
        assert result.returncode == 0
    assert not log.exists(), "out-of-scope hooks must not synthesize, play, or send"


def test_cli_scope_skips_gateway_local_mapped_to_cli(hook_env):
    env, log, workdir = hook_env
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    env["_HERMES_GATEWAY"] = "1"
    result = run_hook(env, workdir, unique_text(), platform="cli")
    assert result.returncode == 0
    assert not log.exists(), "gateway local turns are owned by the native hook"


@pytest.mark.parametrize("nested", [False, True])
def test_native_playback_owner_skips_all_shell_speech(hook_env, nested):
    env, log, workdir = hook_env
    payload = {"platform": "cli", "response": unique_text()}
    owner = {"tts_playback_owner": "native"}
    payload.update({"extra": owner} if nested else owner)
    result = subprocess.run(
        ["bash", env["_TEST_HOOK"]], input=json.dumps(payload), capture_output=True,
        text=True, env=env, cwd=workdir, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert not log.exists(), "native-owned turns must not synthesize, archive or play twice"


def test_ordinary_cli_without_native_owner_still_synthesizes(hook_env):
    env, log, workdir = hook_env
    # CLI rejects implausibly tiny artifacts; use a sufficiently large stub.
    curl = Path(env["PATH"].split(os.pathsep)[0]) / "curl"
    curl.write_text(curl.read_text().replace("RIFF-fake-wav-payload", "RIFF" + "x" * 4096))
    result = run_hook(env, workdir, unique_text(), platform="cli")
    assert result.returncode == 0, result.stderr
    assert len(synth_calls(log)) == 1


@pytest.mark.parametrize("port", ["0", "65536", "localhost:123", "-1"])
def test_shell_profile_port_rejects_invalid_target(hook_env, port):
    env, log, workdir = hook_env
    result = run_hook(dict(env, AFTERWORDS_PORT=port), workdir, unique_text(), platform="cli")
    assert result.returncode == 2
    assert not log.exists()


def test_shell_profile_route_uses_explicit_loopback_port_and_voice(hook_env):
    env, log, workdir = hook_env
    curl = Path(env["PATH"].split(os.pathsep)[0]) / "curl"
    curl.write_text(curl.read_text().replace("RIFF-fake-wav-payload", "RIFF" + "x" * 4096))
    result = run_hook(dict(env, AFTERWORDS_PORT="17862", AFTERWORDS_VOICE="vixen-original-r1"),
                      workdir, unique_text(), platform="cli")
    assert result.returncode == 0, result.stderr
    calls = synth_calls(log)
    assert len(calls) == 1
    assert "http://127.0.0.1:17862/synthesize" in calls[0]
    assert "voice=vixen-original-r1" in calls[0]


@pytest.mark.parametrize("platform", ["discord", "telegram"])
def test_gateway_delivery_is_owned_by_native_voice_mode(hook_env, platform):
    env, log, workdir = hook_env
    result = run_hook(env, workdir, unique_text(), platform=platform)
    assert result.returncode == 0, result.stderr
    assert not log.exists(), "shell hooks must not duplicate gateway delivery"


@pytest.mark.parametrize("source", ["cli", "tui", "desktop"])
def test_local_shell_with_inherited_gateway_marker_still_speaks(hook_env, source):
    env, log, workdir = hook_env
    env.update(_HERMES_GATEWAY="1", HERMES_SESSION_SOURCE=source)
    curl = Path(env["PATH"].split(os.pathsep)[0]) / "curl"
    curl.write_text(curl.read_text().replace("RIFF-fake-wav-payload", "RIFF" + "x" * 4096))
    result = run_hook(env, workdir, unique_text(), platform="cli")
    assert result.returncode == 0, result.stderr
    assert len(synth_calls(log)) == 1


def test_cleared_platform_gateway_shell_never_speaks(hook_env):
    env, log, workdir = hook_env
    env["_HERMES_GATEWAY"] = "1"
    result = run_hook(env, workdir, unique_text(), platform="")
    assert result.returncode == 0
    assert not log.exists()


def test_cli_scope_speaks_desktop_spawned_turns(hook_env):
    """Desktop-spawned hermes chat carries _HERMES_GATEWAY=1 but never reaches
    the gateway agent:end native hook — the shell hook must speak those turns."""
    env, log, workdir = hook_env
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    env["_HERMES_GATEWAY"] = "1"
    env["HERMES_SESSION_SOURCE"] = "desktop"
    result = run_hook(env, workdir, unique_text(), platform="cli")
    assert result.returncode == 0, result.stderr
    # The CLI path's small-file fallback re-synthesizes a chunk when the stub's
    # 20-byte response looks like a failed synthesis, so count >= 1 here.
    calls = synth_calls(log)
    assert calls, "desktop-sourced cli turns must synthesize and play"
    assert len(set(calls)) == 1, "exactly one chunk text must be spoken (no duplicates)"


@pytest.mark.parametrize("gateway_marker", [False, True])
def test_cli_scope_speaks_explicit_desktop_platform(hook_env, gateway_marker):
    """Current Hermes desktop sends platform=desktop in post_llm_call."""
    env, log, workdir = hook_env
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    curl = Path(env["PATH"].split(os.pathsep)[0]) / "curl"
    curl.write_text(curl.read_text().replace("RIFF-fake-wav-payload", "RIFF" + "x" * 4096))
    if gateway_marker:
        env["_HERMES_GATEWAY"] = "1"
        env["HERMES_SESSION_SOURCE"] = "desktop"
    result = run_hook(env, workdir, unique_text(), platform="desktop")
    assert result.returncode == 0, result.stderr
    assert synth_calls(log), "explicit desktop turns must reach synthesis"
    assert any(line.startswith("afplay ") for line in log.read_text().splitlines())
    assert not any(line.startswith("hermes send ") for line in log.read_text().splitlines())


SLOW_AFPLAY_STUB = """#!/usr/bin/env bash
sleep 3
printf 'afplay %s\\n' "$*" >> "$STUB_LOG"
"""

BIG_WAV_CURL_STUB = """#!/usr/bin/env bash
printf 'curl %s\\n' "$*" >> "$STUB_LOG"
out=""; prev=""
for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
[ -n "$out" ] && head -c 4096 /dev/zero > "$out"
exit 0
"""


def test_cli_hook_returns_before_playback_finishes(hook_env, tmp_path):
    """Hermes awaits the hook on piped stdio; playback must not hold the turn."""
    env, log, workdir = hook_env
    env.pop("AFTERWORDS_HOOK_FOREGROUND", None)
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    bindir = Path(env["PATH"].split(":", 1)[0])
    (bindir / "afplay").write_text(SLOW_AFPLAY_STUB)
    (bindir / "curl").write_text(BIG_WAV_CURL_STUB)

    start = time.monotonic()
    result = run_hook(env, workdir, "One short sentence to speak.", platform="cli")
    elapsed = time.monotonic() - start
    assert result.returncode == 0, result.stderr
    assert elapsed < 2.5, f"hook blocked for {elapsed:.1f}s on playback"

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if log.exists() and "afplay " in log.read_text():
            break
        time.sleep(0.2)
    assert "afplay " in log.read_text(), "detached pipeline never played"


def test_detached_playback_holds_the_lock_with_a_live_owner(hook_env, tmp_path):
    """A dead owner looks stale, so another agent would take the lock and talk over Hermes."""
    env, log, workdir = hook_env
    env.pop("AFTERWORDS_HOOK_FOREGROUND", None)
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    pid_file, lock = tmp_path / "afterwords-play.pid", tmp_path / "afterwords-play.lock"
    bindir = Path(env["PATH"].split(":", 1)[0])
    (bindir / "afplay").write_text(SLOW_AFPLAY_STUB)
    (bindir / "curl").write_text(BIG_WAV_CURL_STUB)

    result = run_hook(env, workdir, "One short sentence to speak.", platform="cli")
    assert result.returncode == 0, result.stderr

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (pid_file.exists() and pid_file.read_text().strip()):
        time.sleep(0.05)
    os.kill(int(pid_file.read_text().split()[0]), 0)  # raises if the owner is gone

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and lock.exists():
        time.sleep(0.1)
    assert not lock.exists() and not pid_file.exists(), "lock kept after playback"
    assert "afplay " in log.read_text()


def test_rapid_replies_are_all_spoken_in_order(hook_env):
    """A follow-up sent during a long answer waits its turn instead of racing for the lock."""
    env, log, workdir = hook_env
    env.pop("AFTERWORDS_HOOK_FOREGROUND", None)
    env["AFTERWORDS_SHELL_SCOPE"] = "cli"
    bindir = Path(env["PATH"].split(":", 1)[0])
    (bindir / "afplay").write_text(SLOW_AFPLAY_STUB.replace("sleep 3", "sleep 1"))
    (bindir / "curl").write_text(BIG_WAV_CURL_STUB)

    words = ["alpha", "bravo", "charlie", "delta", "echo"]
    for word in words:
        assert run_hook(env, workdir, f"Reply {word}.", platform="cli").returncode == 0

    deadline = time.monotonic() + 25
    while time.monotonic() < deadline and log.read_text().count("afplay ") < len(words):
        time.sleep(0.1)
    spoken = [w for line in synth_calls(log) for w in words if f"Reply {w}." in line]
    assert spoken == words
    assert log.read_text().count("afplay ") == len(words)
