# kew shadow

`kew shadow` inspects passive shadow-mode experiments (`[shadow]` in `kew.toml`)
and scores counterfactual observations against settled real outcomes before
granting a candidate policy, reviewer, or route live authority.

Shadow evaluations never mutate live forge or dispatch state and never raise
into the live path.

```text
Usage: kew shadow [OPTIONS] COMMAND [ARGS]...

Commands:
  status  Show configured shadow targets and recorded observation counts.
  report  Summarize counterfactual shadow observations and promotion readiness.
```

## kew shadow status

```text
Usage: kew shadow status [OPTIONS]

Options:
  --json  Print one JSON document on stdout.
```

Reports whether `[shadow]` is enabled, its daily spend cap, which targets
(`policy`, `review`, `route`) are active, the journal path
(`<logging.dir>/shadow-observations.jsonl`), and recorded observation counts.

## kew shadow report

```text
Usage: kew shadow report [OPTIONS]

Options:
  --kind TEXT            Filter by shadow kind: policy, review, or route.
  --days INTEGER         Reporting window in days.  [default: 30]
  --min-samples INTEGER  Minimum settled observations for promotion readiness.  [default: 10]
  --json                 Print one JSON document on stdout.
```

Aggregates counterfactual agreement (`agree`, `stricter`, `looser`,
`divergent`), counts settled clean merges vs. false passes (cases where the
candidate would have auto-merged a PR that later reverted or closed), and
computes a non-mutating promotion readiness verdict (`READY` / `NOT READY`).

See the [CLI exit-code scheme](exit-codes.md).
