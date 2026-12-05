"""Regression coverage for session identity, split records and durable delivery."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from watcher.queue import enqueue
from watcher.state import load, save

REPO = Path(__file__).resolve().parents[1]


def module(agent):
    spec = importlib.util.spec_from_file_location(agent, REPO / agent / f'afterwords-{agent}-watch.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def record(text):
    return json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'assistant', 'phase': 'final_answer', 'content': [
        {'type': 'output_text', 'text': text}]}}, ensure_ascii=False).encode() + b'\n'


def meta(session, cwd):
    # Sanitized real rollout session_meta topology; filename deliberately has no
    # identity so a filename-derived session cannot accidentally pass.
    return json.dumps({'type': 'session_meta', 'payload': {'id': session,
        'cwd': cwd, 'originator': 'codex_cli_rs', 'cli_version': '0.0.test',
        'source': 'cli', 'model_provider': 'openai'}}).encode() + b'\n'


@pytest.mark.parametrize('split', [1, 37, -2, -1])
def test_partial_record_survives_restart_and_emits_once(tmp_path, split):
    codex = module('codex')
    path = tmp_path / 'unexpected-name.jsonl'
    path.write_bytes(meta('session-a', '/project/a'))
    state = {}; events = []
    codex.poll(path, state, lambda *event: events.append(event))
    line = record('Café acceptance.')
    if split == 37:
        split = line.index('é'.encode()) + 1  # split within a UTF-8 codepoint
    with path.open('ab') as f: f.write(line[:split])
    codex.poll(path, state, lambda *event: events.append(event))
    assert not events
    statefile = tmp_path / 'state.json'; save(statefile, state)
    state = load(statefile)  # termination and restart between chunks
    with path.open('ab') as f: f.write(line[split:])
    codex.poll(path, state, lambda *event: events.append(event))
    save(statefile, state)
    codex.poll(path, load(statefile), lambda *event: events.append(event))
    assert len(events) == 1
    assert events[0][0] == 'session-a'
    assert events[0][2:] == ('/project/a', 'Café acceptance.')


def test_sessions_separate_identical_answers_and_queue_receipts(tmp_path):
    codex = module('codex'); state = {}; events = []
    for session in ('a', 'b'):
        path = tmp_path / f'{session}.jsonl'
        path.write_bytes(meta(session, f'/project/{session}') + record('Same answer.'))
        codex.poll(path, state, lambda *event: events.append(event))
    assert [x[0] for x in events] == ['a', 'b']
    targets = [enqueue(tmp_path, 'codex', *event) for event in events]
    assert targets[0].parent != targets[1].parent
    for event, target in zip(events, targets):
        assert json.loads(target.read_text())['agent'] == 'codex'
        target.rename(target.with_suffix('.claimed'))
        enqueue(tmp_path, 'codex', *event)
        assert not target.exists()
        target.with_suffix('.claimed').rename(target.with_suffix('.done'))
        enqueue(tmp_path, 'codex', *event)
        assert not target.exists()
        target.with_suffix('.done').rename(target.with_suffix('.failed'))
        enqueue(tmp_path, 'codex', *event)
        assert not target.exists()


def test_enqueue_failure_does_not_advance_and_crash_retry_is_idempotent(tmp_path):
    codex = module('codex'); path = tmp_path / 'rollout.jsonl'; state = {}
    path.write_bytes(meta('a', '/a') + record('A durable answer.'))
    def fail(*event): raise OSError('enqueue failed')
    with pytest.raises(OSError): codex.poll(path, state, fail)
    assert state[str(path)]['offset'] == len(meta('a', '/a'))
    def deliver(*event): enqueue(tmp_path, 'codex', *event)
    # Simulate queue publication followed by termination before saving offsets.
    before = json.loads(json.dumps(state))
    codex.poll(path, state, deliver)
    codex.poll(path, before, deliver)
    assert len(list((tmp_path / 'queues').rglob('*.json'))) == 1


def test_truncation_resets_offset_and_missing_identity_fails_closed(tmp_path):
    codex = module('codex'); path = tmp_path / 'rollout.jsonl'; state = {}; events = []
    path.write_bytes(meta('a', '/a') + record('A' * 1000))
    codex.poll(path, state, lambda *e: events.append(e))
    path.write_bytes(meta('b', '/b') + record('B'))
    codex.poll(path, state, lambda *e: events.append(e))
    with path.open('ab') as f: f.write(record('C'))
    codex.poll(path, state, lambda *e: events.append(e))
    assert [e[3] for e in events] == ['A' * 1000, 'B', 'C']
    other = tmp_path / 'no-meta.jsonl'; other.write_bytes(record('Unsafe identity'))
    with pytest.raises(ValueError): codex.poll(other, state, lambda *e: events.append(e))


def database(path):
    con = sqlite3.connect(path)
    con.executescript('CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT); '
        'CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, data TEXT);'
        "INSERT INTO session_v2 VALUES ('s', '/project');")
    return con


def assistant(text, completed=False):
    return json.dumps({'time': {'created': 1, 'completed': 2 if completed else None},
                      'content': [{'type': 'text', 'text': text}]})


def test_opencode_waits_for_completion_and_delivers_each_message(tmp_path):
    opencode = module('opencode'); db = tmp_path / 'db.sqlite'; con = database(db)
    con.execute('INSERT INTO session_message VALUES (?, ?, ?, ?, ?)',
                ('m1', 's', 'assistant', 1, assistant('Streaming'))); con.commit()
    state = {}; events = []
    opencode.poll(db, state, lambda *e: events.append(e))  # installation baseline
    assert not events
    con.execute('UPDATE session_message SET data=? WHERE id=?', (assistant('First.', True), 'm1'))
    con.execute('INSERT INTO session_message VALUES (?, ?, ?, ?, ?)',
                ('m2', 's', 'assistant', 2, assistant('Second.', True))); con.commit()
    def fail(*event): raise OSError('hook missing')
    with pytest.raises(OSError): opencode.poll(db, state, fail)
    assert state['seen'] == []
    opencode.poll(db, state, lambda *e: events.append(e))
    opencode.poll(db, json.loads(json.dumps(state)), lambda *e: events.append(e))
    assert [(e[1], e[3]) for e in events] == [('m1', 'First.'), ('m2', 'Second.')]
    con.close()


def test_fresh_install_skips_completed_history_but_follows_partial(tmp_path):
    codex = module('codex'); path = tmp_path / 'rollout.jsonl'; state = {}; events = []
    line = record('After installation.')
    path.write_bytes(meta('a', '/a') + record('Old history.') + line[:-1])
    codex.poll(path, state, lambda *e: events.append(e), fresh=True)
    assert not events
    with path.open('ab') as f: f.write(b'\n')
    codex.poll(path, state, lambda *e: events.append(e))
    assert [e[3] for e in events] == ['After installation.']


def test_installer_lifecycle_isolated_home_and_boot_registration(tmp_path, monkeypatch):
    import plistlib
    from watcher import manage
    home = tmp_path / 'fresh home'; calls = []
    def control(*args, check=True):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='state = running\n', stderr='')
    monkeypatch.setattr(manage, 'control', control)
    options = ['all', '--home', str(home), '--label-prefix', 'test.afterwords',
               '--sessions', str(home / 'sessions'), '--db', str(home / 'opencode.db')]
    for action in ('install', 'install', 'restart', 'status'):
        assert manage.main([action, *options]) == 0
    root = home / 'Library/Application Support/Afterwords/watchers'
    for agent in ('codex', 'opencode'):
        plist = home / 'Library/LaunchAgents' / f'test.afterwords-{agent}-watch.plist'
        config = plistlib.loads(plist.read_bytes())
        assert config['RunAtLoad'] and config['KeepAlive']
        assert config['EnvironmentVariables']['HOME'] == str(home)
        assert Path(config['ProgramArguments'][1]).is_file()
    assert load(root / 'opencode.json')['installed_at_ms'] > 0
    assert (root / 'runtime/opencode/tts-hook-opencode.sh').is_file()
    assert not (home / '.claude/settings.json').exists()
    assert not (home / '.afterwords-server').exists()
    assert not list((root / 'runtime').rglob('*.wav'))
    assert not (root / 'runtime/.afterwords').exists()
    save(root / 'codex.json', {'private-progress': 12})
    assert manage.main(['uninstall', *options]) == 0
    assert (root / 'runtime/.claude/hooks/claude-tts-hook.sh').is_file()
    assert (root / 'runtime/.claude/hooks/agy-tts-hook.sh').is_file()
    assert load(root / 'codex.json') == {'private-progress': 12}
    assert manage.main(['uninstall', *options]) == 0
    assert all('tts-server' not in ' '.join(call) for call in calls)


def test_opencode_hook_runs_without_machine_local_helpers(tmp_path):
    # Install copied, explicitly enumerated runtime in a fresh HOME, stub only
    # the audio worker so this test cannot touch the live synthesis endpoint.
    import os
    import shutil
    from watcher.manage import FILES
    runtime = tmp_path / 'runtime'
    for relative in FILES:
        dest = runtime / relative; dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / relative, dest)
    (runtime / '.claude/hooks/codex-tts-worker.sh').write_text('#!/bin/bash\nexit 0\n')
    state = tmp_path / 'state'
    env = {**os.environ, 'HOME': str(tmp_path), 'AFTERWORDS_WATCH_STATE': str(state),
           'AFTERWORDS_PYTHON': sys.executable}
    for _ in range(2):
        result = subprocess.run(['bash', str(runtime / 'opencode/tts-hook-opencode.sh'),
            'session-1', 'message-1', '/project'], input='An OpenCode answer.',
            capture_output=True, text=True, env=env)
        assert result.returncode == 0, result.stderr
    queued = list(state.rglob('event-*.json'))
    assert len(queued) == 1
    assert json.loads(queued[0].read_text()) == {
        'agent': 'opencode', 'project_dir': '/project', 'text': 'An OpenCode answer.'}


def test_sanitized_real_metadata_and_completed_message_fixtures(tmp_path):
    fixture = REPO / 'tests/fixtures/desktop-watchers'
    path = tmp_path / 'filename-is-not-a-session.jsonl'
    meta_bytes = (fixture / 'codex-session-meta.json').read_bytes()
    # Pretty fixture serialized to the actual one-record-per-line format.
    path.write_bytes(json.dumps(json.loads(meta_bytes)).encode() + b'\n' + record('Fixture answer.'))
    events = []; module('codex').poll(path, {}, lambda *e: events.append(e))
    assert events[0][0] == '00000000-0000-4000-8000-000000000001'
    data = json.loads((fixture / 'opencode-completed-message.json').read_text())
    con = database(tmp_path / 'fixture.db')
    con.execute('INSERT INTO session_message VALUES (?, ?, ?, ?, ?)',
        ('fixture-message', 's', 'assistant', 1, json.dumps(data))); con.commit()
    events = []; module('opencode').poll(tmp_path / 'fixture.db', {'seen': []}, lambda *e: events.append(e))
    assert events[0][3] == 'A sanitized OpenCode answer.'
    con.close()


def worker_stubs(tmp_path):
    import os
    bindir = tmp_path / 'bin'; bindir.mkdir()
    stubs = {
        'stat': '#!/bin/bash\ncase "$1" in -f%u) id -u ;; -f%z) wc -c < "$2" ;; -f) echo 1:1 ;; esac\n',
        'curl': '#!/bin/bash\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\n[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n',
        'afplay': '#!/bin/bash\nexit 0\n',
        'lame': '#!/bin/bash\ncp "${@: -2:1}" "${@: -1}"\n',
    }
    for name, source in stubs.items():
        path = bindir / name; path.write_text(source); path.chmod(0o755)
    home = tmp_path / 'home'; home.mkdir(); (home / '.afterwords').write_text('codex: testvoice\n')
    queue = tmp_path / 'queue'; queue.mkdir()
    env = {**os.environ, 'HOME': str(home), 'PATH': f"{bindir}:{os.environ['PATH']}",
           'CODEX_THREAD_ID': 'desktop-regression', 'AFTERWORDS_QUEUE_DIR': str(queue),
           'AFTERWORDS_RELIABLE_QUEUE': '1', 'AFTERWORDS_ARCHIVE_DIR': str(tmp_path / 'archive'),
           'AFTERWORDS_PLAY_LOCK': str(tmp_path / 'play.lock'),
           'AFTERWORDS_PLAY_PID': str(tmp_path / 'play.pid')}
    item = queue / 'event-test.json'
    item.write_text(json.dumps({'agent': 'codex', 'project_dir': str(home), 'text': 'A speech probe.'}))
    return env, queue, bindir


def test_worker_failure_retains_claim_for_retry_then_commits_receipt(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    (bindir / 'curl').write_text('#!/bin/bash\nexit 7\n')
    worker = REPO / '.claude/hooks/codex-tts-worker.sh'
    result = subprocess.run(['bash', str(worker)], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert (queue / 'event-test.claimed').exists()
    assert not (queue / 'event-test.done').exists()
    (bindir / 'curl').write_text('#!/bin/bash\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\n[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain', str(worker), str(queue)],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (queue / 'event-test.done').exists()
    assert len(list((tmp_path / 'archive').glob('*.mp3'))) == 1


def test_worker_encoder_failure_does_not_replay_successful_playback(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    (bindir / 'lame').write_text('#!/bin/bash\nexit 1\n')
    result = subprocess.run(['bash', str(REPO / '.claude/hooks/codex-tts-worker.sh')],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0
    assert (queue / 'event-test.done').exists()
    assert not (queue / 'event-test.claimed').exists()
    assert 'speech played; MP3 archive incomplete' in result.stderr
    assert not list((tmp_path / 'archive').glob('*.txt'))


def test_actual_agy_worker_voice_none_is_terminal_silence(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    (Path(env['HOME']) / '.afterwords').write_text('agy: none\ndefault: testvoice\n')
    (queue / 'event-test.json').write_text(json.dumps({
        'agent': 'agy', 'project_dir': env['HOME'], 'text': 'Must remain silent.',
    }))
    called = tmp_path / 'curl-called'
    (bindir / 'curl').write_text(f'#!/bin/bash\ntouch "{called}"\nexit 99\n')

    result = subprocess.run(
        ['bash', str(REPO / '.claude/hooks/codex-tts-worker.sh')],
        env=env, capture_output=True, text=True,
    )

    assert result.returncode == 0, result.stderr
    assert (queue / 'event-test.done').exists()
    assert not called.exists()
    assert not list((tmp_path / 'archive').iterdir())


@pytest.mark.parametrize(('mapping', 'expected_voice'), [
    ('agy: none\ndefault: testvoice\n', None),
    ('agy: bill-potts\ndefault: wrong\n', 'bill-potts'),
])
def test_staged_managed_worker_keeps_casting_and_silence(tmp_path, mapping, expected_voice):
    """Execute the packaged runtime, not the checkout that supplies its missing files."""
    import shutil
    from watcher.manage import FILES

    env, queue, bindir = worker_stubs(tmp_path)
    runtime = tmp_path/'managed-runtime'
    for relative in FILES:
        dest = runtime/relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO/relative, dest)
    (Path(env['HOME'])/'.afterwords').write_text(mapping)
    (queue/'event-test.json').write_text(json.dumps({
        'agent': 'agy', 'project_dir': env['HOME'], 'text': 'Managed runtime probe.',
    }))
    calls = tmp_path/'curl-calls'
    (bindir/'curl').write_text(
        '#!/bin/bash\n'
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        'while [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\n'
        '[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n')

    worker = runtime/'.claude/hooks/codex-tts-worker.sh'
    result = subprocess.run(['bash', str(worker)], env=env, capture_output=True, text=True, timeout=15)

    assert result.returncode == 0, result.stderr
    assert (queue/'event-test.done').exists()
    if expected_voice is None:
        assert not calls.exists()
        assert not list((tmp_path/'archive').iterdir())
    else:
        assert f'voice={expected_voice}' in calls.read_text()
        assert list((tmp_path/'archive').glob(f'{expected_voice}-*.mp3'))


def test_actual_watcher_termination_between_writer_chunks(tmp_path):
    import os
    import shutil
    import time
    from watcher.manage import FILES
    runtime = tmp_path / 'runtime'
    for relative in FILES:
        dest = runtime / relative; dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / relative, dest)
    (runtime / '.claude/hooks/codex-tts-worker.sh').write_text('#!/bin/bash\nexit 0\n')
    sessions = tmp_path / 'sessions/2026/01/01'; sessions.mkdir(parents=True)
    path = sessions / 'rollout-ambiguous.jsonl'
    path.write_bytes(meta('restart-fixture', '/test/project'))
    root = tmp_path / 'state'
    env = {**os.environ, 'HOME': str(tmp_path), 'AFTERWORDS_WATCH_STATE': str(root),
           'AFTERWORDS_PYTHON': sys.executable}
    cmd = [sys.executable, str(runtime / 'codex/afterwords-codex-watch.py'), '--sessions', str(tmp_path / 'sessions')]
    subprocess.run([*cmd, '--once'], env=env, check=True, capture_output=True)
    line = record('A complete answer survives termination.')
    with path.open('ab') as stream: stream.write(line[:50])
    process = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(.2)
        assert process.poll() is None
    finally:
        process.terminate(); process.communicate(timeout=5)
    with path.open('ab') as stream: stream.write(line[50:])
    for _ in range(2):
        subprocess.run([*cmd, '--once'], env=env, check=True, capture_output=True)
    queued = list(root.rglob('event-*.json'))
    assert len(queued) == 1
    assert json.loads(queued[0].read_text())['text'] == 'A complete answer survives termination.'


def test_worker_termination_preserves_claim_and_releases_drain_lock(tmp_path):
    import os
    import signal
    import time
    env, queue, bindir = worker_stubs(tmp_path)
    marker = tmp_path / 'synthesis-started'
    (bindir / 'curl').write_text(f'#!/bin/bash\ntouch "{marker}"\nsleep 30\n')
    worker = REPO / '.claude/hooks/codex-tts-worker.sh'
    cmd = [sys.executable, '-m', 'watcher.drain', str(worker), str(queue)]
    process = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert marker.exists()
        assert (queue / 'event-test.claimed').exists()
        assert not (queue / 'event-test.done').exists()
    finally:
        os.killpg(process.pid, signal.SIGTERM); process.communicate(timeout=5)
    (bindir / 'curl').write_text('#!/bin/bash\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\n[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n')
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (queue / 'event-test.done').exists()


def test_managed_worker_does_not_reap_fresh_empty_playback_lease(tmp_path):
    """Exercise the installed worker's exact lease function, not an installer copy."""
    import os
    import time

    worker = REPO / '.claude/hooks/codex-tts-worker.sh'
    prefix = worker.read_text().split('\nmkdir -p "$ARCHIVE_DIR"', 1)[0]
    lock, pid, acquired = tmp_path/'play.lock', tmp_path/'play.pid', tmp_path/'acquired'
    lock.mkdir()
    identity = (lock.stat().st_dev, lock.stat().st_ino)
    env = dict(os.environ, AFTERWORDS_PLAY_LOCK=str(lock), AFTERWORDS_PLAY_PID=str(pid))
    process = subprocess.Popen(
        ['bash', '-c', prefix + f'\nacquire_play_lock\ntouch {str(acquired)!r}\nsleep 30'],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(.25)
        assert not acquired.exists(), 'fresh empty lease was reaped during owner publication'
        assert process.poll() is None
        assert (lock.stat().st_dev, lock.stat().st_ino) == identity
    finally:
        process.terminate()
        process.communicate(timeout=5)


def test_managed_worker_discards_failed_stat_dialect_output(tmp_path):
    """GNU stat may print a partial filesystem report before its BSD probe fails."""
    import os

    worker = REPO / '.claude/hooks/codex-tts-worker.sh'
    prefix = worker.read_text().split('\nmkdir -p "$ARCHIVE_DIR"', 1)[0]
    lock, bindir = tmp_path/'play.lock', tmp_path/'bin'
    lock.mkdir(); bindir.mkdir()
    stat = bindir/'stat'
    stat.write_text(
        '#!/bin/bash\n'
        'if [ "$1" = -f ]; then echo poison-from-failed-bsd-probe; exit 1; fi\n'
        'if [ "$2" = "%d:%i" ]; then echo 7:9; else echo 1234567890; fi\n')
    stat.chmod(0o755)
    env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}',
               AFTERWORDS_PLAY_LOCK=str(lock), AFTERWORDS_PLAY_PID=str(tmp_path/'pid'))
    result = subprocess.run(
        ['bash', '-c', prefix + '\nplay_lock_id\nplay_lock_mtime'],
        env=env, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['7:9', '1234567890']


def test_initial_baseline_crash_does_not_replay_unscanned_history(tmp_path, monkeypatch):
    codex = module('codex'); sessions = tmp_path / 'sessions/2026/01/01'; sessions.mkdir(parents=True)
    for session in ('a', 'b'):
        (sessions / f'rollout-{session}.jsonl').write_bytes(meta(session, '/test') + record('Old history.'))
    root = tmp_path / 'state'; root.mkdir()
    monkeypatch.setattr(codex, 'state_root', lambda: root)
    monkeypatch.setattr(codex, 'resume', lambda *args: None)
    monkeypatch.setattr(sys, 'argv', ['watcher', '--once', '--sessions', str(tmp_path / 'sessions')])
    real_save = codex.save
    def crash_after_first_file(path, state):
        real_save(path, state)
        raise SystemExit('power loss during initial sweep')
    monkeypatch.setattr(codex, 'save', crash_after_first_file)
    with pytest.raises(SystemExit): codex.main()
    assert not load(root / 'codex.json')['_initialized']
    monkeypatch.setattr(codex, 'save', real_save)
    deliveries = []
    monkeypatch.setattr(codex.subprocess, 'run', lambda *args, **kwargs: deliveries.append(kwargs['input']))
    assert codex.main() == 0
    assert not deliveries
    assert load(root / 'codex.json')['_initialized']


def test_hook_only_supervisor_retries_preplay_failure_without_another_event(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    counter = tmp_path/'calls'
    (bindir/'curl').write_text('#!/bin/bash\n'
        f'echo call >> "{counter}"\n'
        f'if [ "$(wc -l < "{counter}")" -le 2 ]; then exit 7; fi\n'
        'while [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then out="$2"; shift; fi; shift; done\n'
        '[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain',
        str(REPO/'.claude/hooks/codex-tts-worker.sh'), str(queue)], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (queue/'event-test.done').exists()
    assert not list(queue.glob('*.claimed'))
    assert len(counter.read_text().splitlines()) == 3


def test_hook_only_supervisor_parks_exhausted_claims(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    (bindir/'curl').write_text('#!/bin/bash\nexit 7\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain',
        str(REPO/'.claude/hooks/codex-tts-worker.sh'), str(queue)], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    failed = queue/'event-test.failed'
    assert failed.exists() and json.loads(failed.read_text())['attempts'] == 3
    assert not list(queue.glob('*.json')) and not list(queue.glob('*.claimed'))


def test_reliable_worker_speaks_backlog_oldest_first(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    import os
    env['AFTERWORDS_MUTE_FILE'] = str(tmp_path/'muted')
    (queue/'event-test.json').unlink()
    for index in range(3):
        path = queue/f'event-{index}.json'
        path.write_text(json.dumps({'agent':'codex', 'project_dir':env['HOME'], 'text':f'Response {index}.'}))
        os.utime(path, (100+index, 100+index))
    order = tmp_path/'order'
    (bindir/'curl').write_text('#!/bin/bash\n'
        'while [ "$#" -gt 0 ]; do\n'
        f'if [ "$1" = --data-urlencode ] && [[ "$2" = text=* ]]; then echo "$2" >> "{order}"; fi\n'
        'if [ "$1" = -o ]; then out="$2"; fi; shift; done\n'
        '[ -z "${out:-}" ] || head -c 2048 /dev/zero > "$out"\n')
    result = subprocess.run(['bash', str(REPO/'.claude/hooks/codex-tts-worker.sh')],
                             env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert order.read_text().splitlines() == ['text=Response 0.', 'text=Response 1.', 'text=Response 2.']


def test_retry_budget_is_per_event_and_does_not_strand_later_responses(tmp_path):
    env, queue, bindir = worker_stubs(tmp_path)
    import os
    env['AFTERWORDS_MUTE_FILE'] = str(tmp_path/'muted')
    (queue/'event-test.json').unlink()
    for index in range(3):
        path = queue/f'event-{index}.json'
        path.write_text(json.dumps({'agent':'codex', 'project_dir':env['HOME'], 'text':f'Response {index}.'}))
        os.utime(path, (100+index, 100+index))
    counter = tmp_path/'calls.json'
    (bindir/'curl').write_text(f'#!{sys.executable}\n'
        'import json,sys\nfrom pathlib import Path\n'
        f'counter=Path({str(counter)!r})\n'
        'args=sys.argv[1:]; out=args[args.index("-o")+1]\n'
        'text=next(arg[5:] for arg in args if arg.startswith("text="))\n'
        'counts=json.loads(counter.read_text()) if counter.exists() else {}\n'
        'counts[text]=counts.get(text,0)+1;counter.write_text(json.dumps(counts))\n'
        'if counts[text]==1:raise SystemExit(7)\n'
        'Path(out).write_bytes(b"x"*2048)\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain',
        str(REPO/'.claude/hooks/codex-tts-worker.sh'), str(queue)], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert len(list(queue.glob('*.done'))) == 3
    assert json.loads(counter.read_text()) == {f'Response {i}.':2 for i in range(3)}
    assert not list(queue.glob('*.claimed')) and not list(queue.glob('*.failed'))


def test_concurrent_publishers_do_not_recreate_claimed_event(tmp_path, monkeypatch):
    """Force a second publisher to arrive before the first publication commits."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import watcher.queue as queue_module

    first_at_link, second_at_lock = Event(), Event()
    real_link, real_flock = queue_module.os.link, queue_module.fcntl.flock
    calls = []

    def flock(fd, operation):
        calls.append(fd.fileno())
        if len(calls) == 2:
            second_at_lock.set()
        return real_flock(fd, operation)

    def link(source, target):
        first_at_link.set()
        assert second_at_lock.wait(5), 'second publisher did not reach lock'
        real_link(source, target)
        target.rename(target.with_suffix('.claimed'))

    monkeypatch.setattr(queue_module.fcntl, 'flock', flock)
    monkeypatch.setattr(queue_module.os, 'link', link)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(enqueue, tmp_path, 'claude', 'session', 'event', '/project', 'Once.')
        assert first_at_link.wait(5)
        second = pool.submit(enqueue, tmp_path, 'claude', 'session', 'event', '/project', 'Once.')
        target = first.result(timeout=10)
        assert second.result(timeout=10) == target
    assert not target.exists()
    assert target.with_suffix('.claimed').exists()
    assert len(list(target.parent.glob('event-*'))) == 1


@pytest.mark.parametrize('initial', ['absent', 'schema-pending'])
def test_opencode_first_reply_survives_late_database_initialisation(tmp_path, initial):
    opencode = module('opencode')
    db = tmp_path/'late.sqlite'
    if initial == 'schema-pending':
        sqlite3.connect(db).close()
    state = {'installed_at_ms': 1000}
    with pytest.raises(sqlite3.Error):
        opencode.poll(db, state, lambda *e: pytest.fail('unexpected delivery'))
    statefile = tmp_path/'state.json'
    save(statefile, state)
    state = load(statefile)
    con = database(db)
    for mid, completed in [('old', 500), ('first', 1500)]:
        data = json.dumps({'time': {'created': completed-100, 'completed': completed},
                          'content': [{'type':'text', 'text':mid}]})
        con.execute('INSERT INTO session_message VALUES (?, ?, ?, ?, ?)',
                    (mid, 's', 'assistant', completed, data))
    con.commit();con.close()
    events = []
    opencode.poll(db, state, lambda *e: events.append(e))
    opencode.poll(db, state, lambda *e: events.append(e))
    assert [(e[1],e[3]) for e in events] == [('first','first')]


def test_codex_install_boundary_preserves_reply_before_delayed_first_scan(tmp_path,monkeypatch):
    from watcher import manage
    codex = module('codex')
    sessions = tmp_path/'sessions'
    path = sessions/'2026/10/18/rollout-session.jsonl';path.parent.mkdir(parents=True)
    pending = record('In progress at installation.')
    path.write_bytes(meta('s','/project')+record('Historical.')+pending[:-1])
    monkeypatch.setattr(manage,'control',lambda *args,**kwargs: subprocess.CompletedProcess(args,0,stdout='',stderr=''))
    home = tmp_path/'isolated-home'
    assert manage.main(['install','codex','--home',str(home),'--sessions',str(sessions),
                        '--label-prefix','test.afterwords']) == 0
    baseline = load(home/'Library/Application Support/Afterwords/watchers/codex.json')['_baseline']
    with path.open('ab') as stream:
        stream.write(b'\n'+record('Completed before watcher startup.'))
    state = {};events = []
    # A failed first scan must not move the captured installation boundary.
    with pytest.raises(OSError):
        codex.poll(path,state,lambda *e: (_ for _ in ()).throw(OSError('temporary hook failure')),
                   skip_before=baseline[str(path)]['offset'])
    saved = tmp_path/'state.json';save(saved,state);state=load(saved)
    codex.poll(path,state,lambda *e: events.append(e),skip_before=baseline[str(path)]['offset'])
    codex.poll(path,state,lambda *e: events.append(e))
    assert [e[3] for e in events] == ['In progress at installation.','Completed before watcher startup.']


def test_supervisor_drains_event_published_after_final_scan(tmp_path):
    """A publisher whose drain lost the lock race must not strand its event."""
    queue = tmp_path/'queue'
    queue.mkdir()
    (queue/'first.json').write_text('{}')
    worker = tmp_path/'worker.sh'
    worker.write_text('#!/bin/bash\n'
        f'q="{queue}"\n'
        'for f in "$q"/*.json; do [ -e "$f" ] && mv "$f" "${f%.json}.done"; done\n'
        # First run: a reply lands after this worker's last scan.
        '[ -e "$q/late.done" ] || [ -e "$q/late.json" ] || echo {} > "$q/late.json"\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain', str(worker), str(queue)],
                            cwd=REPO, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (queue/'first.done').exists() and (queue/'late.done').exists()
    assert not list(queue.glob('*.json'))


def test_supervisor_does_not_spin_on_events_the_worker_left_pending(tmp_path):
    queue = tmp_path/'queue'
    queue.mkdir()
    (queue/'stuck.json').write_text('{}')
    worker = tmp_path/'worker.sh'
    runs = tmp_path/'runs'
    worker.write_text(f'#!/bin/bash\necho run >> "{runs}"\nexit 3\n')
    result = subprocess.run([sys.executable, '-m', 'watcher.drain', str(worker), str(queue)],
                            cwd=REPO, capture_output=True, text=True, timeout=15)
    assert result.returncode == 3
    assert runs.read_text().splitlines() == ['run']
    assert (queue/'stuck.json').exists()
