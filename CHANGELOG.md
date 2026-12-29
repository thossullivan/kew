# Changelog

kew follows [Semantic Versioning](https://semver.org/) from 1.0.0.

<!-- version list -->

## 2.6.0

### Added

- Flight Recorder Proof Review Workspace on `/runs/[id]`
  (`frontend/src/lib/components/RunProofPacketCard.svelte`,
  `frontend/src/lib/runs/proof-packet.ts`,
  `frontend/scripts/ui-checks/run-proof-packet.mjs`, and `target_commit_sha`
  on `/api/proofs` in `kew/src/kew/service/proofs.py` / `kew/openapi.json`)
  showing commit-matched proof receipts, proof checklist status, and flagged
  gate/contract paths above run events while keeping raw code diffs collapsed.
- Rung 4 formal verification harnesses and receipt producer (`prover="kani"`):
  six `#[cfg(kani)]` harnesses across `crates/kew-boundary/src/`
  (`canonical.rs`, `timestamp.rs`, `tree_hash.rs`, `audit_chain.rs`),
  `kew/src/kew/formal_proof.py`, `kew/scripts/emit_kani_receipt.py`, and
  `docs/proof.md` emitting signed `proof-receipt/0.1` (`kind="formal"`)
  artifacts verified by both Python `verify.proof_gate` and native Rust
  `kew-boundary`.

## 2.5.0

### Added

- Zero-dependency stdio MCP server (`kew mcp` / `kew mcp serve` /
  `kew mcp tools`, `kew/src/kew/mcp_server.py`, `kew/src/kew/cli/mcp.py`,
  `docs/cli/mcp.md`) exposing strictly the 7 read-only governance tools
  (`kew_govern_review`, `kew_govern_classify`, `kew_govern_merge_check`,
  `kew_govern_verify_receipt`, `kew_doctor_standalone`, `kew_boundary_status`,
  `kew_shadow_report`) without adding any runtime dependencies beyond `typer`
  and `pydantic`.
- Drop-in `kew-govern` GitHub Composite Action
  (`.github/actions/kew-govern/action.yml` and
  `.github/actions/kew-govern/format_packet.py`, documented in
  `docs/cli/govern.md`) that reviews pull requests, verifies optional signed
  `proof-receipt/0.1` artifacts, and posts or updates a sticky Proof Packet
  comment (`<!-- kew-govern-proof-packet -->`).

### Changed

- Added `.github/actions/` to `DEFAULT_MERGE_GATE_PATHS` in
  `kew/src/kew/config.py` so composite action changes are protected alongside
  `.github/workflows/`.

## 2.4.1

### Added

- Web console Model scorecard & routing advisor section on the Health page
  (`frontend/src/lib/components/ScorecardCard.svelte`, demo/fixture payloads,
  and the `health-scorecard` Playwright UI check) with copyable `[routing]`
  TOML snippets when a lane recommends a promotion.
- `kew govern keygen` for generating Ed25519 receipt signing seeds (`0o600`
  regular files via `O_NOFOLLOW`, never printed to stdout/JSON) and standalone
  `--pubkey-hex` / `--key-id` verification on `kew govern verify` and
  `kew govern verify-receipt` without requiring `[verify.proof_gate]` in
  `kew.toml`.
- `kew doctor --standalone` check profile (`STANDALONE_CHECK_IDS`) for
  governance-only repositories without container, runner-credential, or
  `dispatch.db` checks.

### Changed

- Refreshed `kew.dev` landing page positioning (`www/src/lib/Hero.svelte`,
  `Install.svelte`, `runners.ts`, `+page.svelte`) around standalone
  governance, signed proof receipts, model scorecards, and the `fx` runner.
- Distinguished `tier_not_in_auto_merge_tiers` from
  `tier_requires_human_review` in `kew/src/kew/standing_merge.py` when a
  `standing_rule` tier (such as `elevated`) is excluded by `[policy]
  auto_merge_tiers`.

### Fixed

- Escaped Rich markup in `kew govern verify` / `verify-receipt` help text so
  `--help` displays the full description cleanly.

## 2.4.0

### Added

- Fail-closed standing-rule auto-merge eligibility and audit attestation
  (`kew/src/kew/standing_merge.py`, `PolicyConfig.standing_rule_auto_merge` /
  `auto_merge_tiers` rejecting `critical`, `kew govern merge-check`, and
  hash-chained `standing_rule_merged` / `standing_rule_refused` audit events).
- Agent-native `kew govern skill` (`install` / `print --manifest`) packaging
  the standalone `kew-govern` `SKILL.md` and deterministic JSON tool manifest
  with atomic `O_NOFOLLOW` installation for external coding agents.
- Playwright behavioral proof bundles (`npm run ui-check:proof` /
  `frontend/scripts/emit-proof-bundle.mjs`), read-only `GET /api/proofs` and
  `GET /api/proofs/artifact/{name}` (`O_NOFOLLOW`, per-request SHA-256
  re-verification, strict media allowlist and `nosniff`), OpenAPI contract
  updates, Svelte `ProofReceiptsCard` on the Health page, and the
  `health-proofs` Playwright UI check.
- Actionable routing advisor `kew report recommend`
  (`kew/src/kew/routing_advisor.py`) and read-only `GET /api/scorecard`
  Console API endpoint (`kew/src/kew/serve/api_scorecard.py`).
- Tier-A Hypothesis invariant proof-receipt producer
  (`kew/src/kew/invariant_proof.py`, `kew/scripts/emit_invariant_receipt.py`)
  emitting signed `proof-receipt/0.1` (`kind="invariant"`,
  `prover="hypothesis"`) verified by both Python `verify.proof_gate` and
  native Rust `kew-boundary verify-receipt --kind proof`.

### Fixed

- Restored `kew schema`, `kew govern skill print --manifest`, and
  `scripts/www_command_index.py` compatibility across Typer `0.24`–`0.30+`
  (`kew/src/kew/cli/schema.py`), producing byte-identical schema output on
  unpinned PyPI installs.

## 2.3.0

### Added

- `kew boundary install` and `kew boundary status` (SHA-256-verified GitHub
  Releases installer with offline `--from-dir` support) plus a
  `boundary-verifier` check in `kew doctor`.
- `kew govern emit-receipt` with pure-stdlib RFC 8032 Ed25519 signing (zero new
  runtime dependencies) and dir-fd `O_NOFOLLOW` content-addressed artifact
  verification in `kew govern verify-receipt --artifacts-dir`.
- Opt-in `[policy] enforce = true` risk-tier and offline `govern review`
  integrity enforcement plus `[verify.proof_gate]` receipt verification in
  `pre_review_gate.py`.
- Web Console `/api/health` governance posture fields and Health UI governance
  posture card (active boundary verifier, policy enforcement mode, and shadow
  policy readiness) with a `health-governance` Playwright UI check.

### Changed

- Installed SHA-256-pinned `kew-boundary` `v2.2.0` across all three agent
  Dockerfiles (`agent.Dockerfile`, `agent-codex.Dockerfile`,
  `agent-fx.Dockerfile`), replaced `jq -n` in `agent-fx-entrypoint.sh` with
  pure-Bash JSON escaping, enabled `[policy] enforce = true` in `kew.toml`, and
  refreshed OpenAI model lifecycle dates via the live `model-eol-sync`
  workflow.

### Removed

- Removed `jq` from all three agent runtime container images (now both
  Node-free and `jq`-free).

## 2.2.0

### Added

- Standalone governance and proof-plane commands: `kew govern classify`,
  `kew govern verify-receipt`, `kew govern shadow-policy`, `kew govern publish`
  (certify an untrusted workspace against a trusted base and push a host-built
  commit), `kew govern review` (offline diff-integrity and risk-tier review
  with `--shadow` / `--no-shadow`), and `kew shadow` (`report`, `settle`) for
  policy shadow observations and promotion readiness.
- Native Rust `kew-boundary` verifier (`crates/kew-boundary`) covering
  constant-time Ed25519 signature verification, proof-receipt and audit-chain
  verification, Git tree hashing, `O_NOFOLLOW` workspace artifact extraction
  (`extract-artifact`), raw-byte secret scanning (`scan-bytes`), container
  security guard evaluation (`guard`), and `model-eol/0.1` feed evaluation
  (`eval-eol-feed` via `model-eol-scan` v0.16.0), with transparent Python/Bash
  fallbacks and cross-platform release archives plus
  `kew-boundary-SHA256SUMS.txt` attached by the Release workflow.
- Post-merge PR revert tracking (`kew report sync`) and quality-weighted model
  scorecard columns (`Clean merge`, `Reverts`, `Revert rate`, `$/clean PR`,
  `Grade`, and `Review recommendation`) in `kew report --models`.
- Optional offline `[verify.security_gate]` receipt gate, out-of-band
  `kew publication certify`, and host-bound foreground HTTPS publication auth
  blocking cross-host token leaks.
- `model-eol/0.1` feed parsing, retired-route refusal, weekly verified
  `model-eol` sync workflow, and catalog entries for `claude-opus-5-6`,
  `gpt-6.3-astra`, and `gpt-6.2-sol`.

### Changed

- Replaced `jinja2` and `markupsafe` with a strict stdlib prompt template
  engine (`kew.prompt_template`) and replaced direct `rich` imports with stdlib
  table/markup formatting, trimming `kew-cli` runtime dependencies to `typer`
  and `pydantic`.
- Delegated `security-guard.sh`, `docker/extract-artifact.sh`, Ed25519 /
  receipt / audit-chain / tree-hash verification, and publication byte scanning
  to native Rust `kew-boundary` when installed on `PATH`.
- Split hosted static, SAST, complexity, frontend, Rust, and secrets checks
  into `.github/workflows/ci-checks.yml` so PR label transitions never mask
  required checks, and softened the test-quality ratchet to accept reductions
  and legacy test removals while still blocking regressions.

### Fixed

- Recorded resolved `complexity` metadata on container-sandboxed dispatches,
  excluded killed-process reap delays from wait-bottleneck metrics, tagged
  liveness audit actors, hardened risk-tier escalation defaults for governance
  modules, and handled restricted `ps` environments in pytest conftest.

### Removed

- Removed Node.js and npm from all agent runtime container images
  (`docker/agent*.Dockerfile`).

## 2.1.0

### Added

- First-class Node-free `fx` runner (`kew init --runner fx`, pinned
  `agent-fx.Dockerfile`, ephemeral `FX_HOME` proxy isolation, `kew canary
  --runner fx`, OpenRouter provisioning defaults, and Switchyard containment).
- Optional offline `[verify.eval_gate]` pre-review calibration receipt gate
  (`verify.eval_gate`) compatible with `outcome-router`'s `CalibrationReceipt`
  and `EvalGateResult` contract, reading committed git objects with zero host
  code execution and zero new runtime dependencies.
- External-repo dogfooding support across `kew init`, `kew verify`,
  `kew resolve`, `kew ci-fix`, and governed external PR review (including
  custom `[branches] prefix`, Linear work-item keys, and routed check images).

### Fixed

- Hardened host Git containment, untrusted checkout isolation, `.gitmodules`
  filtering, `published_head` output scanning, and templated
  `security-guard.sh` hooks.
- Hardened mixed-runner adversarial review, standalone review reconciliation,
  Linear settlement, `kew serve` Host allowlist, standalone-review console
  links, and SSE stream rewind.
- Hardened crash recovery and stop cleanup: `owner_boot_id` and foreign-run
  liveness guards, stale `exited`/`dead` container cleanup, OpenRouter key
  reconciliation on stop/settle/resume, and SQLite `SQLITE_BUSY` retries.
- Hardened pricing, budgets, wheel diagnostics, and canary checks: dotted
  OpenRouter slug pricing/lifecycle lookup, reconciled cost history filtering,
  weekly and `--force-budget` OpenRouter key clamping, `site-packages`
  provenance guards, and upfront `0700` `--record` canary validation.
- Redacted credentials and URL userinfo from `ci-fix` logs and stored
  `drive_requests` / `run_requests` metadata.

### Changed

- Sharded CI pytest across four parallel runners with combined coverage,
  enforced zero non-directive inline comments across source and tests, and
  refreshed user-facing documentation for v2 clarity.

## 2.0.0

### Added

- Repo-agnostic `kew verify` command that runs configured `[commands]`
  verification gates in any target repository without hardcoded kew-only layout
  assumptions.
- `kew init --acknowledge-open-egress` flag and interactive first-run prompt so
  new repositories can opt into `[sandbox] acknowledge_open_egress = true`
  cleanly during setup.

### Changed

- Focused the control plane around two operator interfaces (agent-native CLI and
  Web Console with the Epic DAG as primary visual engine) and two built-in
  runners (`claude-code`, `codex`) plus a generic `[agent.custom]` CLI/proxy
  harness adapter.
- Externalized self-hosted model routing to external OpenAI/Anthropic-compatible
  proxies (`[inference_transport]` probe + `base_url` forwarding), and moved
  pricing to a lean first-party catalog plus zero-cost `local/` and `custom/`
  prefixes with no scheduled maintenance crons.
- Adopted ephemeral RunsOn AWS Spot CI runners on private runs (falling back to
  `ubuntu-latest` on public/fork PRs) and a 4-layer AI-native verification stack
  with zero-mock Hypothesis invariant suites.

### Removed

- Removed the Textual TUI (`kew tui`), OTLP `ingest/`, built-in `opencode` /
  `hermes` / `pi` / `lemonade` runner implementations, embedded Switchyard
  supervision/benchmarking, legacy `loops/` (`kew loop` / `--loop`), OpenShell
  runtime support, standalone `triage/` classifier, and remote GCP `hosts/`
  provisioning.

## 1.1.1

### Changed

- Package classifier updated from `Development Status :: 3 - Alpha` to
  `Development Status :: 4 - Beta`.
- Scheduled maintenance workflows (`pricing-freshness.yml`,
  `sast-rule-drift.yml`, and `scheduled-audits.yml`) skip cron runs on the
  public repository while remaining runnable via manual `workflow_dispatch`.

### Fixed

- `README.md` and `kew/README.md` now document
  `[sandbox] acknowledge_open_egress = true` and the 1.1.0 egress refusal
  across all credentialed container routes.
- `CONTRIBUTING.md` removes the broken GitHub Discussions link and directs
  questions to GitHub Issues.

## 1.1.0

### Upgrade note

A credentialed container now refuses to start on a network that kew cannot
show is closed. A network is closed when `[sandbox] network = "none"`, or when
`<runtime> network inspect` shows `Internal` true or a `null` or `none`
driver. The `kew-allowlist` network that `kew sandbox network` creates is a
plain bridge. On that network every credentialed container launch refuses
after the upgrade: dispatch on any runner, the adversarial reviewer, review
remediation, `kew resolve`, `kew ci-fix` and epic planning. `kew doctor`
fails `allowlist-network`. Clear the refusal in one of three ways:

- Use the Switchyard sidecar route.
- Make the network internal, where inference does not need the direct route.
- Accept the open egress with `[sandbox] acknowledge_open_egress = true`.
  Each run then warns about the open egress, and `kew doctor` passes
  `allowlist-network` with that warning.

The adversarial reviewer never uses the sidecar, and an internal network
blocks its inference, so for the reviewer only the acknowledgement works. A
host firewall is invisible to kew, so it does not clear the refusal.

The default agent image tag is now `kew-agent:docker-236e8d2ed49d`. kew never
pulls images, so run `kew sandbox build` after the upgrade, and
`kew sandbox build --runner <runner>` for each mapped Codex or OpenCode
runner.

### Changed

- Every credentialed container route checks egress before launch. A dispatch
  placed on a remote instance answers to that instance's network, and a
  refused placed dispatch lands `refused`: a queue item is marked failed and
  an epic node is held. The refusal token is `open_egress_unacknowledged`.
  Remediation's `auto` mode refuses instead of falling back to the host.
- `kew doctor` checks every container route, including the adversarial
  reviewer, and skips host and sidecar routes.
- `kew init` writes a `kew.toml` that turns run reports on. A hand-written
  `kew.toml` still keeps them off by default.
- `kew init` and `kew setup` install the security-guard hook and write the
  `AGENTS.md` block only when the operator passes `--guard-hook` or
  `--agents-md`, or says yes when `kew init` asks.
- The `kew-switchyard` image builds from public upstream Switchyard by commit
  SHA. That build reports version `0.3.0`, so a sidecar setup sets
  `expected_version = "0.3.0"`. kew no longer
  records a served tier. The benchmark counts call attempts, failed fallbacks
  included, and classifier completeness counts routing decisions.
- Every agent image moves to the current debian base.

### Added

- `[sandbox] acknowledge_open_egress` (default `false`).
- `[publication] pr_title_style`: `"sentence"` (the default) or
  `"conventional"`, which titles PRs and squash commits as
  `type(scope): summary`.

### Fixed

- `kew kill` and the console's stop action confirm a contained run's stop on
  the configured container runtime.
- A relative `logging.dir` in a linked worktree opens the main checkout's
  ledger, so removing the worktree no longer causes a wrong-ledger refusal. A
  refusal for a missing registered database says how to recover.
- `kew publication attest` on a branch with no kew run says so and points to
  `kew finalize`.
- Contained verification runs give tests an executable `TMPDIR` while `/tmp`
  stays `noexec`, so the pre-review static gate checks PRs again.
- The upgrade hint kew prints keeps the `serve` extra, so an upgrade keeps the
  web console. `kew serve` without the extra prints the `uv tool install`
  command.

## 1.0.0

First public release.

- kew watches a GitHub issue queue, takes `ready`-labeled issues in priority
  order, gives each one a standalone clone on its own `agent/issue-<N>` branch,
  runs the configured runner and opens a pull request.
- Dispatch is contained by default (`[sandbox] enabled = "auto"`): the agent
  runs in a container or inside a runner-native boundary, and kew refuses the
  run when neither is available. No GitHub token enters the container; the
  host publishes the agent's work.
- A change never defines its own proof: the merge verify (`kew verify`) runs
  the base branch's copy of each test file a pull request changed against the
  pull request's source. The merge verify is wired to kew's own repository
  layout today. Under governed review, only the reviewer's accepted lines reach
  **Behavior changes**.
- Optional governed adversarial review (`[review] adversarial = true`, off by
  default) runs a fresh-context `claude-code` reviewer on epic nodes that
  `kew epic` or `kew drive` advances, and on one pull request with
  `kew review --governed <PR>`. Each verdict is bound to the head commit it
  reviewed.
- Governance sits outside the runner: a hash-chained audit log
  (`kew audit verify`), a fleet kill switch (`kew stop` / `kew resume`),
  opt-in approval gates that hold a dispatch above a cost threshold for
  sign-off, and `kew report`, which ties spend at list price to merged pull
  requests and failed runs.
- `kew epic` drives an `epic:<name>`-labeled dependency graph of issues, one
  issue per node.
- For Claude Code, a `PreToolUse` security hook denies known-destructive shell
  commands. It is defense in depth, not the isolation boundary.
