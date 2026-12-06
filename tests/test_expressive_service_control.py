"""The expressive fleet is explicit, on-demand, and separate from production."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load():
    path = ROOT / "scripts/expressive-services.py"
    spec = importlib.util.spec_from_file_location("expressive_services", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_plist(root, name, *, persistent=False):
    root.mkdir(parents=True, exist_ok=True)
    data = {
        "Label": f"net.afterwords.expressive.{name}",
        "RunAtLoad": persistent,
        "KeepAlive": persistent,
        "ProgramArguments": ["/usr/bin/true"],
    }
    (root / f"net.afterwords.expressive.{name}.plist").write_bytes(
        __import__("plistlib").dumps(data))


def test_start_local_never_implies_m5(monkeypatch, tmp_path):
    module = load()
    for name in ("sidecar", "api", "m5"):
        write_plist(tmp_path, name)
    monkeypatch.setenv("AFTERWORDS_LAUNCH_AGENTS", str(tmp_path))
    calls = []
    monkeypatch.setattr(module, "loaded", lambda name: False)
    monkeypatch.setattr(module, "launchctl", lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(module, "wait_healthy", lambda name, seconds: {"status": "ok"})
    module.start(module.LOCAL)
    command_text = json.dumps(calls)
    assert "expressive.sidecar" in command_text
    assert "expressive.api" in command_text
    assert "expressive.m5" not in command_text
    assert "com.afterwords.tts-server" not in command_text


def test_persistent_definition_is_refused(monkeypatch, tmp_path):
    module = load()
    write_plist(tmp_path, "api", persistent=True)
    monkeypatch.setenv("AFTERWORDS_LAUNCH_AGENTS", str(tmp_path))
    with pytest.raises(RuntimeError, match="refusing persistent"):
        module.validate_plist("api")


def test_failed_start_rolls_back_only_jobs_started_here(monkeypatch, tmp_path):
    module = load()
    for name in ("sidecar", "api"):
        write_plist(tmp_path, name)
    monkeypatch.setenv("AFTERWORDS_LAUNCH_AGENTS", str(tmp_path))
    calls = []
    monkeypatch.setattr(module, "loaded", lambda name: False)
    monkeypatch.setattr(
        module,
        "launchctl",
        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
    )

    def fail_api(name, seconds):
        if name == "api":
            raise RuntimeError("api failed")
        return {"status": "ok"}

    monkeypatch.setattr(module, "wait_healthy", fail_api)
    with pytest.raises(RuntimeError, match="api failed"):
        module.start(module.LOCAL)
    bootouts = [call[-1] for call in calls if call[0] == "bootout"]
    assert bootouts == [
        f"{module.domain()}/net.afterwords.expressive.api",
        f"{module.domain()}/net.afterwords.expressive.sidecar",
    ]


def test_failed_start_preserves_preexisting_service(monkeypatch, tmp_path):
    module = load()
    for name in ("sidecar", "api"):
        write_plist(tmp_path, name)
    monkeypatch.setenv("AFTERWORDS_LAUNCH_AGENTS", str(tmp_path))
    calls = []
    monkeypatch.setattr(module, "loaded", lambda name: name == "sidecar")
    monkeypatch.setattr(
        module,
        "launchctl",
        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        module,
        "wait_healthy",
        lambda name, seconds: (_ for _ in ()).throw(RuntimeError("api failed"))
        if name == "api" else {"status": "ok"},
    )
    with pytest.raises(RuntimeError, match="api failed"):
        module.start(module.LOCAL)
    bootouts = [call[-1] for call in calls if call[0] == "bootout"]
    assert bootouts == [f"{module.domain()}/net.afterwords.expressive.api"]


def test_stop_is_idempotent_and_orders_tunnel_first(monkeypatch):
    module = load()
    calls = []
    monkeypatch.setattr(module, "loaded", lambda name: name != "api")
    monkeypatch.setattr(module, "launchctl", lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    module.stop(module.ALL)
    assert calls[0][-1].endswith("expressive.m5")
    assert calls[-1][-1].endswith("expressive.sidecar")


def test_status_distinguishes_idle_sidecar_from_failure(monkeypatch, capsys):
    module = load()
    monkeypatch.setattr(module, "loaded", lambda name: name in ("sidecar", "api"))
    monkeypatch.setattr(module, "health", lambda name: (
        {"service": "afterwords-expressive", "pending": 0, "worker_alive": False}
        if name == "sidecar" else {"status": "ok", "voices": ["one"]}
    ))
    assert module.status() == 0
    output = capsys.readouterr().out
    assert "sidecar: running pending=0 worker_alive=False" in output
    assert "m5: stopped" in output
