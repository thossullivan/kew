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
  settle  Record the PR outcome for matching unsettled shadow observations.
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

## kew shadow settle

Use the same PR URL that you supplied to `kew govern shadow-policy` or `kew govern review` with `--pr-url ... --record`.
Choose `clean_merge` for a merge that stands, `reverted` for a reverted merge, or `closed` for an unmerged PR.

```bash
kew shadow settle --pr-url https://github.com/example/demo/pull/101 --outcome clean_merge --json
kew shadow report --kind policy --json
```

Both `--pr-url` and `--outcome` are required.
The command updates all unsettled observations with that exact PR URL in the configured journal.
It preserves earlier settlements.
Run one journal writer at a time because settlement rewrites the journal.

By default, the command prints the number of observations it settled, the PR URL, and the outcome.
With `--json`, it prints one JSON document on stdout.

```json
{
  "schema": 1,
  "pr_url": "https://github.com/example/demo/pull/101",
  "outcome": "clean_merge",
  "updated": 1,
  "journal_path": "/project/logs/dispatch/shadow-observations.jsonl"
}
```

If no unsettled observations match, the command returns exit code `0` with `updated` set to `0`.
An empty PR URL or an unknown outcome returns exit code `2`.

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
