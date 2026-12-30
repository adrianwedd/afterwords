# Native Hermes consumer bridge

The Afterwords command returns an artifact to several different callers. A
profile-wide `AFTERWORDS_PLAYBACK_OWNER=hermes` cannot distinguish an ordinary
CLI tool from the native sentence speaker. The bridge scopes ownership to each
native synthesis invocation using a ContextVar, then exports that identity only
to its command subprocess. Gateway attachment delivery remains separate.

The retained patch targets the exact installed Hermes files recorded in
`native-command-playback.json`. It covers the native synchronous sentence
pipeline and both fallback CLI speech consumers. The actual consumer invokes
`native_playback`, which checks the automatic mute flag and acquires the same
mkdir/PID lease used by the shell workers. A native provider does not acquire
that lease while synthesising. This avoids synthesis waiting on its own consumer.
Ordinary CLI tools retain provider playback and profile-local archives; native
speaker artifacts go to `consumer-delivered`, outside the feed poller's scope.

## Revision 2: a missing bridge fails before audio, it does not degrade

Every patched call site reaches the bridge through one guard,
`_afterwords_bridge()`. A missing `afterwords_native`, or one that has lost
`native_synthesis`/`native_playback`/`command_environment`, raises `RuntimeError`
naming the reinstall command **before** any synthesis or playback. There is
deliberately no fallback to stock playback: stock playback bypasses the mute
flag and the shared lease, so degrading would trade a loud failure for silent,
unguarded audio. The tests assert the strong property — with the bridge absent,
zero synthesis calls, zero playback calls, and no lease is created.

Known limitation, deliberately not papered over: Hermes' per-sentence pipeline
catches exceptions from its synthesis step and logs them. A missing bridge
therefore surfaces there as a log line rather than an exception in the UI. The
audio invariant still holds (nothing plays); `--check` exists so the condition is
caught before it becomes that log line.

## Preparation works over any recognised installed state

```sh
python scripts/prepare-hermes-native.py \
  --hermes-root "$HOME/.hermes/hermes-agent" --out NEW_PRIVATE_DIRECTORY
```

Staging starts by hashing the live installed file. A pristine file is accepted
only when it matches `before_sha256`; an already patched file is accepted only
when it matches a recorded revision and reverse-applies to the recorded base.
The full 40-character Hermes HEAD must equal `installed_base`. This deliberately
refuses dirty manifest-owned files instead of hiding them behind `git show`.
The staged output is then hash-checked against `after_sha256`.

Install only during an approved runtime transition: retain every manifest-owned
file, copy the staged replacements and `afterwords_native.py` into Hermes, read
back every hash, and restart affected consumers. Studio currently owns five
Hermes files plus the helper; the historical M5 layout owns four plus the
helper. Existing processes retain imported modules. Do not claim this bridge is
active merely because preparation or tests pass. Rollback restores exactly the
named retained files and the previous helper state.

## Post-update verification (two commands, no new framework)

```sh
python scripts/prepare-hermes-native.py --hermes-root "$HOME/.hermes/hermes-agent" --check
```

`--check` prints a JSON receipt naming each file's state — `current`,
`superseded` (an older revision is installed), `pristine`, `missing`, `changed`
— plus the helper's state, and exits non-zero unless everything is current. It
never writes. Run it after `hermes update`: the update restores the patched
files, so `current` is the expected result and anything else names the exact
file to look at.

For behavioural evidence rather than hashes, use the existing sentence-route
capture (`scripts/verify-hermes-sentence-route.py`) and, when audible output is
acceptable, `scripts/verify-hermes-playback-invariants.py`. The latter records
synthesis, playback invocation and player success separately for the audible,
muted and stale-lease paths, and states plainly that it is not acoustic
acceptance.

Tests exercise the staged **actual installed consumer code**, with artifact
creation and speaker output captured locally. They cover mute, a live shared
lease, release on failure, per-call ownership, ordinary tool calls, absent and
incomplete bridges, and preparation over a superseded installation. They stage
from the recorded base, so `tests/test_native_consumer_bridge.py` is usable as a
regression gate on a host that is already running the patch. They do not send
messages or establish acoustic acceptance. The patch is maintained here as an
explicit local compatibility dependency, not an upstream Hermes release claim.
Applying it is part of the final runtime approval, not preparation.

The preparer selects the manifest by full Hermes commit. The original M5
manifest covers ae2a81c, Studio covers a6d60eda and the latest M5 layout covers
d8778557. The latter two share a directory layout. Each file must still match
a recognised hash. A prepared copy outside Git must carry the exact canonical
manifest and matching files.

Revision 8 covers the synchronous command provider, both CLI fallbacks, the
macOS temporary WAV playback path and the gateway response passed to the end
hook. It preserves the upstream failure callback and reported artifact path.
Staging and running isolated playback tests leave the live gateway untouched.

## Revision 9

The synchronous sentence worker keeps its place in Hermes' existing FIFO
while another process owns playback. It retains the audio file until the
lock becomes available, mute takes effect or the reply is cancelled. The
worker checks the stop event again after acquiring the lock. Whole-file
fallbacks without a cancellation event keep their bounded wait.

Re-stage and install the helper and matching speaker together. Restart the
affected consumers when idle. An earlier installation does not update itself
when the Afterwords repository changes.

The verification scripts select the environment recorded in the checkout's
Hermes package manager facts. A missing or broken selected environment must
be investigated before accepting a playback receipt. The sentence and
gateway probes also support explicitly provisioned unmanaged checkouts.
