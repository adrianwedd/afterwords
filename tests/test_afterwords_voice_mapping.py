"""Mapping semantics of the canonical voice resolver.

These used to exercise a copy-pasted awk snippet, which is exactly how the
surfaces drifted apart. The rules now live once, in repo-root
``voice_resolution.py``; this file tests that implementation directly.
"""
from __future__ import annotations

import textwrap

import pytest

import voice_resolution as vr


def _project(tmp_path, content: str):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".afterwords").write_text(textwrap.dedent(content).lstrip(), encoding="utf-8")
    return project


def resolve_voice(tmp_path, content, agent="", *, profile=None):
    project = _project(tmp_path, content)
    return vr.resolve(profile=profile or agent or "hermes",
                      project_dir=str(project),
                      global_file=tmp_path / "absent")["voice"]


def test_mapping_supports_default_without_space(tmp_path):
    assert resolve_voice(tmp_path, "default:data\n") == "data"


def test_mapping_supports_default_with_space(tmp_path):
    assert resolve_voice(tmp_path, "default: seven-of-nine\n") == "seven-of-nine"


def test_mapping_prefers_exact_agent_over_default(tmp_path):
    assert resolve_voice(tmp_path, "default: seven-of-nine\ncodex: spock\n", "codex") == "spock"


def test_mapping_supports_compound_agent_keys(tmp_path):
    content = "default: seven-of-nine\nfeature-dev:code-reviewer: spock\n"
    assert resolve_voice(tmp_path, content, "feature-dev:code-reviewer") == "spock"


def test_mapping_supports_compound_agent_keys_without_space(tmp_path):
    content = "default:seven-of-nine\nfeature-dev:code-reviewer:spock\n"
    assert resolve_voice(tmp_path, content, "feature-dev:code-reviewer") == "spock"


def test_simple_voice_file_still_works(tmp_path):
    assert resolve_voice(tmp_path, "galadriel\n") == "galadriel"


def test_comments_and_blank_lines_are_ignored(tmp_path):
    content = "# a comment\n\n  default:   data  \n"
    assert resolve_voice(tmp_path, content) == "data"


def test_no_match_without_default_is_unresolved(tmp_path):
    assert resolve_voice(tmp_path, "hermes: seven-of-nine\n", "vixen") == ""


# ---------------------------------------------------------------------------
# Identity: runtime profile vs organisational agent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("profile,agent", [
    ("", "hermes"),
    ("default", "hermes"),
    ("hermes", "hermes"),
    ("vixen", "vixen"),
    ("ffai-bill-potts", "bill-potts"),
    ("ffai-site-and-social-operator", "site-and-social-operator"),
])
def test_agent_identity_derivation(profile, agent):
    assert vr.agent_identity(profile) == agent


def test_named_agent_uses_bare_slug_from_project(tmp_path):
    project = _project(tmp_path, "default: the-doctor\nbill-potts: bill-potts\n")
    record = vr.resolve(profile="ffai-bill-potts", project_dir=str(project),
                        global_file=tmp_path / "absent")
    assert (record["profile"], record["agent"], record["voice"]) == (
        "ffai-bill-potts", "bill-potts", "bill-potts")
    assert record["source"] == "project"


def test_named_agent_never_borrows_the_global_default(tmp_path):
    """The exact defect: FFAI agents all speaking as galadriel."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".afterwords").write_text("default: galadriel\nhermes: seven-of-nine\n")
    record = vr.resolve(profile="ffai-k9", project_dir="",
                        global_file=home / ".afterwords")
    assert record["voice"] == ""
    assert record["source"] == "unresolved"
    assert record["silent"] is False
    assert "galadriel" not in record["reason"]


def test_named_agent_resolves_from_profile_config_without_any_project(tmp_path):
    """Authoritative casting must not depend on session metadata or cwd."""
    config = tmp_path / "config.yaml"
    config.write_text(textwrap.dedent("""
        tts:
          provider: afterwords
          providers:
            afterwords:
              type: command
              command: bash x {input_path} {output_path} {voice}
              voice: romana
        voice:
          record_key: ctrl+b
    """).lstrip())
    record = vr.resolve(profile="ffai-romana", project_dir="",
                        config_path=config, global_file=tmp_path / "absent")
    assert (record["voice"], record["source"]) == ("romana", "profile")


def test_project_mapping_beats_profile_config(tmp_path):
    project = _project(tmp_path, "romana: river-song\n")
    record = vr.resolve(profile="ffai-romana", project_dir=str(project),
                        profile_voice="romana", global_file=tmp_path / "absent")
    assert (record["voice"], record["source"]) == ("river-song", "project")


def test_profile_config_voice_parser_ignores_other_voice_keys(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(textwrap.dedent("""
        voice:
          record_key: ctrl+b
        tts:
          elevenlabs:
            voice: alloy
          providers:
            afterwords:
              voice: k9
              timeout: 300
        stt:
          local:
            model: base
    """).lstrip())
    assert vr.profile_config_voice(config) == "k9"


# ---------------------------------------------------------------------------
# voice: none is a declaration
# ---------------------------------------------------------------------------

def test_voice_none_is_silent_not_a_fallback(tmp_path):
    project = _project(tmp_path, "default: the-doctor\nsite-and-social-operator: none\n")
    record = vr.resolve(profile="ffai-site-and-social-operator", project_dir=str(project),
                        global_file=tmp_path / "absent")
    assert record["voice"] == "none"
    assert record["silent"] is True


def test_voice_none_from_profile_config_is_silent(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("tts:\n  providers:\n    afterwords:\n      voice: none\n")
    record = vr.resolve(profile="ffai-site-and-social-operator", project_dir="",
                        config_path=config, global_file=tmp_path / "absent")
    assert record["silent"] is True
