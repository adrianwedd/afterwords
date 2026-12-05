# Independent review brief: Afterwords reconciliation

Review the exact checked-out Afterwords source and report only evidence-backed
findings. This is a read-only adversarial review: do not edit, install, restart,
send audio, mutate GitHub, delete archives, change feed state, or touch untracked
voice assets.

The target outcome is trustworthy installed voice behaviour, not merely green
fixtures. Inspect the source and tests for:

- persona, project and exact-session casting, including `ffai-<slug>` profiles;
- concurrent session isolation and deliberate `voice: none` silence;
- mute enforcement, shared playback arbitration and cancellation ownership;
- synthesis completion, partial-output handling and archive completeness;
- feed delivery custody, corrupt state, crash recovery, historical backlog and
  any path that could rediscover or bulk-send old audio;
- Hermes source-layout compatibility, installation rollback and detection when
  upstream paths or contracts change;
- weakened, self-fulfilling or lower-layer-only tests and claims that outrun the
  exercised runtime.

Prior review receipts apply only to the SHA they name. Give each finding a
severity, exact file and line, minimal reproduction, impact, and smallest safe
fix. Distinguish confirmed findings, plausible risks and unknowns. If no finding
is supported, say what was actually checked rather than declaring the system
operational.
