"""Typer sub-app objects for the command groups split across `cli/` submodules.

These live in their own cycle-free module (it imports nothing from the package
`__init__`) so a command submodule can attach commands with
`@epic_app.command(...)` by importing the app object here, without importing the
package `__init__` at type-check/definition time. The package `__init__` imports
these same objects and wires them onto the root `app` via `add_typer`.
"""

from __future__ import annotations

import typer

config_app = typer.Typer(help="Inspect effective configuration and its sources.")
models_app = typer.Typer(
    help="Model catalog: refresh prices and lifecycle from their sources."
)
model_eol_app = typer.Typer(
    help="Model lifecycle: read-only check against the curated registry."
)
epic_app = typer.Typer(help="Build, validate, and visualize epic dependency graphs.")
acceptance_app = typer.Typer(
    help="Amend an epic node's acceptance contract; the implementer never edits it."
)
epic_app.add_typer(acceptance_app, name="acceptance")
plan_app = typer.Typer(
    help="Read the acceptance criteria kew recorded for a work item."
)
portfolio_app = typer.Typer(
    help="Aggregate human-review inboxes and model scorecards across repositories."
)
delegate_app = typer.Typer(help="Watch for assign-to-kew delegation and dispatch it.")
doctor_app = typer.Typer(
    help="Run local environment diagnostics.", invoke_without_command=True
)
publication_app = typer.Typer(
    help="Operator evidence about heads published outside kew."
)
serve_app = typer.Typer(
    help="Serve the kew web UI + API + approval inbox on localhost.",
    invoke_without_command=True,
)
prompts_app = typer.Typer(
    help="See and change the operator profile each agent role's prompt runs with."
)
quota_app = typer.Typer(help="Release a runner lane held after a quota refusal.")
drive_app = typer.Typer(
    help="Drive every active epic of the project from one supervised process.",
    invoke_without_command=True,
)
run_request_app = typer.Typer(
    help="Queue a kew command for the running drive, as the console's Run does."
)
no_change_app = typer.Typer(
    help="Decide a no-change outcome: confirm, reject, or retry its sync."
)
merge_app = typer.Typer(
    help="The merge verdict rule, and the merge queue verified with kew verify."
)
merge_queue_app = typer.Typer(
    help="Queue READY PR heads; one FIFO shared by every session on the host."
)
merge_app.add_typer(merge_queue_app, name="queue")
merge_claim_app = typer.Typer(
    help="Hold a PR head while you verify it, so the drive pushes nothing onto it."
)
merge_app.add_typer(merge_claim_app, name="claim")
shadow_app = typer.Typer(
    help="Passive shadow-mode status and counterfactual policy/review/route reports."
)
govern_app = typer.Typer(
    help=(
        "Standalone governance boundary: classify risk, verify receipts, and "
        "run shadow checks."
    )
)
boundary_app = typer.Typer(
    help="Report and install the native kew-boundary verifier binary."
)
mcp_app = typer.Typer(
    help="Serve kew's read-only governance checks to MCP clients over stdio.",
    invoke_without_command=True,
)
