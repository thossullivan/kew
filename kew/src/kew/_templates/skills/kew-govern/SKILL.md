---
name: kew-govern
description: Use when running kew strictly as a standalone governance and proof plane from Claude Code, Codex, Antigravity, Grok Build, or any external coding agent — classifying branch risk tiers, running deterministic offline reviews, certifying and publishing untrusted workspaces, emitting and verifying Ed25519 proof receipts, checking the native kew-boundary verifier, and scoring or settling shadow policy observations without routing your coding loop through kew run or kew epic.
---

# Govern changes with kew

Use `kew` as an offline governance and proof plane around any external coding
agent loop. You keep full control of planning, editing, and test execution;
`kew` classifies risk, verifies proof receipts, scans and publishes untrusted
workspaces, and scores counterfactual policy rules.

Read the live tool manifest before guessing flags:

```bash
kew govern skill print --manifest
```

Every command follows kew's exit-code contract:

| Code | Meaning | Action |
| --- | --- | --- |
| `0` | Ran cleanly; eligible, verified, published, or shadow-reported | Continue |
| `1` | Ran; findings, hold, refusal, or missing proofs | Inspect JSON output and resolve before merge |
| `2` | Did not run; missing prerequisite, bad args, or unreadable repo/config | Fix the prerequisite; do not retry unchanged |

## 1. Classify risk tier and integrity

Compute the merge-base diff (`base...head`), check test/invariant/formal-spec
integrity, resolve the host-side risk tier (`routine`, `elevated`, `critical`),
and evaluate proof-bundle eligibility:

```bash
kew govern classify --base main --head HEAD --json
kew govern classify --base main --head HEAD --satisfied static,held_out_base --json
```

Exit `0` means auto-merge eligible; exit `1` means missing proofs, integrity
flags, or human review required; exit `2` means git or config failed.

## 2. Run deterministic offline review

Review a branch or pull request offline with deterministic integrity and risk
rules (no model invocation, no network calls):

```bash
kew govern review --base main --head HEAD --json
kew govern review --base main --head HEAD --no-shadow --satisfied static,held_out_base --json
```

- `--shadow` (default) reports findings and exits `0`, suitable for non-blocking
  observation or recording with `--record`.
- `--no-shadow` enforces the verdict: exits `0` only on `READY`, and exits `1`
  on `NEEDS_HUMAN_REVIEW` or `NEEDS_CHANGES`.

## 3. Certify and publish an untrusted workspace

Turn a workspace an external agent wrote into a single host-authored commit on
a trusted base without executing git inside the workspace or reading its `.git`:

```bash
kew govern publish <workspace-path> --base main --json
kew govern publish <workspace-path> --base main --branch <branch> --push --record --json
```

- Omit `--push` for a dry-run certification (`status: "certified"` or `"no_change"`).
- Pass `--push --branch <branch> --record` to push a clean fast-forward commit
  and append a `govern_publish` event to the audit ledger.
- Exit `1` means the workspace was `held` (protected path or conflict marker)
  or `refused` (symlink/unsafe file, credential leak, or scan limit exceeded).

## 4. Emit and verify Ed25519 proof receipts

Generate a signing key once. The private seed goes only to `--seed-out` (mode
`0600`, never printed); keep that file outside the repository. The output gives
the public key and the `[verify.proof_gate.verifying_keys]` entry for `kew.toml`:

```bash
kew govern keygen --seed-out ~/.config/kew/proof-seed.hex --key-id pw-ci-v1 --json
export KEW_PROOF_SEED="$(cat ~/.config/kew/proof-seed.hex)"
```

Exit `2` means nothing was written: the file exists (pass `--force` to replace
it), or the target is a symlink or not a regular file.

Emit a `proof-receipt/0.1` JSON artifact bound to the repository's commit SHA,
tree SHA-256, and hashed evidence artifacts (video, screenshot, trace, log, or
certificate), signed from an environment-variable Ed25519 seed:

```bash
kew govern emit-receipt \
  --kind behavioral \
  --prover playwright \
  --prover-version 1.52.0 \
  --toolchain-image-digest sha256:<digest> \
  --target-repo owner/name \
  --checks-executed 6 \
  --artifacts-dir test-results \
  --artifact video:flow.webm \
  --signing-key-env KEW_PROOF_SEED \
  --key-id pw-ci-v1 \
  --output .kew/behavioral-receipt.json \
  --json
```

Verify the receipt offline against `[verify.proof_gate]` in `kew.toml` and check
every named artifact file without following symlinks (`kew govern verify-receipt`
is an alias for `kew govern verify`):

```bash
kew govern verify --artifacts-dir test-results --json
kew govern verify-receipt --artifacts-dir test-results --json
```

In a repository without `[verify.proof_gate]`, name the receipt and the public
key instead. The tree and artifacts are then checked only when you pass
`--tree-sha` and `--artifacts-dir`:

```bash
kew govern verify-receipt --receipt .kew/behavioral-receipt.json \
  --pubkey-hex <64-hex-public-key> --artifacts-dir test-results --json
```

Exit `0` on pass, `1` on refusal, `2` when `--pubkey-hex` is malformed, neither
`[verify.proof_gate]` nor `--pubkey-hex` with `--receipt` is given, or the tree
hash cannot be computed.

## 5. Check or install the native verifier boundary

Inspect whether constant-time native `kew-boundary` or the Python fallback is
active, and install the SHA-256-verified release binary when needed:

```bash
kew boundary status --json
kew boundary install
```

## 6. Score and settle counterfactual shadow observations

Record passive policy evaluations (`kew govern shadow-policy --item <id> --record --json`),
summarize agreement and promotion readiness, and settle outcomes once PRs close:

```bash
kew shadow report --kind policy --json
kew shadow settle --pr-url https://github.com/owner/name/pull/42 --outcome clean_merge --json
```

Valid `--outcome` values are `clean_merge`, `reverted`, and `closed`.
