"""Tests for the two Phase 1 OutcomeProvider implementations."""

from __future__ import annotations

import pytest
from cwm_benchmarks.schema import Datapoint

from execution_tracer.outcomes import FilledDatapointOutcomes, SweBenchLogOutcomes


def _partial(**overrides) -> Datapoint:
    payload = {
        "instance_id": "demo__demo-1",
        "repo": "demo/demo",
        "base_commit": "a" * 40,
        "patch": "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@\n-1\n+2\n",
        "container": "demo:latest",
        "command": "pytest",
    }
    payload.update(overrides)
    return Datapoint.model_validate(payload)


def test_filled_datapoint_outcomes_base_and_augmented() -> None:
    dp = _partial(
        base_passed_tests=["t1", "t2"],
        base_failed_tests=["t3"],
        augmented_passed_tests=["t1", "t2", "t3"],
        augmented_failed_tests=[],
        flipped_tests=["t3"],
        non_flipped_tests=["t1", "t2"],
    )
    provider = FilledDatapointOutcomes()

    base = provider.outcomes_for(dp, "base")
    aug = provider.outcomes_for(dp, "augmented")

    # Outcomes must be lowercase to match what the builder expects.
    assert base == {"t1": "passed", "t2": "passed", "t3": "failed"}
    assert aug == {"t1": "passed", "t2": "passed", "t3": "passed"}


def test_filled_datapoint_outcomes_skipped_and_errored() -> None:
    dp = _partial(
        base_passed_tests=["t1"],
        base_failed_tests=["t2"],
        base_skipped_tests=["t3"],
        base_errored_tests=["t4"],
        augmented_passed_tests=["t1", "t2"],
        augmented_failed_tests=[],
        augmented_skipped_tests=["t3"],
        augmented_errored_tests=[],
        flipped_tests=["t2"],
        non_flipped_tests=["t1"],
    )
    provider = FilledDatapointOutcomes()

    base = provider.outcomes_for(dp, "base")
    aug = provider.outcomes_for(dp, "augmented")

    assert base["t3"] == "skipped"
    assert base["t4"] == "error"
    assert "t3" in aug and aug["t3"] == "skipped"
    assert "t4" not in aug  # not errored on augmented side


def test_filled_datapoint_outcomes_raises_when_unfilled() -> None:
    dp = _partial()
    with pytest.raises(ValueError, match="not filled"):
        FilledDatapointOutcomes().outcomes_for(dp, "base")


def test_filled_datapoint_outcomes_rejects_unknown_side() -> None:
    dp = _partial(
        base_passed_tests=[], base_failed_tests=[],
        augmented_passed_tests=[], augmented_failed_tests=[],
        flipped_tests=[], non_flipped_tests=[],
    )
    with pytest.raises(ValueError, match="unknown side"):
        FilledDatapointOutcomes().outcomes_for(dp, "weird")  # type: ignore[arg-type]


def test_swebench_log_outcomes_uses_repo_parser() -> None:
    captured: list[str] = []

    def _fake_parser(log_text: str) -> dict[str, str]:
        captured.append(log_text)
        return {"test_a": "PASSED", "test_b": "FAILED"}

    provider = SweBenchLogOutcomes(parser_map={"demo/demo": _fake_parser})
    dp = _partial()

    outcomes = provider.outcomes_for(dp, "base", run_log=b"some test log lines\n")

    assert outcomes == {"test_a": "PASSED", "test_b": "FAILED"}
    assert captured == ["some test log lines\n"]


def test_swebench_log_outcomes_requires_run_log() -> None:
    provider = SweBenchLogOutcomes(parser_map={"demo/demo": lambda _: {}})
    with pytest.raises(ValueError, match="requires the container stdout"):
        provider.outcomes_for(_partial(), "base", run_log=None)


def test_swebench_log_outcomes_rejects_unknown_repo() -> None:
    provider = SweBenchLogOutcomes(parser_map={"other/repo": lambda _: {}})
    with pytest.raises(ValueError, match="no swebench log parser"):
        provider.outcomes_for(_partial(repo="unknown/repo"), "base", run_log=b"")
