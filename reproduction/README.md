# Reproducing the dl4c paper results

Turn-key scripts that reproduce the published dl4c artifacts from the
HuggingFace datasets:

| Dataset | Role |
|---|---|
| `JetBrains-Research/cwm-benchmarks-dl4c-environments` | input set for tracing (instances × sides) |
| `JetBrains-Research/cwm-benchmarks-dl4c-benchmark` | input for evaluation (prompts + ground truth) |
| `JetBrains-Research/cwm-benchmarks-dl4c-traces` | reference output tracing is compared against |

All scripts wrap the existing, tested pipeline in `execution_tracer/` and
default to the exact settings that produced the paper artifacts. Run them from
the repository root. Script 3 (`predictions_from_traces.py`) scores an extra
tracer run against the published one to measure run-to-run consistency, and its
output drops straight into the model report.

---

## 1. Reproduce the traces — `reproduce_traces.py`

Re-mines runtime traces for the exact instance set behind the benchmark using
**four complementary tracers**, then rebuilds the heavy 435-row trace table and
compares it against the published `-traces` dataset.

**Why four tracers?** The heavy line-level + memory tracer inflates wall time
and per-method timing by ~10–100× (settrace/`sys.monitoring` + tracemalloc
overhead), so it must not be the source of truth for *every* signal. Each
runtime property is measured by the lightest tracer that can capture it, each
into its own subdir under `--out_dir`:

| Tracer | Subdir | Measures | Batch script |
|---|---|---|---|
| `walltime` | `walltime/` | clean test-level wall time (no overhead) | `run_batch_walltime` |
| `cprofile` | `cprofile/` | method-level time | `run_batch_cprofile` |
| `memprof` | `memprof/` | function-level peak memory (tracemalloc) | `run_batch_memprof` |
| `heavy` | `traces/` | line-level + memory (hot-line reference) | `run_batch_traced` |

```bash
# All four tracers. Point --out_dir at your existing heavy run so it is
# recognized and skipped (never re-mined):
uv run python reproduction/reproduce_traces.py --out_dir data/reproduction_server

# Only the three light tracers — never touches the heavy pass at all:
uv run python reproduction/reproduce_traces.py \
    --out_dir data/reproduction_server --tracers walltime cprofile memprof

# Parallelize mining across processes with disjoint, resume-safe shards,
# then build the heavy table + comparison once:
for i in 0 1 2 3; do
  uv run python reproduction/reproduce_traces.py \
      --out_dir data/reproduction_server --tracers walltime cprofile memprof \
      --shard $i/4 &
done; wait
uv run python reproduction/reproduce_traces.py --out_dir data/reproduction_server --skip_trace

# Smoke test across all tracers on a single instance:
uv run python reproduction/reproduce_traces.py --max_instances 1

# Re-extract + compare the heavy table from traces already mined (no Docker):
uv run python reproduction/reproduce_traces.py --skip_trace
```

**Parallelism.** Two independent levers: `--max_workers N` runs N container
workers *within* one process; `--shard I/N` restricts a process to instance
shard I of N. Launch N invocations with `--shard 0/N … (N-1)/N` to spread mining
across processes — shards are disjoint and every tracer resumes, so concurrent
runs never repeat work. Under `--shard`, the global table/comparison (steps 3–4)
is skipped; run one `--skip_trace` pass after all shards finish to build it.
Always parallelize by **instance shard** (not by launching the same instances in
two processes): SWE-bench names containers `sweb.eval.<instance>.<run_id>`, so
two processes mining the same instance collide on that name.

**`409 Conflict — container name already in use`.** A previous pass was
interrupted and left a container behind — often still **running**, since a
killed client doesn't stop its container — and SWE-bench's `build_container`
won't reuse or replace it. Mining force-removes leftover `sweb.eval.<owned
instance>.*` containers (running or not) automatically before each run (disable
with `--no-reap_stale`); this is safe because it only touches this invocation's
own instances and runs before any of its containers start. To clear one by hand:
`docker rm -f sweb.eval.<instance>.<tracer>` (e.g. `…astropy__astropy-13398.cprofile`).

**`404 ImageNotFound` during startup (`list_images`).** SWE-bench's
`list_images` inspects each image one-by-one and races with a concurrent shard
removing an image (upstream warns "don't use this in multi-threaded context"),
aborting the whole light-tracer pass. `reproduce_traces.py` installs a
race-free replacement on import (single low-level `api.images()` call, no
per-image inspect), so parallel runs no longer hit this. The heavy pass runs as
a subprocess where such a race would fail only the affected instance, not the
whole run.

What it does:

1. Loads the **environments** dataset to recover the unique instance set (114).
2. Mines the selected tracers (default: all four) into their subdirs under
   `--out_dir` (the published `data/dl4c/traces` is never touched). **Every
   tracer is idempotent** — it skips instances it has already produced output
   for. In particular the heavy pass skips any instance already carrying
   `trace_output.*` + `repo_snapshot/` under `<out_dir>/traces`, so **a
   completed heavy run is never re-mined** (it reports "0 to process" and pulls
   no images). Use `--tracers` to run a subset.
3. Rebuilds the reproduced 435-row **heavy** trace table → `traces_reproduced.jsonl`.
4. Compares the heavy table against the published `-traces` dataset →
   `trace_comparison.json`. (Steps 3–4 are heavy-specific and are skipped if no
   heavy traces are present.)

Key flags: `--out_dir` (default `data/reproduction`), `--tracers` (default all
four), `--shard I/N` (parallel mining), `--max_workers`, `--timeout`,
`--max_instances`, `--instance_ids`, `--skip_trace`, `--no_compare`.

**Interpreting the comparison.** `outcome` and the set of covered samples should
match the published dataset exactly. Wall time and memory are inherently
run-dependent (they vary with the host machine), so those are reported as
distributions — median log10 ratio and "within 2× / 10×" rates — rather than
exact equality.

**Requirements:** Docker (for mining only), plus disk/network to pull SWE-bench
images. Each selected light tracer pulls ~114 images one at a time; the heavy
pass pulls only for instances not already mined.

---

## 2. Reproduce a model's evaluation — `reproduce_evaluation.py`

Evaluates one model against the published benchmark and writes results in the
same layout as `data/dl4c/eval_results/<model>/` (`responses/*.json` +
`summary.json`). The **model is the only required parameter**.

```bash
# Anthropic (needs ANTHROPIC_API_KEY):
uv run python reproduction/reproduce_evaluation.py --model claude-sonnet-4-6

# OpenAI (needs OPENAI_API_KEY):
uv run python reproduction/reproduce_evaluation.py --model gpt-5-mini

# Any OpenAI-compatible endpoint (e.g. Nebius; needs the named key env):
uv run python reproduction/reproduce_evaluation.py \
    --model 'Qwen/Qwen3-30B-A3B-Instruct-2507' \
    --base_url https://api.studio.nebius.com/v1/ \
    --api_key_env NEBIUS_API_KEY --max_tokens 2048
```

What it does:

1. Loads the **benchmark** dataset (435 self-contained prompt + ground-truth rows).
2. Reconstructs each row into the in-memory sample shape the evaluation engine
   expects and delegates the model call → parse → score to
   `execution_tracer.scripts.run_evaluation`.
3. Writes one JSON per sample under `<out_dir>/<model>/responses/` and an
   aggregate `<out_dir>/<model>/summary.json` (per-subtask P/R/F1, log10 fit +
   MAE, NDCG@5, Recall@5 — the paper's metric set).

Key flags: `--out_dir` (default `data/reproduction/eval_results`), `--base_url`,
`--api_key_env`, `--max_tokens` (default 4096; bump for reasoning models),
`--workers`, `--resume` (skip already-answered samples), `--max_samples` (smoke
tests). Provider dispatch (Anthropic vs OpenAI-compatible) is chosen from the
model name / `--base_url`.

**Requirements:** an API key for the chosen provider (see `--api_key_env`
defaults: `ANTHROPIC_API_KEY` for `claude-*`, `OPENAI_API_KEY` otherwise). No
Docker needed.

---

## 3. Score a 4-tracer reproduction run as a "model" — `predictions_from_traces.py`

Turns the measurements from a reproduction run (script 1, `--run_dir` holding
the four tracer subdirs) into model-style predictions and scores them against
the published benchmark. The result quantifies **run-to-run consistency**: a
perfectly deterministic tracer scores ~1.0 everywhere; the gap is measurement
noise between runs.

```bash
# Score the server reproduction run, 8 processes:
uv run python reproduction/predictions_from_traces.py \
    --run_dir data/reproduction_server --processes 8

# Smoke test:
uv run python reproduction/predictions_from_traces.py \
    --run_dir data/reproduction_server --max_samples 10
```

What it does:

1. Loads the reference from the **benchmark** dataset's stored `ground_truth_*`
   (+ the per-name `values_by_subtask` tables the ranked metrics score against).
   This is the *merged-original* run — the same thing the models are scored
   against.
2. For each sample, builds the prediction by **merging four reproduction tracer
   runs** for the same `(instance_id, side)` and extracting with
   `builder.gt_combined`: `wall_time_s`←walltime, per-function
   `exclusive_time_s`←cprofile (drives `wall_ms` + `hot_methods_time`),
   `peak_traced_bytes`←memprof (drives `peak_rss`), per-function
   `exclusive_alloc_bytes`←memprof (drives `hot_methods_alloc`), and the heavy
   trace's line-level `lines` (drives `hot_lines_*`). The merge is exactly the
   published pipeline's `merge_trace_outputs`, applied per-test. A missing
   auxiliary tracer falls back to the heavy value and is counted under
   `tracer_enrichment` in the summary.
3. Writes the same layout as script 2 — `<out_dir>/<run_name>/responses/*.json`
   + `summary.json` — plus a compact `predictions.jsonl` that puts each
   prediction next to its reference (and lists which tracers merged).

> **Why merge four tracers, and why score against the stored `ground_truth_*`?**
> The heavy line-level + memory tracer inflates wall time and per-method timing
> by ~10–100× (settrace/`sys.monitoring` + tracemalloc overhead). The published
> benchmark was built by *merging* four passes (clean walltime, cProfile method
> time, tracemalloc memory, heavy line-level), so its `wall_ms` is
> sub-millisecond — cProfile scale, not the heavy tracer's seconds. Scoring the
> **raw heavy** trace against it gives a meaningless ~10× error (`log10 MAE`
> ≈ 1.0–1.2), even though `compare_trace.py` shows the runs agree closely.
> Building the prediction from the same 4-tracer merge makes it apples-to-apples
> (both sides are the merged result). Until you mine the three light tracers,
> `tracer_enrichment` shows them at `0/435` and the wall/peak/method numbers stay
> inflated — that's the signal to run script 1 first.

Because the output is byte-compatible with the model eval layout, you can drop
it straight into the HTML report **alongside the models** (the script prints
this command on exit):

```bash
uv run python -m execution_tracer.scripts.build_report \
    --root data/dl4c/eval_results data/reproduction/eval_results \
    --labels models tracer_repro \
    --out docs/experiment_report.html
```

The tracer run shows up as its own row (display name "tracer rerun (local/
server)") in every table and the pred-vs-GT scatter plots — the scatter is
exactly the run-to-run agreement view for time and memory.

Key flags: `--run_dir` (required; the reproduction root with `traces/ walltime/
cprofile/ memprof/`), `--processes` (parallel scoring workers, default 1),
`--out_dir` (default `data/reproduction/eval_results`), `--run_name` (default
`tracer_<run_dir name>`), `--max_samples` (smoke tests).

**Requirements:** none beyond the trace files on disk — no Docker, no API key.
