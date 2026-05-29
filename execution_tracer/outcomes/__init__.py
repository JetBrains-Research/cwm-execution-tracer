"""Pluggable per-row test-outcome providers.

The runner produces a trace JSON; the benchmark layer needs a
`{test_id: outcome}` map per side. Different input sources fill that
map differently:

  - cwm-benchmarks-built rows: outcomes already live on the Datapoint
    in the six `base_*` / `augmented_*` list fields.
  - SWE-bench Verified rows: outcomes come from grading the container's
    raw stdout with swebench's per-repo log parser.

Both implementations satisfy the `OutcomeProvider` protocol below so
the benchmark layer is agnostic to the input format.
"""

from __future__ import annotations

from typing import Literal, Protocol

from cwm_benchmarks.schema import Datapoint

Side = Literal["base", "augmented"]


class OutcomeProvider(Protocol):
    """Per-(datapoint, side) test-outcome lookup.

    `run_log` is the captured stdout/stderr of the test container run,
    available when the outcomes come from grading a log (swebench).
    Providers that don't need it (`FilledDatapointOutcomes`) ignore the
    argument.
    """

    def outcomes_for(
        self,
        datapoint: Datapoint,
        side: Side,
        run_log: bytes | None = None,
    ) -> dict[str, str]:
        ...


from execution_tracer.outcomes.from_datapoint import FilledDatapointOutcomes
from execution_tracer.outcomes.from_swebench_log import SweBenchLogOutcomes
from execution_tracer.outcomes.merge import merge_outcomes_into_trace

__all__ = [
    "OutcomeProvider",
    "Side",
    "FilledDatapointOutcomes",
    "SweBenchLogOutcomes",
    "merge_outcomes_into_trace",
]
