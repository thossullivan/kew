# kew portfolio

Use `kew portfolio` to review work and compare model outcomes across local checkouts.
Both commands read each repository's `kew.toml` and open its registered ledger in read-only mode.

## Select repositories

Pass `--repo` once per checkout for a single report.

```bash
kew portfolio inbox --repo ~/projects/api --repo ~/projects/web
```

For a reusable list, put the checkout paths in `~/.config/kew/portfolio.toml`.
Relative paths start from the directory containing the file.

```toml
repos = ["~/projects/api", "~/projects/web"]
```

Both commands accept these options.

| Option | Effect |
| --- | --- |
| `--repo DIR`, `-r DIR` | Select a checkout. Repeat to select more. Explicit checkouts replace the configured list. |
| `--portfolio-config FILE` | Read this file instead of `KEW_PORTFOLIO_CONFIG` or the default `~/.config/kew/portfolio.toml`. |
| `--json` | Write one JSON document to stdout. |

## kew portfolio inbox

List elevated and critical pull requests that need human review.
The inbox also shows approval and budget holds as `HELD`.

```bash
kew portfolio inbox
kew portfolio inbox --portfolio-config ./team.toml --json
```

JSON includes `repos`, `items`, and `unavailable`.
Each item includes its repository, item ID, kind, tier, summary, PR URL, command, and age.
Check `unavailable` before treating an empty inbox as complete.
It lists sources that kew could not read in each repository.

## kew portfolio scorecard

Combine stored run outcomes into one [model scorecard](report.md).
Routing advice compares the first repository's routes with results across all selected repositories.
The command leaves routing settings unchanged.

```bash
kew portfolio scorecard --days 14 --min-prs 5
kew portfolio scorecard -r ~/projects/api -r ~/projects/web --json
```

| Option | Default | Effect |
| --- | --- | --- |
| `--days N` | `30` | Include runs from the last N days. The minimum is 1. |
| `--min-prs N` | `3` | Require N settled PRs for a routing recommendation. The minimum is 1. |

JSON includes `repos`, `days`, `generated_at`, `quality_observed`, per-model `rows`, and routing `recommendations`.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | kew printed the report, even if the inbox contains review items. |
| `2` | Invalid options or a missing, unreadable, or invalid configuration or ledger prevented the report. Read stderr for details. |
