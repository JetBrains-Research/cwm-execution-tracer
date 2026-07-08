# Reproducing the dl4c paper results

Two turn-key scripts that reproduce the published dl4c artifacts from the
HuggingFace datasets:

| Dataset | Role |
|---|---|
| `JetBrains-Research/cwm-benchmarks-dl4c-environments` | input set for tracing (instances × sides) |
| `JetBrains-Research/cwm-benchmarks-dl4c-benchmark` | input for evaluation (prompts + ground truth) |
| `JetBrains-Research/cwm-benchmarks-dl4c-traces` | reference output tracing is compared against |

Both scripts wrap the existing, tested pipeline in `execution_tracer/` and
default to the exact settings that produced the paper artifacts. Run them from
the repository root.

---

## 1. Reproduce the 435 traces — `reproduce_traces.py`

Re-mines runtime traces for the exact instance set behind the benchmark, rebuilds
the 435-row trace table, and compares it against the published `-traces` dataset.

```bash
# Full reproduction (requires Docker — pulls SWE-bench images and runs tests):
uv run python reproduction/reproduce_traces.py

# Smoke test on a single instance:
uv run python reproduction/reproduce_traces.py --max_instances 1

# Re-extract + compare using traces already mined earlier (no Docker):
uv run python reproduction/reproduce_traces.py --skip_trace
```

What it does:

1. Loads the **environments** dataset to recover the unique instance set.
2. Re-mines traces with the paper settings — `trace_level=line`,
   `memory_tracking=both`, dual-sided (pre + post), gold patch — delegating to
   `execution_tracer.scripts.run_batch_traced`. Output goes to
   `data/reproduction/traces/` (the published `data/dl4c/traces` is never touched).
   Mining is idempotent: re-running resumes and skips already-traced instances.
3. Rebuilds the reproduced 435-row trace table (reusing the same per-sample
   extraction that built the published dataset) → `traces_reproduced.jsonl`.
4. Compares against the published `-traces` dataset → `trace_comparison.json`.

Key flags: `--out_dir` (default `data/reproduction`), `--max_workers`,
`--timeout`, `--max_instances`, `--instance_ids`, `--skip_trace`, `--no_compare`.

**Interpreting the comparison.** `outcome` and the set of covered samples should
match the published dataset exactly. Wall time and memory are inherently
run-dependent (they vary with the host machine), so those are reported as
distributions — median log10 ratio and "within 2× / 10×" rates — rather than
exact equality.

**Requirements:** Docker (for step 2 only), plus disk/network to pull SWE-bench
images. The full run pulls ~114 images one at a time and removes each after
tracing.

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
