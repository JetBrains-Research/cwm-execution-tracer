"""Regression tests for swebench_tracing.memprof.memory_test_profiler.

Focus is the per-test peak invariant that 0.1.0 violated: when a project
method allocates+frees a large buffer and then control returns to a
sibling method, the per-call `tracemalloc.reset_peak()` resets the
global peak counter — so the test-level `peak_traced_bytes` recorded at
test exit would NOT include the transient peak from the first method.

These tests run the profiler module directly via `sys.setprofile` (no
Docker, no pytest plugin). We point `_REPO_DIR` at this file's
directory so the in-project filter accepts our synthetic methods.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path


def _load_profiler(tmp_out_path: Path):
    """Import a fresh copy of the profiler with env vars set for this test.

    `memory_test_profiler` is import-time-configured (reads env vars at
    module load). We `importlib.reload` after setting env so each test
    sees its own state without leaking globals.
    """
    here = Path(__file__).resolve().parent
    os.environ["SWEBENCH_MEM_OUTPUT"] = str(tmp_out_path)
    os.environ["SWEBENCH_MEM_MODE"] = "manual"  # don't activate pytest hook
    os.environ["SWEBENCH_REPO_DIR"] = str(here)
    os.environ["SWEBENCH_MEM_PATHS"] = ""  # accept anything under repo dir
    mod = importlib.import_module(
        "swebench_tracing.memprof.memory_test_profiler"
    )
    importlib.reload(mod)
    return mod


def _drive(mod, body, test_id="t"):
    """Run `body()` under the profiler and return the per-test record."""
    mod._start_test(test_id)
    try:
        body()
    finally:
        mod._stop_test(test_id, outcome="passed")
    return mod._RESULTS[test_id]


# ── helpers we call from the body so they qualify as in-project frames ──

def _alloc_then_free_8mb():
    # ~8 MB Python list of small ints — definitely visible to tracemalloc.
    x = [0] * (1 << 21)
    del x


def _small_work():
    # A trivial in-project frame that allocates very little — used to be
    # the trigger that wiped the prior peak via reset_peak() on entry.
    return sum(range(100))


def _wrap(*fns):
    def body():
        for f in fns:
            f()
    return body


# ── tests ───────────────────────────────────────────────────────────────


def test_transient_peak_survives_subsequent_small_call(tmp_path):
    """v0.1.0 bug: 8 MB transient is wiped by the next call's reset_peak.

    Sequence: project method A allocates+frees 8 MB; project method B
    runs trivial work; test ends. The test-level peak MUST reflect A's
    transient — i.e. `peak_traced_bytes - start_traced_bytes` must be
    >= 8 MB (with a small tolerance for Python list overhead).
    """
    mod = _load_profiler(tmp_path / "memprof_output.json")
    rec = _drive(mod, _wrap(_alloc_then_free_8mb, _small_work))

    delta_traced = rec["peak_traced_bytes"] - rec["start_traced_bytes"]
    # ~8 MB of Python ints. Conservative lower bound: 4 MB.
    assert delta_traced >= 4_000_000, (
        f"peak_traced delta only {delta_traced} bytes — "
        f"the 8 MB transient was lost. start={rec['start_traced_bytes']} "
        f"peak={rec['peak_traced_bytes']}"
    )


def test_test_level_peak_dominates_any_single_method(tmp_path):
    """For every recorded method, the test-level peak above start must
    be >= that method's inclusive_alloc_peak_max. The 0.1.0 build
    violated this on ~18% of real samples; the fix should make it hold
    in all cases."""
    mod = _load_profiler(tmp_path / "memprof_output.json")
    # Two methods, each peaks at >= 8 MB transient. Test-level peak
    # should be >= either one. The 0.1.0 implementation would record
    # ~0 because the last reset_peak (at the 2nd method's entry)
    # destroyed the high-water mark.
    rec = _drive(mod, _wrap(_alloc_then_free_8mb, _alloc_then_free_8mb))
    delta_traced = rec["peak_traced_bytes"] - rec["start_traced_bytes"]

    for name, f in rec["functions"].items():
        method_peak = f.get("inclusive_alloc_peak_max", 0)
        assert delta_traced >= method_peak, (
            f"test-level peak {delta_traced} < method {name!r} peak "
            f"{method_peak} — per-test counter is being reset under us"
        )


def test_per_method_peak_still_works(tmp_path):
    """The fix must NOT break the per-method peak accounting (that part
    was correct in 0.1.0)."""
    mod = _load_profiler(tmp_path / "memprof_output.json")
    rec = _drive(mod, _wrap(_alloc_then_free_8mb))

    # Find the method we called; its name format ends with the function name.
    matches = [name for name in rec["functions"]
               if name.endswith("_alloc_then_free_8mb")]
    assert matches, f"function not recorded: {list(rec['functions'])}"
    f = rec["functions"][matches[0]]
    assert f["call_count"] == 1
    assert f["inclusive_alloc_peak_max"] >= 4_000_000
    assert f["exclusive_alloc_peak_max"] >= 4_000_000
    # Delta should be ~0 because we freed before return.
    assert f["inclusive_alloc_delta_max"] < 1_000_000


def test_nested_call_peak_attribution(tmp_path):
    """Parent that calls a child which allocates+frees should:
      - parent inclusive_alloc_peak_max >= child's peak
      - parent exclusive_alloc_peak_max << child's peak (child credited)
      - test-level peak >= child's peak
    """
    mod = _load_profiler(tmp_path / "memprof_output.json")

    def _parent():
        _alloc_then_free_8mb()

    rec = _drive(mod, _parent)

    delta_traced = rec["peak_traced_bytes"] - rec["start_traced_bytes"]
    child = next(rec["functions"][n] for n in rec["functions"]
                 if n.endswith("_alloc_then_free_8mb"))
    parent = next(rec["functions"][n] for n in rec["functions"]
                  if n.endswith("_parent"))

    assert child["inclusive_alloc_peak_max"] >= 4_000_000
    assert parent["inclusive_alloc_peak_max"] >= child["inclusive_alloc_peak_max"]
    # Parent's own body did very little — its exclusive should be tiny.
    assert parent["exclusive_alloc_peak_max"] < 500_000, (
        f"parent exclusive_peak={parent['exclusive_alloc_peak_max']} — "
        f"child not credited correctly"
    )
    assert delta_traced >= child["inclusive_alloc_peak_max"]
