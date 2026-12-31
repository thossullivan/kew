"""Check a draft charter manifest before creating issues."""

import argparse
import json
import sys
from pathlib import Path

from kew.charter_manifest import ManifestReport, Violation, validate_manifest


def _describe(error: Violation) -> str:
    fields = (
        error.kind,
        ", ".join(error.nodes),
        " and ".join(repr(p) for p in error.patterns),
        f"at {error.path!r}" if error.path else "",
        error.tier,
        error.detail,
    )
    return " ".join(field for field in fields if field)


def _emit(report: ManifestReport, as_json: bool) -> int:
    if as_json:
        data = {"ok": report.ok, **report.model_dump(exclude_none=True)}
        print(json.dumps(data, sort_keys=True))
    elif report.ok:
        print(
            f"Valid manifest with {len(report.nodes)} nodes "
            f"in {len(report.levels)} levels"
        )
    else:
        for error in report.violations:
            print(_describe(error), file=sys.stderr)
    return 0 if report.ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=False)
    parser.add_argument("path", metavar="PATH", nargs="?", type=Path)
    parser.add_argument(
        "--manifest", metavar="PATH", type=Path, action="append", default=[]
    )
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--json", action="store_true")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError as exc:
        return _emit(ManifestReport.error("arguments", str(exc)), "--json" in sys.argv)
    paths = args.manifest + ([args.path] if args.path is not None else [])
    if len(paths) != 1:
        report = ManifestReport.error(
            "arguments", "Supply exactly one PATH or --manifest PATH"
        )
    else:
        report = validate_manifest(paths[0], args.repo_dir)
    return _emit(report, args.json)


if __name__ == "__main__":
    raise SystemExit(main())
