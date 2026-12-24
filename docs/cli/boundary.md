# kew boundary

`kew boundary` reports which verifier backs kew's Ed25519, proof-receipt and
audit-chain checks, and installs the native Rust `kew-boundary` binary without
Rust or Cargo. kew finds `kew-boundary` on `PATH`; without it, every check runs
on the Python fallback, which gives the same verdicts without the constant-time
guarantees.

```text
Usage: kew boundary [OPTIONS] COMMAND [ARGS]...

Commands:
  status   Show which verifier backend is active: native Rust or the Python fallback.
  install  Install the SHA-256-verified native kew-boundary binary.
```

## kew boundary status

```text
Usage: kew boundary status [OPTIONS]

Options:
  --json  Print one JSON document on stdout.
```

Prints the active `backend` (`rust` or `python`), the binary's `path`, and the
`version` it reported for `--version`. With `--json`:

```json
{
  "backend": "rust",
  "path": "/home/me/.local/bin/kew-boundary",
  "version": "kew-boundary 0.1.0"
}
```

On the Python fallback `path` and `version` are `null` and the prose output
names `kew boundary install`. Always exits `0`. `kew doctor` reports the same
fact as its `boundary-verifier` check (see [`kew doctor`](doctor.md)).

## kew boundary install

```text
Usage: kew boundary install [OPTIONS]

Options:
  --version TEXT   Release version X.Y.Z to download (default: this kew's version).
  --dest PATH      Install path (default: ~/.local/bin/kew-boundary).
  --from-dir PATH  Offline directory holding the release archive and SHA256SUMS.
  --force          Replace an existing file at the install path.
  --json           Print one JSON document on stdout.
```

Installs the release binary for this host. Published targets are
`darwin-arm64`, `linux-x86_64` and `linux-aarch64`; any other platform is
refused before anything is read.

By default the installer downloads two assets from the GitHub release
`v<version>`:

- `kew-boundary-SHA256SUMS.txt`
- `kew-boundary-<target>.tar.gz`

With `--from-dir`, it reads the same two files from a local directory
instead, for air-gapped hosts: download them from the release page on another
machine and copy them across.

Before writing anything the installer:

1. Parses `kew-boundary-SHA256SUMS.txt` strictly. Every line must be a
   lowercase SHA-256 digest followed by a bare file name, in `sha256sum` text
   or binary form, and no name may appear twice.
2. Refuses an archive with no checksum entry, and an archive or checksum file
   over its size limit.
3. Compares the archive's SHA-256 with its entry.
4. Refuses a tarball holding anything other than one regular file named
   `kew-boundary`: symlinks, hardlinks, directories, devices, absolute or `..`
   paths, and extra members are all refused. The one exception is a regular
   `._kew-boundary` file, the metadata macOS `tar` adds, which is skipped and
   never extracted.

It then writes the binary to a temporary file in the install directory with
mode `0755`, runs it with `--version`, and only when that succeeds moves it
into place with an atomic rename. A refused or failed install leaves nothing
at `--dest`. An existing file at `--dest` is replaced only with `--force`.

Downloads use HTTPS; a redirect to any other scheme is refused. When the
install directory is not on `PATH`, the command says so: kew only finds
`kew-boundary` through `PATH`.

With `--json` a successful install prints:

```json
{
  "ok": true,
  "path": "/home/me/.local/bin/kew-boundary",
  "version": "kew-boundary 0.1.0",
  "target": "linux-x86_64",
  "archive_sha256": "<64 hex>",
  "source": "https://github.com/thossullivan/kew/releases/download/v2.2.0/kew-boundary-linux-x86_64.tar.gz",
  "on_path": true
}
```

and a failed one prints `{"ok": false, "error": "<reason>"}`.

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Binary installed and answered `--version`. |
| `1` | Install refused: malformed checksum file, missing checksum entry, SHA-256 mismatch, oversized or unsafe archive, or a binary that fails `--version`. |
| `2` | Could not run: unsupported platform, no `X.Y.Z` release version, download or file read failed, or `--dest` exists without `--force`. |
