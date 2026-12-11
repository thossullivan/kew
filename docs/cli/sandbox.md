# kew sandbox

`kew sandbox` holds the tooling for the container a contained dispatch runs
in. Use it to build a runner image, set up the network, or prove the container
path works before you route work at it.

```text
Usage: kew sandbox COMMAND [ARGS]...
```

## Recorded posture

Every `sandbox_resolved` event carries `attempt_number` and a unique `posture_id`.
Direct contained routes retain `operator-managed-unverified` / `operator-asserted`.

Regular dispatch and the four agent flows share the sidecar lifecycle:

1. Persist the retry's attempt number before writing pending posture.
2. Write `unavailable` / `pending-sidecar` and read that exact event back before setup.
3. Admit both the worker and its route profile.
4. Write `sidecar-certified` / `sidecar-admission` and read that exact event back before worker execution.

An absent pending record refuses setup.
An absent promotion record refuses the attempt before worker execution.
The refusal names the missing durable posture and emits `sandbox_posture_refused` with its attempt number.
Refusal recording remains subject to audit-store availability.

Run details, JSON and HTML evidence packs, and the TUI select the latest attempt's newest posture event.
They reject earlier attempts' certification even when someone appends that stale event later.
Missing current-attempt posture renders pending posture and unavailable egress.
Legacy events without an attempt number apply only to attempt one.
The TUI refreshes selected posture each second without requiring another selection.

## kew sandbox build

Build a runner image with `docker build` from inputs shipped inside `kew-cli`.
No source checkout is required.

The default tag is the digest pin for the packaged inputs.
Claude Code uses `kew-agent:docker-<digest12>`.
Codex uses `kew-agent-codex:docker-<digest12>`.
fx uses `kew-agent-fx:docker-<digest12>` (Node-free native binary image).
Use `--tag` with `--unpinned` to select another output tag.

```text
Usage: kew sandbox build [OPTIONS]

Options:
  --runner TEXT  Packaged image runner: claude-code or codex.
  --tag TEXT     Output tag. Defaults to the packaged input digest pin.
  --unpinned     Allow --tag to differ from the packaged input digest pin.
```

The digest covers each expected filename, byte sequence, and executable bit.
The built image carries the full digest as the label `dev.kew.agent-image-inputs`.
Before a container is created for a `docker-<digest12>` tag, kew reads that label
and refuses an image whose label is missing or names other inputs.
The command validates the packaged manifest before any Docker action.
It refuses links, special files, missing files, extra files, and mode changes.

An explicit tag must equal the digest pin by default.
`--unpinned` permits another tag for local inspection.
The command warns that such a tag is not the packaged pin.
Dispatch runs it only when `[sandbox] image` or `images.<runner>` names it.
With `[sandbox] network = "open"`, the command reports full egress instead of the network check.

The command checks whether the `kew-allowlist` network exists.
It never creates or modifies that network.
If the network is absent, the command prints provisioning instructions.
Provision a restricted network for approved inference endpoints and GitHub.
A plain bridge has unrestricted egress and is not an allowlist.

Success output includes the tag and the full immutable image ID.
The command checks daemon availability before starting the build.
Exit code `2` means a prerequisite prevented the build.
Exit code `1` means the build ran and failed, including image verification failures.

| Exit code | Build outcome |
| --- | --- |
| `0` | Image built and verified. |
| `1` | Build ran and failed. |
| `1` | Built image verification failed. |
| `2` | Docker missing. |
| `2` | Docker daemon unreachable. |

```bash
kew sandbox build
kew sandbox build --runner codex
kew sandbox build --tag local/claude:test --unpinned
```

## kew sandbox network

Create the `kew-allowlist` network that contained dispatch attaches to, on the
`[sandbox] runtime` you configured (`docker` or `podman`).

```text
Usage: kew sandbox network [OPTIONS]

Options:
  --check  Report whether the network exists; create nothing.
```

The command creates a bridge network: `<runtime> network create --driver
bridge kew-allowlist`. That is the network the doctor's `allowlist-network`
check looks for. A plain bridge still fails that check, and every credentialed
container launch refuses it, until the operator closes or acknowledges egress.

It is idempotent. When `kew-allowlist` already exists, the command reports it
and changes nothing, whatever the network's shape. A create that races another
creator reads the network back and reports it present.

kew installs no firewall rules on the network. A plain bridge gives the
container full egress while it holds your provider key, and the command warns
when the network it created or found is one. kew cannot see a host firewall
you add, so a filtered bridge still needs `acknowledge_open_egress = true`.
Alternatively, attach an internal network where inference does not need direct
egress.

| Exit code | Outcome |
| --- | --- |
| `0` | The network was created or already exists. |
| `1` | `--check` found the network absent. |
| `2` | Runtime missing or unresponsive, the create failed, or `[sandbox] network` is not `"allowlist"`. |

**Example:**

```bash
kew sandbox network
kew sandbox network --check
docker network inspect kew-allowlist
```

## kew sandbox smoke

Launch one container end-to-end and report the first failing layer. This proves
the LIVE sandbox path that unit tests can't: runtime resolution, image presence
(built from packaged inputs when a standard tag is absent), container launch,
and the
prompt-file handoff, plus a probe that the agent user's HOME is writable
(the tmpfs mount that keeps Claude Code's Bash tool and git working under the
read-only root). The container only echoes the mounted prompt file and
touches its own HOME, so **no API key is required** for those layers. A final
env-only `auth` layer then
checks that a real dispatch could authenticate: containers cannot inherit CLI
login, so either `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` (from
`claude setup-token`) must be exported.

```text
Usage: kew sandbox smoke [OPTIONS]

Options:
  --runner TEXT  Runner whose containment to prove; its image comes from
                 [sandbox] images.<runner> (default: claude-code).
  --no-build     Fail (don't build) if the configured image tag is absent locally.
```

Exit code `0` means success. Exit code `2` means the runtime prerequisite is missing.
Exit code `1` means the smoke ran and a later layer failed. Failures name the failing layer.

| Exit code | Smoke outcome |
| --- | --- |
| `0` | Smoke completed with success. |
| `2` | Missing runtime prerequisite (`runtime` layer). |
| `1` | Smoke ran; the `image`, `launch`, `execution`, or `auth` layer failed. |

The image is resolved through the same runner-aware resolver dispatch uses
(`[sandbox] images.<runner>`, falling back to `[sandbox] image` for
`claude-code`), so the smoke always proves the image that a dispatch of that
runner would actually launch. A runner with no mapped image fails at the
`image` layer naming the key to set, and the `auth` layer checks the
credential *that runner* needs in-container. Smoke uses the same packaged
builder for the standard Claude Code and Codex tags. A custom image remains
yours to build or pull.

**Example:**

```bash
# Build a standard image if needed, then smoke-test the container path
kew sandbox smoke

# Require the image to already be present (no local build)
kew sandbox smoke --no-build

# Prove the container image for another runner
kew sandbox smoke --runner claude-code
```

### Prompt handoff

The prompt reaches the agent through a mounted prompt file, not argv: the host
writes it to `<checkout>/.kew-prompt.txt` (mounted at `/work/.kew-prompt.txt`),
and the image entrypoint feeds it to `claude --print` on stdin. See
`kew/src/kew/sandbox.py` and `docker/agent-entrypoint.sh` for the full contract.


### Bounded OpenRouter credentials

Every direct OpenRouter route requires `OPENROUTER_PROVISIONING_KEY` in the host environment.
This applies on the host and in a container.
A plain `OPENROUTER_API_KEY` does not satisfy it.
Kew issues `OPENROUTER_API_KEY` for each run and forwards it by name only.
The launch replaces the host inference value without changing the host environment.
The provisioning value never enters an agent process, container, argv, log, or audit record.
Discovery probes also exclude the provisioning credential.
Detached issuance applies only to direct OpenRouter routes.
The parent resolves the item's runner and inference transport before issuance.
Native Claude, native Codex, and local proxy routes require no bounded OpenRouter key or provisioning credential.
These routes receive no issued-key marker and retain their existing upstream authentication.
Issuance and refusal events record the route decision in `credential_route`.
The driver mints each detached run key before spawning `kew epic _dispatch-node`.
This includes delegation runs.
Children never hold management authority.
Every launcher removes `OPENROUTER_PROVISIONING_KEY`, including launchers for Kew itself.
The parent supplies the bounded secret, `KEW_ISSUED_RUN_KEY_HASH`, and `--run-id`.
The child verifies the issuer hash and secret fingerprint against that run's durable issuance event.
The child records phase `inherited` and neither mints nor revokes the inherited key.
A marker on any excluded route also refuses inheritance.
A mismatch refuses launch with `issued credential mismatch` and publishes nothing.
Missing provisioning or failed issuance refuses direct OpenRouter detached dispatch and releases its reservation.
The parent never substitutes the host inference key after an issuance failure.
Generic helpers strip the bounded key and marker when the dispatch process holds an issued-key marker.
Only explicit dispatch handoff, agent launch, and container launch receive the issued key.
Container arguments forward the key by environment name; helpers such as `docker inspect` receive no bounded key.

Each key has a finite dollar limit, `limit_reset: null`, and a UTC expiry.
Kew includes BYOK spend in that limit.
The limit uses the effective run cap, including review or remediation overrides.
Without a run cap, Kew uses the configured daily remaining budget.
Expiry uses UTC and covers the complete bounded retry schedule.
Lifetime is `attempts * timeout + 1.25 * sum(backoff intervals) + 300 seconds`.
Tracked runs use `retry.max_attempts` and the effective per-attempt timeout, including overrides.
Backoff intervals are `retry.backoff_base_seconds * retry.backoff_multiplier**i`, for `i` from zero through `attempts - 2`.
The factor 1.25 covers maximum retry jitter. The final 300 seconds provide cleanup grace.
The shared container streamer has one four-hour attempt and no retry backoff.
Kew refuses launch when the remaining retry schedule exceeds the remaining key lifetime.
Kew also checks each attempt's timeout immediately before process execution.
Nonfinite or unrepresentable lifetimes are refused before issuance.
Retries share one key and one total spend ceiling.
Detached key revocation runs on the next driver tick after terminal status or expiry.
The reconciler reads bounded pages through an issuance index and indexed run lookups.
Large backlogs can require additional ticks.
Successful revocations are skipped; failures retry at most once per hash per tick.
Driver exit also attempts reconciliation, including exceptional exits.
Active detached children keep their keys when the parent exits.
The standalone delegation watcher reconciles terminal and expired keys once per pass.
Watcher exit reconciles again, including exceptional exits, while preserving running children.
A shared seen set prevents duplicate revocation attempts within one pass and its exit cleanup.
If no driver or watcher returns, the key's own expiry is the backstop.
The parent records issuance with `issued_by="driver"` and revocation through `sandbox_resolved` events.

Foreground runs revoke the key at run end, including failed and interrupted runs.
Expiry bounds failures where revocation cannot complete.

The route profile records the key hash and bounds, never the key value.
The `sandbox_resolved` issuance and revocation events record the same identity.
Revocation records `credential_issuer.revoked` and a safe failure reason when needed.
The profile uses `issued:openrouter:<hash>` and requires matching attempt issuance evidence at launch.
Publication requires recorded successful revocation; missing or failed revocation holds publication with `issued_key_unrevoked`.
A later retry releases publication after successful revocation evidence arrives.
Raw ambient `env:` credentials publish only a head the host scanned clean immediately before the push.
See [Publication output scan](../security.md#publication-output-scan).
Direct OpenRouter runs require host `OPENROUTER_PROVISIONING_KEY` before launch, contained or not.
Missing provisioning causes `OpenRouter provisioning key required for direct routes` and exit 2.
The refusal records a `refused` run row and releases its reservation.
See [Configuration](../configuration.md) to configure external proxy or runner credentials.
Every container environment removes ambient `OPENROUTER_API_KEY` before explicit bounded-key injection.
Uncontained/native host launches also remove ambient OpenRouter credentials.
The audit records `credential_issuer: null` with reason `no provisioning key`.
Local proxy routes, Claude OAuth, and native Codex retain their existing credential handling.
