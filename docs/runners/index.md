---
description: The coding agents kew can run, what each one is for, and how each one is contained.
---

# Runners

kew can run several coding agents. This page lists the supported runners, what
each one is for, what each reports, and how each is contained.

kew is **runner-agnostic**. It owns the queue, standalone clone isolation,
budgets, security hook, tamper-evident audit log, and governance. It treats the
coding agent as a pluggable, supervised subprocess.

The pre-dispatch budget caps, the audit log and the `kew stop` latch apply to
every runner; the caps count only the spend a runner reports. Approval gates
apply when `[approval] threshold_usd` is set. The in-run cost watchdog can stop
a run only on a runner that reports cost: the
[capability manifest](#runner-capability-manifest) lists each runner's cost
signal.

Containment differs by runner. The security hook is a Claude Code hook.
External-containment runners use containers. Official Codex uses its own
sandbox. Unavailable containment routes fail closed. Host-execution paths listed
in [Security](../security.md#sandboxed-dispatch-credential-posture) have no kew
guard.

> Governance that lives inside one vendor's console governs one vendor. kew keeps budgets, audit, approval, and the kill switch **outside** the runner, cloud or local. What each control can measure depends on what the runner reports.

## Supported runners

| Runner | Use it for | Models | Config section |
|--------|-----------|--------|----------------|
| **`claude-code`** *(default)* | Deep Claude integration with session resume and structured events | Claude | `[agent.claude_code]` |
| **`codex`** | Official OpenAI Codex CLI, explicitly selected and host-brokered | Authenticated Codex models | `[agent.codex]` |
| **`fx`** | Node-free native Zig runner (`vercel-labs/fx`) with ephemeral `FX_HOME` isolation for Switchyard, local proxies, and multi-provider models | Provider- or proxy-configured | `[agent.fx]` |
| **`custom`** | Generic external harness adapter (`kew-events/v1` JSONL or plain stdout) and self-hosted endpoints | Operator-configured | `[agent.custom]` |

## Runner capability manifest

This manifest records implemented behavior from `RUNNER_CAPABILITIES`.
These are adapter declarations, not current route readiness.

| Runner | Resume | Telemetry | Cost signal | Loop behavior | Containment requirement |
| --- | --- | --- | --- | --- | --- |
| `claude-code` | `session` | `activity`, `tool_use`, `tokens`, `terminal` | `native_total` | `native` | `external` |
| `codex` | `session` | `activity`, `tool_use`, `tokens`, `terminal` | `unavailable` | `native` | `native` |
| `fx` | `none` | `activity`, `tool_use`, `tokens`, `terminal` | `estimated_total` | `native` | `external` |
| `custom` | `none` | `activity`, `tool_use`, `tokens`, `terminal` | `estimated_total` | `native` | `external` |

`session` resume means the adapter retains a session identifier.

These declarations exclude verification, review, publication, metering, tracker workflow, and exclusion evidence.
Those controls belong to separate workflow owners.
Native containment does not imply container execution.
Unpriced local inference does not mean zero operating cost.
An unavailable native dollar total does not mean absent token accounting.

## Runner security capabilities

This table is generated from each runner's security capability declarations.

| Runner | External container | Native containment | Command guard | Credential names | Network support |
| --- | --- | --- | --- | --- | --- |
| `claude-code` | yes | no | yes | `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` | yes |
| `codex` | no | yes | no | none | yes |
| `fx` | yes | no | no | `KEW_FX_API_KEY` | yes |
| `custom` | yes | no | no | `KEW_CUSTOM_API_KEY` | yes |

External network support means the container path accepts Kew's network boundary.
Native network support means the runner enforces its own boundary.
Command guard support does not prove that a checkout loaded the guard.
The run posture records `loaded` only when the target matches the trusted hook.

## Runner comparison

The following table compares the available runners to help you choose the right one for your needs:

| Runner | Provider(s) | Cost | Best for |
|--------|-------------|------|----------|
| **Claude Code** | Anthropic | Metered | Hard work |
| **Official Codex** | OpenAI direct | API-equivalent included-plan value | Explicit host dispatch |
| **fx** | Multi-provider, Switchyard, or local proxy | Estimated from usage or unpriced | Node-free container runs, Switchyard, and local models |
| **Custom** | Operator-configured | Reported or unpriced | Custom harnesses and self-hosted routers |

Each runner is a thin adapter (in `kew/runners/`) that kew shells out to and supervises. Per-runner options - binary path, extra flags, provider knobs - live in that runner's `kew.toml` section; see [Configuration](../configuration.md).

## External proxy transport

Direct provider connections remain the default. To route `claude-code`, `codex`,
or `custom` through an external OpenAI- or Anthropic-compatible proxy (such as
Switchyard, LiteLLM, Ollama, or vLLM), set `[inference_transport]` with your
proxy's `endpoint` and `route`, or set `[agent.custom]` `base_url` / `base_url_env`.
kew forwards only the child-local endpoint override and never writes user or
project CLI configuration. Runner-reported token counts and kew's pricing table
remain the accounting authority.

## Running a runner in a sandbox

With `[sandbox] enabled = true`, kew selects the runner's declared containment requirement.
External containment runs in a container image.
Native containment can remain on the host.
An unavailable containment route fails closed.
Container execution uses a fixed, normative host interface.
See the [container entrypoint contract](../sandbox-entrypoint-contract.md).
Use that contract when you build a new agent image.
Per-runner variation belongs *inside* the image, not in kew.

!!! warning "Containability is declared per runner"

    A resolved container runner needs both a mapped image and a nonempty
    approved credential declaration. Missing either half fails closed. Official
    Codex declares runner-native containment in code instead: on `docker` and
    `podman` it stays on the host under Codex `workspace-write` and records
    posture `native`; mapping an image is neither required nor used.
    Configuration cannot grant any runner native status.

    Do not route a non-Claude runner through the legacy single `[sandbox].image`;
    use an explicit `[sandbox.images]` mapping and the runner's own declared
    credential. No runner borrows the Claude image or credential.

## Routing

Set a `default` runner, then optionally route by issue **complexity** (`simple` / `medium` / `complex`). Each tier can pick its own runner and model:

```toml
[routing]
default = "claude-code"                                                   # default runner
simple  = { runner = "custom",      model = "local/qwen3-coder:30b" }     # local/custom harness for easy issues
complex = { runner = "claude-code", model = "claude-opus-5" }             # strongest for hard issues
```

A tier may be a full `{ runner, model }` table or a bare string shorthand (`medium = "claude-code"`). kew classifies each issue's complexity (from labels / heuristics) and picks the matching tier, falling back to `default`.

### Inferring the runner from the model

If you set only a **model**, kew infers the runner from the model name:

| Model prefix | Runner |
|--------------|--------|
| `claude-*` | `claude-code` |
| `local/*`, `custom/*`, `ollama/*` | `custom` |

`codex` is never inferred; select it explicitly under `[routing]` or `[agent]`.

## Cost & honesty across runners

kew records runner dollar signals when available.
The signal can be a total, an increment, or a runner-produced estimate.
Some runners report token usage without a native dollar total.
Unpriced local inference still uses hardware and electricity.

Costs are **list-price/API-equivalent**, not necessarily your actual bill.
See the value-leverage framing in [`kew report`](../cli/report.md).
The per-model scorecard compares your fleet's merge rate, review cycles, and cost per merged PR.
Run `kew report --models` to view that scorecard.

## Next

- [Official Codex runner](codex.md) - official login, native sandbox, and host publication.
- [Configuration](../configuration.md) - routing and all `[agent.<runner>]` sections.
