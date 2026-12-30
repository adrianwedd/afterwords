"""Native ownership is task local; the actual consumer honours mute and leases."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor

import pytest

from scripts.hermes_runtime import installed_runtime

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('afterwords_native', REPO/'hermes/afterwords_native.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


INSTALLED = Path.home()/'.hermes/hermes-agent'


def _manifest(variant):
    suffix = '' if variant == 'm5' else '-' + variant
    return json.loads((REPO/f'hermes/patches/native-command-playback{suffix}.json').read_text())


def _reviewed_source(tmp_path):
    """Stage only reviewed consumer blobs, leaving the host checkout untouched."""
    installed = INSTALLED
    if not installed.is_dir():
        pytest.skip('installed Hermes checkout unavailable')
    # Prefer a supported installation, including any local edits the real
    # verifier must reject. Otherwise use the local object store, offline.
    head = subprocess.run(['git', '-C', str(installed), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True).stdout.strip()
    manifests = [_manifest(v) for v in ('d8778557', 'studio', 'm5')]
    if any(head == m['installed_base'] for m in manifests):
        return installed
    git = ['git', '-C', str(installed)]
    env = {**os.environ, 'GIT_NO_LAZY_FETCH': '1'}
    for manifest in manifests:
        rev = manifest['installed_base']
        if subprocess.run([*git, 'cat-file', '-e', rev], env=env, capture_output=True).returncode:
            continue
        root = tmp_path/'reviewed'
        for rel in manifest['files']:
            target = root/rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output([*git, 'show', f'{rev}:{rel}'], env=env))
        (root/'preparation.json').write_text(json.dumps(manifest))
        return root
    pytest.skip(f'unsupported Hermes {head} and no reviewed revision available locally')


def test_ownership_does_not_leak_between_callers():
    def check(native):
        if native:
            return bridge.native_synthesis(bridge.command_environment)
        return bridge.command_environment()
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(check, [True, False]*20))
    for native, row in zip([True, False]*20, rows):
        assert row == ({'AFTERWORDS_TTS_CALLER': 'native', 'HERMES_SESSION_PLATFORM': 'cli',
                        'HERMES_SESSION_SOURCE': 'cli'} if native else {})
    assert bridge.command_environment() == {}


def test_native_command_exports_task_local_session_identity(monkeypatch):
    gateway = types.ModuleType('gateway')
    session_context = types.ModuleType('gateway.session_context')
    session_context.get_session_env = lambda name, default='': (
        'session-exact' if name == 'HERMES_SESSION_ID' else default)
    agent = types.ModuleType('agent')
    runtime_cwd = types.ModuleType('agent.runtime_cwd')
    runtime_cwd.scoped_session_cwd = lambda: '/project/exact'
    monkeypatch.setitem(sys.modules, 'gateway', gateway)
    monkeypatch.setitem(sys.modules, 'gateway.session_context', session_context)
    monkeypatch.setitem(sys.modules, 'agent', agent)
    monkeypatch.setitem(sys.modules, 'agent.runtime_cwd', runtime_cwd)

    row = bridge.native_synthesis(bridge.command_environment)
    assert row['AFTERWORDS_SESSION_ID'] == 'session-exact'
    assert row['AFTERWORDS_PROJECT_DIR'] == '/project/exact'
    assert row['AFTERWORDS_TTS_CALLER'] == 'native'


def test_concurrent_task_local_identities_route_through_wrapper_without_bleed(tmp_path, monkeypatch):
    """Exercise ContextVar identity -> bridge env -> project voice wrapper concurrently."""
    session_var = ContextVar("test_hermes_session", default="")
    cwd_var = ContextVar("test_hermes_cwd", default="")
    gateway = types.ModuleType("gateway")
    session_context = types.ModuleType("gateway.session_context")
    session_context.get_session_env = lambda name, default="": (
        session_var.get() if name == "HERMES_SESSION_ID" else default
    )
    agent = types.ModuleType("agent")
    runtime_cwd = types.ModuleType("agent.runtime_cwd")
    runtime_cwd.scoped_session_cwd = cwd_var.get
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.session_context", session_context)
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.runtime_cwd", runtime_cwd)

    first = tmp_path / "first"
    second = tmp_path / "second"
    gateway_cwd = tmp_path / "gateway"
    for path, voice in ((first, "worf"), (second, "galadriel"), (gateway_cwd, "wrong")):
        path.mkdir()
        (path / ".afterwords").write_text(f"hermes: {voice}\n")
    wrapper = REPO / "scripts" / "afterwords-project-voice.sh"
    barrier = threading.Barrier(2)

    def resolve(session_id, project):
        session_token = session_var.set(session_id)
        cwd_token = cwd_var.set(str(project))
        try:
            barrier.wait(timeout=5)
            exported = bridge.native_synthesis(bridge.command_environment)
            result = subprocess.run(
                ["bash", str(wrapper), "--print"],
                cwd=gateway_cwd,
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": str(tmp_path),
                    "HERMES_HOME": str(tmp_path / ".hermes"),
                    **exported,
                },
                capture_output=True,
                text=True,
                check=True,
            )
            return exported, result.stdout.strip()
        finally:
            cwd_var.reset(cwd_token)
            session_var.reset(session_token)

    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(lambda args: resolve(*args), [
            ("session-first", first), ("session-second", second),
        ]))

    assert rows[0][0]["AFTERWORDS_SESSION_ID"] == "session-first"
    assert rows[1][0]["AFTERWORDS_SESSION_ID"] == "session-second"
    assert [row[1] for row in rows] == ["worf", "galadriel"]


def test_consumer_releases_lease_on_playback_error(tmp_path):
    lock, pid = tmp_path/'play.lock', tmp_path/'play.pid'
    def fail(path):
        assert lock.is_dir() and pid.read_text().split()[0] == str(os.getpid())
        raise RuntimeError('captured consumer failure')
    with pytest.raises(RuntimeError):
        bridge.native_playback(fail, 'artifact.wav', mute=tmp_path/'mute', lock=lock, pid=pid)
    assert not lock.exists() and not pid.exists()


def test_old_native_owner_never_releases_same_pid_replacement(tmp_path):
    """A long-lived gateway can replace a lease without changing its PID."""
    lock, pid = tmp_path/'play.lock', tmp_path/'play.pid'

    def replace(_path):
        old_record = pid.read_text()
        pid.unlink()
        lock.rmdir()
        lock.mkdir()
        replacement = f'{os.getpid()} replacement-owner-token'
        pid.write_text(replacement)
        assert replacement != old_record
        return True

    assert bridge.native_playback(
        replace, 'artifact.wav', mute=tmp_path/'mute', lock=lock, pid=pid)
    assert lock.is_dir()
    assert pid.read_text() == f'{os.getpid()} replacement-owner-token'


def test_playback_verifier_refuses_self_authored_manifest(tmp_path):
    staged = tmp_path/'staged'
    staged.mkdir()
    (staged/'preparation.json').write_text(json.dumps({
        'installed_base': 'not-a-real-commit',
        'revision': 999,
        'files': {},
        'helper': {'path': 'afterwords_native.py', 'sha256': '0'*64},
    }))
    (staged/'afterwords_native.py').write_text('forged')
    result = subprocess.run([
        sys.executable, str(REPO/'scripts/verify-hermes-playback-invariants.py'),
        '--hermes-root', str(tmp_path), '--staged', str(staged),
        '--out', str(tmp_path/'receipt'),
    ], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert 'does not exactly match one canonical manifest' in result.stderr
    assert not (tmp_path/'receipt').exists()


@pytest.mark.parametrize('mode', ['audible', 'muted', 'occupied', 'cancel', 'mute_wait'])
def test_staged_installed_sentence_consumer(tmp_path, mode):
    root = _reviewed_source(tmp_path)
    runtime = installed_runtime(INSTALLED)
    if not runtime:
        pytest.skip('installed Hermes runtime unavailable')
    py, sp = runtime
    staged = tmp_path/'staged'
    subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                    '--hermes-root', str(root), '--out', str(staged)], check=True, capture_output=True)
    driver = tmp_path/'driver.py'
    driver.write_text(r'''
import importlib.util, json, os, sys, threading
from pathlib import Path
from types import SimpleNamespace
root, sp, staged, directory, mode = sys.argv[1:]
sys.path[:0] = [staged, root, sp]
import afterwords_native as bridge
modern = (Path(staged)/'speech/command_provider.py').is_file()
if modern:
    from speech.voice import mode as voice_mode
    provider_name = 'speech.command_provider'
    provider_path = Path(staged)/'speech/command_provider.py'
    speaker_name = 'speech.synthesis.speaker'
    speaker_path = Path(staged)/'speech/synthesis/speaker.py'
else:
    from tools import voice_mode
    provider_name = 'tools.tts_command_provider'
    provider_path = Path(staged)/'tools/tts_command_provider.py'
    speaker_name = 'tools.tts_tool_speaker'
    speaker_path = Path(staged)/'tools/tts_tool_speaker.py'
spec = importlib.util.spec_from_file_location(provider_name, provider_path)
provider = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provider)
spec = importlib.util.spec_from_file_location(speaker_name, speaker_path)
speaker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(speaker)
directory = Path(directory)
lock, pid, mute = directory/'lock', directory/'pid', directory/'mute'
os.environ.update(AFTERWORDS_PLAY_LOCK=str(lock), AFTERWORDS_PLAY_PID=str(pid), AFTERWORDS_MUTE_FILE=str(mute))
if mode == 'muted': mute.touch()
if mode in ('occupied', 'cancel', 'mute_wait'):
    lock.mkdir(); pid.write_text(str(os.getpid()))
plays=[]; calls=[]
def tool(**kwargs):
    calls.append(bridge.command_environment())
    result=provider.run_command_provider('printf \'%s:%s\' \"$AFTERWORDS_TTS_CALLER\" \"$HERMES_SESSION_SOURCE\"', timeout=5)
    assert result.returncode==0 and result.stdout=='native:cli', result.stderr
    path=Path(kwargs['output_path']); path.write_text(kwargs['text'])
    return json.dumps({'success':True, 'file_path':str(path)})
def play(path):
    assert lock.is_dir() and pid.read_text().split()[0]==str(os.getpid())
    plays.append(Path(path).read_bytes().decode())
    return True
speaker._origin=lambda:SimpleNamespace(text_to_speech_tool=tool)
voice_mode.play_audio_file=play
stop = threading.Event()
# Advance the lease clock past the old deadline while a live owner holds it.
# Trigger release, mute or cancellation only after a second contention poll.
polls = []
def wait(seconds):
    polls.append(seconds)
    if len(polls) == 2:
        assert not plays
        if mode == 'occupied':
            pid.unlink()
            lock.rmdir()
        elif mode == 'cancel':
            stop.set()
        elif mode == 'mute_wait':
            mute.touch()
    assert len(polls) <= 3
bridge.time = SimpleNamespace(monotonic=lambda: 61 * len(polls), sleep=wait)
pipeline=speaker._SyncSentencePipeline(stop, **({"failed": speaker._FailureNotice(None)} if hasattr(speaker, "_FailureNotice") else {}))
sentences=['First captured sentence.', 'Second captured sentence.']
for sentence in sentences:
    pipeline.speak(sentence)
pipeline.close()
assert all(row.get('AFTERWORDS_TTS_CALLER')=='native' for row in calls)
assert len(calls) in ((1, 2) if mode == 'cancel' else (2,))
assert plays == (sentences if mode in ('audible', 'occupied') else [])
assert bridge.command_environment()=={}
assert lock.exists()==pid.exists()==(mode in ('cancel', 'mute_wait'))
if mode in ('cancel', 'mute_wait'):
    assert pid.read_text() == str(os.getpid())
print(json.dumps({'mode':mode,'syntheses':len(calls),'playback_calls':len(plays),'external_messages_sent':0}))
''')
    result = subprocess.run([str(py), '-I', str(driver), str(INSTALLED), str(sp), str(staged), str(tmp_path), mode],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1])['playback_calls'] == (2 if mode in ('audible','occupied') else 0)


@pytest.mark.parametrize('variant', ['m5', 'studio', 'd8778557'])
def test_preparation_refuses_source_drift_without_creating_output(tmp_path, variant):
    root = tmp_path/'hermes'
    manifest = _manifest(variant)
    for rel in manifest['files']:
        source = root/rel
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text('# unrelated or concurrently changed source\n')
    output = tmp_path/'staged'
    result = subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                             '--variant', variant, '--hermes-root', str(root), '--out', str(output)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2
    assert 'installed source changed' in result.stderr
    assert not output.exists()
    assert all((root/rel).read_text() == '# unrelated or concurrently changed source\n'
               for rel in manifest['files'])


@pytest.mark.parametrize('pid_file', [False, True])
def test_empty_stale_lease_is_recovered_after_recheck(tmp_path, pid_file):
    lock, pid = tmp_path/'lock', tmp_path/'pid'
    lock.mkdir()
    stale = time.time() - 10
    os.utime(lock, (stale, stale))
    if pid_file:
        pid.touch()
    calls = []
    bridge.native_playback(calls.append, 'speech', mute=tmp_path/'mute', lock=lock, pid=pid, timeout=.2)
    assert calls == ['speech']
    assert not lock.exists() and not pid.exists()


def test_fresh_empty_lease_is_not_reaped_during_pid_publication_window(tmp_path):
    lock, pid = tmp_path/'lock', tmp_path/'pid'
    lock.mkdir()
    calls = []
    bridge.native_playback(calls.append, 'speech', mute=tmp_path/'mute', lock=lock, pid=pid, timeout=.1)
    assert calls == []
    assert lock.exists() and not pid.exists()


def test_owner_publishing_pid_during_recheck_is_preserved(tmp_path, monkeypatch):
    lock, pid = tmp_path/'lock', tmp_path/'pid'
    lock.mkdir()
    monkeypatch.setattr(bridge.time, 'sleep', lambda seconds: pid.write_text(str(os.getpid())))
    calls = []
    bridge.native_playback(calls.append, 'speech', mute=tmp_path/'mute', lock=lock, pid=pid, timeout=0)
    assert not calls
    assert lock.exists() and pid.read_text() == str(os.getpid())

def _stage_sandbox(tmp_path, staged):
    """Shadow only the four patched consumers, keep every sibling module beside them.

    A staged tree has no ``__init__.py``, so a bare ``sys.path`` entry loses to the real package.
    Mirror each package as symlinks to the installed tree and replace just the staged files.
    """
    sandbox = tmp_path/'sandbox'
    manifest = json.loads((staged/'preparation.json').read_text())
    patched = set(manifest['files'])
    packages = {Path(rel).parts[0] for rel in patched}
    for package in packages:
        for child in (INSTALLED/package).rglob('*'):
            if '__pycache__' in child.parts:
                continue
            relative = child.relative_to(INSTALLED)
            target = sandbox/relative
            if child.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            elif relative.as_posix() in patched:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((staged/relative).read_bytes())
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(child)
    for rel in patched:
        assert (sandbox/rel).read_bytes() == (staged/rel).read_bytes()
    return sandbox


# --- bridge absence and incompleteness must fail before any audio work -------------------

GUARD_DRIVER = r"""
import json, sys
root, staged, sp, mode, lock = sys.argv[1:6]
sys.path[:0] = [staged, root, sp]
import hermes_cli.voice as voice
calls = {'synth': 0, 'play': 0}
def synth(**kwargs):
    calls['synth'] += 1
    return json.dumps({'success': True, 'file_path': kwargs['output_path']})
def play(path):
    calls['play'] += 1
    return True
voice.text_to_speech_tool = synth
voice.play_audio_file = play
if mode == 'absent':
    sys.modules['afterwords_native'] = None
else:
    import types
    sys.modules['afterwords_native'] = types.SimpleNamespace(native_synthesis=lambda *a, **k: None)
try:
    voice._speak_whole_file('Bridge probe.')
except RuntimeError as exc:
    calls['error'] = str(exc)
else:
    calls['error'] = None
calls['lock'] = __import__('pathlib').Path(lock).exists()
print(json.dumps(calls))
"""


def _guard_probe(tmp_path, mode):
    root = _reviewed_source(tmp_path)
    runtime = installed_runtime(INSTALLED)
    if not runtime:
        pytest.skip('installed Hermes runtime unavailable')
    py, sp = runtime
    staged = tmp_path/'staged'
    subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                    '--hermes-root', str(root), '--out', str(staged)], check=True, capture_output=True)
    sandbox = _stage_sandbox(tmp_path, staged)
    driver = tmp_path/'guard.py'
    driver.write_text(GUARD_DRIVER)
    lock = tmp_path/'lock'
    result = subprocess.run([str(py), '-I', str(driver), str(INSTALLED), str(sandbox), str(sp), mode, str(lock)],
                            capture_output=True, text=True, timeout=60,
                            env={**__import__('os').environ, 'AFTERWORDS_PLAY_LOCK': str(lock),
                                 'AFTERWORDS_PLAY_PID': str(tmp_path/'pid')})
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def test_absent_bridge_fails_before_synthesis_or_playback(tmp_path):
    """A missing shim must stop the consumer before it synthesises or plays anything."""
    row = _guard_probe(tmp_path, 'absent')
    assert row['error'] and 'afterwords_native is not importable' in row['error']
    assert row['error'].count('prepare-hermes-native.py') == 1
    assert row['synth'] == 0 and row['play'] == 0 and row['lock'] is False


def test_incomplete_bridge_fails_before_playback(tmp_path):
    """A shim that lost native_playback is a changed dependency, not a degraded one."""
    row = _guard_probe(tmp_path, 'incomplete')
    assert row['error'] and 'afterwords_native is missing' in row['error']
    assert 'native_playback' in row['error'] and 'command_environment' in row['error']
    assert row['synth'] == 0 and row['play'] == 0 and row['lock'] is False


SENTENCE_GUARD_DRIVER = r"""
import json, sys, threading
from pathlib import Path
from types import SimpleNamespace
root, staged, sp = sys.argv[1:4]
sys.path[:0] = [staged, root, sp]
import types
sys.modules['afterwords_native'] = None
try:
    from speech.synthesis import speaker
    from speech.voice import mode as voice_mode
except ImportError:
    from tools import tts_tool_speaker as speaker
    from tools import voice_mode
calls = {'synth': 0, 'play': 0}
def tool(**kwargs):
    calls['synth'] += 1
    return json.dumps({'success': True, 'file_path': kwargs['output_path']})
speaker._origin = lambda: SimpleNamespace(text_to_speech_tool=tool)
def play(path):
    calls['play'] += 1
    return True
voice_mode.play_audio_file = play
pipeline = speaker._SyncSentencePipeline(threading.Event(), **({"failed": speaker._FailureNotice(None)} if hasattr(speaker, "_FailureNotice") else {}))
pipeline.speak('Sentence without a bridge.')
pipeline.close()
print(json.dumps(calls))
"""


def test_sentence_pipeline_never_plays_without_the_bridge(tmp_path):
    """The pipeline swallows into a log line upstream; the invariant is that it must not play."""
    root = _reviewed_source(tmp_path)
    runtime = installed_runtime(INSTALLED)
    if not runtime:
        pytest.skip('installed Hermes runtime unavailable')
    py, sp = runtime
    staged = tmp_path/'staged'
    subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                    '--hermes-root', str(root), '--out', str(staged)], check=True, capture_output=True)
    sandbox = _stage_sandbox(tmp_path, staged)
    driver = tmp_path/'sentence_guard.py'
    driver.write_text(SENTENCE_GUARD_DRIVER)
    result = subprocess.run([str(py), '-I', str(driver), str(INSTALLED), str(sandbox), str(sp)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout.splitlines()[-1])
    assert row == {'synth': 0, 'play': 0}
    assert 'afterwords_native is not importable' in result.stderr


# --- preparation and checking across installed states -----------------------------------


def test_preparation_stages_over_a_superseded_installation(tmp_path):
    """The live checkout carries a patch already; staging must not need it to be pristine."""
    root = _reviewed_source(tmp_path)
    if not (root/'hermes_cli/voice.py').is_file():
        pytest.skip('installed Hermes checkout unavailable')
    staged = tmp_path/'staged'
    subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                    '--hermes-root', str(root), '--out', str(staged)], check=True, capture_output=True)
    manifest = json.loads((staged/'preparation.json').read_text())
    for rel, hashes in manifest['files'].items():
        import hashlib
        assert hashlib.sha256((staged/rel).read_bytes()).hexdigest() == hashes['after_sha256']
    assert '_afterwords_bridge' in (staged/'hermes_cli/voice.py').read_text()


def test_check_reports_current_superseded_and_changed(tmp_path):
    """--check is the post-update gate: it names the state instead of guessing."""
    root = _reviewed_source(tmp_path)
    if not (root/'hermes_cli/voice.py').is_file():
        pytest.skip('installed Hermes checkout unavailable')
    staged = tmp_path/'staged'
    subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                    '--hermes-root', str(root), '--out', str(staged)], check=True, capture_output=True)
    fake = tmp_path/'fake-root'
    manifest = json.loads((staged/'preparation.json').read_text())
    for rel in manifest['files']:
        (fake/rel).parent.mkdir(parents=True, exist_ok=True)
        (fake/rel).write_bytes((staged/rel).read_bytes())
    (fake/'afterwords_native.py').write_bytes((staged/'afterwords_native.py').read_bytes())
    (fake/'preparation.json').write_bytes((staged/'preparation.json').read_bytes())
    ok = subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                         '--hermes-root', str(fake), '--check'], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout
    assert json.loads(ok.stdout)['current'] is True
    with (fake/'hermes_cli/voice.py').open('a') as handle:
        handle.write('# local edit\n')
    bad = subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                          '--hermes-root', str(fake), '--check'], capture_output=True, text=True)
    assert bad.returncode == 1
    assert json.loads(bad.stdout)['files']['hermes_cli/voice.py'] == 'changed'
    superseded = subprocess.run([sys.executable, str(REPO/'scripts/prepare-hermes-native.py'),
                                 '--hermes-root', str(root), '--check'], capture_output=True, text=True)
    states = set(json.loads(superseded.stdout)['files'].values())
    assert states <= {'current', 'superseded', 'pristine'}, states


@pytest.mark.parametrize('action', ['release', 'cancel', 'mute'])
def test_waiting_sentence_survives_deadline_or_stops(tmp_path, monkeypatch, action):
    lock, pid, mute = (tmp_path/name for name in ('lock', 'pid', 'mute'))
    lock.mkdir()
    holder = str(os.getpid())
    pid.write_text(holder)
    stop = threading.Event()
    polls, plays = [], []

    def advance(_):
        polls.append(True)
        assert not plays and len(polls) <= 3
        if len(polls) == 2:
            if action == 'release':
                pid.unlink()
                lock.rmdir()
            elif action == 'cancel':
                stop.set()
            else:
                mute.touch()

    clock = types.SimpleNamespace(monotonic=lambda: 61 * len(polls), sleep=advance)
    monkeypatch.setattr(bridge, 'time', clock)
    bridge.native_playback(plays.append, 'first', timeout=None, stop_event=stop,
                           lock=lock, pid=pid, mute=mute)
    assert len(polls) == 2
    assert plays == (['first'] if action == 'release' else [])
    assert lock.exists() == pid.exists() == (action != 'release')
    if pid.exists():
        assert pid.read_text() == holder


def test_runtime_uses_committed_environment_not_directory_order(tmp_path):
    import hashlib
    root = tmp_path/'checkout'
    store = tmp_path/'installs'/hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    for name in ['aaa', 'current', 'zzz']:
        env = store/'environments'/name/'venv'
        (env/'bin').mkdir(parents=True)
        (env/'bin/python').symlink_to(sys.executable)
        (env/'lib/python3.14/site-packages').mkdir(parents=True)
    assert installed_runtime(root, tmp_path) is None
    active = store/'environments/current/venv'
    (store/'facts.json').write_text(json.dumps({'packages': {'venv': {'environment': str(active)}}}))
    assert installed_runtime(root, tmp_path) == (active/'bin/python', active/'lib/python3.14/site-packages')
    (active/'bin/python').unlink()
    with pytest.raises(ValueError, match='Incomplete'):
        installed_runtime(root, tmp_path)
