---
name: factory-spec
description: Split a plan into shared changes and parallel routine issues. Validate charter scopes and dependencies before creating GitHub issues.
---

# Factory spec

Use `/factory-spec` with an implementation plan and an epic name.
Read the plan, repository instructions, and local `kew.toml` before drafting any issue.

## Internal docs directory

Resolve `<internal-docs>` once before writing anything.

1. Use the internal docs directory the project declares in `CLAUDE.md` or `AGENTS.md`.
2. Otherwise use `.kew/docs/`. Create the directory if missing and ensure Git ignores it.
3. Keep all plans and charter manifests under `<internal-docs>/plans/` (default `.kew/docs/plans/`).
   Never put this material in the published documentation tree.

## Risk-Topological Decomposition

List each change, its target files, and the contracts it consumes or provides.
Assign stable local IDs and record direct predecessors in `depends_on`.

### Wave 0 — Node 0 Seam Issues

1. Extract shared contracts, schemas, migrations, `pyproject.toml`, lockfiles, and `conftest.py` fixtures into Node 0.
2. Include paths covered by `_GATE_CLASS_PREFIXES`, `[epic].merge_gate_paths`, and elevated or critical rules in `[policy.tiers]`.
3. Set `risk_tier` to `elevated` or `critical` according to the highest applicable tier.
   Gate files require `critical`.
4. For an unchartered seam, use JSON with explicit `"charter": null` and nonempty `target_files`.
   Omit the charter fence from that issue body.
5. Combine seams that share files or order them by dependency.

### Wave 1+ — Parallel Vertical Slice Issues

1. Give each slice one observable outcome, its implementation, and its tests.
2. Make each slice depend on its Node 0 seam issues. Record any additional predecessors.
3. Keep `allowed_paths` pairwise disjoint across all concurrent nodes, including future files.
   Nodes can run concurrently whenever neither depends directly or transitively on the other.
   Different wave numbers alone do not order them.
4. Restrict every target file to the slice's own charter.
   Move shared work to a seam or add a real dependency if scopes intersect.
5. Embed one top-level fenced `kew-charter` block in each slice body.
   Set `max_risk_tier = "routine"` and name the required proofs.
   Use the same charter in the manifest and issue body.

For example, a slice that exports a CSV report could use this charter.

```kew-charter
allowed_paths = ["src/reports/csv.py", "tests/test_csv_export.py"]
max_risk_tier = "routine"
required_proofs = ["static", "invariants"]
```

Give **every** issue the verbatim heading `## Acceptance Criteria`.
Write 2 to 6 item-specific checkboxes numbered AC1 through ACn.
Name an observable result and a concrete runnable proving command for each criterion.
Replace the example with tests specific to that issue. Reject boilerplate.

```markdown
## Acceptance Criteria

- [ ] AC1. CSV fields preserve embedded commas (`uv run pytest tests/test_csv_export.py::test_embedded_comma`).
- [ ] AC2. Empty reports contain only the header (`uv run pytest tests/test_csv_export.py::test_empty_report`).
```

## Charter Manifest Gate

Write one JSON or TOML manifest under `<internal-docs>/plans/`.
Include every seam and slice in `nodes`. Use repository-relative paths.
For example, the CSV slice can share a schema with a separate JSON export slice.

```json
{
  "epic": "reports",
  "nodes": [
    {
      "id": "schema",
      "charter": null,
      "risk_tier": "elevated",
      "target_files": ["src/reports/schema.py"]
    },
    {
      "id": "csv",
      "depends_on": ["schema"],
      "charter": {
        "allowed_paths": ["src/reports/csv.py", "tests/test_csv_export.py"],
        "max_risk_tier": "routine",
        "required_proofs": ["static", "invariants"]
      }
    },
    {
      "id": "json",
      "depends_on": ["schema"],
      "charter": {
        "allowed_paths": ["src/reports/json.py", "tests/test_json_export.py"],
        "max_risk_tier": "routine",
        "required_proofs": ["static", "invariants"]
      }
    }
  ]
}
```

Run this command from `kew/` in a kew source checkout.
Replace both placeholders with absolute paths to the target repository and saved manifest.

```bash
uv run python scripts/validate_charters.py --repo-dir <repo> <manifest.json>
```

**Require exit 0 before creating any GitHub issues.**
If validation fails, correct the dependencies, paths, or risk assignments and rerun the gate.
Revalidate after any change to the drafts. Stop if the validator is unavailable.

## Create and review the epic

1. Create issues only when the user authorizes publication. Otherwise return the drafts and validation result.
2. Create issues in dependency order. Record the GitHub number for each local ID.
3. Add `<!-- kew:depends ... -->` to each dependent body, using space-separated predecessor issue numbers.
   For example, use `<!-- kew:depends 41 42 -->` for two seams.
4. Tag every issue `epic:<name>`. Always create issues **without** the `ready` label.
   Never add a manual `blocked` label in epic mode.
5. Run `kew epic validate <name>` and `kew epic graph <name>`.
   Report the issue numbers, dependencies, and any errors.
6. Leave dispatch to the operator after review with `kew epic run <name>`.
