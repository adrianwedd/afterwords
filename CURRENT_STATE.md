# Afterwords operational entrypoint

This file is an entrypoint, not a promise that yesterday's process is still
running. Re-run the commands below before making a source, installation or
delivery claim.

## Supported baseline

The dependable product is the local Qwen3 0.6B server plus explicit voice
profiles. Agent integrations are optional clients. Fish Drama 3 is an isolated,
resource-gated expressive experiment; it is not the default engine and is not
qualified as a general long-form replacement.

```bash
git status --short --branch
git fetch origin
git rev-list --left-right --count HEAD...origin/main
.venv/bin/python -m pytest -q
curl -fsS --max-time 5 http://127.0.0.1:7860/health
bash afterwords.sh status
bash afterwords.sh integrations
```

Count the public corpus with Git, never the private on-disk directory:

```bash
git ls-files 'voices/*.json' | wc -l
```

## Reconciliation candidate (5 December 2026)

The current source candidate is the local branch
`reconcile/trustworthy-voice-20261123`. It combines the local acquisition work,
current remote `main`, nonblocking Hermes playback, deterministic project-voice
routing, response-group feed semantics, and a bridge manifest bound to the
installed Studio Hermes source.
Use `git rev-parse HEAD` for its exact revision; do not substitute branch name
for commit identity in a review or deployment receipt.

The candidate deliberately does not contain private voice recordings, runtime
receipts, credentials, local preferences or `var/`. Those remain in their
existing custody. The October findings note was reconciled into `docs/history/`
as dated evidence. A dirty canonical checkout is therefore not permission to
clean it.

## Current Studio state (accepted operationally, 5 December 2026)

- Studio Hermes is commit `a6d60eda2aa6d0bf59189a79647ca8e35600a141`.
  Revision 7 of the five-file native bridge plus helper is installed, hash
  current, loaded after gateway restart, and protected by exact owner-token and
  lock-inode arbitration. Empty-owner recovery now has a five-second age gate,
  preventing a descheduled owner from being reaped before PID publication.
- The native hook was installed transactionally with a retained rollback and
  loaded after a healthy gateway restart. Installed sentence-route capture
  produced both requested artifacts without physical playback, and the
  audible/muted/stale-lease verifier observed 1/0/1 player calls with no leaked
  lease. This is runtime evidence, not a human acoustic judgement.
- Managed Claude, Codex, AGy and OpenCode runtime files are installed and match
  source, including the canonical casting resolver. An isolated packaged-runtime
  test proves both named AGy casting and fail-closed `voice: none` behaviour.
- Qwen 0.6B is ready with 198 loaded voices. A real Seven-of-Nine HTTP synthesis
  produced a 5.36-second, 24 kHz PCM artifact. A real muted Hermes one-shot turn
  archived its complete 713-character response as two valid MP3 chunks.
- A
  hash-bound, mode-private receipt excluded 4,356 stale logical groups without
  sending them; no historical backlog was bulk-notified. Six transcript-only
  Hermes groups remain preserved, separately hash-receipted, and are not
  delivery-eligible. The minute scheduler is loaded and exits zero.
- Exactly one fresh QA group was accepted by the configured Telegram CLI path,
  with byte-bound attempt state and logical/per-target success markers. This
  proves local CLI acceptance, not that a human opened or heard the message.
- M5 is explicitly deferred by the operator because it is on another network.
  Studio evidence must not be generalized to M5.

The installation and rollback record is in
[`docs/operations/installed-runtime-plan.md`](docs/operations/installed-runtime-plan.md).
The acceptance summary is in
[`docs/qa/2026-12-05-studio-reconciliation.md`](docs/qa/2026-12-05-studio-reconciliation.md).

## Acceptance layers

Keep these claims separate:

| Layer | Minimum evidence |
| --- | --- |
| Source | Exact commit, clean named diff and passing source tests |
| Installed files | Exact before/after hashes read back from the installed paths |
| Loaded runtime | Process start/reload receipt plus loaded source/config identity |
| Synthesis | Real requested text produces a complete valid audio artifact |
| Queueing | Stable event identity and terminal receipt without replay |
| Playback | The intended playback owner invokes the complete artifact once |
| Audible acceptance | A human actually hears and assesses it |
| External delivery | The intended remote service receives the actual artifact |

Captured adapters, fake players, ASR, identity embeddings and valid WAV files
are useful evidence. None of them, alone, proves audible or external delivery.

## Approval boundary

`STRATEGY.md` remains authoritative. The current reconciliation goal explicitly
authorizes pushing, merging, installing, configuring and restarting the scoped
Afterwords/Hermes components with rollback protection. It does not authorize
deleting private voice assets, publishing recordings, bulk-sending historical
feed items, or overwriting unrelated work.

## Next direction

See [`docs/afterwords-next-direction.md`](docs/afterwords-next-direction.md) for
the bounded proposal: retain Qwen as the reliable engine, make identity and
delivery one thin contract, and qualify Fish only against the failure specimens
where expressive control is worth its cost.
