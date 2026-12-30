"""Caller-scoped bridge for the installed Hermes native speaker.

Installed alongside the matching Hermes consumer patch; never changes process
wide ownership variables. Ordinary command tools retain provider playback.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import time
import uuid

_native = ContextVar('afterwords_native_speaker', default=False)
_EMPTY_LEASE_GRACE_SECONDS = 5.0


def native_synthesis(function, *args, **kwargs):
    token = _native.set(True)
    try:
        return function(*args, **kwargs)
    finally:
        _native.reset(token)


def command_environment():
    if not _native.get():
        return {}
    env = {'AFTERWORDS_TTS_CALLER': 'native',
           'HERMES_SESSION_PLATFORM': 'cli', 'HERMES_SESSION_SOURCE': 'cli'}
    # The command provider deliberately scrubs its child environment.  Export
    # only the task-local identity already bound by Hermes; never read a
    # process-global "most recent" session.  Imports are optional so this
    # helper remains testable outside an installed Hermes tree.
    try:
        from gateway.session_context import get_session_env
        session_id = get_session_env('HERMES_SESSION_ID', '')
    except ImportError:
        session_id = ''
    try:
        from agent.runtime_cwd import scoped_session_cwd
        project_dir = scoped_session_cwd()
    except ImportError:
        project_dir = ''
    if session_id:
        env['AFTERWORDS_SESSION_ID'] = session_id
    if project_dir:
        env['AFTERWORDS_PROJECT_DIR'] = project_dir
    return env


@contextmanager
def playback_lease(*, mute=None, lock=None, pid=None, timeout=60, stop_event=None):
    mute = Path(mute or os.environ.get('AFTERWORDS_MUTE_FILE', '/tmp/afterwords-muted'))
    lock = Path(lock or os.environ.get('AFTERWORDS_PLAY_LOCK', '/tmp/afterwords-play.lock'))
    pid = Path(pid or os.environ.get('AFTERWORDS_PLAY_PID', '/tmp/afterwords-play.pid'))
    # The FIFO sentence worker retains its artifact while queued. Other
    # callers without a cancellation signal keep the bounded wait.
    if timeout is None and stop_event is None:
        raise ValueError("unbounded playback requires a cancellation event")
    deadline = float('inf') if timeout is None else time.monotonic() + timeout

    def cancelled():
        return mute.exists() or (stop_event is not None and stop_event.is_set())

    owned = False
    owned_identity = None
    owner_record = ''
    try:
        while not cancelled():
            try:
                lock.mkdir()
                acquired = lock.stat()
                owned_identity = (acquired.st_dev, acquired.st_ino)
                owner_record = f'{os.getpid()} {os.getpid()}:{uuid.uuid4().hex}'
                try:
                    pid.write_text(owner_record)
                except BaseException:
                    # Publication failed: release only the directory this call
                    # actually acquired, then fail without allowing playback.
                    try:
                        current = lock.stat()
                        if (current.st_dev, current.st_ino) == owned_identity:
                            pid.unlink(missing_ok=True)
                            lock.rmdir()
                    except OSError:
                        pass
                    raise
                owned = True
                break
            except FileExistsError:
                try:
                    lease = lock.stat()
                    def read_holder():
                        try:
                            return pid.read_text().strip()
                        except FileNotFoundError:
                            return ''
                    holder = read_holder()
                    if not holder:
                        time.sleep(.05)
                        holder = read_holder()
                    if not holder:
                        # A freshly-created directory can remain ownerless while
                        # its process is descheduled before publishing the PID.
                        # Reap an empty lease only after the shared grace period.
                        if time.time() - lease.st_mtime < _EMPTY_LEASE_GRACE_SECONDS:
                            if time.monotonic() >= deadline:
                                break
                            time.sleep(.05)
                            continue
                        current = lock.stat()
                        if (current.st_dev, current.st_ino) == (lease.st_dev, lease.st_ino) and not read_holder():
                            pid.unlink(missing_ok=True)
                            lock.rmdir()
                        continue
                    try:
                        os.kill(int(holder.split(maxsplit=1)[0]), 0)
                    except ProcessLookupError:
                        current = lock.stat()
                        if ((current.st_dev, current.st_ino) == (lease.st_dev, lease.st_ino)
                                and read_holder() == holder):
                            pid.unlink(missing_ok=True)
                            lock.rmdir()
                        continue
                except (OSError, ValueError):
                    pass
                if time.monotonic() >= deadline:
                    break
                time.sleep(.05)
        yield owned and not cancelled()
    finally:
        if owned:
            try:
                current = lock.stat()
                current_record = pid.read_text().strip()
                if ((current.st_dev, current.st_ino) == owned_identity
                        and current_record == owner_record):
                    pid.unlink(missing_ok=True)
                    lock.rmdir()
            except OSError:
                pass


def native_playback(function, path, **lease_options):
    with playback_lease(**lease_options) as allowed:
        return function(path) if allowed else False
