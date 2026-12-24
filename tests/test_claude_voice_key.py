"""`claude:` and `opencode:` keys in `.afterwords`.

The managed runtime (session hook -> queue -> shared worker -> voice_resolution.py)
is the supported path and is covered first. The legacy shell worker that setup.sh
still installs to ~/.claude/hooks/tts-worker.sh is covered after it, because an
install that has not moved to the managed runtime still routes Claude through it.
"""
import re
import subprocess
from pathlib import Path

import pytest

import voice_resolution as vr
from claude_session_hook import event

SETUP = Path(__file__).resolve().parent.parent / "setup.sh"


def _lookup(tmp_path, content: str, agent: str) -> str:
    match = re.search(r"VOICE=\$\(awk -v agent=.*?' \"\$AW_FILE\" 2>/dev/null\)", SETUP.read_text(), re.S)
    assert match, "voice lookup not found in the worker that setup.sh installs"
    config = tmp_path / ".afterwords"
    config.write_text(content, encoding="utf-8")
    script = f'AGENT="$1"; AW_FILE="$2"\n{match.group(0)}\nprintf %s "$VOICE"\n'
    return subprocess.run(["bash", "-c", script, "bash", agent, str(config)],
                          capture_output=True, text=True, check=True).stdout


@pytest.mark.parametrize("content, agent, expected", [
    ("default: data\nclaude: holly\n", "", "holly"),
    ("claude: holly\ndefault: data\n", "", "holly"),
    ("default: data\ncodex: spock\n", "", "data"),
    ("default: data\nclaude: holly\nfeature-dev:code-reviewer: spock\n", "feature-dev:code-reviewer", "spock"),
    ("default: data\nclaude: holly\n", "opencode", "data"),
    ("# cast: a note with a colon\ndefault: data\nopencode: bender\n", "opencode", "bender"),
])
def test_worker_voice_lookup(tmp_path, content, agent, expected):
    assert _lookup(tmp_path, content, agent) == expected


MAPPING = "default: data\nclaude: holly\nopencode: lister\nfeature-dev:code-reviewer: spock\nsilent-role: none\n"


def _managed(tmp_path, agent: str) -> dict:
    (tmp_path / ".afterwords").write_text(MAPPING, encoding="utf-8")
    return vr.resolve(profile=agent, project_dir=str(tmp_path), global_file=tmp_path / "absent")


def _claude_voice_agent(tmp_path, **extra) -> str:
    path = tmp_path / "session.jsonl"
    path.write_text('{"type": "assistant", "uuid": "a-1", "message": {"content": "Done."}}\n')
    payload = {"hook_event_name": "Stop", "session_id": "s-1", "transcript_path": str(path),
               "cwd": str(tmp_path), "last_assistant_message": "Done.", **extra}
    return event(payload)["voice_agent"]


def test_managed_main_claude_conversation_uses_the_claude_key(tmp_path):
    agent = _claude_voice_agent(tmp_path)
    assert agent == "claude"
    result = _managed(tmp_path, agent)
    assert (result["voice"], result["source"]) == ("holly", "project")


def test_managed_claude_subagent_keeps_its_own_key(tmp_path):
    agent = _claude_voice_agent(tmp_path, agent_type="feature-dev:code-reviewer")
    assert _managed(tmp_path, agent)["voice"] == "spock"


def test_managed_opencode_uses_the_opencode_key(tmp_path):
    result = _managed(tmp_path, "opencode")
    assert (result["voice"], result["source"]) == ("lister", "project")


def test_managed_unmapped_agent_falls_back_to_default(tmp_path):
    result = _managed(tmp_path, "gemini")
    assert (result["voice"], result["source"]) == ("data", "project-default")


def test_managed_none_is_silence(tmp_path):
    assert _managed(tmp_path, "silent-role")["silent"] is True
