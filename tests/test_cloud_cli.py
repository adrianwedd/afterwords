"""Cloud commands (push, pull, voices --cloud) against a fake curl.

Nothing here reaches the network: `curl` is replaced on PATH. `head` is replaced
too, with one that rejects negative line counts as macOS does, so a GNU-only
`head -n -1` fails on Linux CI as well as on a Mac.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
AFTERWORDS = REPO / "afterwords.sh"
API = "https://cloud.invalid"
VOICE_ID = "11111111-2222-3333-4444-555555555555"

FAKE_CURL = """\
import json, os, sys
args = sys.argv[1:]
url = next(a for a in args if a.startswith("http"))
if not url.startswith(os.environ["FAKE_API"]):
    sys.exit(7)  # local server: not running
with open(os.environ["CURL_LOG"], "a") as f:
    f.write(json.dumps(args) + "\\n")
if "-o" in args:
    with open(args[args.index("-o") + 1], "wb") as f:
        f.write(b"RIFFfake")
    sys.stdout.write("200")
else:
    sys.stdout.write(os.environ["FAKE_BODY"] + "\\n" + os.environ["FAKE_STATUS"])
"""

BSD_HEAD = """\
#!/bin/bash
for arg in "$@"; do
    case "$arg" in
        -[0-9]*) [ "$prev" = "-n" ] && { echo "head: illegal line count -- $arg" >&2; exit 1; } ;;
    esac
    prev="$arg"
done
exec /usr/bin/head "$@"
"""


@pytest.fixture
def cloud(tmp_path):
    """Return run(*args, status, body, stdin) -> (result, logged curl calls)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "fake_curl.py").write_text(FAKE_CURL)
    (bin_dir / "curl").write_text(
        f'#!/bin/bash\nexec "{sys.executable}" "{tmp_path / "fake_curl.py"}" "$@"\n'
    )
    (bin_dir / "head").write_text(BSD_HEAD)
    for tool in ("curl", "head"):
        (bin_dir / tool).chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    (home / ".afterwords-cloud").write_text(f"api_key=test-key\ncloud_url={API}\n")
    (tmp_path / "voices").mkdir()
    log = tmp_path / "curl.log"

    def run(*args, status, body, stdin=""):
        env = os.environ | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            "AFTERWORDS_REPO_DIR": str(tmp_path),
            "AFTERWORDS_NO_LAUNCHCTL": "1",
            "FAKE_API": API,
            "FAKE_STATUS": str(status),
            "FAKE_BODY": body if isinstance(body, str) else json.dumps(body),
            "CURL_LOG": str(log),
        }
        result = subprocess.run(
            ["bash", str(AFTERWORDS), *args],
            input=stdin, capture_output=True, text=True, env=env, timeout=60,
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return result, calls

    run.voices = tmp_path / "voices"
    return run


def add_voice(voices: Path, name: str, **extra) -> Path:
    (voices / f"{name}-ref.wav").write_bytes(b"RIFFfake")
    profile = voices / f"{name}.json"
    profile.write_text(json.dumps({
        "name": name, "reference_audio": f"{name}-ref.wav",
        "reference_text": "Hello there.", "backend": "qwen3-0.6b", **extra,
    }))
    return profile


def form_fields(call: list[str]) -> dict[str, tuple[str, str]]:
    """Map each form field to (curl flag, value)."""
    return {
        value.partition("=")[0]: (flag, value.partition("=")[2])
        for flag, value in zip(call, call[1:])
        if flag in ("-F", "--form-string")
    }


def test_push_sends_consent_and_saves_voice_id_once_confirmed(cloud):
    profile = add_voice(cloud.voices, "picard")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "permission" in result.stdout
    assert len(calls) == 1
    assert form_fields(calls[0])["consent"][1] == "true"
    assert json.loads(profile.read_text())["cloud_voice_id"] == VOICE_ID


@pytest.mark.parametrize("answer", ["", "\n", "n\n"], ids=["no-stdin", "enter", "no"])
def test_push_uploads_nothing_without_a_yes(cloud, answer):
    profile = add_voice(cloud.voices, "picard")
    before = profile.read_text()
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin=answer)

    assert result.returncode != 0
    assert calls == []
    assert profile.read_text() == before


def test_push_names_every_family_voice_and_asks_once(cloud):
    add_voice(cloud.voices, "picard", family="picard")
    add_voice(cloud.voices, "picard-alt", family="picard")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    question = result.stdout.partition("[y/N]")[0]
    assert "picard-alt" in question
    assert result.stdout.count("[y/N]") == 1
    assert [form_fields(c)["consent"][1] for c in calls] == ["true", "true"]


def test_push_shows_the_api_error(cloud):
    profile = add_voice(cloud.voices, "picard")
    result, _ = cloud("push", "picard", status=429, body={"error": "voice_limit_exceeded"}, stdin="y\n")

    assert result.returncode == 1
    assert "voice_limit_exceeded (HTTP 429)" in result.stdout
    assert "cloud_voice_id" not in json.loads(profile.read_text())


def test_push_sends_the_transcript_literally(cloud):
    """curl -F cuts a value at ';' and reads a file for a leading '@' or '<'."""
    text = "Hello there; general Kenobi."
    add_voice(cloud.voices, "kenobi", reference_text=text)
    _, calls = cloud("push", "kenobi", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert form_fields(calls[0])["ref_text"] == ("--form-string", text)


def test_pull_writes_profile_from_metadata(cloud):
    result, _ = cloud("pull", VOICE_ID, status=200,
                      body={"name": "picard", "ref_text": "Make it so.", "backend": "qwen3-0.6b"})

    assert result.returncode == 0, result.stdout + result.stderr
    profile = json.loads((cloud.voices / "picard.json").read_text())
    assert profile["reference_text"] == "Make it so."
    assert profile["cloud_voice_id"] == VOICE_ID


def test_voices_cloud_lists_cloud_voices(cloud):
    result, _ = cloud("voices", "--cloud", status=200,
                      body=[{"name": "cloudpicard", "backend": "qwen3-0.6b", "voice_id": VOICE_ID}])

    assert "cloudpicard" in result.stdout, result.stdout + result.stderr
