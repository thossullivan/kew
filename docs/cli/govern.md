# kew govern

`kew govern` exposes kew's trust-boundary primitives directly so external
orchestrators, agent teams, and pilot repositories can classify risk tiers,
verify offline proof receipts, and run shadow-policy checks without routing
dispatch through `kew run` or `kew epic`.

```text
Usage: kew govern [OPTIONS] COMMAND [ARGS]...

Commands:
  classify       Classify a branch's risk tier, integrity flags, and proof-bundle eligibility.
  verify         Verify an offline proof-receipt/0.1 artifact against [verify.proof_gate].
  shadow-policy  Evaluate a branch against candidate policy tiers passively in shadow mode.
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

See the [CLI exit-code scheme](exit-codes.md).
