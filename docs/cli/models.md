# kew models

`kew models` maintains the prices and lifecycle data in `kew/src/kew/models.json`.
Submit catalog changes through a pull request for human review.

```text
Usage: kew models COMMAND [ARGS]...
```

```text
Usage: kew models refresh [OPTIONS]

Options:
  --write
  --report PATH
  --eol-feed TEXT
  --eol-feeds-dir PATH
  --eol-index TEXT
  --eol-only
  --accept-large-change
  --catalog PATH
```

By default, `kew models refresh` fetches prices from the
[OpenRouter models API](https://openrouter.ai/api/v1/models).
Supply model-eol feeds to refresh lifecycle data.
The command prints a Markdown report with each change and its source.
Use `--write` to update the catalog and `--report` to save the report.

## Refresh lifecycle data

- `--eol-only` skips OpenRouter and preserves all prices.
- `--eol-feed` accepts a local path or HTTPS URL for a `model-eol/0.1` feed or publication index.
  Repeat the option for multiple sources.
- `--eol-index` accepts a local path or HTTPS URL for a `model-eol/publication@0.1` index.
  kew checks each feed's SHA-256 digest against the index.
  For a local index, kew reads the files from the adjacent `feeds/` directory.
- `--eol-feeds-dir` reads the JSON feeds directly from a local directory.
  Use this option for individual feed files without a publication index.

After verifying and extracting a release archive, run an offline refresh from its root.

```bash
kew models refresh --eol-only --eol-index publication.json \
  --write --report refresh.md
```

## Weekly lifecycle sync

`.github/workflows/model-eol-sync.yml` runs every Monday at 14:00 UTC in `thossullivan/kew`.
You can also run **Sync model lifecycle** manually from `main` in GitHub Actions.

1. The workflow downloads the archive and checksums from the
   [latest model-eol release](https://github.com/thossullivan/model-eol/releases/latest).
   It verifies the archive's SHA-256 digest before extraction.
   Missing assets or a failed check stop the workflow.
2. It runs the lifecycle refresh above and regenerates both catalog mirrors.
   It checks `docs/cli/model-eol.md` and `www/src/lib/data/model-lifecycle.json` against the catalog.
3. If the catalog or either mirror changes, it opens or updates one pull request from `models-refresh/eol-weekly`.
   It uses `refresh.md` as the body and applies the labels `model-catalog-refresh` and `needs-human-merge`.
   A person reviews and merges the pull request.
   If all three files match, the workflow exits without pushing or opening a pull request.

## Fetched data is untrusted

Prices set cost figures and lifecycle facts reach routing, so every fetched
value a refresh would use is checked before anything is written. If any check
fails, the command names the row and writes nothing, neither the catalog nor
the report:

- a price must be greater than 0 and below $1000/MTok;
- a price more than double, or less than half, the committed one refuses
  unless you pass `--accept-large-change` after checking it;
- lifecycle dates must be ISO `YYYY-MM-DD` dates, statuses and evidence kinds
  must be known, and evidence URLs must be `https://`;
- the merged catalog must pass the same strict validation kew loads it with.

A source sets only a row's price and lifecycle. It never sets `id`,
`display_name`, `provider`, `runner`, `price_source`, `routable`,
`default_lanes` or `aliases`, and it never adds a row. An id a source names
that the catalog lacks is listed under **New ids** in the report for a person
to add. From OpenRouter, only ids under a vendor the catalog already routes
through OpenRouter are listed.

## First-party prices

Each catalog row has a `price_source`:

| `price_source` | What the refresh does with an OpenRouter price |
| --- | --- |
| `first-party` | Keeps the catalog price (the vendor's own list price, kept by hand). A disagreeing OpenRouter value is listed in the report only. |
| `openrouter` | Sets the catalog price from OpenRouter, within the bounds above. |

## Never at dispatch time

Nothing in dispatch, review or `kew doctor` runs a refresh or touches the
network for prices. Governed cost reads the committed catalog, so the same
commit prices a run the same way on every machine.

`kew models refresh` replaces `kew pricing sync openrouter` and its
`pricing.openrouter.toml` overlay; the `[pricing]` keys `snapshot_path`,
`warn_age_days` and `max_age_days` are gone. Prices for OpenRouter models now
live in their catalog rows.

See the shared [exit-code scheme](exit-codes.md).

| Exit | Meaning |
| --- | --- |
| `0` | Refresh written, dry run, or nothing to change. |
| `2` | A source fetch failed or a fetched value was refused; nothing written. |
