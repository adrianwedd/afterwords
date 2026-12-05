# Studio reconciliation acceptance — 5 December 2026

Scope: Studio only. M5 was unavailable on the current network and is explicitly
deferred. This report separates observed runtime outcomes from acoustic or
remote-human claims.

## Accepted identities

- Afterwords repair head containing the final runtime code:
  `c197aa90cc8a53e454e150e78a48021dcfb17222`.
- Studio Hermes source: `a6d60eda2aa6d0bf59189a79647ca8e35600a141`.
- Native bridge: Studio manifest revision 7, five Hermes files plus
  `afterwords_native.py`; `prepare-hermes-native.py --variant studio --check`
  reports every path and the helper `current`.
- The local-only native hook was installed with a retained rollback, then the
  supervised gateway was restarted and reported healthy.
- The managed Claude/Codex/AGy/OpenCode runtime readback matches source;
  `voice_resolution.py` is present at SHA-256
  `7eb21e7ac528b84ec3f2ba08e37a5f45ecd8766bedc7d1f23f117ccf1704daaa`.

Unrelated Hermes modifications (`agent/coding_context.py` and
`scratch-commit.log`), the repository's personal `.afterwords`, the Fish QA
tree, and `voices/elon-musk-ref.wav` were preserved.

## Operational evidence

| Property | Observed result |
| --- | --- |
| Server | `/health` ready, Qwen 0.6B loaded, 198 voices |
| Direct synthesis | Seven-of-Nine request produced 5.36 s, mono 24 kHz PCM; SHA-256 `a2c2c9333164ca8ba78d0c94d63b26cf9f7a64d1d5998f248016726bf2a6ea3e` |
| Modern Hermes route | Two sentences produced two captured, decodable artifacts; provider playback calls 0; global mute untouched |
| Playback arbitration | Audible/muted/stale-lease modes invoked the player 1/0/1 times; all leases released |
| Empty-owner publication | Five-second age gate is installed in native, hook, provider and managed-worker owners; deterministic fresh-lock non-reap tests pass |
| Mute | Automatic playback remained muted during the real Hermes turn while synthesis and archival continued |
| Real Hermes turn | 713-character response preserved from first through final sentence as two valid MP3 chunks, 20.8 s and 18.0 s |
| Casting/isolation | Task-local Hermes session/project routing and concurrent profiles pass; packaged managed-runtime AGy mapping selects `bill-potts`, while `agy: none` performs no synthesis |
| Cancellation | Handler cancellation terminates owned playback before exact-token lease release; deterministic replacement-owner tests cover handler and native helper |
| Archive completeness | Completion sidecars publish only after all requested chunks archive; partials remain non-eligible evidence |
| Feed | One fresh QA group only; scheduled run exit 0; byte-bound attempt journal and `hermes:<stem>` plus `:telegram` success markers; no in-flight state; post-run zero eligible sends |

The playback verifier establishes player-process behaviour, not that a person
heard or approved the sound. The feed receipt establishes Hermes CLI acceptance,
not that a person opened or listened to the Telegram message.

## Historical backlog disposition

The live pre-transition state contained 4,353 legacy Hermes chunk groups plus
three newly exposed complete groups. A mode-private receipt added 4,356 logical
exclusion markers without sending or deleting their source assets; seen-state
count moved from 9,442 to 13,798. Six transcript-only Hermes groups have no
audio. They are preserved, hash-receipted separately as
`incomplete_preserved_not_delivery_eligible`, and remain visible as deferrals.

The issue's old claim of 1,226 complete unseen Claude responses is historical
and cannot be treated as current truth. The live archive retained only 142
Claude groups in its stated 2–20 November date range. Filename-only censuses of
the encrypted 22 and 24 November backups contain 592 and 654 Claude completion
sidecars overall, but both contain exactly 142 from 2–20 November. Thus the
claimed 1,226-item date-bounded corpus is absent even from the closest pre- and
post-issue snapshots; it was not a trustworthy inventory. No missing historical
item is being relabelled as delivered, and no historical corpus was bulk-notified.

## Independent review and agent-crack findings

Independent Codex review found and drove repairs for the modern Hermes verifier
layout, same-process replacement-owner lease deletion, self-authored manifest
trust, mute-safe capture, and unreachable shell messaging ownership. AGy then
found that the managed runtime omitted `voice_resolution.py`, allowing installed
casting and `voice: none` to fail open even though repo-local tests passed. The
packaging list, installed runtime, status agreement, and isolated packaged-worker
tests were corrected before acceptance.

The canonical source suite completed with 1,126 passed and 2 skipped. Linux CI
first exposed the missing GNU `stat` fallback, then proved that a failed GNU
interpretation of the BSD probe could emit a changing filesystem report before
the fallback ran. Each dialect's output is now quarantined until that probe
succeeds; the poisoned-output and six-way concurrency regressions pass locally.
The final exact head must also pass CI before merge.
