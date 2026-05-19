# swebench-tracing

Anonymized code slice for mining runtime observables from SWE-bench Verified instances,
building benchmark samples, evaluating LLMs on them, and rendering reports.

## What's in here

```
swebench_tracing/
├── tracer/                        # in-container instrumentation (injected per test)
│   └── injectable_tracer.py       # sys.settrace / sys.monitoring tracer:
│                                  #   outcome + exception + line-level time & memory
├── memprof/
│   └── memory_test_profiler.py    # sys.setprofile + tracemalloc.reset_peak per call:
│                                  #   test-level peak + per-method exclusive alloc peak
├── profiler/
│   └── cprofile_test_profiler.py  # cProfile wrapper: per-method exclusive wall time
├── timer/
│   └── test_timer.py              # plain perf_counter timer (no profiler attached):
│                                  #   clean test-level wall time
│
├── harness/                       # Docker-side orchestration (uses swebench harness)
│   ├── run_traced.py              # outcome + line-trace pass (one or two-sided)
│   ├── run_memprof.py             # memory-only pass; --only_f2p restricts pytest to
│   │                              #   FAIL_TO_PASS tests for huge files
│   ├── run_cprofile.py            # method-time pass
│   └── run_walltime.py            # clean walltime pass
│
├── benchmark/
│   ├── builder.py                 # trace JSON + repo snapshot → BenchmarkSample
│   │                              #   (eligibility filters, GT extractors,
│   │                              #    oracle & smart-slice context strategies,
│   │                              #    prompt templates per sub-task)
│   ├── samples.py                 # BenchmarkSample dataclass + on-disk layout
│   └── scoring.py                 # per-sample metrics + cross-sample aggregation
│                                  #   (P/R/F1, log10 linear fit, NDCG@5, Recall@5)
│
└── scripts/                       # CLI drivers + reporting
    ├── run_single.py              # mine one instance
    ├── run_batch_traced.py        # batch trace miner
    ├── run_batch_memprof.py       # batch memprof miner
    ├── run_batch_cprofile.py      # batch cprofile miner
    ├── run_batch_walltime.py      # batch walltime miner
    ├── build_benchmark.py         # traces + snapshots → benchmark samples
    ├── run_evaluation.py          # LLM evaluation runner (OpenAI / Anthropic /
    │                              #   OpenAI-compatible base_url for self-hosted)
    └── build_report.py            # eval results → self-contained HTML report

scripts/
├── update_ground_truth.py         # rewrite ground_truth in benchmark samples from
│                                  #   the freshly-mined memprof/walltime/cprofile
│                                  #   data (no re-eval; just GT refresh)
└── refresh_response_ground_truth.py  # propagate refreshed GT into per-model
                                   #   response files and re-score / regenerate
                                   #   summary.json

tests/                             # unit tests for the tracer + profilers + harness
```

## Data flow

```
SWE-bench Verified
       │
       ▼
┌──────────────────┐
│ Docker container │  one per instance, gold-patched
└──────┬───────────┘
       │
       │  inject one of four passes (pre-patch + post-patch each):
       │    • run_traced     → trace_output.json[.gz]    (outcome, lines)
       │    • run_memprof    → memprof_output.json       (peak, methods)
       │    • run_cprofile   → cprofile_output.json      (method times)
       │    • run_walltime   → walltime_output.json      (test wall time)
       ▼
trace_results/<inst>/  memprof_results/<inst>/  cprofile_results/<inst>/  walltime_results/<inst>/
       │
       ▼
build_benchmark.py  +  update_ground_truth.py
       │                    (cross-pass GT extraction — peak_bytes, wall_ms,
       │                     hot_methods_*, hot_lines_*)
       ▼
benchmark_samples/combined/*.json   (one prompt + GT per (instance, test, side))
       │
       ▼
run_evaluation.py  (per model)
       │
       ▼
eval_results/<model>/responses/*.json + summary.json
       │
       ▼
build_report.py → experiment_report.html
```

## Per-level measurement strategy

Each profiling sub-task is mined in its own pass so attached instrumentation never
inflates the very numbers it measures.

|         | **Test-level**                        | **Method-level**                        | **Line-level**                              |
|---------|---------------------------------------|-----------------------------------------|---------------------------------------------|
| **Time**| `walltime` pass: `perf_counter` with no profiler attached → `tests[<id>].wall_time_s` | `cprofile` pass: cProfile self-time per fully-qualified function name | `traced` pass: delta between consecutive `sys.settrace` line events, charged to the previous line |
| **Memory** | `memprof` pass: `max(peak_traced − start_traced, peak_rss − start_rss, max(per-method inclusive_alloc_peak_max))` — peak Python-heap rise, peak process RSS rise, plus a floor at the largest single per-method peak to catch tests that free setup memory mid-run | `memprof` pass: `max(exclusive_alloc_peak_sum, exclusive_rss_delta_sum)` per method — sum over calls of per-call tracemalloc peak (catches transient allocate-then-free) combined with summed RSS deltas (catches numpy / C-extension buffers) | `traced` pass: per-line tracemalloc and RSS deltas between consecutive line events |

`memprof` calls `tracemalloc.reset_peak()` on every project-frame entry so per-call
exclusive peaks are accurate, and ratchets the test-level peak on every event before
that reset so the test-level high-water mark is preserved.

## Quick start

```bash
pip install -e .                      # or: uv pip install -e .

# 1. Mine one instance (smoke test)
python -m swebench_tracing.scripts.run_single \
    --instance_id pytest-dev__pytest-10356 \
    --trace_level function

# 2. Mine a batch — four separate passes, each independent
python -m swebench_tracing.scripts.run_batch_traced    --run_id trace_run    --workers 4
python -m swebench_tracing.scripts.run_batch_memprof   --run_id memprof_run  --workers 4 --only_f2p
python -m swebench_tracing.scripts.run_batch_cprofile  --run_id cprof_run    --workers 4
python -m swebench_tracing.scripts.run_batch_walltime  --run_id walltime_run --workers 4

# 3. Build benchmark samples from the trace pass
python -m swebench_tracing.scripts.build_benchmark \
    --trace_dir trace_results/trace_run \
    --out benchmark_samples \
    --context_strategy smart

# 4. (Optional) Re-mine GT from the dedicated memprof/cprofile/walltime passes
#    (peak_bytes, wall_ms, hot_methods_*)
python scripts/update_ground_truth.py --samples_dir benchmark_samples

# 5. Evaluate an LLM on the benchmark
python -m swebench_tracing.scripts.run_evaluation \
    --samples_dir benchmark_samples \
    --out_dir eval_results \
    --model gpt-5-mini --workers 8

# 6. (If GT was refreshed after evals) propagate new GT into response files
python scripts/refresh_response_ground_truth.py \
    --root eval_results --samples_dir benchmark_samples

# 7. Build the HTML report
python -m swebench_tracing.scripts.build_report \
    --root eval_results --out experiment_report.html
```

## Tasks the benchmark evaluates

Each combined-task sample asks the model, given a slice of the project's source and
the full test file, to predict — without executing the code — the runtime behavior:

| Sub-task              | What the model predicts                                                          | Metric                                                    |
|-----------------------|----------------------------------------------------------------------------------|-----------------------------------------------------------|
| `outcome`             | `passed` / `failed` (AssertionError) / `error` (other exception); plus the exception class name and a 1-based failure line for non-pass cases | Precision / Recall / F1 on non-pass as positive class; exception class exact-match on non-pass GT |
| `peak_bytes`          | Peak memory the test needs above its entry baseline, in bytes                    | log10 linear fit (slope, bias) + log10 MAE                |
| `wall_ms`             | Total test wall-clock time in milliseconds                                       | log10 linear fit + log10 MAE                              |
| `hot_methods_time`    | Top-20 in-project functions by exclusive wall time                               | NDCG@5 + Recall@5 (of GT top-1)                            |
| `hot_methods_alloc`   | Top-20 in-project functions by exclusive allocation                              | NDCG@5 + Recall@5                                          |
| `hot_lines_time`      | Top-20 `path/file.py:line` strings by wall time                                  | NDCG@5 + Recall@5                                          |
| `hot_lines_alloc`     | Top-20 `path/file.py:line` strings by allocation                                 | NDCG@5 + Recall@5                                          |

All seven sub-tasks are emitted as a single combined JSON prompt + GT per sample.
The model returns a single JSON object with all seven fields and is scored against
each independently.

## Tests

```bash
pytest tests/
```

Notable test files:
- `test_memprof.py` — exercises the test-level peak ratchet that was the v0.2.0 → v0.2.1 fix
- `test_tracer.py` / `test_tracer_features.py` — line + function event handling, gzip output, sysmonitoring backend
- `test_harness.py` — docker harness scaffolding (Docker-less; mocks the swebench harness)

## Dependencies

- `swebench` — provides the Docker harness, dataset loader, and instance specs
- `datasets` — Hugging Face datasets for loading SWE-bench Verified
- `openai`, `anthropic` — LLM clients (`openai` is reused for OpenAI-compatible
  endpoints like Nebius Token Factory via `--base_url`)
- `docker` — container management (the harness drives Docker via the SDK)
