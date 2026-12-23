# kew govern

`kew govern` exposes kew's trust-boundary primitives directly so external
orchestrators, agent teams, and pilot repositories can classify risk tiers,
verify offline proof receipts, run shadow-policy checks, and publish an
untrusted workspace without routing dispatch through `kew run` or `kew epic`.

```text
Usage: kew govern [OPTIONS] COMMAND [ARGS]...

Commands:
  classify       Classify a branch's risk tier, integrity flags, and proof-bundle eligibility.
  verify         Verify an offline proof-receipt/0.1 artifact against [verify.proof_gate].
  shadow-policy  Evaluate a branch against candidate policy tiers passively in shadow mode.
  publish        Certify an untrusted workspace against a trusted base; push it with --push.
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
  --receipt PATH   Path to a proof-receipt/0.1 JSON file (defaults to verify.proof_gate.receipt_path).
  --repo-dir PATH  Repository directory for tree-hash binding.  [default: .]
  --tree-sha TEXT  Explicit expected 64-hex tree sha256.
  --json           Print one JSON document on stdout.
```

Evaluates an offline Ed25519-verifiable `proof-receipt/0.1` artifact (Lean 4,
Kani, Rattle/AnTT, Hypothesis, or Playwright) against `[verify.proof_gate]`
without network access or executing candidate code. Exits `0` on pass, `1` on
refusal, and `2` when `[verify.proof_gate]` is unconfigured or unreadable.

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

See the [CLI exit-code scheme](exit-codes.md).
