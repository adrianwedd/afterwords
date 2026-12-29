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
import threading
import wave
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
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
LOCAL_WAV = make_wav(40000).encode("latin-1")  # differs from CLOUD_WAV, so a swap shows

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
    (voices / f"{name}-ref.wav").write_bytes(LOCAL_WAV)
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


def test_push_uploads_only_the_named_voice(cloud):
    add_voice(cloud.voices, "picard", family="picard")
    add_voice(cloud.voices, "picard-alt", family="picard", reference_text="Engage.")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert [form_fields(c)["name"][1] for c in calls] == ["picard"]
    assert "picard-alt" not in result.stdout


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
                      body={"name": "picard", "ref_text": "Make it so.", "backend": "qwen3-0.6b", "lang": "fr"})

    assert result.returncode == 0, result.stdout + result.stderr
    profile = json.loads((cloud.voices / "picard.json").read_text())
    assert profile["reference_text"] == "Make it so."
    assert profile["cloud_voice_id"] == VOICE_ID
    assert profile["lang"] == "fr"
    assert profile["reference_audio"] == "picard-ref.wav"
    assert (cloud.voices / "picard-ref.wav").read_bytes() == CLOUD_WAV.encode("latin-1")
    assert sorted(snapshot(cloud.voices)) == ["picard-ref.wav", "picard.json"]


def test_voices_cloud_lists_cloud_voices(cloud):
    result, _ = cloud("voices", "--cloud", status=200,
                      body=[{"name": "cloudpicard", "backend": "qwen3-0.6b", "voice_id": VOICE_ID}])

    assert "cloudpicard" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("body", ["", "{}", "<html>", '{"voice_id": null}', '{"voice_id": " "}'])
def test_push_reports_missing_id_in_success_reply(cloud, body):
    profile = add_voice(cloud.voices, "picard")
    result, _ = cloud("push", "picard", status=201, body=body, stdin="y\n")

    assert result.returncode == 1
    assert "no voice ID" in result.stdout
    assert "cloud_voice_id" not in json.loads(profile.read_text())


def test_push_refuses_duplicate_before_consent(cloud):
    profile = add_voice(cloud.voices, "picard", cloud_voice_id="old-id")
    before = profile.read_bytes()
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")
    assert result.returncode == 1 and not calls
    assert "already has" in result.stdout and "[y/N]" not in result.stdout
    assert profile.read_bytes() == before


@pytest.mark.parametrize("frames", [39999, 480001])
def test_push_refuses_out_of_range_duration_before_consent(cloud, frames):
    add_voice(cloud.voices, "picard")
    (cloud.voices / "picard-ref.wav").write_bytes(make_wav(frames).encode("latin-1"))
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")
    assert result.returncode == 1 and not calls
    assert "5 and 60 seconds" in result.stdout and "[y/N]" not in result.stdout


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
def test_failed_pull_leaves_nothing_behind(cloud, audio):
    add_voice(cloud.voices, "other")
    before = snapshot(cloud.voices)
    result, _ = cloud("pull", VOICE_ID, body=META, audio=audio)

    assert result.returncode == 1
    assert snapshot(cloud.voices) == before


@pytest.mark.parametrize("existing", ["voice", "recording-only", "profile-only", "shared-recording"])
def test_pull_never_replaces_a_local_voice(cloud, existing):
    """The cloud does not store a profile's source, start time or notes."""
    add_voice(cloud.voices, "picard", source_url="https://example.invalid/v", notes="mine")
    if existing == "recording-only":
        (cloud.voices / "picard.json").unlink()
    elif existing == "profile-only":
        (cloud.voices / "picard-ref.wav").unlink()
    elif existing == "shared-recording":
        (cloud.voices / "picard.json").rename(cloud.voices / "picard-qwen3-06b.json")
    before = snapshot(cloud.voices)
    result, calls = cloud("pull", VOICE_ID, body=META, stdin="y\n")

    assert result.returncode == 1
    assert "already have" in result.stdout
    assert snapshot(cloud.voices) == before
    assert len(calls) == 1  # looked up the name, downloaded nothing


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


@pytest.mark.parametrize("escape", ["path", "symlink", "missing"])
def test_push_refuses_a_recording_outside_the_voices_folder(cloud, escape):
    """The API sees the bytes before it can reject them, so this must stop first."""
    secret = cloud.voices.parent / "secret.wav"
    secret.write_text(CLOUD_WAV, encoding="latin-1")
    if escape == "symlink":
        (cloud.voices / "link.wav").symlink_to(secret)
        add_voice(cloud.voices, "picard", reference_audio="link.wav")
    elif escape == "path":
        add_voice(cloud.voices, "picard", reference_audio="../secret.wav")
    else:
        add_voice(cloud.voices, "picard", reference_audio="gone.wav")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 1
    assert calls == []
    assert "[y/N]" not in result.stdout
    assert "picard has no recording inside voices/" in result.stdout


@pytest.mark.parametrize("how", ["path-argument", "symlinked-profile"])
def test_push_refuses_a_profile_outside_the_voices_folder(cloud, how):
    """The folder is fixed; it must not follow the profile to wherever it lives."""
    outside = cloud.voices.parent / "outside"
    outside.mkdir()
    profile = add_voice(outside, "private")
    before = profile.read_text()
    name = "../outside/private"
    if how == "symlinked-profile":
        name = "private"
        (cloud.voices / "private-ref.wav").write_bytes(LOCAL_WAV)
        (cloud.voices / "private.json").symlink_to(profile)
    result, calls = cloud("push", name, status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 1
    assert calls == []
    assert "[y/N]" not in result.stdout
    assert profile.read_text() == before


def test_push_refuses_a_file_that_is_not_a_recording(cloud):
    add_voice(cloud.voices, "picard", reference_audio="notes.txt")
    (cloud.voices / "notes.txt").write_text("private notes")
    result, calls = cloud("push", "picard", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert result.returncode == 1
    assert calls == []
    assert "[y/N]" not in result.stdout


def test_push_prompt_names_the_recording(cloud):
    add_voice(cloud.voices, "picard")
    (cloud.voices / "other.wav").write_bytes(LOCAL_WAV)
    add_voice(cloud.voices, "captain", reference_audio="other.wav")
    result, _ = cloud("push", "captain", status=201, body={"voice_id": VOICE_ID}, stdin="y\n")

    assert "other.wav" in result.stdout.partition("[y/N]")[0]


@pytest.mark.parametrize("name", ["picard", "a,b", "o'brien", "semi;colon", 'quo"te', "back\\slash", "two words"])
def test_push_with_real_curl_sends_the_approved_recording(tmp_path, name):
    """A fake curl cannot show how the real one parses a filename, so this uses it."""
    received = []

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            reply = json.dumps({"voice_id": VOICE_ID}).encode()
            self.send_response(201)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    voices = tmp_path / "voices"
    voices.mkdir()
    text = 'Line one; "quoted".\nLine two, caf\u00e9.'
    profile = add_voice(voices, name, reference_text=text, family="crew", lang="fr")
    recording = LOCAL_WAV
    (voices / f"{name}-ref.wav").write_bytes(recording)
    for decoy in ("a", "semi"):
        (voices / decoy).write_bytes(b"NOT APPROVED")

    server = HTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = os.environ | {
            "HOME": str(tmp_path), "AFTERWORDS_REPO_DIR": str(tmp_path),
            "AFTERWORDS_NO_LAUNCHCTL": "1", "AFTERWORDS_API_KEY": "test-key",
            "AFTERWORDS_CLOUD_URL": f"http://127.0.0.1:{server.server_port}", "NO_PROXY": "*",
        }
        result = subprocess.run(["bash", str(AFTERWORDS), "push", name], input="y\n",
                                capture_output=True, text=True, env=env, timeout=60)
    finally:
        server.shutdown()
        server.server_close()

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(received) == 1
    headers, body = received[0]
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body)
    parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
    audio = parts.pop("ref_audio")
    assert audio.get_payload(decode=True) == recording
    assert audio.get_content_type() == "audio/wav"
    assert audio.get_filename()  # without one the API sees text, not a file
    assert {k: p.get_payload(decode=True).decode() for k, p in parts.items()} == {
        "consent": "true", "name": name, "backend": "qwen3-0.6b",
        "ref_text": text, "family": "crew", "lang": "fr",
    }
    assert json.loads(profile.read_text())["cloud_voice_id"] == VOICE_ID


def test_pull_does_not_say_ready_without_a_transcript(cloud):
    """The server skips such a voice, but still lists an older one with its name."""
    result, _ = cloud("pull", VOICE_ID, body=META | {"ref_text": None},
                      reload=(200, {"status": "ok", "reloaded": ["picard"]}))

    assert "is ready" not in result.stdout
    assert "transcript" in result.stdout
