#!/usr/bin/env python3
"""Capture the staged consumer's real playback invariants, layer by layer.

Three modes run against the staged revision with the live Hermes runtime behind it:

    audible      real synthesis, real speaker playback
    muted        real synthesis, no playback (the automatic mute flag wins)
    stale-lease  real synthesis, real playback after clearing a lease whose holder is gone

This probes the whole-file fallback. The separate sentence pipeline tests cover
long contention, cancellation and mute during a wait.

Each mode records synthesis, whether playback was invoked, whether the player succeeded, and
whether the shared lease survived. Nothing here claims acoustic acceptance: a successful
player process is not evidence that a human heard anything.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

# Isolated Python and runpy do not add the script directory to sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from hermes_runtime import installed_runtime

CHILD = r'''
import json, os, sys
from pathlib import Path
root, sp, mode, receipt, text = sys.argv[1:6]
sys.path[:0] = [root, sp]
import hermes_cli.voice as voice
calls = {'playback_calls': 0, 'player_success': False}
real_play = voice.play_audio_file
def play(path):
    calls['playback_calls'] += 1
    ok = real_play(path)
    calls['player_success'] = bool(calls['player_success'] or ok)
    return ok
voice.play_audio_file = play
lock, pid = Path(os.environ['AFTERWORDS_PLAY_LOCK']), Path(os.environ['AFTERWORDS_PLAY_PID'])
before = lock.exists()
voice._speak_whole_file(text)
row = {'mode': mode, 'synthesis': True, 'lock_held_before': before,
       'lease_present_after': lock.exists(), **calls}
Path(receipt).write_text(json.dumps(row))
'''


def verify_installed(staged, root, manifest):
    """Bind the runtime probe to the exact staged and installed bytes."""
    paths = [*manifest['files'], manifest['helper']['path']]
    for rel in paths:
        expected = staged / rel
        installed = root / rel
        if not expected.is_file() or not installed.is_file():
            raise SystemExit(f'missing staged/installed compatibility path: {rel}')
        if hashlib.sha256(expected.read_bytes()).digest() != hashlib.sha256(installed.read_bytes()).digest():
            raise SystemExit(f'installed bytes do not match staged candidate: {rel}')
        recorded = (manifest['helper']['sha256'] if rel == manifest['helper']['path']
                    else manifest['files'][rel]['after_sha256'])
        if hashlib.sha256(expected.read_bytes()).hexdigest() != recorded:
            raise SystemExit(f'staged bytes do not match canonical manifest: {rel}')
    return paths


def canonical_manifest(staged_manifest, root):
    repo = Path(__file__).resolve().parents[1]
    candidates = [repo/'hermes/patches/native-command-playback-d8778557.json',
                  repo/'hermes/patches/native-command-playback-studio.json',
                  repo/'hermes/patches/native-command-playback.json']
    matches = [(path, json.loads(path.read_text())) for path in candidates
               if json.loads(path.read_text()) == staged_manifest]
    if len(matches) != 1:
        raise SystemExit('staged preparation.json does not exactly match one canonical manifest')
    path, manifest = matches[0]
    commit = manifest.get('installed_base', '')
    if len(commit) != 40 or any(ch not in '0123456789abcdef' for ch in commit):
        raise SystemExit('canonical manifest installed_base is not a full commit')
    live = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, check=True).stdout.strip()
    if live != commit:
        raise SystemExit(f'live Hermes HEAD {live} does not match canonical manifest {commit}')
    return path, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--hermes-root', type=Path, required=True)
    parser.add_argument('--staged', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--text', default='Playback invariant receipt. One two three.')
    args = parser.parse_args()
    if args.out.exists():
        parser.error('output exists; preserve previous attempts')
    manifest_path = args.staged/'preparation.json'
    if not manifest_path.is_file():
        parser.error('staged preparation.json is required')
    staged_manifest = json.loads(manifest_path.read_text())
    canonical_path, manifest = canonical_manifest(staged_manifest, args.hermes_root)
    patched = verify_installed(args.staged, args.hermes_root, manifest)
    runtime = installed_runtime(args.hermes_root)
    if not runtime:
        parser.error('Hermes installation facts not found for this checkout')
    python, site_packages = runtime
    args.out.mkdir(parents=True, mode=0o700)
    driver = args.out/'child.py'
    driver.write_text(CHILD)
    rows = []
    for mode in ('audible', 'muted', 'stale-lease'):
        lease = args.out/mode
        lease.mkdir()
        lock, pid, mute = lease/'play.lock', lease/'play.pid', lease/'muted'
        if mode == 'muted':
            mute.touch()
        if mode == 'stale-lease':
            lock.mkdir()
            pid.write_text('999999')  # a holder that cannot be running
        env = {**os.environ, 'AFTERWORDS_PLAY_LOCK': str(lock),
               'AFTERWORDS_PLAY_PID': str(pid), 'AFTERWORDS_MUTE_FILE': str(mute)}
        row_path = lease/'row.json'
        done = subprocess.run([str(python), '-I', str(driver),
                               str(args.hermes_root), str(site_packages), mode,
                               str(row_path), args.text], env=env, capture_output=True, text=True)
        if done.returncode != 0:
            raise SystemExit(f'{mode}: {done.stderr.strip()}')
        row = json.loads(row_path.read_text())
        expected = mode != 'muted'
        if (row['playback_calls'] != int(expected) or row['player_success'] != expected
                or row['lease_present_after'] or row['lock_held_before'] != (mode == 'stale-lease')):
            raise SystemExit(f'{mode}: playback invariant failed: {row}')
        rows.append(row)
    receipt = {
        'status': 'playback_invariants_observed_not_acoustic_acceptance',
        'interpreter': str(python),
        'hermes_commit': manifest.get('installed_base'),
        'manifest_revision': manifest.get('revision'),
        'canonical_manifest': str(canonical_path.relative_to(Path(__file__).resolve().parents[1])),
        'canonical_manifest_sha256': hashlib.sha256(canonical_path.read_bytes()).hexdigest(),
        'staged_sha256': {rel: hashlib.sha256((args.staged/rel).read_bytes()).hexdigest()
                          for rel in patched},
        'text': args.text,
        'modes': rows,
        'acoustic_acceptance': False,
        'notes': ['player_success means the system player exited 0, not that anyone heard it',
                  'whole-file fallback only; sentence contention is tested separately'],
    }
    (args.out/'receipt.json').write_text(json.dumps(receipt, indent=2)+'\n')
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    raise SystemExit(main())
