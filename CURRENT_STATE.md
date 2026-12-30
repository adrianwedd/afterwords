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

## Accepted source (5 December 2026)

The reconciliation was accepted in `main` by PR #145. Its exact accepted head
was `ca62ec38a1487723c0df0b07a0fe6c9d5f927b09`; the merge commit is
`54fa4fb53f6d913ef1dd7e5c8f3fdc238cb9fa3b`. A local checkout may remain on the
contained reconciliation branch to preserve unrelated user work; branch name
is not runtime identity.

Private recordings, runtime receipts, credentials, local preferences and
`var/` remain in their existing custody. A dirty canonical checkout is not
permission to clean it.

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

## M5 readback (30 December 2026)

The server was restarted on loopback after the Qwen runaway-generation fix.
The ready voice inventory matched the pre-restart inventory. Claude and
Antigravity hooks pointed at the managed runtime. Codex and OpenCode were
running under launchd and all 18 runtime files matched source. Real Claude
and Codex replies produced numbered audio and matching text sidecars.
The existing Python environment and server plist were retained. The optional
Gemini registration is still manual.

Hermes d8778557 now has bridge revision 8 and the local-only end hook.
After an idle restart the replacement gateway loaded the hook and served
the same 35 profiles. All five consumer files and the helper matched the
manifest. The installed hook archived one isolated local response and
skipped CLI, empty and messaging platform events.

With the shared lock free, both test sentences reached native playback
capture exactly once. The normal and stale-lock probes returned player
success and the muted probe made zero player calls. These checks used the
active Hermes environment recorded in its installation facts. The stock
verifier can select an older environment when several are installed.

A Codex worker held the lock beyond the native 60-second deadline during
the first probe. Only one of two synthesised sentences reached playback
capture. See [#170](https://github.com/adrianwedd/afterwords/issues/170).

## Expressive research lane (maintained on demand, 6 December 2026)

Fish Drama 3 and the private expressive gallery remain supported research
capabilities. Their sidecar, isolated API and optional M5 tunnel have independent
nonpersistent launchd definitions. `afterwords expressive start` starts only the
local services; `--with-m5` is required for the tunnel. Failed local activation
rolls back only jobs started by that invocation. `release` unloads an idle model
worker and `stop` returns the lane to zero continuously running jobs.

A cold start from zero expressive jobs verified the exact 14-file Qwen snapshot,
started both local services, and produced a valid 3.715-second Fish Drama 3 WAV.
The worker then released and both expressive ports closed. The production server
remained healthy on its existing PID with 198 voices throughout. This is runtime
and artifact evidence, not an acoustic judgement.

The actual consumers, measured costs, cold-start contract and rollback steps are
recorded in
[`docs/operations/expressive-runtime.md`](docs/operations/expressive-runtime.md).
Private Hyacinth, Vixen and Elon decisions are recorded without identity
substitution in
[`docs/operations/private-voice-assets.md`](docs/operations/private-voice-assets.md).

## Dependency state (6 December 2026)

The default locks now select `filelock` 4.3.3, and the installed production
environment matches without a service restart. The isolated Drama environment
uses `filelock` 4.3.3 and `opentelemetry-api` 1.45.2. The installed CPU acoustic
audit environment uses `filelock` 4.3.3, `setuptools` 84.1.0, Torch 2.13.0 and
torchaudio 2.11.1; an actual 16 kHz to 8 kHz resample and the audit CLI import
both pass.

Optional backend manifests incorporate the compatible Dependabot updates and
the alert-fixed Torch, Hydra, Filelock and OpenTelemetry floors. The SciPy 1.18
proposal is deliberately not adopted: Afterwords still supports Python 3.11,
whose main lock resolves SciPy 1.17.1, and the standalone Dependabot PR fails
CI. That PR is maintenance-incompatible, not ignored work.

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

## Remaining work

- Complete the Hermes installation and real playback acceptance tracked in #144 and #149.
- Run a new expressive campaign only for a named research question or consumer.
  The infrastructure is available on demand; campaign completion is not grounds
  to abandon it or keep it resident.
- Human listening is required only for an actual promotion, replacement or
  acoustic-acceptance decision listed in the private asset custody record.
