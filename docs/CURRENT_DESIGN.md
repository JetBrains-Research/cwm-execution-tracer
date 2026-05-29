# cwm-execution-tracer — current design

This document describes what `cwm-execution-tracer` (a.k.a. `swebench-tracing`) is
today, before any refactor for integration with
[`cwm-benchmarks`](../ext-cwm-benchmarks/README.md). It is meant as the
"before" picture: structure, contracts, data shapes, and the assumptions the
code currently makes. The companion refactor proposal will live in a separate
doc and will reference this one.

The repository has two responsibilities that are tightly coupled today:

1. **Tracing library** — instrumentation modules that get *injected into a
   running test container* and produce a JSON blob with per-test runtime
   observables (outcome, wall time, memory, hot methods, hot lines).
2. **Benchmark pipeline** — using those traces, build a benchmark of
   "predict the runtime behavior" tasks for LLMs, run model evaluation, and
   render reports.

Both responsibilities are baked into the SWE-bench Verified workflow: the
container build/runner machinery, dataset loader, and grading all come from
the upstream `swebench` package, and the harness modules in this repo extend
`swebench.harness.*` to bolt on tracer injection and trace extraction.

---

## 1. Repository layout

```
execution_tracer/
├── tracers/                    # In-container instrumentation (1 file = 1 strategy)
│   ├── injectable_tracer.py    # sys.settrace / sys.monitoring tracer
│   │                           #   outcome + exception + line/function-level
│   │                           #   time + memory (RSS + tracemalloc)
│   ├── memory_test_profiler.py # sys.setprofile + tracemalloc.reset_peak per call
│   │                           #   test-level peak + per-method exclusive alloc peak
│   ├── cprofile_test_profiler.py # cProfile wrapper: per-method exclusive wall time
│   └── test_timer.py           # perf_counter only: clean test-level wall time
│
├── harness/                    # Docker-side orchestration (extends swebench harness)
│   ├── run_traced.py           # outcome + line-trace pass (one or two-sided)
│   ├── run_memprof.py          # memory-only pass; --only_f2p shortcut for heavy files
│   ├── run_cprofile.py         # method-time pass
│   └── run_walltime.py         # clean walltime pass (no profiler attached)
│
├── benchmark/                  # Trace → BenchmarkSample → score
│   ├── builder.py              # trace JSON + repo snapshot → BenchmarkSample
│   │                           #   (eligibility filters, GT extractors,
│   │                           #    oracle + smart-slice context strategies)
│   ├── samples.py              # BenchmarkSample dataclass + on-disk layout
│   └── scoring.py              # per-sample metrics + cross-sample aggregation
│
└── scripts/                    # CLI drivers + reporting
    ├── run_single.py
    ├── run_batch_traced.py
    ├── run_batch_memprof.py
    ├── run_batch_cprofile.py
    ├── run_batch_walltime.py
    ├── build_benchmark.py      # traces + snapshots → benchmark samples
    ├── build_hf_datasets.py    # local artifacts → Hugging Face datasets
    ├── run_evaluation.py       # LLM evaluation runner (OpenAI / Anthropic
    │                           #   / OpenAI-compatible base_url)
    └── build_report.py         # eval results → self-contained HTML report

tests/                          # Unit tests for tracer + profilers + harness
data/                           # On-disk artifacts (traces, samples, eval_results, hf_datasets)
```

Two natural layers, in dependency order:

- `tracers/` — pure, dependency-free Python files that are *shipped as source*
  into a container and run there. They know nothing about Docker, SWE-bench,
  or the host filesystem.
- `harness/` — host-side glue that drives the SWE-bench Docker harness,
  injects a chosen tracer into the container, runs tests, and pulls the
  resulting JSON file back out. Each `run_*.py` is a thin wrapper around one
  tracer.
- `benchmark/` — pure post-processing on the extracted JSON + a snapshot of
  the repo source. Builds prompts, ground truth, and scores.
- `scripts/` — argparse entrypoints. Most call into `harness/` (`run_*`) or
  `benchmark/` (`build_benchmark.py`, `run_evaluation.py`).

---

## 2. End-to-end data flow

```
SWE-bench Verified dataset
       │
       ▼
┌─────────────────────────────────────────────┐
│ swebench-built Docker container (per inst)  │   (image: swebench/sweb.eval.x86_64.<inst>:latest)
│   - repo checked out at base_commit         │
│   - swebench-provided eval_script           │
└─────────┬───────────────────────────────────┘
          │  harness.run_<X>.py:
          │    1. patch eval_script to export SWEBENCH_<X>_* env vars
          │    2. inject tracer source as /testbed/conftest.py
          │       (or /testbed/_swebench_<X>.py + a runpy wrapper
          │        for Django/sympy non-pytest runners)
          │    3. run eval_script  → tests run with tracer attached
          │    4. extract /testbed/<X>_output.json[.gz] back to host
          │    5. (run_traced only) extract repo source snapshot
          ▼
trace_results/<run_id>/<instance_id>/
    trace_output.json[.gz]            # post-patch
    trace_output_pre.json[.gz]        # pre-patch (when --dual_trace / --pre_only)
    repo_snapshot/                    # files referenced by trace + neighbors
    repo_snapshot_pre/                # only when pre snapshot was captured
    snapshot_manifest.json
memprof_results/<run_id>/<instance_id>/memprof_output.json[.gz]
cprofile_results/<run_id>/<instance_id>/cprofile_output.json[.gz]
walltime_results/<run_id>/<instance_id>/walltime_output.json[.gz]
       │
       │  scripts/build_benchmark.py
       │      + cross-pass GT enrichment (peak_bytes, wall_ms,
       │        hot_methods_*, hot_lines_*)
       ▼
benchmark_samples/<task>/*.json       # one BenchmarkSample per file
       │
       │  scripts/run_evaluation.py
       ▼
eval_results/<model>/responses/*.json + summary.json
       │
       │  scripts/build_report.py
       ▼
experiment_report.html
```

Each profiling sub-task runs in its **own pass**. We never measure two
observables simultaneously, because one form of instrumentation reliably
inflates the other (e.g. `sys.settrace` line mode adds ~10–100× wall-clock
overhead). The four passes are independent: a benchmark can be built off
just the `traced` pass, or enriched by joining results from all four.

---

## 3. The four tracing strategies

Each strategy lives in a single file under `execution_tracer/tracers/` and
follows a uniform shape:

| Strategy | File | Hook | Observables collected | Output env var |
|---|---|---|---|---|
| **trace** | `injectable_tracer.py` | `sys.setprofile` / `sys.settrace` / `sys.monitoring` | outcome, exception, function-level wall+memory, optionally per-line hits+time+memory | `SWEBENCH_TRACE_OUTPUT` |
| **memprof** | `memory_test_profiler.py` | `sys.setprofile` + `tracemalloc.reset_peak()` per call | per-test peak heap + RSS, per-function inclusive/exclusive alloc peak (max + sum) | `SWEBENCH_MEM_OUTPUT` |
| **cprofile** | `cprofile_test_profiler.py` | `cProfile.Profile()` around each test | per-function exclusive + inclusive wall time | `SWEBENCH_PROF_OUTPUT` |
| **walltime** | `test_timer.py` | `time.perf_counter()` around each test, no profiler | per-test wall time only | `SWEBENCH_TIMER_OUTPUT` |

Common conventions every tracer follows:

- **No host-side dependencies.** Everything the tracer needs is in the
  Python stdlib (`tracemalloc`, `cProfile`, `time`, `sys`, `json`, `gzip`).
  This is what lets the file be `cp`'d into an image at any Python ≥ 3.5
  and used unchanged — there is *no* `pip install` step inside the
  container.
- **Pytest plugin + unittest monkey-patch in the same file.** Mode chosen
  by env var (`SWEBENCH_TRACE_MODE` / `SWEBENCH_MEM_MODE` / etc.). Default
  is `pytest`. For Django (`runtests.py`) and SymPy (`bin/test`) the
  harness flips to `unittest` mode and copies the tracer as
  `_swebench_<tool>.py` + a small `runpy` wrapper that imports it before
  invoking the original test runner.
- **In-project filter.** `SWEBENCH_<TOOL>_PATHS` is a comma-separated list
  of repo-relative directory prefixes (derived from the gold patch by the
  harness). Function/line events whose source file is outside any of these
  prefixes are dropped, which keeps the output focused on the code being
  changed instead of the full framework.
- **FAIL_TO_PASS gating.** `SWEBENCH_<TOOL>_FAIL_TO_PASS` is an optional
  set; when present, only those tests get instrumented. Critical for
  matplotlib-class instances where one test file has 600 tests but only
  1 is in scope.
- **Atomic write at exit.** Each tracer registers `atexit` (and
  `pytest_sessionfinish` when running under pytest) to dump its
  accumulated `_RESULTS` / `_all_traces` dict as JSON. Optional gzip via
  `SWEBENCH_<TOOL>_COMPRESS=1`.

### 3.1 Output JSON shapes

All four output formats are shallow `{header_fields, "tests": {<test_id>: {...}}}`
dicts. The schema differences come from what each strategy actually measures.

**trace** (`trace_output.json`):

```json
{
  "tracer_version": "0.4.0",
  "trace_level": "function" | "line",
  "memory_tracking": "rss" | "tracemalloc" | "both",
  "backend": "auto" | "setprofile" | "settrace" | "sysmon",
  "compress": false,
  "python_version": "3.12...",
  "instance_id": "<id>",
  "test_count": 7,
  "instance_resolved": true,            // added post-hoc by harness
  "tests": {
    "tests/test_foo.py::test_bar": {
      "outcome": "passed" | "failed" | "error" | "skipped",
      "outcome_details": {              // when outcome ∈ {failed, error}
        "exception_type": "AssertionError",
        "exception_message": "...",
        "is_assertion": true,
        "failure_file": "src/...py",
        "failure_line": 42,
        "failure_phase": "call" | "setup" | "teardown",
        "traceback_text": "..."         // last 4096 chars
      },
      "setup_time_s":   ...,
      "call_time_s":    ...,
      "teardown_time_s": ...,
      "functions": [
        {
          "func": "module.path.qualname",
          "file": "module/path.py",     // repo-relative
          "lineno": 17,
          "call_count": 3,
          "total_time_s":     ...,      // inclusive
          "exclusive_time_s": ...,
          "max_time_s":       ...,
          "max_depth":        ...,
          "max_rss_delta_bytes": ...,
          "total_rss_inclusive_bytes": ...,
          "exclusive_rss_bytes":       ...,
          "max_rss_inclusive_bytes":   ...,
          "total_alloc_bytes":     ...,  // only when tracemalloc enabled
          "exclusive_alloc_bytes": ...,
          "max_alloc_bytes":       ...
        }
      ],
      "call_sequence": [{"func": "...", "depth": 2, "wall_ns": 12345}, ...],
      "call_sequence_truncated": false,
      "total_call_events": 17,
      "lines": {                        // only when trace_level == "line"
        "module/path.py": {
          "42": {"hits": 5, "time_ns": 1200, "alloc_bytes": 0, "rss_bytes": 0}
        }
      }
    }
  }
}
```

Session-mode (Django/sympy) records additionally carry `"session_outcomes":
{tid: outcome}` aggregating all tests that ran in that session, and the
record key may be `"session"` if the test boundary detector failed to split
a session into per-test buckets.

**memprof** (`memprof_output.json`):

```json
{
  "profiler_version": "0.2.1",
  "mode": "pytest" | "unittest",
  "trace_paths": ["src/foo"],
  "tests": {
    "tests/test_foo.py::test_bar": {
      "start_traced_bytes": 12345,
      "peak_traced_bytes":  67890,      // ratchets across all events (the v0.2.1 fix)
      "start_rss_bytes":    ...,
      "peak_rss_bytes":     ...,
      "outcome":            "passed",
      "functions": {
        "module.path.qualname": {
          "call_count":               int,
          "inclusive_alloc_peak_sum": int,
          "inclusive_alloc_peak_max": int,
          "exclusive_alloc_peak_sum": int,
          "exclusive_alloc_peak_max": int,
          "inclusive_rss_delta_sum":  int,
          "inclusive_rss_delta_max":  int,
          "exclusive_rss_delta_sum":  int,
          "exclusive_rss_delta_max":  int
        }
      }
    }
  }
}
```

**cprofile** (`cprofile_output.json`):

```json
{
  "profiler_version": "0.1.0",
  "mode": "pytest" | "unittest",
  "trace_paths": [...],
  "tests": {
    "<test_id>": {
      "wall_time_s":     float,        // perf_counter around the test
      "profile_time_s":  float,        // cProfile's own measure (with overhead)
      "outcome":         str | null,
      "functions": {
        "<module.qualname>": {
          "call_count":       int,
          "exclusive_time_s": float,
          "inclusive_time_s": float
        }
      }
    }
  }
}
```

**walltime** (`walltime_output.json`):

```json
{
  "timer_version": "0.1.0",
  "mode": "pytest" | "unittest",
  "tests": {
    "<test_id>": {"wall_time_s": float, "outcome": str | null}
  }
}
```

### 3.2 Per-level measurement strategy (why four passes)

|             | **Test-level** | **Method-level** | **Line-level** |
|-------------|----------------|------------------|----------------|
| **Time**    | `walltime` pass: `perf_counter` with no profiler attached → `tests[id].wall_time_s` | `cprofile` pass: cProfile self-time per fully-qualified function name | `traced` pass: delta between consecutive `sys.settrace` line events, charged to the previous line |
| **Memory**  | `memprof` pass: `max(peak_traced − start_traced, peak_rss − start_rss, max(per-method inclusive_alloc_peak_max))` | `memprof` pass: `max(exclusive_alloc_peak_sum, exclusive_rss_delta_sum)` per method | `traced` pass: per-line tracemalloc and RSS deltas between consecutive line events |

The `memprof` pass calls `tracemalloc.reset_peak()` on every project-frame
entry so per-call exclusive peaks are accurate, and ratchets the test-level
peak on every event *before* that reset so the test-level high-water mark
is preserved across the whole test (the v0.2.0 → v0.2.1 fix).

---

## 4. The harness layer

Each `harness/run_<X>.py` is a near-clone of `swebench.harness.run_evaluation`
patched to inject one tracer. They all follow the same skeleton, with
`run_traced.py` being the most elaborate (it also extracts a repo snapshot).

### 4.1 Per-instance lifecycle (the `run_traced` flow)

```
run_instance_traced(test_spec, pred, run_id, ...):

  if already-traced(trace_dir):
      return                                       # idempotent skip

  build_container(test_spec, ...)                  # swebench
  container.start()

  inject_tracer(container, test_spec)              # see 4.2
  # → puts tracer source at /testbed/conftest.py (or _swebench_tracer.py
  #   + _trace_wrapper.py for Django/sympy)

  if dual_trace or pre_only:
      # PRE-PATCH trace: run the test command unmodified, before applying
      # the gold patch. Used to capture the buggy behavior.
      pre_script = patch_eval_script(..., output_path=".../trace_output_pre.json")
      _run_eval_script(container, pre_script, ...)
      pre_trace = extract_trace_from_container(...)
      # SWE-bench doesn't grade pre-patch runs, so we parse the raw test
      # output ourselves with swebench's repo-specific log parsers, then
      # merge the {test_id → outcome} dict into the pre trace.

  apply_patch_to_container(gold_patch)             # git apply

  # POST-PATCH trace
  patched_script = patch_eval_script(..., output_path=".../trace_output.json")
  _run_eval_script(container, patched_script, timeout, ...)
  trace = extract_trace_from_container(...)

  extract_repo_snapshot(container, [trace, pre_trace], ...)
  # → for every file referenced in trace function entries, also for every
  #   .py file in those same directories (neighbors), and for the test
  #   files themselves, copy the file out of the container into
  #   trace_dir/repo_snapshot/<rel_path>. Reapplies test_patch on top of
  #   the snapshot (SWE-bench reverts test_patch at the end of the eval
  #   script; the snapshot is taken after that revert).

  report = get_eval_report(test_spec, prediction, ...)   # swebench grading
  merge_outcomes_into_trace(trace, report, instance_id)  # adds outcome / instance_resolved
```

`patch_eval_script` inserts a block of `export SWEBENCH_<TOOL>_*` lines into
the swebench-generated eval shell script (right after `set -uxo pipefail`)
and, for Django/sympy, replaces the test-runner invocation with a `python
/testbed/_trace_wrapper.py <original-args>`.

### 4.2 Tracer injection modes

| Repo style | Injection point | How tracer activates |
|---|---|---|
| Pytest-based (default) | `/testbed/conftest.py` | pytest autoloads conftest; tracer registers `pytest_runtest_*` hooks |
| Django (`./tests/runtests.py`) | `/testbed/_swebench_<tool>.py` + `/testbed/_trace_wrapper.py` | wrapper imports the tracer (installing a `unittest.TestCase.run` monkeypatch), then uses `runpy.run_path` to execute the original `runtests.py` |
| SymPy (`bin/test`) | same as Django | same wrapper |

### 4.3 Output layout per pass

```
trace_results/<run_id>/<instance_id>/
    trace_output.json[.gz]
    trace_output_pre.json[.gz]        # only with --dual_trace / --pre_only
    repo_snapshot/                    # files referenced + neighbors + test files
    repo_snapshot_pre/                # only when pre snapshot is captured
    snapshot_manifest.json            # { traced_files, test_files, neighbor_files,
                                      #   total_extracted, total_skipped,
                                      #   test_patch_applied }
memprof_results/<run_id>/<instance_id>/
    memprof_output.json[.gz]
    memprof_output_pre.json[.gz]
cprofile_results/<run_id>/<instance_id>/
    cprofile_output.json[.gz]
    cprofile_output_pre.json[.gz]
walltime_results/<run_id>/<instance_id>/
    walltime_output.json[.gz]
    walltime_output_pre.json[.gz]
```

Each `<run_id>` is the user-supplied identifier; the harness also writes
SWE-bench's per-instance log dir at `logs/run_evaluation/<run_id>/<model>/<instance>/`
(`run.log`, `report.json`, `eval.sh`, `test_output.txt`, `patch.diff`).

---

## 5. The benchmark layer

`execution_tracer/benchmark/builder.py` consumes one trace JSON + one repo
snapshot per `(instance_id, side)` and emits `BenchmarkSample` objects.

### 5.1 `BenchmarkSample`

```python
@dataclass
class SampleContext:
    test_file_path: str
    test_file_content: str
    source_files: dict           # rel_path -> content
    context_strategy: str = "oracle"  # "oracle" | "smart" | "essential"

@dataclass
class BenchmarkSample:
    sample_id: str               # f"{instance_id}::{sha1(test_nodeid)[:10]}::{task}::{side}"
    task: str                    # "combined" or one of seven sub-tasks
    instance_id: str
    test_nodeid: str
    repo: str
    base_commit: str
    context: SampleContext
    system_prompt: str
    user_prompt: str
    ground_truth: Any            # shape depends on task
    metric: str                  # always "combined_task" today
    metric_args: dict
    metadata: dict
```

The seven evaluated sub-tasks, all emitted as a single `combined` sample
with one prompt and a structured GT:

| Sub-task              | What the model predicts                                                          | Metric                                                    |
|-----------------------|----------------------------------------------------------------------------------|-----------------------------------------------------------|
| `outcome`             | `passed` / `failed` / `error`; exception class; 1-based failure line             | P/R/F1 on non-pass as positive class; exception exact-match |
| `peak_bytes`          | Peak memory above entry baseline, bytes                                          | log10 linear fit (slope, bias) + log10 MAE                |
| `wall_ms`             | Total test wall-clock time, milliseconds                                         | log10 linear fit + log10 MAE                              |
| `hot_methods_time`    | Top-20 in-project functions by exclusive wall time                                | NDCG@5 + Recall@5 (of GT top-1)                            |
| `hot_methods_alloc`   | Top-20 in-project functions by exclusive allocation                               | NDCG@5 + Recall@5                                          |
| `hot_lines_time`      | Top-20 `path/file.py:line` strings by wall time                                  | NDCG@5 + Recall@5                                          |
| `hot_lines_alloc`     | Top-20 `path/file.py:line` strings by allocation                                 | NDCG@5 + Recall@5                                          |

Scoring (`benchmark/scoring.py`):
- `score_combined_task(pred, gt, ..., values_by_subtask)` emits flat
  per-sample signals (TP/FP/FN, log10 values, NDCG, recall).
- `aggregate_combined(records)` rolls those up into per-subtask aggregates
  (P/R/F1, log-log linear fit, log10 MAE, mean NDCG, mean recall).

### 5.2 Context strategies

The benchmark prompt includes (a) the full test file, (b) a slice of the
project source the test will exercise. Three slicers exist in
`builder.py`:

- **`oracle`** — only files the trace says were executed, each truncated at
  `PER_FILE_CHARS=30_000`. Tends to clip executed code (~25% of files,
  ~60% of samples lost executed lines in measurements). Cheapest.
- **`smart`** — for each executed file, parse with `ast`, identify every
  function/method whose body contains an executed line, guarantee those
  bodies are kept verbatim, fill the remaining budget
  (`SOURCE_BUDGET_CHARS=400_000`) with the module prefix and non-executed
  siblings in source order. Emits elision markers (`# ... [N lines elided:
  original lines a-b]`) so line numbers in the rendered slice still map
  cleanly to source line numbers.
- **`essential`** — same as `smart` but with no optional fill: only the
  essential ranges are kept.

The test file is *never* truncated by `PER_FILE_CHARS`. Instead, when it
exceeds `TEST_FILE_MAX_CHARS=60_000`, the slicer carves an
`TEST_FILE_PREFIX_CHARS=8_000` prefix + a `TEST_FILE_WINDOW_CHARS=50_000`
window centered on the target test function (located by `^\s*def
<func>\s*\(`).

### 5.3 Eligibility filters

`builder.py` drops samples that aren't useful:
- Tests with no functions/lines recorded (tracer attached but nothing in
  scope).
- Tests where the GT outcome is unknown / `skipped`.
- Tests whose test file can't be located in the snapshot.
- For session-mode (Django/sympy) records, samples where the F2P
  `test_nodeid` can't be resolved to a file in the snapshot (see
  `_test_file_from_f2p`).

---

## 6. Storage layout (today)

```
data/
├── dl4c/                              # dl4c run series
│   ├── traces/
│   │   ├── trace_single_<instance>/
│   │   │   └── <instance>/
│   │   │       ├── trace_output.json.gz
│   │   │       ├── trace_output_pre.json.gz
│   │   │       ├── repo_snapshot/...
│   │   │       ├── repo_snapshot_pre/...
│   │   │       └── snapshot_manifest.json
│   │   └── _swebench_reports/
│   │       └── gold.trace_single_<instance>.json   # swebench report.json
│   ├── samples/                       # benchmark_samples
│   │   └── combined/<sample_id>.json
│   ├── prompts/                       # debug dump of materialized prompts
│   └── eval_results/<model>/responses/*.json + summary.json
└── hf_datasets/                       # Datasets exported via build_hf_datasets.py
    ├── environments/
    ├── benchmark/
    └── traces/
```

`build_hf_datasets.py` exports three companion HF datasets:

- `cwm-benchmarks-dl4c-environments` — ~217 rows, one per
  `(instance_id, side)`. The "environment" row carries instance metadata,
  the eval-script-derived pytest command, FAIL_TO_PASS, etc. This is the
  precursor to what `cwm-benchmarks` itself stores.
- `cwm-benchmarks-dl4c-benchmark` — 435 rows, one per BenchmarkSample
  (prompts + GT).
- `cwm-benchmarks-dl4c-traces` — 435 rows, one per BenchmarkSample,
  carrying the raw trace observables that produced the GT.

---

## 7. What "the protocol" looks like today

Worth spelling this out before refactoring, because what is currently a set
of implicit conventions has to become an explicit contract:

### 7.1 How an environment is prepared (today)

Implicit, mostly inherited from upstream `swebench`:

- The dataset (`SWE-bench/SWE-bench_Verified`) gives us per-instance
  `instance_id`, `repo`, `base_commit`, `patch`, `test_patch`,
  `FAIL_TO_PASS`, `PASS_TO_PASS`, `version`, `problem_statement`.
- `swebench.harness.test_spec.make_test_spec(instance)` derives a
  `TestSpec` with the Docker image references, the full eval shell script
  (apply test_patch → run test command → revert test_patch), the
  per-repo log parser, etc.
- `swebench.harness.docker_build.build_container` builds (or reuses) the
  per-instance image, named `swebench/sweb.eval.x86_64.<inst>:latest`.

We treat all of that as a hard dependency. There is no separate path for a
non-SWE-bench environment.

### 7.2 How that environment is passed to the tracing library (today)

The "library" is invoked from inside `harness/run_*.py`. The integration
points are:

1. A `TestSpec` is built from a dataset row.
2. The harness opens a swebench-built container, copies a `tracers/*.py`
   file into a known path (`conftest.py` for pytest, or `_swebench_*.py`
   + `_trace_wrapper.py` for unittest-based runners), and patches the
   swebench eval script with `export SWEBENCH_<TOOL>_*` env vars.
3. The container's eval script is run end-to-end (swebench's logic,
   unchanged apart from the patches above).
4. The tracer's `atexit`/`pytest_sessionfinish` dumps JSON to a
   well-known path in the container.
5. The harness extracts that JSON file (and, for the trace pass, a
   source snapshot).
6. The harness merges grading outcomes back into the trace JSON.

The contract is therefore: *the tracing library only knows about the
container if you give it a swebench `TestSpec` and one of swebench's
container images*. Everything else (which tracer to use, what env vars,
which output path) is encoded inside `harness/run_<X>.py`.

### 7.3 How the data is stored (today)

- One directory tree per pass: `trace_results/`, `memprof_results/`,
  `cprofile_results/`, `walltime_results/`. No common parent. No
  "instance manifest" file.
- Inside each, `<run_id>/<instance_id>/<tool>_output.json[.gz]` (and an
  optional `_pre` variant). The traced pass additionally stores
  `repo_snapshot/` and `snapshot_manifest.json`.
- The link between passes is implicit: `(instance_id, side)`. Joining
  observables across passes happens in `build_benchmark.py`
  (`update_ground_truth.py`-style cross-pass enrichment).

### 7.4 How multiple tracing strategies are handled (today)

By copy-paste, with a small `run_traced.py`-imported helper set
(`_copy_string_to_container`, `_extract_*_from_container`,
`_is_session_trace_instance`, `_extract_patch_dirs`,
`_extract_test_patch_from_eval_script`). Each `harness/run_<X>.py`:

- Reads a different `tracers/*.py` source file.
- Exports a different set of env vars (`SWEBENCH_<TOOL>_*`).
- Expects a different output file name.
- Knows its own `pytest` vs `unittest` activation.

There is **no shared "tracer spec" object** today. Each strategy is a
self-contained tracer-source-file + harness-script pair.

---

## 8. Where this lines up with `ext-cwm-benchmarks`

`cwm-benchmarks` (see `ext-cwm-benchmarks/README.md` and
`ext-cwm-benchmarks/docs/PIPELINE.md`) takes a different approach: it
treats each benchmark row as a `Datapoint`
(`ext-cwm-benchmarks/src/cwm_benchmarks/schema.py`) with an *opaque*
container image, a `command` that produces parser-readable output in
`/results/`, and a `parser` keyed on `instance_id`. The image is the
contract; what's inside it is the user's problem.

Concretely, the alignment looks like this:

| Concept | cwm-execution-tracer (today) | cwm-benchmarks |
|---|---|---|
| Instance identity | `instance_id` from SWE-bench Verified row | `instance_id` from a manually-written partial JSONL row |
| Repo state | `base_commit` + gold `patch` + optional `test_patch`, all from the dataset row | identical: `base_commit` + `patch` + optional `test_patch` |
| Container | swebench-built `swebench/sweb.eval.x86_64.<inst>:latest`, opaque inputs | arbitrary image declared by the row's `container:` field |
| What runs | swebench-generated eval shell script (apply `test_patch` → run tests → revert), patched by us to set tracer env vars | the row's `command:` string, run by `docker run --rm` |
| What the container produces | tracer-written JSON file in `/testbed/<tool>_output.json[.gz]` | runner output (e.g. JUnit XML) under `/results/` |
| How outputs are interpreted | hard-coded JSON loader in `harness/run_<X>.py` + swebench's grading on test logs | `parsers/<id>.py` returns `list[TestResult]` |
| What "filling a row" means | producing a trace JSON + repo snapshot per instance per pass | producing `base_*` / `augmented_*` / `flipped_tests` / `non_flipped_tests` lists |

The two systems already agree on: instance identity, the base-commit +
patch + (optional) test_patch triple, and the idea of "the container is
the thing that runs". They disagree on: who controls the container
contents (swebench vs the row author), how the container produces output,
and what counts as a "result row" (trace JSON vs filled JSONL row).

That delta is what the refactor will need to bridge — but the design of
the bridge is deliberately out of scope for this doc.

---

## 9. Implicit assumptions / sharp edges to be aware of

These are not bugs, but they shape what a refactor will and won't be able
to keep:

- **The tracer is shipped as a single Python file, copied verbatim into
  the container.** Adding a `pip install` step (let alone an editable
  install) inside the test container is *not* an option today, because
  SWE-bench images vary wildly in Python version (3.5+) and base
  packaging. Any future tracer module has to remain a self-contained
  source file with no third-party imports.
- **The harness assumes swebench's container layout.** `/testbed`,
  `DOCKER_PATCH`, `DOCKER_WORKDIR`, the eval-script generation, the
  per-repo log parser registry — all of these come from `swebench.harness`.
  None of `harness/run_*.py` will work against a non-swebench image
  today.
- **Grading is delegated to swebench** (`get_eval_report` +
  `MAP_REPO_TO_PARSER`), which means "what is a test outcome" is defined
  by swebench's grading rules, not by us. The pre-patch run has to be
  parsed manually because swebench refuses to grade it (see
  `_pre_outcomes_from_log`).
- **The `(instance_id, side)` pair is the universal join key**, but it is
  encoded only in directory names — there is no top-level manifest tying
  one instance's four passes together. Cross-pass enrichment in
  `build_benchmark.py` walks the four trees and joins by string match.
- **The repo snapshot is taken from inside the container after the eval
  script ran**, which means SWE-bench's `git checkout <base_commit>
  <files>` revert of `test_patch` has happened. We work around this by
  re-applying `test_patch` on the snapshot dir after extraction — the
  refactor will need to keep this property (or solve it more cleanly).
- **Session-mode tracing for non-pytest runners is fragile.** Django and
  sympy needed a custom wrapper + test-boundary-detection patch
  (`SWEBENCH_TRACE_SESSION_TEST_DETECT=1`) so a single session can be
  split into per-test records. This logic lives inside
  `injectable_tracer.py` and `patch_eval_script`'s Django/sympy
  branches; it does not exist in the other three tracers (which fall back
  to `unittest.TestCase.run` patching).
- **Tracer output paths and env-var prefixes are per-tracer
  (`SWEBENCH_TRACE_*`, `SWEBENCH_MEM_*`, `SWEBENCH_PROF_*`,
  `SWEBENCH_TIMER_*`).** There is no unified env-var scheme. Likewise,
  each tracer reads its own `<TOOL>_OUTPUT`, `<TOOL>_PATHS`,
  `<TOOL>_MODE`, `<TOOL>_FAIL_TO_PASS` — there is no shared
  configuration object.
- **The benchmark/evaluation half of the project depends on the tracing
  half** (it consumes `trace_output.json` directly), but the tracing half
  does not depend on the benchmark half. That asymmetry is what makes it
  reasonable to split the repo into a library + a benchmark consumer.

---

## 10. Summary of what we want to preserve through the refactor

(Listed here for the next design pass; not committing to a design yet.)

- The four tracing strategies as **single-file, dependency-free Python
  modules**.
- The **one-pass-per-observable** discipline — never mixing two profilers
  in the same run.
- The **same JSON output shapes** for each tracer (so existing analysis
  code, including `benchmark/builder.py` and `scoring.py`, keeps working
  on already-collected data).
- The **`(instance_id, side)` join key** for cross-pass linking, plus the
  repo snapshot capturing the source state the test actually ran
  against.
- A clear separation between **tracer source** (what runs inside the
  container), **environment** (the container image + how it runs tests),
  and **storage** (where results land on the host) — currently muddled
  inside `harness/run_<X>.py`.

The companion refactor doc will lay out how to express each of those as
an explicit contract that is compatible with the `cwm-benchmarks`
`Datapoint` + parser registry model.
