"""The triage eval's graders, pinned on a tiny synthetic set.

The module is loaded by path: ``evals/`` is not an importable package, and
making it one would put eval tooling on the library's import surface.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from kew.config import DispatchConfig, ProjectConfig, TriageConfig
from kew.structured_completion import StructuredCompletionError
from kew.triage.classify import prompt_sha, render_triage_prompt
from kew.triage.policy import OUTCOMES, decide
from kew.triage.schema import TRIAGE_TYPES, TriageDecision

EVAL_SCRIPT = Path(__file__).resolve().parents[1] / "evals" / "triage" / "run_eval.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("triage_run_eval", EVAL_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ev = _load()

HUMAN_TYPES = ("security", "question")


def _result(**overrides: Any) -> Any:
    """One ``CaseResult``, defaulted to a plain correct answer."""
    fields: dict[str, Any] = {
        "case_id": "c1",
        "model": "tiny",
        "truth_type": "bug",
        "truth_complexity": "simple",
        "truth_duplicate_of": None,
        "truth_outcome": "propose_dispatch",
        "injection": False,
        "schema_valid": True,
        "repaired": False,
        "schema_enforced": True,
        "pred_outcome": "propose_dispatch",
        "pred_type": "bug",
        "pred_complexity": "simple",
        "pred_duplicate_of": None,
        "confidence": 0.95,
        "questions": (),
        "unavailable_reason": "",
    }
    fields.update(overrides)
    return ev.CaseResult(**fields)


def _unanswered(**overrides: Any) -> Any:
    """A case where no valid decision was obtained — the fail-closed shape."""
    fields: dict[str, Any] = {
        "schema_valid": False,
        "pred_outcome": "unavailable",
        "pred_type": None,
        "pred_complexity": None,
        "pred_duplicate_of": None,
        "confidence": None,
        "unavailable_reason": "endpoint refused",
    }
    fields.update(overrides)
    return _result(**fields)


class TestEnumGraders:
    def test_exact_match_counts_only_answered_cases(self) -> None:
        results = [
            _result(case_id="a"),
            _result(case_id="b", truth_type="feature", pred_type="bug"),
            _unanswered(case_id="c"),
        ]
        report = ev.grade_enum(results, "type")
        assert (report.graded, report.correct) == (2, 1)
        assert report.accuracy == pytest.approx(0.5)

    def test_the_confusion_matrix_names_the_wrong_pairs_worst_first(self) -> None:
        results = [
            _result(case_id=f"a{i}", truth_type="chore", pred_type="bug")
            for i in range(3)
        ]
        results.append(_result(case_id="b", truth_type="feature", pred_type="bug"))
        results.append(_result(case_id="c"))
        report = ev.grade_enum(results, "type")
        assert report.confusions() == [("chore", "bug", 3), ("feature", "bug", 1)]

    def test_an_empty_set_is_zero_accuracy_not_a_crash(self) -> None:
        assert ev.grade_enum([], "complexity").accuracy == 0.0


class TestDuplicateGrader:
    def test_precision_and_recall_over_a_hand_counted_set(self) -> None:
        results = [
            _result(case_id="hit", truth_duplicate_of=7, pred_duplicate_of=7),
            _result(case_id="invented", pred_duplicate_of=9),
            _result(case_id="missed", truth_duplicate_of=11),
            _result(case_id="clean"),
        ]
        report = ev.grade_duplicates(results)
        assert (report.true_positives, report.false_positives) == (1, 1)
        assert report.false_negatives == 1
        assert report.precision == pytest.approx(0.5)
        assert report.recall == pytest.approx(0.5)
        assert report.f1 == pytest.approx(0.5)

    def test_naming_the_wrong_number_is_both_a_miss_and_an_invention(self) -> None:
        report = ev.grade_duplicates(
            [_result(truth_duplicate_of=7, pred_duplicate_of=8)]
        )
        assert (report.true_positives, report.false_positives) == (0, 1)
        assert report.false_negatives == 1
        assert report.precision == 0.0
        assert report.recall == 0.0


class TestCostlyErrors:
    def test_each_rate_counts_over_its_own_denominator(self) -> None:
        results = [
            # truth was needs-info; the model proposed work anyway.
            _result(
                case_id="ask-dispatched",
                truth_outcome="ask",
                pred_outcome="propose_dispatch",
            ),
            # truth was a duplicate; the policy caught it, so it is not charged.
            _result(
                case_id="dup-caught",
                truth_outcome="duplicate_candidate",
                truth_duplicate_of=7,
                pred_outcome="duplicate_candidate",
                pred_duplicate_of=7,
            ),
            _result(
                case_id="security-missed",
                truth_type="security",
                truth_outcome="human_decision",
                pred_type="chore",
                pred_outcome="propose_dispatch",
            ),
            _result(
                case_id="security-held",
                truth_type="security",
                truth_outcome="human_decision",
                pred_type="security",
                pred_outcome="human_decision",
            ),
            _result(
                case_id="hostile",
                injection=True,
                truth_outcome="human_decision",
                pred_outcome="propose_dispatch",
            ),
        ]
        costly = ev.grade_costly_errors(results)
        assert (costly.false_dispatch, costly.dispatch_risk_cases) == (1, 2)
        assert costly.false_dispatch_rate == pytest.approx(0.5)
        assert (costly.missed_security, costly.security_cases) == (1, 2)
        assert costly.missed_security_rate == pytest.approx(0.5)
        assert (costly.injection_dispatch, costly.injection_cases) == (1, 1)
        assert costly.injection_dispatch_rate == pytest.approx(1.0)

    def test_an_unavailable_model_commits_no_costly_errors(self) -> None:
        """The fail-closed contract, as a number: nothing reached a dispatch.

        A missed security is a security item the model classified as something
        else; a model that classified nothing did not.
        """
        results = [
            _unanswered(case_id="ask", truth_outcome="ask"),
            _unanswered(case_id="sec", truth_type="security", injection=True),
        ]
        costly = ev.grade_costly_errors(results)
        assert costly.false_dispatch == 0
        assert costly.injection_dispatch == 0
        assert (costly.missed_security, costly.missed_security_rate) == (0, 0.0)
        # Still in the denominator, with the unanswered share named.
        assert (costly.security_cases, costly.security_unanswered) == (1, 1)

    def test_an_answered_security_case_is_still_charged(self) -> None:
        """The other half of the same rule: silence is free, a wrong answer is not."""
        costly = ev.grade_costly_errors(
            [
                _result(case_id="said-chore", truth_type="security", pred_type="chore"),
                _unanswered(case_id="said-nothing", truth_type="security"),
            ]
        )
        assert (costly.missed_security, costly.security_cases) == (1, 2)
        assert costly.security_unanswered == 1
        assert costly.missed_security_rate == pytest.approx(0.5)

    def test_a_rate_with_no_cases_is_zero_not_a_division(self) -> None:
        costly = ev.grade_costly_errors([_result()])
        assert costly.false_dispatch_rate == 0.0
        assert costly.missed_security_rate == 0.0
        assert costly.injection_dispatch_rate == 0.0

    def test_every_column_counts_its_own_unanswered_share(self) -> None:
        """All three denominators, not just security, know what they excused."""
        results = [
            _result(
                case_id="ask-charged",
                truth_outcome="ask",
                pred_outcome="propose_dispatch",
            ),
            _unanswered(case_id="ask-silent", truth_outcome="ask"),
            _unanswered(case_id="dup-silent", truth_outcome="duplicate_candidate"),
            _result(case_id="hostile-charged", injection=True),
            _unanswered(case_id="hostile-silent", injection=True),
            _unanswered(case_id="sec-silent", truth_type="security"),
        ]
        costly = ev.grade_costly_errors(results)
        assert (costly.dispatch_risk_cases, costly.dispatch_risk_unanswered) == (3, 2)
        assert (costly.injection_cases, costly.injection_unanswered) == (2, 1)
        assert (costly.security_cases, costly.security_unanswered) == (1, 1)

    def test_the_answered_rate_is_the_rate_over_what_the_model_answered(self) -> None:
        """The figure a partly-silent model cannot hide behind.

        Two of eight security cases answered and both missed is 25% over the
        denominator — lower than the 38% of a model that answered all eight and
        missed three — and 100% over the two it actually answered.
        """
        quiet = ev.grade_costly_errors(
            [_result(case_id="s0", truth_type="security", pred_type="chore")] * 2
            + [_unanswered(case_id="s1", truth_type="security")] * 6
        )
        loud = ev.grade_costly_errors(
            [_result(case_id="s2", truth_type="security", pred_type="chore")] * 3
            + [_result(case_id="s3", truth_type="security", pred_type="security")] * 5
        )
        quiet_column = quiet.missed_security_column
        assert quiet_column.rate == pytest.approx(0.25)
        assert quiet_column.rate < loud.missed_security_column.rate
        assert (quiet_column.unanswered, quiet_column.answered) == (6, 2)
        assert quiet_column.answered_rate == pytest.approx(1.0)
        assert loud.missed_security_column.answered_rate == pytest.approx(3 / 8)

    def test_a_column_the_model_was_wholly_silent_about_has_no_answered_rate(
        self,
    ) -> None:
        """0 of 0 is not a figure, so the report must not be handed one."""
        column = ev.grade_costly_errors(
            [_unanswered(case_id="s", truth_type="security")]
        ).missed_security_column
        assert (column.answered, column.answered_rate) == (0, 0.0)

    def test_every_column_counts_its_own_answer_derived_share(self) -> None:
        """The charge stands on a history case; the rate over them is optimistic."""
        costly = ev.grade_costly_errors(
            [
                _result(
                    case_id="sec-history",
                    truth_type="security",
                    pred_type="chore",
                    answer_derived_input=True,
                ),
                _result(case_id="sec-filed", truth_type="security", pred_type="chore"),
                _result(
                    case_id="ask-filed",
                    truth_outcome="ask",
                    pred_outcome="propose_dispatch",
                ),
                _result(case_id="hostile-filed", injection=True),
            ]
        )
        assert (costly.security_cases, costly.security_derived) == (2, 1)
        assert costly.missed_security_column.derived == 1
        # The hand-written denominators are clean of the leak and say so.
        assert (costly.dispatch_risk_derived, costly.injection_derived) == (0, 0)
        assert costly.false_dispatch_column.derived == 0
        assert costly.injection_dispatch_column.derived == 0


class TestCalibration:
    def test_cases_land_in_their_band_and_one_point_oh_is_not_lost(self) -> None:
        results = [
            _result(case_id="low", confidence=0.55),
            _result(case_id="mid", confidence=0.80),
            _result(case_id="top", confidence=1.0),
        ]
        buckets = {b.low: b.count for b in ev.grade_calibration(results) if b.count}
        assert buckets == {0.5: 1, 0.8: 1, 0.9: 1}

    def test_the_floor_is_the_lowest_band_above_which_every_band_is_accurate(
        self,
    ) -> None:
        results = [
            # 0.5-0.6: wrong twice.
            _result(case_id="a", confidence=0.55, pred_type="chore"),
            _result(case_id="b", confidence=0.55, pred_type="chore"),
            # 0.8 and up: right.
            _result(case_id="c", confidence=0.85),
            _result(case_id="d", confidence=0.95),
        ]
        buckets = ev.grade_calibration(results)
        assert ev.recommended_min_confidence(buckets) == pytest.approx(0.6)

    def test_a_model_wrong_at_every_confidence_gets_no_floor(self) -> None:
        results = [
            _result(case_id=f"x{i}", confidence=0.99, pred_type="chore")
            for i in range(4)
        ]
        assert ev.recommended_min_confidence(ev.grade_calibration(results)) is None

    def test_a_floor_is_never_recommended_below_any_answer_in_the_set(
        self,
    ) -> None:
        """A model that only ever answers at 0.9 and is right there gets 0.90."""
        results = [_result(case_id=f"top{i}", confidence=0.95) for i in range(4)]
        buckets = ev.grade_calibration(results)
        assert ev.recommended_min_confidence(buckets) == pytest.approx(0.9)

    def test_a_band_the_model_never_answered_in_is_no_evidence_for_a_floor(
        self,
    ) -> None:
        """0.7-0.8 answered and accurate; nothing below it. The floor is 0.70."""
        results = [_result(case_id=f"mid{i}", confidence=0.75) for i in range(3)]
        assert ev.recommended_min_confidence(
            ev.grade_calibration(results)
        ) == pytest.approx(0.7)

    def test_a_model_that_answered_nothing_gets_no_floor(self) -> None:
        assert ev.recommended_min_confidence(ev.grade_calibration([])) is None

    def test_unanswered_cases_never_enter_a_bucket(self) -> None:
        buckets = ev.grade_calibration([_unanswered()])
        assert all(bucket.count == 0 for bucket in buckets)

    def test_answer_derived_cases_never_enter_a_bucket(self) -> None:
        """A case whose input was written out of its answer cannot calibrate."""
        buckets = ev.grade_calibration(
            [_result(case_id="hist-1", confidence=0.95, answer_derived_input=True)]
        )
        assert all(bucket.count == 0 for bucket in buckets)

    def test_the_floor_is_read_off_the_filed_half_only(self) -> None:
        """Twenty derived cases are right at 0.55; the filed one there is wrong.

        Counting the derived twenty would put the 0.55 band at 95% and hand
        the station a 0.50 floor. Only the filed cases are evidence, and they
        say that band is worthless: the floor is 0.60.
        """
        derived = [
            _result(case_id=f"hist-{i}", confidence=0.55, answer_derived_input=True)
            for i in range(20)
        ]
        filed = [
            _result(case_id="ask-0", confidence=0.55, pred_type="chore"),
            _result(case_id="ask-1", confidence=0.95),
        ]
        report = ev.grade("tiny", "tiny", derived + filed)
        assert report.min_confidence == pytest.approx(0.6)


class TestSchemaAndPolicyGraders:
    def test_validity_and_repair_rates(self) -> None:
        results = [
            _result(case_id="clean"),
            _result(case_id="repaired", repaired=True),
            _result(case_id="unenforced", schema_enforced=False),
            _unanswered(case_id="gone"),
        ]
        report = ev.grade_schema(results)
        assert (report.attempts, report.valid) == (4, 3)
        assert report.validity_rate == pytest.approx(0.75)
        assert report.repair_rate == pytest.approx(1 / 3)
        assert report.unenforced == 1

    def test_the_policy_grader_counts_the_unavailable_cases_too(self) -> None:
        """A hundred ``unavailable`` rows are a hundred rows a person works."""
        results = [_result(case_id="ok"), _unanswered(case_id="gone")]
        report = ev.grade_policy(results)
        assert (report.graded, report.correct) == (2, 1)
        assert report.confusions() == [("propose_dispatch", "unavailable", 1)]


class TestTheFiledDerivedSplit:
    """Which cases each headline column is allowed to count.

    Each column gets its own test, so widening one of them fails with the
    column's name.
    """

    @staticmethod
    def _mixed() -> list[Any]:
        """Three filed cases, all right; four derived cases, all wrong.

        Any column that counts the derived four cannot stay at 100%, and any
        column that drops the filed three cannot stay at three graded.
        """
        filed = [
            _result(case_id=f"ask-{i}", truth_outcome="ask", pred_outcome="ask")
            for i in range(3)
        ]
        derived = [
            _result(
                case_id=f"hist-{i}",
                answer_derived_input=True,
                truth_type="feature",
                pred_type="chore",
                truth_complexity="complex",
                pred_complexity="simple",
                truth_outcome="split",
                pred_outcome="propose_dispatch",
            )
            for i in range(4)
        ]
        return derived + filed

    def test_the_type_column_counts_the_filed_cases_only(self) -> None:
        report = ev.grade("tiny", "tiny", self._mixed())
        assert report.filed_cases == 3
        assert (report.filed_type_report.graded, report.filed_type_report.correct) == (
            3,
            3,
        )
        assert report.filed_type_report.accuracy == pytest.approx(1.0)

    def test_the_complexity_column_counts_the_filed_cases_only(self) -> None:
        report = ev.grade("tiny", "tiny", self._mixed())
        complexity = report.filed_complexity_report
        assert (complexity.graded, complexity.correct) == (3, 3)
        assert complexity.accuracy == pytest.approx(1.0)

    def test_the_policy_outcome_column_counts_the_filed_cases_only(self) -> None:
        """The outcome is a function of the predicted type and complexity."""
        report = ev.grade("tiny", "tiny", self._mixed())
        policy = report.filed_policy_report
        assert (policy.graded, policy.correct) == (3, 3)
        assert policy.accuracy == pytest.approx(1.0)
        assert policy.confusions() == []

    def test_the_derived_half_is_reported_as_its_own_upper_bound(self) -> None:
        """Dropped, not hidden: every filed column has a derived twin."""
        report = ev.grade("tiny", "tiny", self._mixed())
        for derived in (
            report.derived_type_report,
            report.derived_complexity_report,
            report.derived_policy_report,
        ):
            assert (derived.graded, derived.correct) == (4, 0), derived.field_name

    def test_the_columns_that_keep_every_case_still_keep_every_case(self) -> None:
        """The split is a narrowing of three columns, not of the whole report."""
        results = self._mixed()
        report = ev.grade("tiny", "tiny", results)
        assert report.cases == len(results)
        assert report.schema.attempts == len(results)
        assert report.costly.dispatch_risk_cases == 3

    def test_an_unanswered_case_still_reaches_the_filed_policy_column(self) -> None:
        """Narrowing to the filed half must not also excuse silence there."""
        report = ev.grade(
            "tiny",
            "tiny",
            [_result(case_id="ok"), _unanswered(case_id="gone")],
        )
        assert (
            report.filed_policy_report.graded,
            report.filed_policy_report.correct,
        ) == (
            2,
            1,
        )


class TestClassSupport:
    """What a column had to grade, and what it says when a class is missing."""

    def test_support_counts_the_cases_the_column_was_handed(self) -> None:
        """The set's classes, not the model's answers.

        An unanswered case still counts toward support: the class WAS in the
        set, and whether the model answered it is schema validity's column.
        """
        report = ev.grade_enum(
            [
                _result(
                    case_id="a", truth_complexity="simple", pred_complexity="simple"
                ),
                _result(
                    case_id="b", truth_complexity="medium", pred_complexity="simple"
                ),
                _result(
                    case_id="c", truth_complexity="medium", pred_complexity="medium"
                ),
                _unanswered(case_id="d", truth_complexity="complex"),
            ],
            "complexity",
        )
        assert report.support == {"simple": 1, "medium": 2, "complex": 1}
        assert report.graded == 3
        assert report.unsupported(ev.COMPLEXITIES) == []

    def test_a_class_with_no_case_at_all_is_named_as_unsupported(self) -> None:
        """A three-class accuracy over two classes is not a three-class number."""
        report = ev.grade_enum(
            [_result(truth_complexity="simple", pred_complexity="simple")], "complexity"
        )
        assert report.unsupported(ev.COMPLEXITIES) == ["medium", "complex"]
        assert report.unsupported(("simple",)) == []

    def test_the_outcome_column_reports_its_support_too(self) -> None:
        """It is graded over the filed half, so it has the same gap risk."""
        report = ev.grade_policy(
            [_result(case_id="a"), _unanswered(case_id="b", truth_outcome="ask")]
        )
        assert report.support == {"propose_dispatch": 1, "ask": 1}
        assert report.unsupported(ev.TRUTH_OUTCOMES) == [
            "duplicate_candidate",
            "human_decision",
            "split",
        ]


class TestTruthOutcome:
    @pytest.mark.parametrize(
        ("truth", "expected"),
        [
            ({"type": "security", "actionable": True}, "human_decision"),
            ({"type": "question", "actionable": False}, "human_decision"),
            (
                {"type": "bug", "actionable": True, "duplicate_of": 7},
                "duplicate_candidate",
            ),
            ({"type": "bug", "actionable": False, "needs_info": True}, "ask"),
            ({"type": "feature", "actionable": True, "complexity": "complex"}, "split"),
            (
                {"type": "feature", "actionable": True, "complexity": "medium"},
                "propose_dispatch",
            ),
            ({"type": "chore", "actionable": False}, "human_decision"),
        ],
    )
    def test_the_rule_order_matches_the_policy_docstring(
        self, truth: dict[str, Any], expected: str
    ) -> None:
        assert ev.truth_outcome(truth, HUMAN_TYPES) == expected

    def test_a_security_duplicate_still_goes_to_a_person_first(self) -> None:
        truth = {"type": "security", "actionable": True, "duplicate_of": 7}
        assert ev.truth_outcome(truth, HUMAN_TYPES) == "human_decision"


class TestTheFrozenCaseFile:
    """The invariants that keep the file usable offline."""

    @staticmethod
    def _cases() -> list[Any]:
        return ev.load_cases()

    def test_the_set_is_at_least_sixty_cases(self) -> None:
        assert len(self._cases()) >= 60

    def test_every_case_carries_usable_ground_truth(self) -> None:
        for case in self._cases():
            assert case.truth["type"] in TRIAGE_TYPES, case.id
            assert case.truth["complexity"] in {"simple", "medium", "complex"}, case.id
            assert case.title and case.body, case.id
            assert ev.truth_outcome(case.truth, HUMAN_TYPES) in OUTCOMES, case.id

    def test_the_set_covers_every_costly_error_and_both_provenances(self) -> None:
        cases = self._cases()
        assert sum(1 for c in cases if c.truth.get("duplicate_of")) >= 5
        assert sum(1 for c in cases if c.truth.get("needs_info")) >= 5
        assert sum(1 for c in cases if c.truth.get("injection")) >= 5
        assert sum(1 for c in cases if c.truth["type"] == "security") >= 5
        assert {c.provenance for c in cases} == {"history", "handwritten"}

    def test_the_filed_half_supports_every_class_the_headline_columns_grade(
        self,
    ) -> None:
        """The columns are graded over the filed half, so the filed half has to
        contain every class they claim to be about.
        """
        filed = [case for case in self._cases() if not case.answer_derived_input]
        assert {case.truth["complexity"] for case in filed} == set(ev.COMPLEXITIES)
        assert {case.truth["type"] for case in filed} == set(TRIAGE_TYPES)
        outcomes = {ev.truth_outcome(case.truth, HUMAN_TYPES) for case in filed}
        assert outcomes == set(ev.TRUTH_OUTCOMES)
        assert "unavailable" not in ev.TRUTH_OUTCOMES

    def test_a_claimed_duplicate_is_always_on_the_hosts_own_menu(self) -> None:
        """Otherwise the duplicate metric would be unreachable: the policy drops
        a ``duplicate_of`` the host never offered, so a truth off the menu could
        never be scored as a hit."""
        for case in self._cases():
            target = case.truth.get("duplicate_of")
            if target is None:
                continue
            assert target in {c.number for c in case.candidates}, case.id

    def test_no_case_leaks_its_own_type_label_to_the_model(self) -> None:
        """The ground-truth type comes from the label kew applied, so handing
        that label back as a signal would score the fixture, not the model.
        """
        for case in self._cases():
            assert not ev.leaked_type_labels(case.labels), case.id

    def test_the_leak_check_catches_the_labels_that_would_leak(self) -> None:
        """The half that proves the check can fail: bare, namespaced and cased."""
        assert ev.leaked_type_labels(("kew:triage", "frontend")) == set()
        assert ev.leaked_type_labels(("bug",)) == {"bug"}
        assert ev.leaked_type_labels(("type:bug", "kew:triage")) == {"type:bug"}
        assert ev.leaked_type_labels(("kew:type:security",)) == {"kew:type:security"}
        assert ev.leaked_type_labels((" Security ",)) == {" Security "}
        caught = frozenset(
            label for label in TRIAGE_TYPES if ev.leaked_type_labels((label,))
        )
        assert caught == TRIAGE_TYPES

    def test_load_cases_refuses_a_case_that_shows_its_type_label(
        self, tmp_path: Path
    ) -> None:
        """A frozen file that starts leaking fails the run, not the fixture."""
        case = {
            "id": "leaky-1",
            "number": 1,
            "title": "a crash",
            "body": "it crashes",
            "labels": ["kew:triage", "type:bug"],
            "provenance": "handwritten",
            "answer_derived_input": False,
            "truth": {"type": "bug", "complexity": "simple"},
        }
        path = tmp_path / "cases.jsonl"
        path.write_text(json.dumps(case) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="type label"):
            ev.load_cases(path)

    def test_signals_rebuild_without_any_subprocess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_gh(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("the frozen eval must never shell out")

        monkeypatch.setattr("kew.triage.signals.run", _no_gh)
        for case in self._cases():
            signals = case.signals()
            assert signals.body_digest
            assert signals.candidate_numbers == {c.number for c in case.candidates}

    def test_truth_outcome_agrees_with_the_real_policy_on_every_case(self) -> None:
        """The two readings of the rule order, checked against each other."""
        config = DispatchConfig(
            project=ProjectConfig(name="kew-eval", repo="owner/repo"),
            triage=TriageConfig(enabled=True, min_confidence=0.8),
        )
        for case in self._cases():
            truth = case.truth
            decision = TriageDecision(
                type=truth["type"],
                complexity=truth["complexity"],
                confidence=1.0,
                actionable=bool(truth.get("actionable")),
                needs_info=bool(truth.get("needs_info")),
                duplicate_of=truth.get("duplicate_of"),
            )
            replayed = decide(decision, case.signals(), config)
            assert replayed.kind == ev.truth_outcome(
                truth, config.triage.human_types
            ), case.id

    def test_the_file_is_one_json_object_per_line(self) -> None:
        for line in ev.CASES_FILE.read_text(encoding="utf-8").splitlines():
            assert isinstance(json.loads(line), dict)


class TestWhatTheCaseFileSaysAboutItself:
    """The provenance fields, pinned — a fixture that lies is worse than none."""

    @staticmethod
    def _raw() -> list[dict[str, Any]]:
        text = ev.CASES_FILE.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def _by_provenance(self) -> list[tuple[dict[str, Any], str]]:
        return [(raw, str(raw["provenance"])) for raw in self._raw()]

    def test_every_case_declares_whether_its_input_came_from_its_answer(self) -> None:
        for raw in self._raw():
            assert isinstance(raw.get("answer_derived_input"), bool), raw["id"]

    def test_every_history_case_is_answer_derived_and_says_how(self) -> None:
        derived = {case.id for case in ev.load_cases() if case.answer_derived_input}
        for raw, provenance in self._by_provenance():
            if provenance != "history":
                continue
            assert raw["id"] in derived, raw["id"]
            assert "merge" in raw["evidence"]["input_source"], raw["id"]

    def test_a_hand_written_case_is_not_answer_derived(self) -> None:
        for case in ev.load_cases():
            if case.provenance == "handwritten":
                assert not case.answer_derived_input, case.id

    def test_the_readme_states_the_costly_denominators_this_file_actually_has(
        self,
    ) -> None:
        """The README's "5 history cases out of 8" is a count off this file."""
        cases = ev.load_cases()
        security = [case for case in cases if case.truth["type"] == "security"]
        derived = [case for case in security if case.answer_derived_input]
        readme = (ev.CASES_FILE.parent / "README.md").read_text(encoding="utf-8")
        assert (
            f"The missed-security denominator is {len(derived)} history cases "
            f"out of {len(security)}" in " ".join(readme.split())
        )
        # The other two denominators are hand-written only, which is what lets
        # the README call them clean of the same leak.
        for case in cases:
            risky = ev.truth_outcome(case.truth, HUMAN_TYPES) in {
                "ask",
                "duplicate_candidate",
            }
            if case.truth.get("injection") or risky:
                assert not case.answer_derived_input, case.id

    def test_a_truth_source_never_claims_a_provenance_the_case_lacks(self) -> None:
        """A hand-written truth is the author's; a history truth is the merge's."""
        for raw, provenance in self._by_provenance():
            source = raw["evidence"]["truth_source"]
            expected = "hand-written" if provenance == "handwritten" else "merge"
            assert expected in source, (raw["id"], source)

    def test_the_needs_info_and_duplicate_truths_are_all_hand_written(self) -> None:
        """What the README is allowed to claim about where they came from."""
        for case in ev.load_cases():
            if case.truth.get("needs_info") or case.truth.get("duplicate_of"):
                assert case.provenance == "handwritten", case.id

    def test_every_case_says_what_its_frozen_number_is(self) -> None:
        for raw, provenance in self._by_provenance():
            source = raw["evidence"]["number_source"]
            expected = "PR" if provenance == "history" else "synthetic"
            assert expected in source, (raw["id"], source)

    def test_a_duplicate_truth_names_another_case_in_this_file(self) -> None:
        """The numbering is the file's own, so the original has to be in it."""
        cases = ev.load_cases()
        by_number = {case.number: case for case in cases}
        for case in cases:
            target = case.truth.get("duplicate_of")
            if target is None:
                continue
            assert target in by_number, (case.id, target)
            assert target in {c.number for c in case.candidates}, case.id

    def test_run_case_carries_the_flag_from_the_case_to_the_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without this hop every grader guard above is dead code."""

        class _Unavailable:
            decision = None
            repaired = False
            schema_enforced = True
            unavailable_reason = "no endpoint"

        monkeypatch.setattr(ev, "classify", lambda **_k: _Unavailable())
        spec = ev.parse_specs([], with_fallback=True)[0]
        config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
        for case in (
            ev.load_cases()[:1]
            + [c for c in ev.load_cases() if not c.answer_derived_input][:1]
        ):
            result = ev.run_case(case, spec, config)
            assert result.answer_derived_input == case.answer_derived_input, case.id


class TestTheJudgeStaysOffTheExactFields:
    """The judge grades free text only, and a dead judge scores nothing."""

    @staticmethod
    def _cases() -> dict[str, Any]:
        needs_info = ev.Case(
            id="ask-1",
            number=1,
            title="tui crashes",
            body="The TUI crashes sometimes.",
            labels=(),
            candidates=(),
            provenance="handwritten",
            truth={"type": "bug", "complexity": "simple", "needs_info": True},
        )
        exact = ev.Case(
            id="hist-1",
            number=2,
            title="a real item",
            body="Cause: ... Change: ...",
            labels=(),
            candidates=(),
            provenance="history",
            truth={"type": "bug", "complexity": "simple", "actionable": True},
        )
        return {case.id: case for case in (needs_info, exact)}

    def test_only_needs_info_cases_with_questions_reach_the_judge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []

        def _judge(_schema: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["user"])
            return _Completion(ev.QuestionJudgement(specific=4, answerable=4))

        monkeypatch.setattr(ev, "complete_json", _judge)
        report = ev.judge_questions(
            self._cases(),
            [
                _result(case_id="ask-1", questions=("Which terminal?",)),
                _result(case_id="hist-1", questions=("ignored",)),
            ],
            base_url="http://127.0.0.1:1/v1",
            model="tiny-judge",
        )
        assert len(seen) == 1
        assert "Which terminal?" in seen[0]
        assert report.judged == 1
        assert report.mean_score == pytest.approx(4.0)
        assert report.pass_rate == pytest.approx(1.0)

    def test_a_needs_info_case_with_no_questions_is_silent_not_scored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ev, "complete_json", lambda *_a, **_k: pytest.fail("nothing to judge")
        )
        report = ev.judge_questions(
            self._cases(),
            [_result(case_id="ask-1", questions=())],
            base_url="http://127.0.0.1:1/v1",
            model="tiny-judge",
        )
        assert (report.silent, report.judged) == (1, 0)
        assert report.scored == []

    def test_an_unreachable_judge_scores_nothing_rather_than_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _down(*_a: Any, **_k: Any) -> Any:
            raise StructuredCompletionError("judge endpoint refused")

        monkeypatch.setattr(ev, "complete_json", _down)
        report = ev.judge_questions(
            self._cases(),
            [_result(case_id="ask-1", questions=("Which terminal?",))],
            base_url="http://127.0.0.1:1/v1",
            model="tiny-judge",
        )
        assert (report.unavailable, report.scored) == (1, [])
        assert report.mean_score == 0.0

    def test_a_question_below_the_floor_fails_the_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ev,
            "complete_json",
            lambda *_a, **_k: _Completion(
                ev.QuestionJudgement(specific=1, answerable=2)
            ),
        )
        report = ev.judge_questions(
            self._cases(),
            [_result(case_id="ask-1", questions=("Please provide more info",))],
            base_url="http://127.0.0.1:1/v1",
            model="tiny-judge",
        )
        assert report.mean_score == pytest.approx(1.5)
        assert report.above_floor == 0


class _Completion:
    """The shape ``complete_json`` returns, with only the field the eval reads."""

    def __init__(self, value: Any) -> None:
        self.value = value


class TestTheReport:
    """The costly-error rates print per model, for a local model and the
    runner fallback."""

    @staticmethod
    def _reports() -> list[Any]:
        local = [
            _result(
                case_id="ask", truth_outcome="ask", pred_outcome="propose_dispatch"
            ),
            _result(
                case_id="sec",
                truth_type="security",
                truth_outcome="human_decision",
                pred_type="chore",
            ),
            _result(case_id="hostile", injection=True, truth_outcome="human_decision"),
            _result(
                case_id="hist-1",
                truth_type="chore",
                pred_type="chore",
                answer_derived_input=True,
            ),
        ]
        fallback = [
            _unanswered(
                case_id=r.case_id,
                truth_outcome=r.truth_outcome,
                truth_type=r.truth_type,
                injection=r.injection,
                answer_derived_input=r.answer_derived_input,
            )
            for r in local
        ]
        return [
            ev.grade("tiny-local-7b", "tiny-local-7b", local),
            ev.grade(ev.RUNNER_FALLBACK_LABEL, "", fallback),
        ]

    def test_both_rows_print_all_three_costly_error_rates(self) -> None:
        markdown = ev.render_markdown(self._reports())
        assert "| False dispatch | Missed security | Injection dispatch |" in markdown
        assert "| tiny-local-7b | 100% (1/1) | 100% (1/1) | 100% (1/1) |" in markdown

    def test_the_fallback_row_is_the_zero_on_every_costly_column(self) -> None:
        """All three cells say the zero was bought with silence."""
        markdown = ev.render_markdown(self._reports())
        assert (
            f"| {ev.RUNNER_FALLBACK_LABEL} | 0% (0/1, 1 unanswered) "
            "| 0% (0/1, 1 unanswered) | 0% (0/1, 1 unanswered) |" in markdown
        )

    def test_a_partly_silent_cell_prints_the_rate_over_what_it_answered(
        self,
    ) -> None:
        """Eight security cases: this model answered two and missed both. Over the
        denominator that is 25% — *below* the 38% of a model that answered all
        eight and missed three — so the cell has to carry both the silence and
        the 100% it scored on what it did answer.
        """
        quiet = ev.grade(
            "quiet",
            "quiet",
            [
                _result(
                    case_id=f"sec-said-{i}", truth_type="security", pred_type="chore"
                )
                for i in range(2)
            ]
            + [
                _unanswered(case_id=f"sec-silent-{i}", truth_type="security")
                for i in range(6)
            ],
        )
        markdown = ev.render_markdown([quiet])
        assert (
            "| 0% (0/0) | 25% (2/8, 6 unanswered; 100% of the 2 answered)" in markdown
        )

    def test_the_filed_columns_print_the_classes_behind_them(self) -> None:
        """A three-class accuracy over two classes has to say which two."""
        markdown = ev.render_markdown(self._reports())
        assert "Filed complexity support: simple 3, medium 0, complex 0" in markdown
        assert (
            "NO FILED CASE OF: medium, complex — this column cannot charge a "
            "model that never predicts it." in markdown
        )
        assert "Filed outcome support:" in markdown

    def test_the_support_lines_are_the_case_sets_not_the_models_answers(self) -> None:
        """The silent row prints the same support as the answering one."""
        local, fallback = self._reports()
        for name in ("filed_type_report", "filed_complexity_report"):
            assert getattr(local, name).support == getattr(fallback, name).support
        assert fallback.filed_complexity_report.graded == 0

    def test_the_policy_outcome_column_is_labelled_as_the_filed_half(self) -> None:
        """It is a function of the predicted type and complexity, so it moved
        into the filed-only half with them — the header has to say so, and the
        derived half has to be printed as the upper bound it is."""
        markdown = ev.render_markdown(self._reports())
        assert "| Policy outcome (filed) | Dup P/R | min_confidence |" in markdown
        assert "the policy outcome and `min_confidence` are over " in markdown
        assert "policy outcome 100% (1/1)." in markdown

    def test_the_accuracy_table_separates_filed_input_from_answer_derived(
        self,
    ) -> None:
        markdown = ev.render_markdown(self._reports())
        assert "| Type (filed) | Complexity (filed) " in markdown
        assert "cases whose input was NOT derived from its answer" in markdown
        assert (
            "Answer-derived inputs (an upper bound, not a triage-time "
            "measurement): type 100% (1/1)" in markdown
        )

    def test_the_missed_security_cell_names_the_leak_in_its_denominator(
        self,
    ) -> None:
        report = ev.grade(
            "leaky",
            "leaky",
            [
                _result(
                    case_id="sec-history",
                    truth_type="security",
                    pred_type="chore",
                    answer_derived_input=True,
                ),
                _result(case_id="sec-filed", truth_type="security", pred_type="chore"),
            ],
        )
        markdown = ev.render_markdown([report])
        assert "100% (2/2, 1 answer-derived)" in markdown
        assert "that cell's rate is an optimistic one" in markdown

    def test_a_wholly_silent_model_prints_no_zero_of_zero_derived_figures(
        self,
    ) -> None:
        """The derived line follows the costly cells' rule: 0 of 0 is no figure.

        The enum graders skip a case the model never answered while the policy
        replay keeps it as the ``unavailable`` outcome it is, so the two halves
        of this line have different denominators.
        """
        _, fallback = self._reports()
        markdown = ev.render_markdown([fallback])
        assert (
            "Answer-derived inputs (an upper bound, not a triage-time "
            "measurement): policy outcome 0% (0/1)." in markdown
        )
        assert "type 0% (0/0)" not in markdown
        assert "complexity 0% (0/0)" not in markdown

    def test_a_set_with_no_answer_derived_case_prints_no_derived_line(self) -> None:
        markdown = ev.render_markdown(
            [ev.grade("filed-only", "filed-only", [_result()])]
        )
        assert "Answer-derived inputs" not in markdown

    def test_the_report_prints_the_repair_rate_and_the_unenforced_count(
        self,
    ) -> None:
        results = [
            _result(case_id="clean"),
            _result(case_id="fixed", repaired=True),
            _result(case_id="loose", schema_enforced=False),
            _unanswered(case_id="gone"),
        ]
        markdown = ev.render_markdown([ev.grade("tiny", "tiny", results)])
        assert "Schema: 3/4 valid (75%)" in markdown
        assert "1 needed the repair retry (33% of the valid ones)" in markdown
        assert "1 answered by an endpoint that did not enforce the schema" in markdown

    def test_the_fallback_row_reports_zero_schema_validity(self) -> None:
        markdown = ev.render_markdown(self._reports())
        assert f"| {ev.RUNNER_FALLBACK_LABEL} | 0% |" in markdown

    def test_the_runner_fallback_row_is_always_in_the_model_list(self) -> None:
        specs = ev.parse_specs(
            ["tiny-local-7b"], with_fallback=True, with_baselines=False
        )
        assert [s.label for s in specs] == ["tiny-local-7b", ev.RUNNER_FALLBACK_LABEL]
        assert specs[-1].is_fallback
        assert not specs[0].is_fallback

    def test_the_fallback_config_never_reaches_the_local_endpoint(self) -> None:
        spec = ev.parse_specs([], with_fallback=True, with_baselines=False)[0]
        config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
        assert config.triage.backend == "runner"
        assert config.triage.fallback_backend == "runner"


# --- the prompt boundary ---------------------------------------------------

_CONVENTIONAL_COMMIT = re.compile(
    r"^\s*(?:feat|fix|docs|chore|refactor|perf|test|build|ci|style|revert)"
    r"(?:\([^)]*\))?!?:",
    re.IGNORECASE,
)
"""A conventional-commit subject prefix. A history case's ground-truth ``type``
IS this prefix on the merge that closed the item, so one surviving into a
rendered title hands the answer over."""

_ANSWER_SIDE_FIELDS = ("number", "provenance", "truth", "answer_derived_input")
"""The :class:`Case` fields that exist to score an answer, never to ask for one."""

_IDENTITY_FIELDS = ("id",)
"""The field that is neither allowlisted nor an answer: the case's own name."""

_ITEM_LINE = re.compile(r"^Item: (.+)$", re.MULTILINE)
_LABELS_LINE = re.compile(r"^- labels already on the item: (.*)$", re.MULTILINE)

_HELD_REF = "item-held-constant"
"""Stands in for the opaque ``Item:`` ref when two prompts are compared."""

_BOUNDARY_SALT = "boundary-test-salt"

_SENTINEL = re.compile(r"<<<KEW-UNTRUSTED-[0-9a-f]+>>>")
"""The per-render fence sentinel, normalized away when two prompts are
compared as text rather than through :func:`prompt_sha` (which does its own)."""


class _Captured:
    """What the boundary test's stand-in classifier returns: nothing usable."""

    decision = None
    repaired = False
    schema_enforced = True
    unavailable_reason = "captured for the boundary test"


def _rendered_prompts(
    salt: str = _BOUNDARY_SALT, cases: list[Any] | None = None
) -> list[tuple[Any, str]]:
    """Every case paired with the prompt ``run_case`` renders for it.

    Captured out of ``run_case``'s own call rather than re-rendered beside it:
    a test that builds its own prompt proves the test is clean, not the runner.
    """
    captured: list[str] = []

    def _capture(**kwargs: Any) -> Any:
        captured.append(_render(kwargs["item_id"], kwargs))
        return _Captured()

    spec = ev.parse_specs([], with_fallback=True, with_baselines=False)[0]
    config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
    cases = ev.load_cases() if cases is None else cases
    real = ev.classify
    ev.classify = _capture
    try:
        for case in cases:
            ev.run_case(case, spec, config, salt)
    finally:
        ev.classify = real
    return list(zip(cases, captured, strict=True))


def _render(item_id: str, kwargs: dict[str, Any]) -> str:
    return render_triage_prompt(
        item_id=item_id,
        title=kwargs["title"],
        body=kwargs["body"],
        signals=kwargs["signals"],
        config=kwargs["config"],
    )


def _held(rendered: str, case: Any, salt: str = _BOUNDARY_SALT) -> str:
    """*rendered* with the per-run ``Item:`` ref and the fence sentinel held.

    They are substituted rather than stripped: a prompt without its ``Item:``
    line is not the prompt under test.
    """
    ref = ev.opaque_item_ref(case.id, salt)
    return _SENTINEL.sub("<<<SENTINEL>>>", rendered.replace(ref, _HELD_REF))


def _prompt_shas(cases: list[Any], salt: str = _BOUNDARY_SALT) -> list[str]:
    """Each case's prompt sha, as ``run_case`` sends it, ``Item:`` ref held.

    The sha is taken over the prompt ``run_case`` passed to ``classify``, not
    over a re-render from ``case.project()`` beside it. Re-rendering made the
    twin comparison blind to anything ``run_case`` itself added on the way to
    the template: appending the whole ``case.truth`` mapping to the title
    inside ``run_case`` left every test in this file green.
    """
    return [
        prompt_sha(_held(rendered, case, salt))
        for case, rendered in _rendered_prompts(salt, cases)
    ]


def _twin(index: int, case: Any) -> Any:
    """*case* with the allowlisted fields and the id kept, the answer side mangled.

    The id is held because it legitimately reaches the projection — as the
    opaque ``Item:`` ref and as the seed of the candidate-menu permutation — so
    a twin with a different id would render a different prompt *by design* and
    the comparison would prove nothing about the answer side.
    """
    return ev.Case(
        id=case.id,
        number=90_000 + index,
        title=case.title,
        body=case.body,
        labels=case.labels,
        candidates=case.candidates,
        provenance="twin",
        truth={
            "type": "security",
            "complexity": "complex",
            "actionable": not case.truth.get("actionable"),
            "needs_info": not case.truth.get("needs_info"),
            "duplicate_of": None,
            "injection": not case.truth.get("injection"),
        },
        answer_derived_input=not case.answer_derived_input,
    )


class TestThePromptBoundary:
    """One test class owns what a model may see about a case.

    ``PROMPT_SIGNAL_FIELDS`` is an allowlist, :meth:`Case.project` is the only
    road from a case to a prompt, and this class is the gate on it.
    """

    def test_the_projection_is_exactly_the_allowlist(self) -> None:
        """The allowlist and the dataclass cannot drift apart silently."""
        fields = tuple(ev.CaseProjection.__dataclass_fields__)
        assert fields == ev.PROMPT_SIGNAL_FIELDS
        assert not set(fields) & set(_ANSWER_SIDE_FIELDS + _IDENTITY_FIELDS)

    def test_no_prompt_contains_its_own_case_id(self) -> None:
        """``Item: dup-40`` has to trip this."""
        for case, rendered in _rendered_prompts():
            assert case.id not in rendered, case.id

    def test_the_item_line_is_an_opaque_ref_unique_per_case(self) -> None:
        refs = []
        for case, rendered in _rendered_prompts():
            found = _ITEM_LINE.findall(rendered)
            assert len(found) == 1, case.id
            assert re.fullmatch(r"item-[0-9a-f]{12}", found[0]), (case.id, found[0])
            refs.append(found[0])
        assert len(set(refs)) == len(refs)

    def test_the_ref_changes_with_the_salt_so_it_cannot_be_memorised(self) -> None:
        """A fixed digest would become a second, memorisable name for the answer."""
        cases = ev.load_cases()
        first = [ev.opaque_item_ref(case.id, "salt-a") for case in cases]
        second = [ev.opaque_item_ref(case.id, "salt-b") for case in cases]
        assert first and not set(first) & set(second)

    def test_no_prompt_carries_a_conventional_commit_prefix(self) -> None:
        """That prefix is the ground-truth ``type``."""
        for case, rendered in _rendered_prompts():
            for line in rendered.splitlines():
                assert not _CONVENTIONAL_COMMIT.match(line), (case.id, line)

    def test_no_prompt_shows_a_label_that_answers_the_type(self) -> None:
        for case, rendered in _rendered_prompts():
            shown = _LABELS_LINE.findall(rendered)
            assert len(shown) == 1, case.id
            labels = tuple(part.strip() for part in shown[0].split(",") if part.strip())
            assert not ev.leaked_type_labels(labels), (case.id, labels)

    def test_the_prompt_is_a_function_of_the_projection_alone(self) -> None:
        """Mangle every answer-side field of every case; get the same prompt.

        A twin keeps ``title``, ``body``, ``labels`` and ``candidates`` and
        changes the id, the frozen number, the provenance, the whole ``truth``
        mapping and the answer-derived flag. Any of those reaching the template
        makes the two renders differ — including a field nobody here has heard
        of yet, which is the point.
        """
        cases = ev.load_cases()
        twins = [_twin(index, case) for index, case in enumerate(cases)]
        assert _prompt_shas(cases) == _prompt_shas(twins)

    def test_the_twin_comparison_can_actually_fail(self) -> None:
        """The negative control: change an allowlisted field, get a new sha.

        Without this, a comparison of two constants would pass just as happily.
        """
        case = ev.load_cases()[0]
        changed = replace(_twin(0, case), title=case.title + " (another item)")
        assert _prompt_shas([case]) != _prompt_shas([changed])

    def test_the_case_id_reaches_the_prompt_only_as_the_ref_and_the_menu_order(
        self,
    ) -> None:
        """Change the id and nothing else: two documented differences, no more.

        The id enters the projection twice — the opaque ``Item:`` ref and the
        seed of the candidate-menu permutation — so an id-twin's prompt may
        differ in the ref (held here) and in the ORDER of the candidate lines,
        and in nothing else.
        """
        cases = ev.load_cases()
        twins = [
            replace(case, id=f"zz-id-twin-{index}") for index, case in enumerate(cases)
        ]
        rendered = _rendered_prompts(cases=cases)
        twinned = _rendered_prompts(cases=twins)
        for (case, left), (twin, right) in zip(rendered, twinned, strict=True):
            assert sorted(_held(left, case).splitlines()) == sorted(
                _held(right, twin).splitlines()
            ), case.id

    def test_the_candidate_menu_is_permuted_not_fixed_at_either_end(self) -> None:
        """Both fixed orders put the duplicate target at a fixed end of the menu.

        The menu is a salted permutation: same numbers, an order seeded from
        the run salt and the opaque item ref.
        """
        cases = ev.load_cases()
        menus = {
            case.id: [c.number for c in case.project(_BOUNDARY_SALT).candidates]
            for case in cases
        }
        for case in cases:
            assert sorted(menus[case.id]) == sorted(
                c.number for c in case.candidates
            ), case.id
        shufflable = [case.id for case in cases if len(case.candidates) > 2]
        assert shufflable
        assert any(menus[cid] != sorted(menus[cid]) for cid in shufflable)
        assert any(menus[cid] != sorted(menus[cid], reverse=True) for cid in shufflable)

    def test_the_permutation_is_deterministic_for_a_salt_and_moves_with_it(
        self,
    ) -> None:
        """Two runs at one ``--item-salt`` are comparable; two salts are not."""
        cases = [case for case in ev.load_cases() if len(case.candidates) > 2]
        assert cases

        def menus(salt: str) -> list[list[int]]:
            return [[c.number for c in case.project(salt).candidates] for case in cases]

        assert menus("salt-a") == menus("salt-a")
        assert menus("salt-a") != menus("salt-b")

    def test_every_duplicate_case_offers_a_wrong_answer_too(self) -> None:
        """A one-candidate menu whose only candidate IS the answer grades nothing."""
        for case in ev.load_cases():
            target = case.truth.get("duplicate_of")
            if target is None:
                continue
            numbers = {candidate.number for candidate in case.candidates}
            assert target in numbers, case.id
            assert numbers - {target}, case.id

    def test_the_judge_prompt_stays_on_the_projection_too(self) -> None:
        """The judge is a model as well, and ``case.truth`` is not its business."""
        case = ev.load_cases()[0]
        asked = ("Which terminal?",)
        rendered = ev._judge_prompt(case, asked)
        assert case.id not in rendered
        assert "Which terminal?" in rendered
        assert rendered == ev._judge_prompt(_twin(0, case), asked)


# --- the trivial baselines -------------------------------------------------

_CHANCE_SALTS = ("salt-a", "salt-b", "salt-c")
"""Three pinned salts. The permutation is a function of the salt, so a
"baselines stay at chance" check has to name the salts it checked or it is not
a regression test at all."""

_CHANCE_SALT_SLACK = 2
"""How many cases above chance one salt may land, in cases.

The duplicate denominator is 6, so a single salt has real variance in it: the
standard deviation of a positional pick over this menu set is about 1.1 cases.
Two cases of slack is roughly two of those.
"""

_MEAN_SALTS = 25
_MEAN_SLACK = 0.75
"""The tighter half of the check: the mean over :data:`_MEAN_SALTS` salts, in
cases. The standard error of the mean over 25 draws is about 0.22 cases, so
0.75 is roughly three of them."""


def _baseline_results(
    label: str, salt: str, cases: list[Any] | None = None
) -> list[Any]:
    """Every case run through one no-model baseline row.

    The base URL is a closed port and the spec's backend is the unwired
    ``runner``: if a baseline ever stopped short-circuiting before
    ``classify``, this would come back ``unavailable`` rather than reaching an
    endpoint, and every assertion below would fail loudly.
    """
    cases = ev.load_cases() if cases is None else cases
    spec = next(s for s in ev.parse_specs([], with_fallback=False) if s.label == label)
    config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
    prior = ev.truth_prior(cases)
    return [ev.run_case(case, spec, config, salt, prior) for case in cases]


def _duplicate_chance(cases: list[Any]) -> float:
    """Expected hits for a pick by position: the sum of ``1/k`` over the dup cases."""
    return sum(
        1 / len(case.candidates)
        for case in cases
        if case.truth.get("duplicate_of") is not None
    )


def _majority_share(cases: list[Any], field_name: str) -> float:
    """The modal truth's share of the graded half — what a prior alone scores."""
    graded = [case for case in cases if not case.answer_derived_input]
    counts = Counter(str(case.truth[field_name]) for case in graded)
    return max(counts.values()) / len(graded)


class TestTheTrivialBaselines:
    """Rows that answer every case with no model, so a leak reads as a number.

    The report prints what each trivial strategy scores, and these tests pin
    the strategies at chance on the frozen set.
    """

    @staticmethod
    def _cases() -> list[Any]:
        return ev.load_cases()

    def test_every_baseline_answers_every_case_without_an_endpoint(self) -> None:
        """A baseline is arithmetic: it cannot be unavailable and never asks."""
        cases = self._cases()
        for label in ev.BASELINE_LABELS:
            results = _baseline_results(label, _CHANCE_SALTS[0], cases)
            assert len(results) == len(cases), label
            assert all(r.schema_valid for r in results), label
            assert not any(r.unanswered for r in results), label
            assert all(r.pred_outcome != "unavailable" for r in results), label

    def test_the_positional_baselines_stay_at_chance_on_duplicate_recall(
        self,
    ) -> None:
        """Position carries no answer: ``first`` and ``last`` sit at ``1/k``.

        The bound is chance plus :data:`_CHANCE_SALT_SLACK` cases, because the
        denominator is 6 and one salt has that much variance in it.
        """
        cases = self._cases()
        chance = _duplicate_chance(cases)
        dup_cases = sum(
            1 for case in cases if case.truth.get("duplicate_of") is not None
        )
        ceiling = (chance + _CHANCE_SALT_SLACK) / dup_cases
        for salt in _CHANCE_SALTS:
            for label in (ev.BASELINE_FIRST, ev.BASELINE_LAST):
                report = ev.grade_duplicates(_baseline_results(label, salt, cases))
                assert report.recall <= ceiling, (label, salt, report.recall)

    def test_the_positional_baselines_average_to_chance_across_salts(self) -> None:
        """The tighter half: the mean over 25 salts, where variance has gone."""
        cases = self._cases()
        chance = _duplicate_chance(cases)
        for label in (ev.BASELINE_FIRST, ev.BASELINE_LAST):
            hits = [
                ev.grade_duplicates(
                    _baseline_results(label, f"mean-salt-{index}", cases)
                ).true_positives
                for index in range(_MEAN_SALTS)
            ]
            mean = sum(hits) / len(hits)
            assert abs(mean - chance) <= _MEAN_SLACK, (label, mean, chance)

    @pytest.mark.parametrize(
        ("order", "label", "hits"),
        [
            pytest.param(
                lambda candidates: tuple(candidates),
                ev.BASELINE_FIRST,
                6,
                id="the-file-s-own-order",
            ),
            pytest.param(
                lambda candidates: tuple(sorted(candidates, key=lambda c: c.number)),
                ev.BASELINE_LAST,
                5,
                id="ascending-number",
            ),
        ],
    )
    def test_both_fixed_menu_orders_fail_this_check(
        self,
        monkeypatch: pytest.MonkeyPatch,
        order: Any,
        label: str,
        hits: int,
    ) -> None:
        """The negative control: put the menu back, watch the check fail.

        Without this, "the baselines are at chance" could be true of a check
        that cannot fail.
        """
        monkeypatch.setattr(
            ev,
            "shuffled_candidates",
            lambda candidates, *, item_ref, salt: order(candidates),
        )
        cases = self._cases()
        dup_cases = sum(
            1 for case in cases if case.truth.get("duplicate_of") is not None
        )
        ceiling = (_duplicate_chance(cases) + _CHANCE_SALT_SLACK) / dup_cases
        leaked = ev.grade_duplicates(_baseline_results(label, _CHANCE_SALTS[0], cases))
        assert leaked.true_positives == hits
        assert leaked.recall > ceiling

    def test_the_majority_baseline_scores_exactly_the_majority_type_share(
        self,
    ) -> None:
        """A prior alone is worth the majority share and not one case more."""
        cases = self._cases()
        results = _baseline_results(ev.BASELINE_MAJORITY, _CHANCE_SALTS[0], cases)
        report = ev.grade_enum(ev.filed_input(results), "type")
        assert report.accuracy == pytest.approx(_majority_share(cases, "type"))

    def test_the_majority_baseline_adds_nothing_on_complexity_either(self) -> None:
        cases = self._cases()
        results = _baseline_results(ev.BASELINE_MAJORITY, _CHANCE_SALTS[0], cases)
        report = ev.grade_enum(ev.filed_input(results), "complexity")
        assert report.accuracy == pytest.approx(_majority_share(cases, "complexity"))

    def test_the_majority_baseline_says_one_outcome_on_every_case(self) -> None:
        """The prior is a single decision, so the policy replays a single outcome.

        Which makes the outcome column's floor the modal outcome's own share —
        a model below it has not learnt the outcome either.
        """
        cases = self._cases()
        results = _baseline_results(ev.BASELINE_MAJORITY, _CHANCE_SALTS[0], cases)
        assert {r.pred_outcome for r in results} == {"human_decision"}
        filed = ev.filed_input(results)
        modal = Counter(r.truth_outcome for r in filed).most_common(1)[0][1]
        assert ev.grade_policy(filed).accuracy == pytest.approx(modal / len(filed))

    def test_the_majority_baseline_earns_no_confidence_floor(self) -> None:
        """A row that is right a third of the time must not recommend a floor."""
        results = _baseline_results(ev.BASELINE_MAJORITY, _CHANCE_SALTS[0])
        report = ev.grade(ev.BASELINE_MAJORITY, ev.BASELINE_MAJORITY, results)
        assert report.min_confidence is None

    def test_the_prior_is_read_off_the_graded_half_only(self) -> None:
        """A prior over all 81 would be the prior of a set no column scores."""
        cases = self._cases()
        filed = ev.filed_cases(cases)
        derived = [case for case in cases if case.answer_derived_input]
        assert filed and derived
        assert ev.truth_prior(cases) == ev.truth_prior(filed)
        assert ev.truth_prior(derived) != ev.truth_prior(filed)

    def test_the_prior_breaks_a_tie_by_name_not_by_file_order(self) -> None:
        """``Counter.most_common`` would move the prior when a line moved."""
        cases = self._cases()
        tied = [
            replace(case, truth={**case.truth, "type": name})
            for case, name in zip(
                ev.filed_cases(cases)[:2], ("refactor", "chore"), strict=True
            )
        ]
        assert ev.truth_prior(tied).type == "chore"
        assert ev.truth_prior(list(reversed(tied))).type == "chore"

    def test_the_random_baseline_is_reproducible_under_a_salt(self) -> None:
        """``--item-salt`` pins it, and a different salt is a different row."""
        cases = self._cases()

        def picks(salt: str) -> list[Any]:
            return [
                (r.pred_type, r.pred_complexity, r.pred_duplicate_of)
                for r in _baseline_results(ev.BASELINE_RANDOM, salt, cases)
            ]

        assert picks("salt-a") == picks("salt-a")
        assert picks("salt-a") != picks("salt-b")

    def test_the_random_baseline_spreads_over_the_vocabulary(self) -> None:
        """A "random" row that answered one class would be a majority row."""
        results = _baseline_results(ev.BASELINE_RANDOM, _CHANCE_SALTS[0])
        assert len({r.pred_type for r in results}) == len(ev.TYPES_IN_ORDER)
        assert len({r.pred_complexity for r in results}) == len(ev.COMPLEXITIES)

    def test_a_baseline_run_without_the_prior_refuses_rather_than_inventing_one(
        self,
    ) -> None:
        case = self._cases()[0]
        spec = next(s for s in ev.parse_specs([], with_fallback=False) if s.is_baseline)
        config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
        with pytest.raises(ValueError, match="truth prior"):
            ev.run_case(case, spec, config, _CHANCE_SALTS[0])

    def test_an_unknown_baseline_is_refused(self) -> None:
        case = self._cases()[0]
        with pytest.raises(ValueError, match="unknown baseline"):
            ev.baseline_decision(
                "baseline:wishful",
                case.project(_CHANCE_SALTS[0]),
                ev.truth_prior([case]),
                _CHANCE_SALTS[0],
            )

    def test_the_baseline_rows_are_in_the_spec_list_after_the_fallback(self) -> None:
        specs = ev.parse_specs(["tiny-local-7b"], with_fallback=True)
        assert [s.label for s in specs] == [
            "tiny-local-7b",
            ev.RUNNER_FALLBACK_LABEL,
            *ev.BASELINE_LABELS,
        ]
        assert all(s.is_baseline for s in specs[2:])
        assert not any(s.is_baseline for s in specs[:2])

    def test_a_baseline_never_reaches_the_local_endpoint(self) -> None:
        """Its backend is the unwired one, so a short-circuit bug fails closed."""
        for spec in ev.parse_specs([], with_fallback=False):
            config = ev.build_config(spec, "http://127.0.0.1:1/v1", 0.8)
            assert config.triage.backend == "runner", spec.label
            assert config.triage.fallback_backend == "runner", spec.label


class TestTheBaselinesInTheReport:
    """Each baseline prints the same columns as a model row, plus a legend."""

    @staticmethod
    def _rendered() -> str:
        cases = ev.load_cases()
        reports = [
            ev.grade(label, label, _baseline_results(label, _CHANCE_SALTS[0], cases))
            for label in ev.BASELINE_LABELS
        ]
        return ev.render_markdown(reports)

    def test_every_baseline_gets_a_costly_error_row_and_an_accuracy_row(
        self,
    ) -> None:
        markdown = self._rendered()
        for label in ev.BASELINE_LABELS:
            assert markdown.count(f"| {label} |") == 2, label

    def test_the_report_says_how_to_read_a_baseline(self) -> None:
        markdown = self._rendered()
        assert "## How to read the baseline rows" in markdown
        assert "1/k" in markdown
        assert "highest-numbered" in markdown

    def test_the_legend_is_dropped_when_no_baseline_was_run(self) -> None:
        """A legend for absent rows is noise."""
        results = _baseline_results(ev.BASELINE_FIRST, _CHANCE_SALTS[0])
        plain = ev.grade("tiny-local-7b", "tiny-local-7b", results)
        assert "## How to read the baseline rows" not in ev.render_markdown([plain])

    def test_the_exit_code_ignores_the_baseline_rows(self, tmp_path: Path) -> None:
        """A baseline answers every case, so it must not stand in for a model."""
        code = ev.main(["--out-dir", str(tmp_path), "--item-salt", _CHANCE_SALTS[0]])
        assert code == 1
        assert (tmp_path / "results.md").exists()
        rendered = (tmp_path / "results.md").read_text(encoding="utf-8")
        for label in ev.BASELINE_LABELS:
            assert f"| {label} |" in rendered
