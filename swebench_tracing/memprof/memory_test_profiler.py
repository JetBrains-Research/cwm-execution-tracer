"""Per-test function-level memory profiler. NO time, NO line-level.

The existing tracer records per-function `exclusive_alloc_bytes` as
`delta(tracemalloc.current)` between function entry and exit. That metric
misses transient peaks: a function that allocates 100 MB and frees it
before returning has `delta(current)=0` but its true memory pressure was
100 MB.

This profiler uses `tracemalloc.reset_peak()` at every function entry to
capture per-call PEAK above baseline:

    peak_during_call = tracemalloc.get_traced_memory()[1] - baseline_at_entry

Children-aware exclusive accounting:
    exclusive_peak = max(0, inclusive_peak - sum(children_inclusive_peak))

Why this works despite the global peak counter:
    parent reset_peak -> peak = X
    parent allocates 100 -> peak = X+100
    child reset_peak    -> peak = X+100 (= current at that moment)
    child allocates 200 -> peak = X+300
    child returns: read peak=X+300, baseline_child=X+100, incl=200  ✓
    parent returns: peak still X+300, baseline_parent=X
                   incl_parent = X+300 - X = 300 (covers parent + child)  ✓
    exclusive_parent = 300 - 200 = 100  ✓

Hook: `sys.setprofile` (function-level only, no line events). One callback
per call+return — no `sys.settrace` line callback overhead.

Output JSON shape:

    {
      "profiler_version": "0.1.0",
      "mode": "pytest" | "unittest",
      "trace_paths": [...],
      "tests": {
        "<test_id>": {
          "start_traced_bytes": <int>,
          "peak_traced_bytes":  <int>,
          "start_rss_bytes":    <int>,
          "peak_rss_bytes":     <int>,
          "outcome":            <str or null>,
          "functions": {
            "<module.qualname>": {
              "call_count":                <int>,
              "inclusive_alloc_peak_sum":  <int>,  # tracemalloc-based
              "inclusive_alloc_peak_max":  <int>,
              "exclusive_alloc_peak_sum":  <int>,
              "exclusive_alloc_peak_max":  <int>,
              "inclusive_rss_delta_sum":   <int>,  # RSS-sampling-based
              "inclusive_rss_delta_max":   <int>,
              "exclusive_rss_delta_sum":   <int>,
              "exclusive_rss_delta_max":   <int>
            }
          }
        }
      }
    }

Selected via `SWEBENCH_MEM_MODE`:
    SWEBENCH_MEM_MODE=pytest    -> register pytest_runtest_call hook
    SWEBENCH_MEM_MODE=unittest  -> monkeypatch unittest.TestCase.run

Compatible with Python 3.5+ (Django SWE-bench instances use 3.5/3.6).
"""
import atexit
import json
import os
import sys
import tracemalloc

# 0.2.0: fix test-level peak tracking. The per-call `reset_peak()` in
# `_profile_cb` clobbered tracemalloc's global peak counter, so by the time
# `_stop_test` read peak it only reflected activity since the last
# project-frame entry — not the high-water mark across the test. Now we
# ratchet the test-level peak (both tracemalloc AND RSS) on every callback
# event, BEFORE any reset, so the global peak is preserved into
# `peak_traced_bytes`.
# 0.2.1: performance — only the tracemalloc ratchet runs on every event
# (~0.8 us per call). RSS is sampled only at project-frame entry/exit
# (where v0.1.0 already read it), so heavy tests with millions of
# `setprofile` events don't pay a `/proc/self/statm` read per event.
# Test-level peak_rss is now ratcheted at those project-frame samples
# instead of only at start/end.
_VERSION = "0.2.1"
_OUT_PATH = os.environ.get(
    "SWEBENCH_MEM_OUTPUT", "/testbed/memprof_output.json")
_MODE = os.environ.get("SWEBENCH_MEM_MODE", "pytest")
_REPO_DIR = os.environ.get("SWEBENCH_REPO_DIR", "/testbed").rstrip("/")
_TRACE_PATHS = [p for p in os.environ.get("SWEBENCH_MEM_PATHS", "").split(",") if p]
# Only instrument these tests. Empty set = no filter (every test gets
# instrumented). Critical for matplotlib-class instances where pytest
# discovers ~600 tests in a module but we only need profile data for the
# FAIL_TO_PASS test — instrumenting all 600 multiplies overhead 600x.
def _decode_f2p(s):
    items = [t.replace("%2C", ",") for t in s.split(",") if t]
    return set(items)

_FAIL_TO_PASS = _decode_f2p(os.environ.get("SWEBENCH_MEM_FAIL_TO_PASS", ""))

_RESULTS = {}
_active_test_id = None
# Each entry: [name, baseline_traced, baseline_rss, children_alloc_sum, children_rss_sum]
_call_stack = []

_PAGE_SIZE = None


def _get_page_size():
    global _PAGE_SIZE
    if _PAGE_SIZE is None:
        try:
            _PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, ValueError):
            _PAGE_SIZE = 4096
    return _PAGE_SIZE


def _get_rss():
    """Current RSS in bytes. Linux fast path via /proc/self/statm."""
    try:
        with open("/proc/self/statm", "r") as f:
            parts = f.read().split()
            return int(parts[1]) * _get_page_size()
    except (OSError, IndexError, ValueError):
        return 0


_HAS_RESET_PEAK = hasattr(tracemalloc, "reset_peak")


def _tracemalloc_reset_peak():
    """Reset tracemalloc peak. Only safe to call PER-CALL on Python 3.9+.

    On older Python the stop()+start() fallback is O(N) where N = currently
    tracked allocations. For matplotlib-class tests (~100K live allocations,
    ~30K in-project function calls), that is catastrophic — the matplotlib
    SWE-bench instances using Python 3.8 timed out at 1200s under per-call
    fallback. We now skip the fallback at per-call sites; downstream the
    *_alloc_peak_* fields degrade to equal *_alloc_delta_* on older Python.
    """
    if _HAS_RESET_PEAK:
        tracemalloc.reset_peak()


def _tracemalloc_reset_peak_test_start():
    """Per-TEST reset_peak. Safe on any Python — we do it once per test, so
    even the stop+start fallback is cheap. Used at test boundaries to
    isolate the test's high-water mark from session baseline."""
    if _HAS_RESET_PEAK:
        tracemalloc.reset_peak()
    else:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
            tracemalloc.start(1)


def _is_in_project(filename):
    if not filename or filename.startswith("<"):
        return False
    if not filename.startswith(_REPO_DIR):
        return False
    rel = filename[len(_REPO_DIR):].lstrip("/")
    if not _TRACE_PATHS:
        return True
    for d in _TRACE_PATHS:
        if rel.startswith(d):
            return True
    return False


def _format_func_name(code):
    filename = getattr(code, "co_filename", "") or ""
    name = getattr(code, "co_name", "") or "<unknown>"
    qualname = getattr(code, "co_qualname", name)
    module = ""
    if filename.startswith(_REPO_DIR):
        rel = filename[len(_REPO_DIR):].lstrip("/")
        if rel.endswith(".py"):
            module = rel[:-3].replace("/", ".").replace("\\", ".")
    if module:
        return module + "." + qualname
    return qualname


def _empty_func_record():
    """Per-function aggregate fields.

    Two complementary allocation metrics are tracked, both inclusive
    (with in-project children) and exclusive (children's contribution
    subtracted), both summed across calls and max-across-calls:

      *_alloc_peak_*    = tracemalloc peak above baseline DURING the call.
                          Catches transient allocate-then-free patterns.
                          Has a ~5-15 KB per-call noise floor from Python
                          frame / locals / arg dict creation that
                          tracemalloc unavoidably sees.
      *_alloc_delta_*   = tracemalloc current at call exit minus baseline.
                          Clean (no per-call noise) but ONLY captures
                          memory the function RETAINED through return.
                          Allocate-then-free within a call: invisible.

    Plus RSS deltas (page-granular ~4 KB; catches large
    C-extension / numpy buffers that bypass pymalloc):
      *_rss_delta_*

    For NDCG ranking GT, max(delta, peak - noise_per_call * call_count)
    is a sensible combined signal.
    """
    return {
        "call_count": 0,
        "inclusive_alloc_peak_sum": 0,
        "inclusive_alloc_peak_max": 0,
        "exclusive_alloc_peak_sum": 0,
        "exclusive_alloc_peak_max": 0,
        "inclusive_alloc_delta_sum": 0,
        "inclusive_alloc_delta_max": 0,
        "exclusive_alloc_delta_sum": 0,
        "exclusive_alloc_delta_max": 0,
        "inclusive_rss_delta_sum": 0,
        "inclusive_rss_delta_max": 0,
        "exclusive_rss_delta_sum": 0,
        "exclusive_rss_delta_max": 0,
    }


def _profile_cb(frame, event, arg):
    if _active_test_id is None:
        return
    # Ratchet test-level tracemalloc peak on EVERY event, BEFORE any
    # per-call `reset_peak()` runs. tracemalloc's `peak` is monotonic
    # between resets, so reading it now captures the true high-water
    # mark of everything that happened since the previous reset. RSS is
    # NOT sampled here — `/proc/self/statm` is ~30x more expensive than
    # `get_traced_memory()` and on heavy tests with millions of profile
    # events that overhead times out 900s SWE-bench runs. RSS is
    # sampled (and the test-level peak_rss ratcheted) at project-frame
    # entry/exit below — same sampling rate as v0.1.0, just with an
    # added ratchet of the test-level peak.
    cur, peak = tracemalloc.get_traced_memory()
    test_rec = _RESULTS[_active_test_id]
    if peak > test_rec["peak_traced_bytes"]:
        test_rec["peak_traced_bytes"] = peak
    code = frame.f_code
    if event == "call":
        if not _is_in_project(code.co_filename):
            return
        _tracemalloc_reset_peak()
        cur, _ = tracemalloc.get_traced_memory()
        rss = _get_rss()
        if rss > test_rec["peak_rss_bytes"]:
            test_rec["peak_rss_bytes"] = rss
        # Stack frame: [name, base_traced, base_rss,
        #               child_alloc_peak, child_rss, child_alloc_delta]
        _call_stack.append([_format_func_name(code), cur, rss, 0, 0, 0])
        return
    if event == "return":
        if not _call_stack:
            return
        if not _is_in_project(code.co_filename):
            return
        # Each stack frame carries: [name, base_traced, base_rss,
        #                            child_alloc_peak, child_rss,
        #                            child_alloc_delta]
        name, base_traced, base_rss, child_alloc_peak, child_rss, child_alloc_delta = _call_stack.pop()
        # `peak` and `cur` came from the top-of-cb ratchet — no need to
        # re-read tracemalloc. RSS needs a fresh read at this project
        # frame boundary so we ratchet the test-level peak and compute
        # the per-call delta.
        rss = _get_rss()
        if rss > test_rec["peak_rss_bytes"]:
            test_rec["peak_rss_bytes"] = rss
        # Peak-delta (catches transients)
        incl_alloc_peak = peak - base_traced
        if incl_alloc_peak < 0:
            incl_alloc_peak = 0
        excl_alloc_peak = incl_alloc_peak - child_alloc_peak
        if excl_alloc_peak < 0:
            excl_alloc_peak = 0
        # Current-delta (clean signal: retained allocation)
        incl_alloc_delta = cur - base_traced
        if incl_alloc_delta < 0:
            incl_alloc_delta = 0
        excl_alloc_delta = incl_alloc_delta - child_alloc_delta
        if excl_alloc_delta < 0:
            excl_alloc_delta = 0
        # RSS-delta (page-granular, catches C-extension allocations)
        incl_rss = rss - base_rss
        if incl_rss < 0:
            incl_rss = 0
        excl_rss = incl_rss - child_rss
        if excl_rss < 0:
            excl_rss = 0
        # Bubble inclusive figures up to parent's children-counters
        if _call_stack:
            _call_stack[-1][3] += incl_alloc_peak
            _call_stack[-1][4] += incl_rss
            _call_stack[-1][5] += incl_alloc_delta
        bucket = _RESULTS[_active_test_id]["functions"]
        rec = bucket.get(name)
        if rec is None:
            rec = _empty_func_record()
            bucket[name] = rec
        rec["call_count"] += 1
        rec["inclusive_alloc_peak_sum"] += incl_alloc_peak
        if incl_alloc_peak > rec["inclusive_alloc_peak_max"]:
            rec["inclusive_alloc_peak_max"] = incl_alloc_peak
        rec["exclusive_alloc_peak_sum"] += excl_alloc_peak
        if excl_alloc_peak > rec["exclusive_alloc_peak_max"]:
            rec["exclusive_alloc_peak_max"] = excl_alloc_peak
        rec["inclusive_alloc_delta_sum"] += incl_alloc_delta
        if incl_alloc_delta > rec["inclusive_alloc_delta_max"]:
            rec["inclusive_alloc_delta_max"] = incl_alloc_delta
        rec["exclusive_alloc_delta_sum"] += excl_alloc_delta
        if excl_alloc_delta > rec["exclusive_alloc_delta_max"]:
            rec["exclusive_alloc_delta_max"] = excl_alloc_delta
        rec["inclusive_rss_delta_sum"] += incl_rss
        if incl_rss > rec["inclusive_rss_delta_max"]:
            rec["inclusive_rss_delta_max"] = incl_rss
        rec["exclusive_rss_delta_sum"] += excl_rss
        if excl_rss > rec["exclusive_rss_delta_max"]:
            rec["exclusive_rss_delta_max"] = excl_rss


def _start_test(test_id):
    global _active_test_id
    if not tracemalloc.is_tracing():
        tracemalloc.start(1)
    _tracemalloc_reset_peak_test_start()
    cur, _ = tracemalloc.get_traced_memory()
    rss = _get_rss()
    _RESULTS[test_id] = {
        "start_traced_bytes": cur,
        "peak_traced_bytes": cur,
        "start_rss_bytes": rss,
        "peak_rss_bytes": rss,
        "outcome": None,
        "functions": {},
    }
    _active_test_id = test_id
    del _call_stack[:]
    sys.setprofile(_profile_cb)


def _stop_test(test_id, outcome=None):
    global _active_test_id
    sys.setprofile(None)
    if test_id in _RESULTS:
        _, peak = tracemalloc.get_traced_memory()
        rss = _get_rss()
        if peak > _RESULTS[test_id]["peak_traced_bytes"]:
            _RESULTS[test_id]["peak_traced_bytes"] = peak
        if rss > _RESULTS[test_id]["peak_rss_bytes"]:
            _RESULTS[test_id]["peak_rss_bytes"] = rss
        if outcome is not None:
            _RESULTS[test_id]["outcome"] = outcome
    _active_test_id = None
    del _call_stack[:]


def _dump():
    try:
        payload = {
            "profiler_version": _VERSION,
            "mode": _MODE,
            "trace_paths": _TRACE_PATHS,
            "tests": _RESULTS,
        }
        with open(_OUT_PATH, "w") as f:
            json.dump(payload, f)
    except Exception:
        pass


atexit.register(_dump)


if _MODE == "pytest":
    try:
        import pytest

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_call(item):
            # Skip non-FAIL_TO_PASS tests entirely (no setprofile installed).
            # This is the big saver on matplotlib-class instances where pytest
            # runs a whole module of ~600 tests but we only need data for the
            # F2P test(s).
            if _FAIL_TO_PASS and item.nodeid not in _FAIL_TO_PASS:
                yield
                return
            _start_test(item.nodeid)
            outcome = "passed"
            try:
                yield
            except BaseException as e:
                outcome = type(e).__name__
                raise
            finally:
                _stop_test(item.nodeid, outcome=outcome)

        def pytest_sessionfinish(session, exitstatus):
            _dump()
    except ImportError:
        pass


elif _MODE == "unittest":
    import unittest as _ut

    _orig_run = _ut.TestCase.run

    def _django_id(case):
        cls = type(case)
        return "%s (%s.%s)" % (
            case._testMethodName, cls.__module__, cls.__name__)

    def _patched_run(self, result=None):
        tid = _django_id(self)
        # Skip non-FAIL_TO_PASS tests entirely.
        if _FAIL_TO_PASS and tid not in _FAIL_TO_PASS:
            return _orig_run(self, result)
        _start_test(tid)
        try:
            return _orig_run(self, result)
        finally:
            _stop_test(tid, outcome=None)

    _ut.TestCase.run = _patched_run
