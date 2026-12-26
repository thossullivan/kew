# kew govern skill

`kew govern skill` installs or prints the packaged `kew-govern` agent skill
and its live machine-readable governance tool manifest. It lets Claude Code,
Codex, Antigravity, Grok Build, or any external coding agent use `kew` strictly
as a standalone governance and proof plane without routing its outer coding
loop through `kew run` or `kew epic`.

Everything installs offline from the wheel's package data with no network
fetch.

```text
Usage: kew govern skill [OPTIONS] COMMAND [ARGS]...

Commands:
  install  Install the packaged kew-govern skill for an external coding agent.
  print    Print the packaged kew-govern SKILL.md or its JSON tool manifest.
```

## kew govern skill install

```text
Usage: kew govern skill install [OPTIONS]

Options:
  --target [agents|claude|custom]  Install layout: agents (.agents/skills), claude
                                   (.claude/skills), or custom.  [default: agents]
  --root PATH                      Base directory for agents or claude targets
                                   (default: current directory).  [default: .]
  --dest PATH                      Explicit destination file path when --target is custom.
  --force                          Overwrite an existing regular SKILL.md at the destination.
  --json                           Print one JSON document on stdout.
```

Installs the packaged `kew-govern` `SKILL.md` to the target layout:

| `--target` | Destination path |
| --- | --- |
| `agents` | `<root>/.agents/skills/kew-govern/SKILL.md` |
| `claude` | `<root>/.claude/skills/kew-govern/SKILL.md` |
| `custom` | Explicit `--dest` path (required) |

Safety guarantees:

- Refuses symlinks anywhere along the destination path (checked with
  `O_NOFOLLOW` on every directory hop and `lstat` on the target file), even
  when `--force` is passed.
- Refuses to overwrite an existing file unless `--force` is passed.
- Writes atomically via a temporary file in the destination directory, sets
  mode `0644`, calls `fsync`, and swaps into place with `os.replace`.

**Examples**

```bash
kew govern skill install --target agents --json
kew govern skill install --target claude --root /path/to/repo
kew govern skill install --target custom --dest .codex/skills/kew-govern/SKILL.md --force
```

With `--json`, a successful install prints one JSON document on stdout:

```json
{
  "schema": 1,
  "ok": true,
  "skill": "kew-govern",
  "target": "agents",
  "path": "/path/to/repo/.agents/skills/kew-govern/SKILL.md",
  "sha256": "<64-hex>",
  "bytes_written": 3421,
  "overwrote": false
}
```

On refusal or error with `--json`, it prints `{"schema": 1, "ok": false, "skill": "kew-govern", "error": "<reason>"}`.

## kew govern skill print

```text
Usage: kew govern skill print [OPTIONS]

Options:
  --manifest  Print the machine-readable JSON tool manifest instead of SKILL.md.
```

Without `--manifest`, prints the raw packaged `kew-govern` `SKILL.md` markdown
to stdout.

With `--manifest`, prints a deterministic, schema-versioned (`schema: 1`,
`skill: "kew-govern"`) JSON tool manifest covering every visible command under
`kew govern`, `kew boundary`, and `kew shadow`, derived directly from the live
Typer command tree (`kew.cli.schema`):

```bash
kew govern skill print --manifest
```

Each command entry in `commands` includes `command`, `path`, `group`, `help`,
`arguments`, `options` (with `flags`, `type`, `required`, `default`, `is_flag`,
and `choices` when present), `json` (whether `--json` is supported), and
`exit_codes` (`codes: [0, 1, 2]`, `family`, and `reference`).

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Skill installed, or `SKILL.md` / JSON manifest printed. |
| `1` | Install refused: destination already exists without `--force`, or a symlink was encountered along the destination path. |
| `2` | Could not run: invalid `--target`, missing `--dest` for `custom`, `--dest` passed with `agents`/`claude`, destination is a directory, or filesystem I/O error. |

See the [CLI exit-code scheme](exit-codes.md) and [`kew govern`](govern.md).
