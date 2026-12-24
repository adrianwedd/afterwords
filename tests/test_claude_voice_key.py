"""The Claude worker resolves a main conversation (no agent_type) via `claude:`."""
import re
import subprocess
from pathlib import Path

import pytest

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
