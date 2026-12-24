"""Named-agent voice casting for the CLI shell hook.

A named FFAI agent runs as the Hermes profile ``ffai-<slug>``; its organisational
identity is the bare ``<slug>`` the project roster and the persona declarations
use. The hook used to look up ``ffai-bill-potts``, miss, and take the file's
``default:`` — or, when the payload cwd was the profile home rather than the
project, the global ``~/.afterwords`` default (``galadriel``). Every FFAI agent
therefore spoke as one wrong voice.

These tests drive the REAL shell hook with stubbed externals and assert the
voice it actually requests from the TTS server. The harness scrubs
``_HERMES_GATEWAY`` so an inherited value from the operator's own Hermes
terminal cannot make the hook take its gateway early-exit and turn every
assertion into a false "no synth requests".
"""
from __future__ import annotations

import json
import os
import shlex
import sqlite3
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# Overridable so the same assertions can be run against a retired implementation
# (proving the test actually fails without the fix).
SHELL_HOOK = Path(os.environ.get(
    "AFTERWORDS_SHELL_HOOK_UNDER_TEST", REPO / "scripts/afterwords-post-llm.sh"))
STRIP_MODULE = REPO / "strip_markdown.py"
CHUNKS_MODULE = REPO / "chunks.py"
RESOLVER_MODULE = REPO / "voice_resolution.py"
PROJECT_FILE = (
    "hermes: seven-of-nine\n"
    "default: the-doctor\n"
    "bill-potts: bill-potts\n"
    "clara-oswald: clara-oswald\n"
    "romana: romana\n"
    "k9: k9\n"
    "site-and-social-operator: none\n"
)


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _curl_stub(log: Path) -> str:
    return (
        "#!/usr/bin/env bash\n"
        "{\n"
        '  printf "%s\\n" "---ARG---"\n'
        '  for a in "$@"; do printf "%s\\n" "$a"; done\n'
        '  printf "%s\\n" "---END---"\n'
        f'}} >> "{log}"\n'
        'out=""; prev=""\n'
        'for a in "$@"; do\n'
        '  if [ "$prev" = "-o" ]; then out="$a"; fi\n'
        '  prev="$a"\n'
        'done\n'
        'if [ -n "$out" ]; then head -c 4000 /dev/zero > "$out"; fi\n'
        "exit 0\n"
    )


def _parse_records(log: Path) -> list[list[str]]:
    records: list[list[str]] = []
    current: list[str] | None = None
    if not log.exists():
        return records
    for line in log.read_text().splitlines():
        if line == "---ARG---":
            current = []
        elif line == "---END---":
            if current is not None:
                records.append(current)
            current = None
        elif current is not None:
            current.append(line)
    return records


def _requested_voices(requests: list[list[str]]) -> list[str]:
    import urllib.parse

    voices = []
    for argv in requests:
        if not any("/synthesize" in arg for arg in argv):
            continue
        for i, token in enumerate(argv):
            if token == "--data-urlencode" and i + 1 < len(argv):
                key, _, value = argv[i + 1].partition("=")
                if key == "voice":
                    voices.append(urllib.parse.unquote(value))
    return voices


def _environment(tmp_path: Path, *, profile: str, project_afterwords: str | None,
                 profile_voice: str | None) -> dict:
    """Build one isolated hook environment: stubs, home, profile config, DB."""
    home = tmp_path / "home"
    home.mkdir()
    # Global file: the cross-project fallback whose default is galadriel.
    (home / ".afterwords").write_text("default: galadriel\nhermes: seven-of-nine\n")

    project = tmp_path / "project"
    project.mkdir()
    if project_afterwords is not None:
        (project / ".afterwords").write_text(project_afterwords)

    profile_home = home / ".hermes" / "profiles" / profile
    profile_home.mkdir(parents=True, exist_ok=True)
    if profile_voice:
        (profile_home / "config.yaml").write_text(
            "tts:\n  provider: afterwords\n  providers:\n    afterwords:\n"
            "      type: command\n"
            "      command: bash x {input_path} {output_path} {voice}\n"
            f"      voice: {profile_voice}\n"
            "voice:\n  record_key: ctrl+b\n"
        )
    return {"home": str(home), "profile_home": str(profile_home), "project": str(project)}


def _session_row(profile_home: str, session_id: str, cwd: str) -> None:
    db = sqlite3.connect(Path(profile_home) / "state.db")
    db.execute("create table if not exists sessions (id text primary key, cwd text)")
    db.execute("insert or replace into sessions values (?, ?)", (session_id, cwd))
    db.commit()
    db.close()


def _hook_copy(root: Path) -> Path:
    """Copy the hook beside the canonical modules so ../voice_resolution.py resolves."""
    hook_dir = root / "scripts"
    hook_dir.mkdir()
    for module in (STRIP_MODULE, CHUNKS_MODULE, RESOLVER_MODULE):
        (root / module.name).symlink_to(module)
    hook = hook_dir / SHELL_HOOK.name
    source = SHELL_HOOK.read_text()
    for filename in ("afterwords-play.lock", "afterwords-play.pid"):
        source = source.replace(f'"/tmp/{filename}"', shlex.quote(str(root / filename)))
        source = source.replace(
            f'"${{AFTERWORDS_{"PLAY_LOCK" if filename.endswith(".lock") else "PLAY_PID"}:-/tmp/{filename}}}"',
            shlex.quote(str(root / filename)),
        )
    hook.write_text(source)
    return hook


def _env(parts: dict, bindir: Path, log: Path) -> dict:
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = parts["home"]
    env["HERMES_HOME"] = parts["profile_home"]
    env["HERMES_SESSION_PLATFORM"] = "cli"
    env["HERMES_SESSION_SOURCE"] = "cli"
    env["AW_TEST_LOG"] = str(log)
    env["AFTERWORDS_HOOK_FOREGROUND"] = "1"  # assert on requests after exit
    for key in ("AFTERWORDS_REPO", "AFTERWORDS_VOICE", "_HERMES_GATEWAY"):
        env.pop(key, None)
    return env


def _payload(profile: str, cwd: str, session_id: str) -> str:
    return json.dumps({
        "hook_event_name": "post_llm_call",
        "session_id": session_id,
        "cwd": cwd,
        "extra": {"assistant_response": "One probe sentence.", "platform": "cli",
                  "profile": profile},
    })


def _run_hook(tmp_path: Path, *, profile: str, cwd: str, session_id: str,
              project_afterwords: str | None, session_cwd: str | None,
              profile_voice: str | None = None):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "requests.log"
    _write_exe(bindir / "curl", _curl_stub(log))
    for tool in ("afplay", "lame", "ffmpeg", "hermes"):
        _write_exe(bindir / tool, "#!/usr/bin/env bash\nexit 0\n")
    # Exercise the GNU fallback even on macOS: reject BSD `stat -f`, accept
    # `stat -c` with a stable identity for the currently owned lock.
    _write_exe(bindir / "stat", "#!/usr/bin/env bash\n"
               "[ \"$1\" = -f ] && exit 1\n"
               "[ \"$1\" = -c ] && { echo 1:1; exit 0; }\n"
               "exit 2\n")

    parts = _environment(tmp_path, profile=profile, project_afterwords=project_afterwords,
                         profile_voice=profile_voice)
    if session_id and session_cwd:
        _session_row(parts["profile_home"], session_id, session_cwd)

    hook = _hook_copy(tmp_path)
    result = subprocess.run(["bash", str(hook)], input=_payload(profile, cwd, session_id),
                            capture_output=True, text=True,
                            env=_env(parts, bindir, log), timeout=180)
    return _requested_voices(_parse_records(log)), result, parts


def test_ffai_profile_speaks_as_its_bare_agent_slug(tmp_path):
    """Profile `ffai-bill-potts` must use the roster key `bill-potts`."""
    voices, result, _ = _run_hook(
        tmp_path, profile="ffai-bill-potts", cwd=str(tmp_path / "not-the-project"),
        session_id="s1", project_afterwords=PROJECT_FILE,
        session_cwd=str(tmp_path / "project"),
    )
    assert result.returncode == 0, result.stderr
    assert set(voices) == {"bill-potts"}, f"spoke as {set(voices)} instead of bill-potts"


def test_ffai_profile_resolves_project_from_the_exact_session(tmp_path):
    """A payload cwd with no .afterwords must not demote the agent."""
    voices, result, _ = _run_hook(
        tmp_path, profile="ffai-clara-oswald", cwd=str(tmp_path),
        session_id="s2", project_afterwords=PROJECT_FILE,
        session_cwd=str(tmp_path / "project"),
    )
    assert result.returncode == 0, result.stderr
    assert set(voices) == {"clara-oswald"}, f"spoke as {set(voices)}"


def test_ffai_profile_resolves_without_any_session_metadata(tmp_path):
    """Authoritative casting comes from the profile, not from cwd or a session row."""
    voices, result, parts = _run_hook(
        tmp_path, profile="ffai-romana", cwd=str(tmp_path),
        session_id="", project_afterwords=None, session_cwd=None,
        profile_voice="romana",
    )
    assert result.returncode == 0, result.stderr
    assert set(voices) == {"romana"}, f"spoke as {set(voices)}"


def test_unresolved_named_agent_is_silent_with_diagnostic(tmp_path):
    """No project, no profile voice: do NOT borrow galadriel or the Doctor."""
    voices, result, parts = _run_hook(
        tmp_path, profile="ffai-romana", cwd=str(tmp_path),
        session_id="", project_afterwords=None, session_cwd=None,
    )
    assert result.returncode == 0, result.stderr
    assert voices == [], f"unresolved agent spoke as {set(voices)}"
    log = Path(parts["profile_home"]) / "logs" / "afterwords-voice.log"
    assert log.is_file(), "an unresolved identity must leave a diagnostic"
    text = log.read_text()
    assert "skipped:unresolved" in text and "ffai-romana" in text


def test_roster_agent_with_voice_none_is_silent(tmp_path):
    """`voice: none` means no persona — never borrow the default voice."""
    voices, result, parts = _run_hook(
        tmp_path, profile="ffai-site-and-social-operator", cwd=str(tmp_path),
        session_id="s4", project_afterwords=PROJECT_FILE,
        session_cwd=str(tmp_path / "project"),
    )
    assert result.returncode == 0, result.stderr
    assert voices == [], f"an unvoiced role spoke as {set(voices)}"
    log = Path(parts["profile_home"]) / "logs" / "afterwords-voice.log"
    text = log.read_text()
    assert "silent:voice-none" in text
    assert "skipped:unresolved" not in text


def test_default_profile_still_speaks_as_hermes(tmp_path):
    voices, result, _ = _run_hook(
        tmp_path, profile="hermes", cwd=str(tmp_path / "project"),
        session_id="s3", project_afterwords=PROJECT_FILE,
        session_cwd=str(tmp_path / "project"),
    )
    assert result.returncode == 0, result.stderr
    assert set(voices) == {"seven-of-nine"}, f"default profile spoke as {set(voices)}"


def test_shell_hook_never_owns_gateway_delivery():
    """Gateway messaging has one owner; the local shell hook must not send."""
    source = SHELL_HOOK.read_text()
    assert "hermes send" not in source
    assert "telegram|discord) exit 0" in source
    assert "agent_identity" in (REPO / "voice_resolution.py").read_text()


def test_concurrent_named_agents_do_not_contaminate_each_other(tmp_path):
    """Six agents, six sessions, one project file: each keeps its own voice."""
    profiles = {
        "ffai-bill-potts": "bill-potts",
        "ffai-clara-oswald": "clara-oswald",
        "ffai-romana": "romana",
        "ffai-k9": "k9",
        "ffai-amy-pond": None,       # only in the profile config
        "ffai-site-and-social-operator": "none",
    }
    root = tmp_path / "shared"
    root.mkdir()
    bindir = root / "bin"
    bindir.mkdir()
    for tool in ("afplay", "lame", "ffmpeg", "hermes"):
        _write_exe(bindir / tool, "#!/usr/bin/env bash\nexit 0\n")
    hook = _hook_copy(root)

    home = root / "home"
    home.mkdir()
    (home / ".afterwords").write_text("default: galadriel\nhermes: seven-of-nine\n")
    project = root / "project"
    project.mkdir()
    (project / ".afterwords").write_text(PROJECT_FILE)
    sessions = {p: f"session-{p}" for p in profiles}

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["HOME"] = str(home)
    env["HERMES_SESSION_PLATFORM"] = "cli"
    env["HERMES_SESSION_SOURCE"] = "cli"
    env["AFTERWORDS_HOOK_FOREGROUND"] = "1"
    for key in ("AFTERWORDS_REPO", "AFTERWORDS_VOICE", "_HERMES_GATEWAY"):
        env.pop(key, None)

    procs = []
    for profile in profiles:
        profile_home = home / ".hermes" / "profiles" / profile
        profile_home.mkdir(parents=True)
        if profiles[profile] is None:
            # amy-pond is deliberately absent from the project file: only the
            # profile config knows her voice.
            (profile_home / "config.yaml").write_text(
                "tts:\n  providers:\n    afterwords:\n      voice: amy-pond\n")
        _session_row(str(profile_home), sessions[profile], str(project))
        log = root / f"{profile}.log"
        _write_exe(bindir / f"curl-{profile}", _curl_stub(log))
        run_env = dict(env, HERMES_HOME=str(profile_home))
        # The hook calls `curl`; give each concurrent run its own wrapper on PATH.
        shim_dir = root / f"bin-{profile}"
        shim_dir.mkdir()
        (shim_dir / "curl").symlink_to(bindir / f"curl-{profile}")
        run_env["PATH"] = f"{shim_dir}:{env['PATH']}"
        procs.append((profile, log, subprocess.Popen(
            ["bash", str(hook)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=run_env)))
        procs[-1][2].stdin.write(_payload(profile, str(root / "elsewhere"), sessions[profile]))
        procs[-1][2].stdin.close()

    observed = {}
    for profile, log, proc in procs:
        proc.wait(timeout=180)
        observed[profile] = set(_requested_voices(_parse_records(log)))

    expected = {
        "ffai-bill-potts": {"bill-potts"},
        "ffai-clara-oswald": {"clara-oswald"},
        "ffai-romana": {"romana"},
        "ffai-k9": {"k9"},
        "ffai-amy-pond": {"amy-pond"},
        "ffai-site-and-social-operator": set(),
    }
    assert observed == expected, f"cross-agent contamination: {observed}"
