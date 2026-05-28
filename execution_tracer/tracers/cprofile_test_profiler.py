"""Per-test cProfile-based profiler (function-level time, no memory, no per-line).

Runs `cProfile.Profile()` around every test method. cProfile is implemented in
C and adds ~3-10% overhead in line-mode-free workloads, an order of magnitude
better than `sys.settrace` in line mode. Output is per-function (no per-line)
and contains no memory information by design.

Function naming aligns with `execution_tracer/tracer/injectable_tracer.py`'s
format `<module>.<qualname>` so the ground-truth lists match what the
benchmark prompts ask the model to return:
  - module: derived from `co_filename` relative to `SWEBENCH_REPO_DIR`
            (default `/testbed`), with `/` -> `.` and `.py` stripped
  - qualname: `code.co_qualname` (Python 3.11+) falling back to `code.co_name`

Filters to in-project functions only via `SWEBENCH_PROF_PATHS=<dir1>,<dir2>`
(extracted from the gold patch by the harness). All cProfile entries whose
filename starts with a path outside this whitelist are dropped from the
output, exactly matching the existing tracer's scope.

Activation mode is selected by `SWEBENCH_PROF_MODE`:

    SWEBENCH_PROF_MODE=pytest    -> register pytest_runtest_call hook
    SWEBENCH_PROF_MODE=unittest  -> monkeypatch unittest.TestCase.run

Output JSON shape (written atexit + at pytest_sessionfinish):

    {
      "profiler_version": "0.1.0",
      "mode": "pytest" | "unittest",
      "trace_paths": [...],
      "tests": {
        "<test_id>": {
          "wall_time_s": <float>,           # clean perf_counter around the test
          "profile_time_s": <float>,         # cProfile's own measure (with overhead)
          "outcome": <str or null>,
          "functions": {
             "<module.qualname>": {
               "call_count": <int>,
               "exclusive_time_s": <float>,  # cProfile inlinetime
               "inclusive_time_s": <float>   # cProfile totaltime
             }
          }
        }
      }
    }

Compatible with Python 3.5+ (Django SWE-bench instances use 3.5/3.6).
No type hints, no `from __future__ import annotations`, no f-strings used
inside conditionals or complex expressions that would parse-fail on 3.5.
"""
import atexit
import cProfile
import json
import os
import time

_VERSION = "0.1.0"
_OUT_PATH = os.environ.get(
    "SWEBENCH_PROF_OUTPUT", "/testbed/cprofile_output.json")
_MODE = os.environ.get("SWEBENCH_PROF_MODE", "pytest")
_REPO_DIR = os.environ.get("SWEBENCH_REPO_DIR", "/testbed").rstrip("/")
_TRACE_PATHS = [p for p in os.environ.get("SWEBENCH_PROF_PATHS", "").split(",") if p]

_RESULTS = {}


def _is_in_project(filename):
    """True if `filename` is inside the repo and within an allowed dir."""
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
    """Build `<module>.<qualname>` exactly like the injectable_tracer."""
    filename = getattr(code, "co_filename", "") or ""
    name = getattr(code, "co_name", "") or "<unknown>"
    qualname = getattr(code, "co_qualname", name)
    # Module from filename
    module = ""
    if filename.startswith(_REPO_DIR):
        rel = filename[len(_REPO_DIR):].lstrip("/")
        if rel.endswith(".py"):
            module = rel[:-3].replace("/", ".").replace("\\", ".")
    if module:
        return module + "." + qualname
    return qualname


def _profile_to_funcs(p):
    """Convert cProfile.Profile().getstats() to {func_name: dict}.

    Filters out:
      - C built-ins (no code.co_filename attr)
      - Files outside the repo / outside allowed patch dirs
    Aggregates entries that resolve to the same `<module>.<qualname>`
    (rare; happens when the same name is defined more than once).
    """
    out = {}
    for entry in p.getstats():
        code = entry.code
        # Built-ins: code is a string like "<built-in method ...>".
        # Skip — they aren't in the project.
        if not hasattr(code, "co_filename"):
            continue
        if not _is_in_project(code.co_filename):
            continue
        name = _format_func_name(code)
        rec = out.get(name)
        if rec is None:
            out[name] = {
                "call_count": int(entry.callcount),
                "exclusive_time_s": float(entry.inlinetime),
                "inclusive_time_s": float(entry.totaltime),
            }
        else:
            rec["call_count"] += int(entry.callcount)
            rec["exclusive_time_s"] += float(entry.inlinetime)
            rec["inclusive_time_s"] += float(entry.totaltime)
    return out


def _record(test_id, wall_s, profile_s, funcs, outcome):
    prior = _RESULTS.get(test_id)
    # If we see a duplicate test_id (parametrized retries, etc.) keep the
    # longer-running record — matches what test_timer.py does.
    if prior is not None and prior.get("wall_time_s", 0.0) >= wall_s:
        return
    _RESULTS[test_id] = {
        "wall_time_s": wall_s,
        "profile_time_s": profile_s,
        "outcome": outcome,
        "functions": funcs,
    }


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
            t0 = time.perf_counter()
            p = cProfile.Profile()
            outcome = "passed"
            p.enable()
            try:
                yield
            except BaseException as e:
                outcome = type(e).__name__
                raise
            finally:
                p.disable()
                wall = time.perf_counter() - t0
                # cProfile profile time = sum of inlinetime for every entry.
                try:
                    funcs = _profile_to_funcs(p)
                    total = 0.0
                    for entry in p.getstats():
                        total += float(getattr(entry, "inlinetime", 0.0))
                    _record(item.nodeid, wall, total, funcs, outcome)
                except Exception:
                    pass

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
        t0 = time.perf_counter()
        p = cProfile.Profile()
        p.enable()
        try:
            return _orig_run(self, result)
        finally:
            p.disable()
            wall = time.perf_counter() - t0
            try:
                funcs = _profile_to_funcs(p)
                total = 0.0
                for entry in p.getstats():
                    total += float(getattr(entry, "inlinetime", 0.0))
                _record(_django_id(self), wall, total, funcs, None)
            except Exception:
                pass

    _ut.TestCase.run = _patched_run
