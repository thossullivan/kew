# kew govern

`kew govern` exposes kew's trust-boundary primitives directly so external
orchestrators, agent teams, and pilot repositories can classify risk tiers,
emit and verify offline proof receipts, run shadow-policy checks, publish an
untrusted workspace, review a branch or pull request, and decide whether it may
auto-merge under the standing rule without routing dispatch through `kew run`
or `kew epic`.

```text
Usage: kew govern [OPTIONS] COMMAND [ARGS]...

Commands:
  classify       Classify a branch's risk tier, integrity flags, and proof-bundle eligibility.
  verify         Verify an offline proof-receipt/0.1 against verify.proof_gate or --pubkey-hex.
  keygen         Generate an Ed25519 key for signing receipts; only the public half is printed.
  emit-receipt   Emit a proof-receipt/0.1 bound to a commit, optionally Ed25519-signed.
  shadow-policy  Evaluate a branch against candidate policy tiers passively in shadow mode.
  publish        Certify an untrusted workspace against a trusted base; push it with --push.
  review         Review a branch or pull request offline; block on findings with --no-shadow.
  merge-check    Decide whether a branch may auto-merge under the standing rule; fail closed.
  skill          Install or print the packaged kew-govern skill and tool manifest.
```

## kew govern classify

```text
Usage: kew govern classify [OPTIONS]

Options:
  --base TEXT       Base git ref for the merge-base diff.  [default: main]
  --head TEXT       Candidate git ref to classify.  [default: HEAD]
  --repo-dir PATH   Repository directory to inspect.  [default: .]
  --satisfied TEXT  Comma-separated proof names already verified for this head.
  --json            Print one JSON document on stdout.
```

Computes the merge-base diff (`base...head`), runs test-, Hypothesis-, and
formal-spec integrity checks, resolves the change's host-side risk tier
(`routine`, `elevated`, or `critical`), and evaluates whether the supplied
proofs satisfy that tier's merge policy. Exits `0` when auto-merge eligible,
`1` when findings or human review are required, and `2` on operational errors.

## kew govern verify

```text
Usage: kew govern verify [OPTIONS]

Options:
  --receipt PATH        Path to a proof-receipt/0.1 JSON file (defaults to verify.proof_gate.receipt_path).
  --repo-dir PATH       Repository directory for tree-hash binding.  [default: .]
  --tree-sha TEXT       Explicit expected 64-hex tree sha256.
  --artifacts-dir PATH  Directory the receipt's artifact paths resolve under; each must match its
                        sha256 (defaults to --repo-dir when require_artifacts_present is set).
  --pubkey-hex TEXT     Verify against this 64-hex Ed25519 public key instead of verify.proof_gate;
                        the tree and artifacts are then checked only with --tree-sha and
                        --artifacts-dir.
  --key-id TEXT         verifier_key_id that --pubkey-hex belongs to (defaults to the one the
                        receipt names).
  --json                Print one JSON document on stdout.
```

Evaluates an offline Ed25519-verifiable `proof-receipt/0.1` artifact (Lean 4,
Kani, Rattle/AnTT, Hypothesis, or Playwright) against `[verify.proof_gate]`
without network access or executing candidate code. Exits `0` on pass, `1` on
refusal, and `2` when `[verify.proof_gate]` is unconfigured or unreadable and no
`--pubkey-hex` is given. `kew govern verify-receipt` is the same command.

With `--artifacts-dir`, every artifact the receipt names is checked by content.
Its `path` must be relative with no `..` segment, every directory under
`--artifacts-dir` and the file itself are opened without following symlinks, the
file must be a regular file, and its SHA-256 must equal the receipt's `sha256`.
The artifacts directory itself may be a symlink. Each failure adds one reason
and one `artifact_failures` entry (`<reason>:<path>`) to the verdict:

| Reason | Meaning |
| --- | --- |
| `artifact_missing` | No file at the path |
| `artifact_path_unsafe` | Absolute path, `..` segment, symlink, or not a regular file |
| `artifact_sha256_mismatch` | The file's bytes differ from the receipt |
| `artifacts_root_missing` | `require_artifacts_present` is set but no artifacts directory was given |
| `required_artifact_kind_missing` | A kind in `required_artifact_kinds` is absent from the receipt |

Two `[verify.proof_gate]` keys control artifacts:

```toml
[verify.proof_gate]
receipt_path = ".kew/behavioral-receipt.json"
allowed_provers = ["playwright"]
require_artifacts_present = true          # check artifact files; --artifacts-dir defaults to --repo-dir
required_artifact_kinds = ["video"]       # any of video, screenshot, trace, log, certificate

[verify.proof_gate.verifying_keys]
pw-ci-v1 = "<64-hex Ed25519 public key>"
```

### Verify without a configured proof gate

`--pubkey-hex` checks a receipt in any directory, with no `[verify.proof_gate]`
section:

```bash
kew govern verify-receipt --receipt receipt.json \
  --pubkey-hex "<64-hex Ed25519 public key>" --artifacts-dir test-results
```

The receipt must be signed by that key, and the default thresholds in
[`verify.proof_gate`](../configuration.md) apply: at least one check, no failed
checks, no `sorry` or unapproved axiom, and a receipt at most 14 days old. Any
`[verify.proof_gate]` policy in `kew.toml` is not applied; only its
`receipt_path` is used, when `--receipt` is omitted.

- The tree is compared only when `--tree-sha` is given. Without it, a pass does
  not show that the receipt describes the current checkout.
- Artifact files are checked only when `--artifacts-dir` is given.
- `--key-id` requires the receipt to name that `verifier_key_id`. Without it the
  id in the receipt is used, and the signature still has to match the key.

The command exits `2` when `--pubkey-hex` is not 64 hex characters, when
`--receipt` is omitted and no proof gate is configured, or when `--key-id` is
given without `--pubkey-hex`.

## kew govern keygen

```text
Usage: kew govern keygen [OPTIONS]

Options:
  --seed-out PATH  File the 64-hex Ed25519 private seed is written to, mode 0600.  [required]
  --key-id TEXT    verifier_key_id to publish the key under.  [default: ci-verifier]
  --force          Replace an existing regular file at --seed-out.
  --json           Print one JSON document on stdout.
```

Generates the Ed25519 key `kew govern emit-receipt` signs with. The private seed
goes only to `--seed-out`, readable by its owner; it is never printed. Keep the
file outside the repository. The output holds the public key, the
`[verify.proof_gate.verifying_keys]` entry to paste into `kew.toml`, and the
`export` line that loads the seed for `--signing-key-env`.

With `--json` one document is printed instead: `schema` (`1`), `key_id`,
`public_key_hex`, and `seed_path`.

The command exits `2`, writing nothing, when `--seed-out` already exists and
`--force` is not given, when it is a symlink or anything else but a regular file
(even with `--force`), when it cannot be written, or when `--key-id` is blank,
padded with spaces, or holds control characters. Replacing a seed with `--force`
destroys the old one: receipts it signed still verify against its public key,
but it cannot sign new ones.

**Example**

```bash
kew govern keygen --seed-out ~/.config/kew/proof-seed.hex --key-id pw-ci-v1
```

## kew govern emit-receipt

```text
Usage: kew govern emit-receipt [OPTIONS]

Options:
  --kind [formal|invariant|behavioral]  What the proof establishes.  [required]
  --prover [lean4|kani|rattle|antt|hypothesis|playwright]
                                        Prover or test runner that produced it.  [required]
  --prover-version TEXT                 Version of the prover.  [required]
  --toolchain-image-digest TEXT         Digest of the container image the prover ran in.  [required]
  --target-repo TEXT                    owner/name of the proven repository.  [required]
  --checks-executed INTEGER RANGE [x>=0]  Checks the prover ran.  [required]
  --failed-checks INTEGER RANGE [x>=0]    Checks that failed.  [default: 0]
  --repo-dir PATH                       Repository whose tree the receipt binds.  [default: .]
  --ref TEXT                            Commit the receipt binds.  [default: HEAD]
  --artifact TEXT                       kind:relpath of a video, screenshot, trace, log or certificate
                                        under --artifacts-dir; repeatable.
  --artifacts-dir PATH                  Directory --artifact paths resolve under (defaults to --repo-dir).
  --signing-key-env TEXT                Environment variable holding the 64-hex Ed25519 private seed.
  --key-id TEXT                         verifier_key_id the signature is bound to.
  --output PATH                         Write the receipt here instead of stdout.
  --json                                Print one JSON document on stdout.
```

Writes a `proof-receipt/0.1` for a UX, end-to-end, property or formal run that
finished on the operator's host, so `kew govern verify` and
`kew-boundary verify-receipt --kind proof` can check it later. The receipt binds
`--ref` by commit SHA and by the same tree SHA-256 `kew govern verify` computes,
leaving out `verify.proof_gate.receipt_path` (or the `--output` path inside the
repository when no proof gate is configured). Each `--artifact` is hashed with
the same no-symlink rules `verify` applies.

The private key is never taken on the command line: `--signing-key-env` names an
environment variable holding the 32-byte Ed25519 seed as 64 hex characters, and
`--key-id` names the `verifying_keys` entry that verifies it. Without both, the
receipt is unsigned, and a gate with `require_signature = true` (the default)
refuses it.

**Example**

```bash
KEW_PROOF_SEED="$(cat ~/.config/kew/proof-seed.hex)" kew govern emit-receipt \
  --kind behavioral --prover playwright --prover-version 1.52.0 \
  --toolchain-image-digest sha256:... --target-repo example/demo \
  --checks-executed 6 --artifacts-dir test-results \
  --artifact video:approval-flow.webm --artifact trace:approval-flow.zip \
  --signing-key-env KEW_PROOF_SEED --key-id pw-ci-v1 \
  --output .kew/behavioral-receipt.json --json
kew govern verify --artifacts-dir test-results
```

Without `--output` the receipt is printed on stdout. With `--json` one document
is printed instead: `schema` (`1`), `output`, `signed`, `verifier_key_id`,
`public_key_hex` (put this in `verifying_keys`), `receipt_sha256`, and the
`receipt` itself. The command exits `0` once the receipt is written, and `2`,
writing nothing, when the signing variable is unset or malformed, only one of
`--signing-key-env` and `--key-id` is given, an artifact is missing or unsafe,
or `--ref` does not resolve.

### Tier-A invariant receipts

`kew/scripts/emit_invariant_receipt.py` runs kew's own Tier-A Hypothesis suites
(security redaction, pricing and budgets, Epic DAG, and the stateful run store)
and writes a `proof-receipt/0.1` with `kind = "invariant"` and
`prover = "hypothesis"`. It needs only kew's development environment.

```bash
cd kew
KEW_PROOF_SEED="$(cat ~/.config/kew/proof-seed.hex)" \
  uv run python scripts/emit_invariant_receipt.py \
  --out /tmp/proof/receipt.json --artifacts-dir /tmp/proof \
  --signing-key-env KEW_PROOF_SEED --key-id hypothesis-ci-v1
kew-boundary verify-receipt --kind proof \
  --pubkey-hex "<public key it printed>" --key-id hypothesis-ci-v1 \
  < /tmp/proof/receipt.json
```

| Option | Meaning |
|---|---|
| `--out` | Where the receipt is written. Required. |
| `--artifacts-dir` | Where `invariant-hypothesis.log` is written. Required. |
| `--project-dir` | Directory holding `tests/`. Defaults to the script's own `kew/`. |
| `--target-repo` | `owner/name`. Defaults to the `origin` remote's. |
| `--toolchain-image-digest` | Defaults to `local:python-<version>`. |
| `--signing-key-env`, `--key-id` | As for `emit-receipt`; without both the receipt is unsigned. |

- **What runs:** the suites as committed at `HEAD`, in a temporary export.
  Uncommitted, untracked and ignored files have no effect. The suites do not
  see the signing variable or publication credentials.
- **What is counted:** `checks_executed` is the number of Hypothesis tests, not
  generated examples. Other tests in those files are not run.
- **What is hashed:** the log holds pytest's output and is the receipt's one
  `log` artifact. Its path is relative to `--artifacts-dir`, so pass the same
  directory to `kew govern verify --artifacts-dir`. The console's Health page
  looks for artifacts under the repository root.

The script exits `0` when every invariant held. It exits `1` when the receipt was
written with `failed_checks` above zero, which the proof gate refuses as
`checks_failed`. It exits `2`, writing no receipt, when there is no complete
result to attest: a suite is missing, skipped a test or ran no Hypothesis test,
pytest reached no verdict, or the signing options are invalid.

`kew-boundary` checks the receipt's signature only. `kew govern verify` also
refuses failed checks, a different tree, and, with
`require_artifacts_present = true`, a log edited after the receipt was written.

## kew govern shadow-policy

```text
Usage: kew govern shadow-policy [OPTIONS]

Options:
  --item TEXT           Work item identifier for the shadow observation.  [required]
  --base TEXT           Base git ref for the merge-base diff.  [default: main]
  --head TEXT           Candidate git ref to evaluate in shadow mode.  [default: HEAD]
  --repo-dir PATH       Repository directory to inspect.  [default: .]
  --live-decision TEXT  Live decision to compare against.  [default: HELD:human_review]
  --pr-url TEXT         Optional PR URL for later outcome settlement.
  --candidate-id TEXT   Identifier for the candidate policy.  [default: policy-tiers]
  --satisfied TEXT      Comma-separated proof names already verified for this head.
  --record              Append observation to the shadow journal.
  --json                Print one JSON document on stdout.
```

Evaluates a branch passively against `[policy.tiers]` without touching GitHub
or mutating the repository. Pass `--record` to append the counterfactual
observation to `<logging.dir>/shadow-observations.jsonl` for scoring via
[`kew shadow report`](shadow.md).

## kew govern publish

```text
Usage: kew govern publish [OPTIONS] WORKSPACE_DIR

Arguments:
  WORKSPACE_DIR     Untrusted workspace whose regular files are certified.  [required]

Options:
  --base TEXT       Base git ref, resolved only in --repo-dir.  [default: main]
  --branch TEXT     Remote branch to push; required with --push.
  --remote TEXT     Remote URL or path the base is fetched from and --push writes to
                    (defaults to --repo-dir, or its origin with --push).
  --repo-dir PATH   Trusted operator repository.  [default: .]
  --message TEXT    Commit message for the published commit.
  --item TEXT       Work item identifier for the report and event.
  --satisfied TEXT  Comma-separated proof names already verified for this change.
  --push            Push the certified commit (default: dry run).
  --record          Append a govern_publish event to the audit ledger.
  --json            Print one JSON document on stdout.
```

Turns a workspace an agent wrote into one host-authored commit on a trusted
base. The workspace supplies regular-file bytes only: kew runs no git command
inside it and never reads its `.git`, so its commits, config and hooks do not
count. kew resolves `--base` in `--repo-dir`, builds the commit in a fresh bare
repository, scans that exact commit for credentials, and classifies its diff the
way [`kew govern classify`](#kew-govern-classify) does.

**Example**

```bash
kew govern publish ../agent-workspace --json
kew govern publish ../agent-workspace --push --branch agent/eng-7 --item ENG-7 --record
```

Without `--push` nothing is written to any remote. With it, the push is a plain
fast-forward: a branch that already holds other work is left alone and the
command exits `2`. An HTTPS remote is sent a token only when it is on the host of
the repository's origin.

| `status` | Meaning | Exit |
| --- | --- | --- |
| `certified` | Dry run: the commit was built, scanned clean and classified | `0` |
| `published` | The same, and the commit is on the remote branch | `0` |
| `no_change` | The workspace adds nothing to the base | `0` |
| `held` | A person must publish it: a [protected path](../security.md) changed, or a changed file holds a conflict block | `1` |
| `refused` | A symlink or other unsafe file, a credential, or output too large to scan | `1` |

It exits `2`, and prints no document, when it cannot reach a verdict: a missing
workspace, an unknown base, an unusable `--branch`, a repository or remote that
is unreadable or inside the workspace, or a failed push.

The risk tier is reported, not enforced. A `critical` change, such as one that
deletes assertions, is still certified and pushed, so read `tier`,
`integrity_flags` and `missing_proofs` before merging it.

### JSON document {#publish-json}

| Field | Value |
| --- | --- |
| `schema` | `1` |
| `status` | One of the statuses above |
| `pushed` | Whether this run put the commit on the remote |
| `base`, `base_sha` | The ref asked for and the commit it resolved to |
| `branch`, `remote` | Where the commit goes or would go; a URL is shown without its credentials |
| `commit_sha` | The commit, for `certified` and `published`; a later push builds a new commit with the same `tree_sha` |
| `tree_sha` | The published tree, or the base's tree for `no_change` |
| `changed_paths` | Paths the commit changes |
| `scan_clean` | Whether the credential scan passed; `false` when the tree was held or refused before the scan |
| `tier`, `merge_mode`, `required_proofs`, `missing_proofs`, `integrity_flags`, `escalation_reasons` | The classification; `null` or empty when the change was not classified |
| `reasons` | Why it was held or refused |
| `item_id` | The `--item` value |
| `recorded` | Whether the audit event was written |

A credential finding names its source and form, never the value, the line or the
path. Any other text that holds a credential kew knows is replaced whole by
`[withheld: holds a credential]`.

`--record` appends a [`govern_publish`](../audit.md#standalone-publication) event
to the ledger of `--repo-dir`. The ledger is opened and tested before anything is
pushed. If the event still cannot be written afterwards, the document says
`recorded: false` and the command exits `2`. A run that exits `2` without a
verdict records nothing.

## kew govern review

```text
Usage: kew govern review [OPTIONS]

Options:
  --base TEXT             Base git ref for the merge-base diff.  [default: main]
  --head TEXT             Candidate git ref to review.  [default: HEAD]
  --repo-dir PATH         Trusted host repository to inspect.  [default: .]
  --item TEXT             Work item or PR identifier for the report.
  --pr-url TEXT           PR URL for later outcome settlement.
  --candidate-id TEXT     Shadow candidate identifier.  [default: govern-review]
  --satisfied TEXT        Comma-separated proof names already verified for this head.
  --shadow / --no-shadow  Report only and exit 0, or exit 1 unless the verdict is READY.
                          [default: shadow]
  --record                Append observation to the shadow journal.
  --json                  Print one JSON document on stdout.
```

Reviews the merge-base diff (`base...head`) of any branch or pull request with
deterministic rules: no model runs and nothing is fetched. It reports changes
that weaken tests, Hypothesis settings or formal specs, the paths that raise the
risk tier under `[policy.tiers]` and `[epic] merge_gate_paths`, and the proofs
that `--satisfied` does not name. kew takes the names in `--satisfied` as given;
it does not check the proofs.

**Example**

```bash
kew govern review --base origin/main --json
kew govern review --base origin/main --no-shadow --satisfied static,held_out_base,invariants,adversarial_review
kew govern review --base origin/main --record --item ENG-7 --pr-url https://github.com/example/demo/pull/101
```

| `verdict` | Meaning | `--shadow` | `--no-shadow` |
| --- | --- | --- | --- |
| `READY` | No integrity flag, no critical path, and every required proof satisfied | `0` | `0` |
| `NEEDS_HUMAN_REVIEW` | The tier requires a person, or a proof is missing | `0` | `1` |
| `NEEDS_CHANGES` | The diff raises at least one integrity flag | `0` | `1` |

Shadow mode is the default, so a CI job can run the command from day one without
blocking anyone. Neither mode comments on a pull request or changes a ref, the
working tree or GitHub.

Both modes exit `2`, and print no document, when there is no verdict: an
unreadable repository, an unknown `--base` or `--head`, two refs with no merge
base, an invalid `kew.toml`, or a shadow journal that cannot be written. A
shallow CI clone usually lacks the merge base, so check out the full history and
name a base ref that exists there, such as `origin/main`.

The policy comes from the `kew.toml` in the `--repo-dir` checkout. A change to
`kew.toml` is itself a critical path, so a branch that loosens the policy it is
reviewed under still needs a person.

### Review JSON document {#review-json}

| Field | Value |
| --- | --- |
| `schema` | `1` |
| `verdict` | One of the verdicts above |
| `shadow` | Whether the run was in shadow mode |
| `base`, `base_sha`, `head`, `head_sha` | The refs asked for and the commits they resolved to |
| `item_id`, `pr_url`, `candidate_id` | The `--item`, `--pr-url` and `--candidate-id` values |
| `findings` | A list of `severity`, `code`, `detail`, `path` and `line`; `path` and `line` are `null` when the finding has none |
| `touched_paths` | Paths the range changes |
| `integrity_flags`, `tier`, `merge_mode`, `required_proofs`, `satisfied_proofs`, `missing_proofs`, `escalation_reasons`, `eligible_for_auto_merge` | The classification, as in [`kew govern classify`](#kew-govern-classify) |
| `recorded` | Whether the observation was appended to the shadow journal |

A finding is `high` for an integrity flag or a critical path, `medium` for a
missing proof or a required human review, and `low` for an elevated path, which
does not hold the change by itself. `line` is the head line for added text and
the base line for removed text. An integrity finding's `detail` quotes the
changed line.

`--record` appends one `review` observation to
`<logging.dir>/shadow-observations.jsonl` and nothing to the audit ledger. It is
compared with a live decision of `HELD:human_review`, so a `READY` verdict counts
as looser and any other as agreement. Without `--item`, the observation is filed
under the PR URL, or the head commit when there is none. Score observations with
[`kew shadow report --kind review`](shadow.md), and settle them with
[`kew shadow settle`](shadow.md#kew-shadow-settle) and the same `--pr-url`.

## GitHub Actions (`kew-govern`)

Save this workflow as `.github/workflows/govern.yml`. It reviews the pull request head against the event's base commit.
Each push updates one Proof Packet comment. The action runs independently of `kew dispatch`.

```yaml
on: pull_request
permissions: { contents: read, pull-requests: write }
concurrency:
  group: kew-govern-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  govern:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
          persist-credentials: false
      - uses: thossullivan/kew/.github/actions/kew-govern@v2.6.0
```

To verify a signed `proof-receipt/0.1`, add this block under the final `uses` line.
Store the trusted 64-hex Ed25519 public key in the repository variable `KEW_PROOF_PUBLIC_KEY`.

```yaml
        with:
          receipt-path: .kew/behavioral-receipt.json
          pubkey-hex: ${{ vars.KEW_PROOF_PUBLIC_KEY }}
          artifacts-dir: test-results
```

Omit `artifacts-dir` to skip standalone artifact SHA-256 checks.
Standalone verification checks the signature without binding the receipt to the checkout.
Without `pubkey-hex`, kew uses the checkout's [proof gate](#kew-govern-verify).

The action exposes `verdict`, `tier`, `eligible-for-auto-merge`, and a separate `receipt-passed` result.
It fails on `NEEDS_CHANGES` or a refused receipt. Set `fail-on-needs-changes: 'false'` for advisory results.
Set `post-comment: 'false'` for read-only tokens, including those on fork pull requests.

## kew govern merge-check

```text
Usage: kew govern merge-check [OPTIONS]

Options:
  --base TEXT                    Base git ref for the merge-base diff.  [default: main]
  --head TEXT                    Candidate git ref to check.  [default: HEAD]
  --repo-dir PATH                Trusted host repository to inspect.  [default: .]
  --satisfied TEXT               Comma-separated proof names already verified for this head.
  --ci-passed / --no-ci-passed   Whether required CI passed on the head.
                                 [default: no-ci-passed]
  --item TEXT                    Work item or PR identifier for the review.
  --pr-url TEXT                  PR URL for the review.
  --json                         Print one JSON document on stdout.
```

Decides whether a branch or pull request may merge without a person under the
standing rule. It runs the same offline review as
[`kew govern review --no-shadow`](#kew-govern-review) and fails closed: the
change is eligible only when every condition below holds, and the refusal names
every one that does not.

| Condition | Refusal reason |
| --- | --- |
| `[policy] enforce = true` | `policy_enforce_disabled` |
| `[policy] standing_rule_auto_merge = true` | `standing_rule_disabled` |
| The tier is listed in `[policy] auto_merge_tiers`, is not `critical`, and its `merge_mode` is `standing_rule` | `tier_requires_human_review` |
| `--ci-passed` was given | `ci_not_passed` |
| The review raised no integrity flag | `integrity_flags_present` |
| `--satisfied` names every proof the tier requires | `proofs_missing` |
| The review verdict is `READY` | `verdict_not_ready` |

Exits `0` when the change is eligible, `1` when it is refused, and `2`, with no
document, when there is no decision: an unreadable repository, an unknown
`--base` or `--head`, two refs with no merge base, or an invalid `kew.toml`.
kew takes `--satisfied` and `--ci-passed` as given; it does not check the
proofs or query CI. The command merges nothing and writes nothing.

**Example**

```bash
kew govern merge-check --base origin/main --ci-passed \
  --satisfied static,held_out_base,invariants,adversarial_review --json
```

The JSON document holds `schema` (`1`), `eligible`, `tier`, `merge_mode`,
`verdict`, `reasons`, `integrity_flags`, `missing_proofs`, `base_sha` and
`head_sha`. An orchestrator that merges on an eligible decision records it with
`kew.standing_merge.record_standing_merge_decision`, which appends a
`standing_rule_merged` event to the hash-chained audit ledger, or a
`standing_rule_refused` event for a decision it did not merge, and refuses to
record a refused decision as merged.

See the [CLI exit-code scheme](exit-codes.md).

## kew govern skill

`kew govern skill install` installs the packaged standalone `kew-govern` skill
into `.agents/skills/kew-govern/SKILL.md`, `.claude/skills/kew-govern/SKILL.md`,
or a custom `--dest` path. `kew govern skill print` prints the raw `SKILL.md`
or, with `--manifest`, a deterministic JSON tool manifest of the standalone
`kew govern`, `kew boundary`, and `kew shadow` commands. See
[`kew govern skill`](govern-skill.md) for all flags and exit codes.
