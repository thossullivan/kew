"""Render kew govern review and verify JSON as a bounded GitHub comment."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

MARKER = "<!-- kew-govern-proof-packet -->"
BADGES = {"READY": "✅", "NEEDS_HUMAN_REVIEW": "🟡", "NEEDS_CHANGES": "🔴"}
MAX_FINDINGS = 25
MAX_ITEMS = 12
ESCAPES = {
    **{c: f"&#{ord(c)};" for c in "\\|`*[]~@#"},
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
}


def text(value: object, limit: int = 160) -> str:
    """Limit each field in UTF-8 bytes without splitting a Markdown escape."""
    if value is None:
        return "—"
    parts = []
    for char in str(value):
        token = ESCAPES.get(char, char if char.isprintable() else " ")
        limit -= len(token.encode("utf-8"))
        if limit < 0:
            parts.append("…")
            break
        parts.append(token)
    return "".join(parts)


def bullets(title: str, items: list[str]) -> list[str]:
    if not items:
        return []
    lines = ["", f"### {title}", ""]
    lines.extend(f"- {text(item)}" for item in items[:MAX_ITEMS])
    if len(items) > MAX_ITEMS:
        lines.append(f"- … and {len(items) - MAX_ITEMS} more")
    return lines


def checklist(review: dict) -> list[str]:
    required = review["required_proofs"]
    satisfied = set(review["satisfied_proofs"])
    missing = set(review["missing_proofs"])
    lines = ["", "### Required proofs", ""]
    if not required:
        lines.append("No proofs required.")
    for proof in required[:MAX_ITEMS]:
        check = "x" if proof in satisfied and proof not in missing else " "
        lines.append(f"- [{check}] {text(proof)}")
    if len(required) > MAX_ITEMS:
        lines.append(f"- … and {len(required) - MAX_ITEMS} more")
    return lines


def receipt_summary(receipt: dict) -> list[str]:
    status = "PASS" if receipt["passed"] else "FAIL"
    return [
        "",
        f"### Receipt verification · {status}",
        "",
        f"Prover: {text(receipt.get('prover'))} · Kind: {text(receipt.get('kind'))}  ",
        f"Checks executed: {text(receipt.get('checks_executed'))} · "
        f"Artifacts: {text(receipt.get('artifact_count'))}",
        *bullets("Refusal reasons", receipt.get("reasons", [])),
        *bullets("Artifact failures", receipt.get("artifact_failures", [])),
    ]


def findings_table(findings: list[dict]) -> list[str]:
    if not findings:
        return []
    lines = [
        "",
        "### Findings",
        "",
        "| Severity | Code | Location | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for finding in findings[:MAX_FINDINGS]:
        location = text(finding.get("path"))
        if finding.get("line") is not None:
            location += ":" + text(finding["line"], 12)
        lines.append(
            f"| {text(finding['severity'], 16)} | {text(finding['code'], 64)} "
            f"| {location} | {text(finding['detail'], 320)} |"
        )
    if len(findings) > MAX_FINDINGS:
        lines.extend(["", f"… and {len(findings) - MAX_FINDINGS} more findings."])
    return lines


def render(review: dict, receipt: dict | None) -> str:
    verdict = review["verdict"]
    lines = [
        MARKER,
        "## kew Proof Packet",
        "",
        f"{BADGES[verdict]} **{verdict}** · Risk tier: {text(review['tier'])} · "
        f"Merge mode: {text(review['merge_mode'])} · "
        f"Commit: `{text(review['head_sha'][:12])}`",
        *bullets("Integrity flags", review["integrity_flags"]),
        *bullets("Escalation reasons", review["escalation_reasons"]),
        *checklist(review),
    ]
    if receipt is not None:
        lines.extend(receipt_summary(receipt))
    lines.extend(findings_table(review["findings"]))
    return "\n".join(lines) + "\n"


def outputs(review: dict, receipt: dict | None) -> dict[str, str]:
    """Only fixed vocabulary can reach the runner's line-based output file."""
    if review["verdict"] not in BADGES or review["tier"] not in (
        "routine",
        "elevated",
        "critical",
    ):
        raise ValueError("Unknown review verdict or tier")
    eligible = review["eligible_for_auto_merge"]
    passed = receipt["passed"] if receipt is not None else None
    if not isinstance(eligible, bool) or (
        receipt is not None and not isinstance(passed, bool)
    ):
        raise ValueError("Expected boolean review and verification results")
    return {
        "verdict": review["verdict"],
        "tier": review["tier"],
        "eligible-for-auto-merge": str(eligible).lower(),
        "receipt-passed": "skipped" if receipt is None else str(passed).lower(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-json", type=Path, required=True)
    parser.add_argument("--receipt-json", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    review = json.loads(args.review_json.read_text(encoding="utf-8"))
    receipt = None
    if args.receipt_json:
        receipt = json.loads(args.receipt_json.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict):
            parser.error("Expected a verification result")
    results = outputs(review, receipt)
    args.out.write_text(render(review, receipt), encoding="utf-8")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as stream:
            for name, value in results.items():
                print(f"{name}={value}", file=stream)


if __name__ == "__main__":
    main()
