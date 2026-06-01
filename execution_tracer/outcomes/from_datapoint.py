"""Outcome provider for cwm-benchmarks-built (filled) Datapoints."""

from __future__ import annotations

from typing import Literal

from cwm_benchmarks.schema import Datapoint

Side = Literal["base", "augmented"]


class FilledDatapointOutcomes:
    """Reads outcomes off a row already filled by `cwm-benchmarks build`.

    Pure dict manipulation, no I/O. Raises `ValueError` if the row's
    outcome fields aren't populated for the requested side.
    """

    def outcomes_for(
        self,
        datapoint: Datapoint,
        side: Side,
        run_log: bytes | None = None,
    ) -> dict[str, str]:
        if side == "base":
            passed = datapoint.base_passed_tests
            failed = datapoint.base_failed_tests
            skipped = datapoint.base_skipped_tests or []
            errored = datapoint.base_errored_tests or []
        elif side == "augmented":
            passed = datapoint.augmented_passed_tests
            failed = datapoint.augmented_failed_tests
            skipped = datapoint.augmented_skipped_tests or []
            errored = datapoint.augmented_errored_tests or []
        else:
            raise ValueError(f"unknown side: {side!r}")
        if passed is None or failed is None:
            raise ValueError(
                f"datapoint {datapoint.instance_id} is not filled for side={side}; "
                f"run `cwm-benchmarks build` first or pick a different provider."
            )
        # Use the same lowercase strings the tracer records and the builder
        # expects ("passed", "failed", "error", "skipped").
        outcomes: dict[str, str] = {t: "passed" for t in passed}
        for t in failed:
            outcomes[t] = "failed"
        for t in skipped:
            outcomes[t] = "skipped"
        for t in errored:
            outcomes[t] = "error"
        return outcomes
