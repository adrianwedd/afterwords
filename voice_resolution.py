"""Canonical agent/voice resolution shared by every Afterwords synthesis surface.

One implementation. The CLI shell hook, the Hermes gateway hook and any other
consumer must call this rather than re-deriving the precedence in bash/py:

    project .afterwords (agent key) -> profile config voice -> global ~/.afterwords
    (agent key) -> [non-FFAI only] global `default:` -> unresolved

Two identity rules make the result independent of harness, delegation path and
working directory:

* Runtime vs organisational identity.  A named FFAI agent runs as the Hermes
  profile ``ffai-<slug>``; the organisational agent (the key the project roster
  and the persona declarations use) is the bare ``<slug>``.  ``agent_identity``
  derives the organisational key and never mutates the runtime profile name.
* Fail closed for named agents.  An ``ffai-*`` profile that matches nothing is
  UNRESOLVED — it must not borrow the global file's ``default:`` (that is how
  every FFAI agent once spoke as ``galadriel``/``the-doctor``).  Callers treat
  unresolved as silence plus a diagnostic.

``voice: none`` is a declaration, not a missing value: it resolves to
``silent=True`` and every caller must synthesise nothing for it.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

VOICE_NONE = "none"
NAMED_AGENT_PREFIX = "ffai-"
_SIMPLE_KEY = ""  # sentinel for a single-voice .afterwords file


def agent_identity(profile: str) -> str:
    """Organisational agent key for a runtime profile name."""
    profile = (profile or "").strip()
    if profile in ("", "default"):
        return "hermes"
    if profile.startswith(NAMED_AGENT_PREFIX):
        return profile[len(NAMED_AGENT_PREFIX):]
    return profile


def _is_named_agent(profile: str) -> bool:
    return (profile or "").strip().startswith(NAMED_AGENT_PREFIX)


def read_afterwords(path: Path | str) -> dict[str, str] | None:
    """Parse an ``.afterwords`` file into a key->voice map.

    Mapping mode (any ``key: value`` line) is returned as-is; a file that holds
    only a bare voice name is returned under the ``""`` sentinel.  Returns None
    when the file is absent or has no entries.
    """
    candidate = Path(path).expanduser()
    if not candidate.is_file():
        return None
    try:
        text = candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    mapping: dict[str, str] = {}
    simple: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.rpartition(":")
        if sep and key.strip():
            mapping[key.strip()] = value.strip()
        else:
            simple.append(stripped)
    if mapping:
        return mapping
    return {_SIMPLE_KEY: simple[0]} if simple else {}


def profile_config_voice(config_path: Path | str | None) -> str:
    """Voice declared by ``tts.providers.afterwords.voice`` in a Hermes profile.

    A dependency-free slice of YAML: find the ``afterwords:`` mapping and read
    its ``voice:`` child before the block dedents.  Empty string when absent.
    """
    if not config_path:
        return ""
    candidate = Path(config_path).expanduser()
    if not candidate.is_file():
        return ""
    try:
        lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    block_indent: int | None = None
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if block_indent is None:
            if stripped == "afterwords:":
                block_indent = indent
            continue
        if indent <= block_indent:
            break
        if stripped.startswith("voice:"):
            return stripped.split(":", 1)[1].strip().strip("'\"")
    return ""


def resolve(*, profile: str = "", project_dir: str = "", profile_voice: str = "",
            config_path: Path | str | None = None,
            global_file: Path | str | None = None) -> dict:
    """Resolve the voice for one synthesis request.

    Returns ``{profile, agent, voice, source, silent, reason}``.  ``profile`` is
    the untouched runtime identity; ``agent`` is the organisational identity.
    """
    runtime = (profile or "").strip() or "default"
    agent = agent_identity(runtime)
    named = _is_named_agent(runtime)
    result = {"profile": runtime, "agent": agent, "voice": "", "source": "unresolved",
              "silent": False, "reason": ""}

    def finish(voice: str, source: str, reason: str = "") -> dict:
        voice = (voice or "").strip()
        result.update(voice=voice, source=source, reason=reason,
                      silent=voice.lower() == VOICE_NONE)
        return result

    if project_dir:
        project_map = read_afterwords(Path(project_dir) / ".afterwords")
        if project_map:
            if agent in project_map:
                return finish(project_map[agent], "project", f"{project_dir}/.afterwords:{agent}")
            if _SIMPLE_KEY in project_map:
                return finish(project_map[_SIMPLE_KEY], "project-simple",
                              f"{project_dir}/.afterwords (single voice)")
            if not named and "default" in project_map:
                return finish(project_map["default"], "project-default",
                              f"{project_dir}/.afterwords:default")

    voice = (profile_voice or "").strip()
    source = "profile"
    if not voice and config_path:
        voice = profile_config_voice(config_path)
    if voice:
        return finish(voice, source, f"tts.providers.afterwords.voice in {config_path or 'profile config'}")

    global_map = read_afterwords(global_file or (Path.home() / ".afterwords"))
    if global_map:
        if agent in global_map:
            return finish(global_map[agent], "global", f"~/.afterwords:{agent}")
        if not named and _SIMPLE_KEY in global_map:
            return finish(global_map[_SIMPLE_KEY], "global-simple", "~/.afterwords (single voice)")
        if not named and "default" in global_map:
            return finish(global_map["default"], "global-default", "~/.afterwords:default")

    if named:
        return finish("", "unresolved",
                      f"named agent {runtime!r}: no project mapping, no profile voice, "
                      f"and the global default is not a legitimate substitute")
    return finish("", "unresolved", "no voice declared")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve the Afterwords voice for a synthesis request.")
    parser.add_argument("--profile", default="", help="runtime Hermes profile name")
    parser.add_argument("--project", default="", help="session project directory")
    parser.add_argument("--config", default="", help="profile config.yaml (tts.providers.afterwords.voice)")
    parser.add_argument("--voice", default="", help="explicit voice (highest-precedence profile value)")
    parser.add_argument("--global-file", default="", help="override ~/.afterwords")
    parser.add_argument("--json", action="store_true", help="emit the full resolution record")
    parser.add_argument("--explain", action="store_true", help="human summary on stderr")
    args = parser.parse_args(argv)

    result = resolve(profile=args.profile, project_dir=args.project,
                     profile_voice=args.voice,
                     config_path=args.config or None,
                     global_file=args.global_file or None)
    if args.explain:
        print(f"profile={result['profile']} agent={result['agent']} "
              f"voice={result['voice'] or '-'} source={result['source']} "
              f"silent={result['silent']} ({result['reason']})", file=sys.stderr)
    if args.json:
        print(json.dumps(result))
    else:
        print(result["voice"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
