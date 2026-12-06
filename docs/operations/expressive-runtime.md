# Expressive runtime operations

The expressive lane is maintained, resumable research infrastructure. It is
not part of the production Qwen service's availability contract and does not
run continuously without a consumer.

## Consumers and lifecycle

| Service | Established consumer | Address | Resource/lifecycle contract |
| --- | --- | --- | --- |
| Production Qwen | Local API clients and managed agent integrations | `127.0.0.1:7860` | Login service; this document and the expressive controller never stop or restart it. |
| Expressive sidecar | Local Fish research requests from the isolated API | `127.0.0.1:7861` | On demand. The supervisor is small when idle; the model worker loads on first request and can be released independently. |
| Expressive API | Local qualification tools and the M5 Vixen route | `127.0.0.1:7862` | On demand. Loads the private expressive gallery and its explicitly configured backends. Stop after the research session. |
| M5 reverse tunnel | The configured M5 Vixen profile, when M5 is reachable | Studio `7862` to M5 loopback `17862` | Explicit opt-in with `--with-m5`; never implied by local research and never left retrying an unavailable host. |

The 6 December 2026 Studio inventory found no continuously running local
consumer of ports 7861 or 7862. Before transition, the idle sidecar and API
processes used approximately 16 MiB and 25 MiB RSS respectively, but the
resident MLX model allocation was the material cost. The M5 tunnel had recorded
26,530 failed reconnect attempts while the remote SSH endpoint was unavailable.
These observations justify on-demand activation; they are not capacity promises.

The sidecar worker is deliberately lazy. `worker_alive: false` with an otherwise
healthy sidecar means no model is resident, not service failure. `release`
unloads only an idle model worker; it does not stop the API or production.

## Operator commands

The installed plists must have both `RunAtLoad` and `KeepAlive` set to `false`.
The controller refuses persistent definitions.

```bash
afterwords expressive status
afterwords expressive start             # local sidecar + API
afterwords expressive release           # release an idle model worker
afterwords expressive start --with-m5   # local services plus explicit tunnel
afterwords expressive stop              # tunnel, API, sidecar
```

Local startup is transactional. If a newly bootstrapped service does not become
healthy, the controller stops only the jobs started by that invocation. It does
not stop a pre-existing research session. The M5 tunnel is started only after
the local services are healthy.

Prepare or refresh definitions without loading them:

```bash
.venv/bin/python scripts/prepare-expressive-services.py \
  --out var/expressive-voice/service-plists-CURRENT \
  --peer m5-tb --tailscale-ip CURRENT_M5_TAILSCALE_IPV4
plutil -lint var/expressive-voice/service-plists-CURRENT/*.plist
```

Read the current Studio infrastructure runbook before substituting addresses.
Use the direct Thunderbolt alias only when the cable is present; otherwise use
the current Tailscale identity. Do not revive old LAN addresses.

## Cold-start and rollback contract

An on-demand service is not maintained if it can only restart while a previous
process still holds its model. Before calling the lane resumable:

1. Verify the exact pinned model snapshots are complete in the Hugging Face
   cache.
2. Start from all three jobs stopped and require healthy sidecar and API
   readback.
3. Exercise one real synthesis with the requested expressive backend and retain
   its backend header and valid audio receipt.
4. Release the idle worker, stop the jobs, and confirm production health and PID
   are unchanged.

The retained Studio rollback definitions live below
`var/expressive-voice/service-rollbacks/`. To roll back the lifecycle policy,
restore the exact saved plists and read them back before loading. Do not modify
the production plist as part of expressive rollback.

## Studio cold-start receipt — 6 December 2026

- Hugging Face verification checked all 14 files at Qwen revision
  `50f45ef0047cde7e84c2ef04326acb8ada2436a7` with no missing files.
- From all expressive jobs stopped, the sidecar and API became healthy and the
  API reported 240 private/research voices. The M5 tunnel remained stopped.
- A real `fish-elon-musk` request returned `x-backend: fish-drama3` and a valid
  3.715-second, 44.1 kHz mono WAV with SHA-256
  `c3686d4c8ab2c9e5963b32d6a64ee1f7d5f3c5c1a4123ecc30e95446defccf2d`.
  This is execution evidence, not listening or public-release acceptance.
- `afterwords expressive release` changed the sidecar from
  `worker_alive: true` to `false`. `stop` then closed ports 7861 and 7862.
- The production server stayed healthy on PID 92675 with 198 voices; it was not
  restarted during installation, cache repair, synthesis, release or stop.
