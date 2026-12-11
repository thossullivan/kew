# Linear sync and webhooks

Linear epics and delegation poll the Linear API on their configured intervals
and require no inbound network listener.

!!! warning "Experimental"
    The Linear epic driver and delegation rail have run against a live Linear
    workspace using polling. The standalone webhook receiver (`kew ingest serve`)
    was removed in v2.0. See
    [What works with Linear](configuration.md#what-works-with-linear).

## Polling behavior

- **`kew epic advance` / `kew epic run`** fetches the Linear project graph on
  each tick and caches the latest graph snapshot in `epic_graph_cache`
  (off-chain, not covered by `kew audit verify`).
- **`kew delegate watch`** polls on `[delegation].poll_interval_seconds`
  (default `20` seconds) and uses the claim reservation in `dispatch.db` to
  prevent double dispatches.

No webhook URL, tunnel, or signing secret is needed for Linear operation in v2.0.

## See also

- [Configuration - Linear tracker](configuration.md#what-works-with-linear)
- [`kew delegate`](cli/delegate.md) - assign-to-kew delegation watcher
- [`kew epic`](cli/epic.md) - DAG epic driver
