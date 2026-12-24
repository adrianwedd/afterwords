"""Cloud commands (push, pull, voices --cloud) against a fake curl.

Nothing here reaches the network: `curl` is replaced on PATH. `head` is replaced
too, with one that rejects negative line counts as macOS does, so a GNU-only
`head -n -1` fails on Linux CI as well as on a Mac.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import wave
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
plan = json.loads(os.environ["FAKE_PLAN"])
if url.startswith("http://localhost:"):
    if plan["reload"] is None:
        sys.exit(7)  # local server: not running
    status, body = plan["reload"] if url.endswith("/reload") else (200, {"status": "ok"})
elif not url.startswith(plan["api"]):
    sys.exit(6)
else:
    log = os.environ["CURL_LOG"]
    done = len(open(log).readlines()) if os.path.exists(log) else 0
    with open(log, "a") as f:
        f.write(json.dumps(args) + "\\n")
    if url.endswith("/audio"):
        status, content, code = plan["audio"]
        with open(args[args.index("-o") + 1], "wb") as f:
            f.write(content.encode("latin-1"))
        sys.stdout.write(str(status))
        sys.exit(code)
    status, body = plan["replies"][min(done, len(plan["replies"]) - 1)]
text = body if isinstance(body, str) else json.dumps(body)
if "-o" not in args:
    sys.stdout.write(text)
if "-w" in args:
    fmt = args[args.index("-w") + 1]
    sys.stdout.write(fmt.replace("\\\\n", "\\n").replace("%{http_code}", str(status)))
"""

def make_wav(frames: int = 800) -> str:
    """A real mono WAV, as latin-1 text so it can travel through JSON."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x01\x02" * frames)
    return out.getvalue().decode("latin-1")


CLOUD_WAV = make_wav()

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
    """Return run(*args, replies=[(status, body), ...]) -> (result, cloud curl calls).

    The last reply repeats. `audio` is (status, content, curl exit code) for the
    recording download. `reload` is the local server's reply, or None when it is down.
    """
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

    def run(*args, status=200, body="", replies=None, stdin="",
            audio=(200, CLOUD_WAV, 0), reload=None):
        inherited = {k: v for k, v in os.environ.items()
                     if k not in ("AFTERWORDS_API_KEY", "AFTERWORDS_CLOUD_URL")}
        env = inherited | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            "AFTERWORDS_REPO_DIR": str(tmp_path),
            "AFTERWORDS_NO_LAUNCHCTL": "1",
            "FAKE_PLAN": json.dumps({"api": API, "replies": replies or [(status, body)],
                                     "audio": audio, "reload": reload}),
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
    add_voice(cloud.voices, "picard-alt", family="picard", reference_text="Engage.")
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


def test_push_sends_the_requested_voice_first_and_skips_identical_copies(cloud):
    """The free tier holds one voice, so it must go to the one that was asked for."""
    add_voice(cloud.voices, "picard", family="picard", backend=None)
    add_voice(cloud.voices, "picard-copy", family="picard", reference_audio="picard-ref.wav")
    add_voice(cloud.voices, "a-variant", family="picard", reference_text="Engage.")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert [form_fields(c)["name"][1] for c in calls] == ["picard", "a-variant"]
    assert "picard-copy" not in result.stdout


def test_push_fails_when_any_upload_fails(cloud):
    add_voice(cloud.voices, "picard", family="picard")
    add_voice(cloud.voices, "picard-alt", family="picard", reference_text="Engage.")
    result, _ = cloud("push", "picard", stdin="y\n",
                      replies=[(201, {"voice_id": VOICE_ID}), (429, {"error": "voice_limit_exceeded"})])

    assert result.returncode == 1
    assert "Pushed 1, failed 1" in result.stdout


@pytest.mark.parametrize("body", ["", "{}", "<html>", '{"voice_id": null}', '{"voice_id": " "}'])
def test_push_keeps_the_old_id_when_the_reply_has_none(cloud, body):
    profile = add_voice(cloud.voices, "picard", cloud_voice_id="old-id")
    result, _ = cloud("push", "picard", status=201, body=body, stdin="y\n")

    assert result.returncode == 1
    assert json.loads(profile.read_text())["cloud_voice_id"] == "old-id"


def test_push_sends_the_voice_language(cloud):
    add_voice(cloud.voices, "amelie", lang="fr")
    _, calls = cloud("push", "amelie", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert form_fields(calls[0])["lang"][1] == "fr"


def test_push_rejects_an_unreadable_profile_before_asking(cloud):
    (cloud.voices / "broken.json").write_text("{")
    result, calls = cloud("push", "broken", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 1
    assert "[y/N]" not in result.stdout
    assert calls == []


META = {"name": "picard", "ref_text": "Make it so.", "backend": "qwen3-0.6b"}


def snapshot(voices: Path) -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in voices.iterdir()}


@pytest.mark.parametrize("audio", [
    (500, "", 0), (200, CLOUD_WAV, 18), (200, "<html>", 0),
    (200, "RIFFcloud", 0), (200, CLOUD_WAV[:-200], 0), (200, make_wav(0), 0),
], ids=["http-error", "cut-off", "not-a-wav", "riff-only", "truncated-audio", "no-audio"])
def test_failed_pull_leaves_existing_voice_untouched(cloud, audio):
    add_voice(cloud.voices, "picard")
    before = snapshot(cloud.voices)
    result, _ = cloud("pull", VOICE_ID, body=META, audio=audio, stdin="y\n")

    assert result.returncode == 1
    assert snapshot(cloud.voices) == before


@pytest.mark.parametrize("answer", ["", "n\n"], ids=["no-stdin", "no"])
def test_pull_replaces_an_existing_voice_only_after_a_yes(cloud, answer):
    add_voice(cloud.voices, "picard")
    before = snapshot(cloud.voices)
    result, _ = cloud("pull", VOICE_ID, body=META, stdin=answer)
    assert result.returncode == 1
    assert snapshot(cloud.voices) == before

    result, _ = cloud("pull", VOICE_ID, body=META, stdin="y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (cloud.voices / "picard-ref.wav").read_bytes() == CLOUD_WAV.encode("latin-1")
    assert sorted(snapshot(cloud.voices)) == ["picard-ref.wav", "picard.json"]


@pytest.mark.parametrize("name", ["../escape", "/abs", ".hidden", "two\nlines"])
def test_pull_rejects_a_name_that_is_not_a_plain_filename(cloud, name):
    result, _ = cloud("pull", VOICE_ID, body=META | {"name": name})

    assert result.returncode == 1
    assert "name" in result.stdout
    assert snapshot(cloud.voices) == {}
    assert not (cloud.voices.parent / "escape.json").exists()


@pytest.mark.parametrize("reload, ready", [
    ((200, {"status": "ok", "reloaded": ["picard"]}), True),
    ((200, {"status": "ok", "reloaded": ["other"]}), False),
    ((404, {"error": "gallery reload not enabled"}), False),
    ((500, {"status": "failed", "errors": []}), False),
])
def test_pull_says_ready_only_when_the_server_loaded_the_voice(cloud, reload, ready):
    result, _ = cloud("pull", VOICE_ID, body=META, reload=reload)

    assert result.returncode == 0, result.stdout + result.stderr
    assert ("picard is ready" in result.stdout) is ready


def test_listed_cloud_id_works_with_pull(cloud):
    result, _ = cloud("voices", "--cloud",
                      body=[{"name": "picard", "backend": "qwen3-0.6b", "voice_id": VOICE_ID}])
    assert VOICE_ID in result.stdout


@pytest.mark.parametrize("escape", ["path", "symlink", "family-member"])
def test_push_refuses_a_recording_outside_the_voices_folder(cloud, escape):
    """The API sees the bytes before it can reject them, so this must stop first."""
    secret = cloud.voices.parent / "secret.wav"
    secret.write_text(CLOUD_WAV, encoding="latin-1")
    name = "picard"
    if escape == "symlink":
        (cloud.voices / "link.wav").symlink_to(secret)
        add_voice(cloud.voices, "picard", reference_audio="link.wav")
    elif escape == "path":
        add_voice(cloud.voices, "picard", reference_audio="../secret.wav")
    else:
        name = "picard-alt"
        add_voice(cloud.voices, "picard", family="picard")
        add_voice(cloud.voices, name, family="picard", reference_audio="../secret.wav")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 1
    assert calls == []
    assert "[y/N]" not in result.stdout
    assert f"{name} has no recording inside voices/" in result.stdout


def test_push_prompt_names_the_recording(cloud):
    add_voice(cloud.voices, "picard")
    (cloud.voices / "other.wav").write_bytes(b"RIFFfake")
    add_voice(cloud.voices, "captain", reference_audio="other.wav")
    result, calls = cloud("push", "captain", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert "other.wav" in result.stdout.partition("[y/N]")[0]
    assert form_fields(calls[0])["ref_audio"][1].partition(";")[0].endswith("/voices/other.wav")


def test_pull_leaves_a_recording_other_voices_use(cloud):
    """picard and picard-qwen3-06b ship sharing picard-ref.wav."""
    add_voice(cloud.voices, "picard")
    add_voice(cloud.voices, "picard-qwen3-06b", reference_audio="picard-ref.wav")
    before = snapshot(cloud.voices)
    result, _ = cloud("pull", VOICE_ID, body=META, stdin="y\n")

    assert result.returncode == 0, result.stdout + result.stderr
    after = snapshot(cloud.voices)
    for kept in ("picard-ref.wav", "picard-qwen3-06b.json"):
        assert after[kept] == before[kept]
    recording = json.loads(after["picard.json"])["reference_audio"]
    assert recording != "picard-ref.wav"
    assert after[recording] == CLOUD_WAV.encode("latin-1")


def test_pull_does_not_say_ready_without_a_transcript(cloud):
    """The server skips such a voice, but still lists an older one with its name."""
    result, _ = cloud("pull", VOICE_ID, body=META | {"ref_text": None},
                      reload=(200, {"status": "ok", "reloaded": ["picard"]}))

    assert "is ready" not in result.stdout
    assert "transcript" in result.stdout
