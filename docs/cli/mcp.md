# kew mcp

`kew mcp` serves kew's read-only governance checks to any
[Model Context Protocol](https://modelcontextprotocol.io) client, so a coding
agent can review its own branch, see its risk tier and verify a proof receipt
as tool calls. It speaks JSON-RPC 2.0 over stdin and stdout, opens no port and
needs no package beyond kew itself.

```text
Usage: kew mcp [OPTIONS] [COMMAND] [ARGS]...

Options:
  --repo-dir PATH  Repository the tools read, and the base for a relative
                   repo_dir (default: .).

Commands:
  serve  Serve the tools over stdio until stdin closes, as bare kew mcp does.
  tools  List the tools the server exposes, without starting it.
```

Bare `kew mcp` starts the server. The client starts and stops it; there is
nothing to run by hand.

## Client setup

`kew` must be on the `PATH` the client starts servers with; otherwise give the
absolute path as the command. Use an absolute `--repo-dir` when the client does
not start servers in the repository.

### Claude Code

```bash
claude mcp add --transport stdio kew -- kew mcp --repo-dir /path/to/repo
```

To share the server with everyone who works in a repository, commit a
`.mcp.json` at its root:

```json
{
  "mcpServers": {
    "kew": {
      "type": "stdio",
      "command": "kew",
      "args": ["mcp"]
    }
  }
}
```

### Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.kew]
command = "kew"
args = ["mcp", "--repo-dir", "/path/to/repo"]
```

### Cursor

In `.cursor/mcp.json` in the repository, or `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "kew": {
      "command": "kew",
      "args": ["mcp", "--repo-dir", "/path/to/repo"]
    }
  }
}
```

## Tools

| Tool | Arguments | Returns |
| --- | --- | --- |
| `kew_govern_review` | `base`, `head`, `repo_dir`, `satisfied` | The [`kew govern review`](govern.md) document: verdict, findings, integrity flags, tier, missing proofs. Always a shadow review, never recorded. |
| `kew_govern_classify` | `base`, `head`, `repo_dir`, `satisfied` | Risk tier, integrity flags and proof-bundle eligibility. |
| `kew_govern_merge_check` | `base`, `head`, `repo_dir`, `satisfied`, `ci_passed` | Whether the standing rule would let the range merge unattended, with every reason it would not. No audit event is written. |
| `kew_govern_verify_receipt` | `receipt_path` (required), `repo_dir`, `tree_sha`, `artifacts_dir`, `pubkey_hex`, `key_id` | The offline verdict on a `proof-receipt/0.1` file. |
| `kew_doctor_standalone` | `repo_dir` | The [`kew doctor --standalone`](doctor.md) readiness report. |
| `kew_boundary_status` | none | The active verifier: `backend`, `path`, `version`. |
| `kew_shadow_report` | `kind`, `days` | The [`kew shadow report`](shadow.md) document for the `--repo-dir` repository. |

`base` defaults to `main`, `head` to `HEAD`, `repo_dir` to `.`, `days` to `30`.
`satisfied` is a list of proof names. A relative `repo_dir` resolves against
`--repo-dir`; a relative `receipt_path` or `artifacts_dir` resolves against
`repo_dir`. Each tool reads the `kew.toml` of the repository it was asked about,
whatever directory the server was started in and whatever `kew --project` says.

Without `pubkey_hex`, `kew_govern_verify_receipt` verifies against the
repository's `[verify.proof_gate]`. With it, the tree and the artifacts are
checked only when `tree_sha` and `artifacts_dir` are given.

### Results and errors

Every result carries the document twice: as `structuredContent`, and as JSON
text in `content`. A negative verdict, such as `NEEDS_CHANGES` or a refused
receipt, is a normal result. `isError` is `true` only when the check could not
run, for example because a ref does not exist or `kew.toml` is invalid; the
reason is then in `error`.

| Code | Meaning |
| --- | --- |
| `-32700` | The line is not JSON. |
| `-32600` | Not a JSON-RPC 2.0 request, a batch, or a line over 1 MiB. |
| `-32601` | Unknown method. |
| `-32602` | Unknown tool, or arguments outside the tool's `inputSchema`. |
| `-32603` | Internal error; the traceback is on stderr. |

The server keeps serving after any of them.

## Security boundary

The server exposes no tool that writes. `kew govern publish`, `keygen`,
`emit-receipt`, approving, merging and dispatching a run are absent, and calling
them by name is refused like any other unknown tool. The agent on the other end
of the connection is usually the one whose work is being judged, and it may be
acting on instructions it read in an issue or a web page. An agent that could
publish, sign a receipt or approve through the same connection could pass its
own gate. Those steps stay with a person or a trusted host at the command line.

Know what the boundary does not cover:

- `satisfied` and `ci_passed` are taken as given. A `READY` or `eligible` result
  repeats the caller's claims about proofs and CI; do not merge on one that an
  agent reports.
- `--repo-dir` sets where relative paths start. It is not a sandbox: a client
  can name any absolute path the server's user can read.
- `kew_doctor_standalone` runs `gh auth status`, which may contact GitHub. The
  other tools use no network.

## kew mcp serve

```text
Usage: kew mcp serve [OPTIONS]

Options:
  --repo-dir PATH  Repository the tools read, and the base for a relative
                   repo_dir (default: the one given to kew mcp).
```

The same server as bare `kew mcp`, for clients and scripts that prefer an
explicit command. Only JSON-RPC messages are written to stdout; logs go to
stderr.

## kew mcp tools

```text
Usage: kew mcp tools [OPTIONS]

Options:
  --json  Print the tools/list result as JSON on stdout.
```

Lists the tools without starting the server. `--json` prints exactly what the
server answers to `tools/list`, including each `inputSchema`, in a fixed order,
so it can be reviewed or diffed between versions.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The client closed the connection, or the tools were listed. |
| `2` | `--repo-dir` is not a directory, or `kew --project` names an unusable project. |
