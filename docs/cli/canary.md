# kew canary

`kew canary` checks that kew still reads **fresh** vendor CLI output correctly;
it is the runtime twin of [`kew health`](health.md). Run it after a vendor CLI
update, which can rename a JSON key and silently break kew's capture of tokens,
session and cost.

`kew canary` runs the real runner against a trivial prompt and checks the
governance fields the meter depends on.

```text
Usage: kew canary [OPTIONS]

Options:
  --runner TEXT
  --json
  --record TEXT
  --model TEXT
  --exercise-resume
```

```bash
kew canary                                       # human table; exit 0/1/2
kew canary --runner claude-code --runner codex   # repeatable
kew canary --json                                # machine-readable JSON (stdout only)
kew canary --record DIR                          # write each runner's raw stream to DIR/<runner>.jsonl
kew canary --runner codex --model gpt-5.6-sol
kew canary --runner codex --model gpt-5.6-sol --exercise-resume
```

## Checks

| Check | Verifies |
| --- | --- |
| `tokens_present` | input and output tokens were captured (> 0). |
| `session_captured` | a session id was captured (runners that emit one). |
| `cost_captured` | derived cost (`compute_cost_from_tokens`) > 0. Free/local models skip. |
| `result_classified` | the run classified `success` with a terminal result event. |
| `session_deleted` | standard session deletion completed with bounded cleanup. |
| `resume_*` | the resumed session was captured, completed, left the tree clean, and passed session deletion. |

## Exit codes

See the shared [exit-code scheme](exit-codes.md).

| Code | Meaning |
| --- | --- |
| `0` | every requested runner ran and all checks passed (full attestation). |
| `1` | a runner ran and a check failed - **drift** (the nightly files a `canary` issue and goes red). |
| `2` | a runner couldn't run (binary missing / unauthenticated / vendor blip) and no drift - **incomplete**, not an alarm. |

## Nightly workflow

`.github/workflows/canary.yml` runs `kew canary` on demand or on a configured
runner host. On GitHub-hosted `ubuntu-latest`, supply `ANTHROPIC_API_KEY` to
attest `claude-code`; runners without credentials report `skip` (exit `2`),
not drift.

Refresh the golden fixtures after a deliberate CLI upgrade with
`kew canary --record tests/fixtures/canary` and review the `.jsonl` diff.

Raw `--record` output is sensitive: it can contain prompts, source text,
commands, paths, thread IDs, or secrets. Keep it temporary, replace sensitive
values with type-preserving placeholders, review every JSON line, and delete
the raw directory before committing a sanitized fixture.

`--model` is valid only with one requested runner. `--exercise-resume` is valid
only with one resumable runner and writes raw output, when explicitly requested,
to the `--record DIR` directory as `DIR/codex-resume.jsonl`. Codex reachability
requires CLI 0.145.0 or newer and an existing `codex login`; terminal and JSON
output expose only boolean session presence/deletion state, never the session
identifier.

Exit precedence is drift (exit 1), then incomplete (exit 2), then success (exit 0). Both standard
and resumed Codex paths check session deletion; resume additionally requires a
tree-clean result.
