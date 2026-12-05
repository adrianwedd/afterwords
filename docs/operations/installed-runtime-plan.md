# Studio installed-runtime reconciliation

Status: Studio transition completed on 5 December 2026. M5 is explicitly
deferred by the operator and has no acceptance claim in this document.

Current receipts and rollback material are under the repository's ignored
`var/reconciliation/2026-12-05-studio/` tree and the hook installer's private
rollback directory. Preserve both until final acceptance. Neither contains a
published voice reference.

## Hermes handler

The candidate provides exact-session project routing, task-local Hermes homes,
playback off the gateway event loop, cancellation that terminates and waits for
owned `afplay`, owner-token/inode-aware lease release, mute enforcement beside
the side effect, and a completion sidecar published only after every chunk is
archived.
Generate and install the recorded hash with this exact ownership scope:

```bash
AFTERWORDS_PYTHON=/Users/adrian/repos/afterwords/.venv/bin/python \
  bash scripts/install-hermes-hook.sh --local-only
```

The `--local-only` flag is material: the direct CLI remains owned by the shell
hook, while the native handler owns only Hermes' local platform. The installer
stages and validates both files, retains the prior bytes, installs each staged
file by atomic rename, read-back validates, and rolls back transactionally on
failure.

Rollback: before installation, preserve the current handler by its exact hash in
the existing reconciliation custody root. Restore it only if the installed
candidate fails loaded-runtime acceptance, then restart the same gateway once it
is idle. Do not roll back profile configuration or unrelated Hermes files.

## Hermes native consumer bridge

Inspected Studio Hermes source is
`a6d60eda2aa6d0bf59189a79647ca8e35600a141`. Manifest revision 7 owns five
Hermes files plus `afterwords_native.py`; its helper SHA-256 is
`5779ca42f17206afd046f0d6b1020c1c374d251a8c022a09521bc7db16fe880c`.
The manifest records the exact before and after hashes for every owned file.

The patch still applies cleanly to the inspected source. The updated helper
exports Hermes' task-local session ID and runtime cwd into the scrubbed command
child; it does not consult process-global recency. Fresh empty playback leases
are protected for five seconds across native, hook, provider and managed-worker
owners, while older empty leases remain recoverable. Focused staging, missing
bridge, incomplete bridge, mute, occupied-lock and playback tests pass.

Installation is a named-file, hash-guarded copy from a fresh staged directory.
Abort if any installed hash or Hermes HEAD changes. Do not reset, update, or
clean the Hermes checkout as part of installation; unrelated modifications in
`agent/coding_context.py` and `scratch-commit.log` are outside this scope.

Rollback is the inverse named-file operation: restore the five exact inspected
files, verify their hashes, and restart only the affected idle gateway. Preserve
new unrelated Hermes changes and the candidate files in the custody root.

## Managed agent integrations

`setup.sh --integrations` installed the current managed runtime for detected
Claude, Codex, AGy and OpenCode surfaces. Readback matches source, including
`voice_resolution.py`; AGy independently reviewed the change and its packaged
worker test exercises both named casting and deliberate silence. Global and
per-session watchers must never own the same event simultaneously.

Each later installation needs its own source/registration/runtime/queue/playback
receipt. “Detected” and “speaks once” are different claims.

## Feed delivery (#143)

The scheduler was healthy before reconciliation and is deliberately unloaded
while feed semantics and state are reconciled. The earlier missing-interpreter
narrative did not describe the current Studio installation. Completed actions:

1. A private receipt froze and excluded 4,356 stale logical groups without
   external sends: 4,353 legacy Hermes chunk groups and three newly visible
   complete groups.
2. Seen state moved from 9,442 to 13,798 markers under the disposition contract.
3. Six Hermes transcript-only groups remain preserved and ineligible because no
   complete audio exists.
4. The historical 1,226-item claim is not supported by current live custody.
   Backup filename inventories are being used to determine what existed; absence
   is not being rewritten as delivery.

The pre-activation dry run showed exactly one fresh, recognisable QA group and
no historical send candidates. The scheduled launchd run sent that one group,
exited zero, wrote its byte-bound attempt journal and logical/Telegram success
markers, and left no in-flight marker. A post-run dry run showed no eligible
sends. The minute schedule is enabled. CLI acceptance is not remote listening.

Each external target gets a durable, byte-bound attempt journal and in-flight
marker before `hermes send`, then a success marker immediately after confirmed
CLI acceptance. The journal freezes the exact delivery media and original
source-object hashes; later archive edits cannot rewrite the attempt record. A
timeout is indeterminate: later scheduled runs hold that target instead of
retrying it and risking a duplicate. Reconcile the remote service first; a zero
CLI exit still does not prove remote receipt. Then make one non-sending,
mode-0600 receipted transition bound to the source-media hashes:

```bash
scripts/tts-feed-send.py \
  --resolve-indeterminate 'hermes:ITEM.mp3:discord' \
  --resolution delivered \
  --receipt PRIVATE_PATH
```

Use `--resolution retry` only after confirming the remote service did not
receive it. Neither resolution sends a message.

Rollback restores the exact prior plist bytes and label. It is for unexpected
side effects, not a successful operational end state; current interpreter
identity must always be re-read rather than inferred from the November issue.
