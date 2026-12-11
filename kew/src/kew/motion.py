"""One motion vocabulary: what is MOVING, what is waiting, and on whom.

Four words:

* ``executing`` — kew is running code against this right now. ONLY these move.
* ``waiting_kew`` — stopped, and kew's own turn to act (it will, unasked).
* ``waiting_human`` — stopped, and a person is the next move.
* ``settled`` — terminal. Nothing more happens here.
"""

from __future__ import annotations

from typing import Literal, get_args

Motion = Literal["executing", "waiting_kew", "waiting_human", "settled"]

MOTIONS: frozenset[str] = frozenset(get_args(Motion))

FALLBACK_MOTION: Motion = "waiting_kew"

LOOP_STALE_AFTER_SECS: float = 3 * 60 * 60

MOTION_OF: dict[str, Motion] = {
    "todo": "waiting_kew",
    "queued": "waiting_human",
    "in_progress": "executing",
    "awaiting_publication": "waiting_kew",
    "awaiting_continuation": "waiting_human",
    "in_review": "waiting_human",
    "adversarial_review": "executing",
    "remediating": "executing",
    "awaiting_no_change": "waiting_human",
    "done": "settled",
    "blocked": "waiting_human",
    "failed": "waiting_human",
    "cancelled": "settled",
    "held": "waiting_human",
    "pending": "executing",
    "success": "settled",
    "failure": "settled",
    "refused": "settled",
    "budget_exceeded": "settled",
    "budget_stopped": "settled",
    "budget_stop": "settled",
    "killed": "settled",
    "running": "executing",
    "working": "executing",
    "idle": "waiting_kew",
    "flawed": "settled",
    "manual": "waiting_human",
    "pursuing": "executing",
    "achieved": "settled",
    "unmet": "settled",
    "budget_limited": "waiting_human",
    "needs_human": "waiting_human",
    "paused": "waiting_human",
}


Vocabulary = Literal["epic", "run"]

RUN_MOTION_OF: dict[str, Motion] = {
    "queued": "waiting_kew",
}


def normalize(raw: str) -> str:
    """``in-progress``, ``In Progress`` and ``in_progress`` are one status."""
    return "_".join(raw.replace("-", " ").lower().split())


def motion_of(status: str | None, *, vocabulary: Vocabulary = "epic") -> Motion:
    """The motion of one status word, by the tables alone.

    Never raises and never answers nothing: an unrecognised or missing word
    degrades to :data:`FALLBACK_MOTION`.

    Pass ``vocabulary="run"`` when the word was handed over as a RUN's status;
    it changes only the words the two vocabularies spell the same and read
    differently (:data:`RUN_MOTION_OF`).

    This is the UNREFINED reading. A ``pending`` run and a ``pursuing`` loop
    need one more fact each before the console may animate them — see
    :func:`run_motion` and :func:`loop_motion`.
    """
    if not status:
        return FALLBACK_MOTION
    word = normalize(status)
    if vocabulary == "run" and word in RUN_MOTION_OF:
        return RUN_MOTION_OF[word]
    return MOTION_OF.get(word, FALLBACK_MOTION)


def is_alive(motion: str) -> bool:
    """Whether this motion is an open concern rather than history."""
    return motion != "settled"


def run_motion(status: str | None, *, owner_alive: bool | None) -> Motion:
    """The motion of one run, refined by whether its owner is still alive.

    ``owner_alive=None`` means undeterminable — no recorded owner, or a
    container the cheap probe cannot ask about — and keeps ``executing``.
    """
    motion = motion_of(status, vocabulary="run")
    if motion == "executing" and owner_alive is False:
        return "waiting_kew"
    return motion


def loop_motion(
    status: str | None,
    *,
    age_secs: float | None,
    stale_after_secs: float = LOOP_STALE_AFTER_SECS,
) -> Motion:
    """The motion of one goal loop, refined by how long since it last moved.

    ``age_secs`` is how long the loop has been QUIET in seconds — the age of the
    newest thing it wrote, not of ``updated_at`` alone, since ``add_iteration``
    never touches that column (``service.loops._quiet_secs`` is the reading) —
    or ``None`` when it recorded nothing readable.
    """
    motion = motion_of(status)
    if motion == "executing" and age_secs is not None and age_secs > stale_after_secs:
        return "waiting_kew"
    return motion
