"""Reproduce the dl4c model evaluation for a given model.

Single, turn-key entry point that evaluates one model against the published
benchmark (``JetBrains-Research/cwm-benchmarks-dl4c-benchmark``) and writes
results in the same layout the paper used
(``<out_dir>/<model>/responses/*.json`` + ``summary.json``).

The benchmark dataset is self-contained: each row carries the exact
``system_prompt`` / ``user_prompt`` sent to the model, the flattened ground
truth, and the ``values_*`` maps needed for the ranked (hot methods/lines)
metrics. We rebuild the in-memory sample shape the evaluation engine expects
and delegate the model call + parsing + scoring to the already-tested
:mod:`execution_tracer.scripts.run_evaluation`.

Usage
-----
    # Anthropic (ANTHROPIC_API_KEY):
    uv run python reproduction/reproduce_evaluation.py --model claude-sonnet-4-6

    # OpenAI (OPENAI_API_KEY):
    uv run python reproduction/reproduce_evaluation.py --model gpt-5-mini

    # OpenAI-compatible endpoint (e.g. Nebius):
    uv run python reproduction/reproduce_evaluation.py \
        --model 'Qwen/Qwen3-30B-A3B-Instruct-2507' \
        --base_url https://api.studio.nebius.com/v1/ \
        --api_key_env NEBIUS_API_KEY --max_tokens 2048

Provider dispatch (Anthropic vs OpenAI-compatible) is inherited from
run_evaluation.call_model based on the model name / --base_url.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Make the repo root importable when this file is run directly
# (`uv run python reproduction/reproduce_evaluation.py`): the package is resolved
# from the working tree rather than a site-packages install.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datasets import load_dataset

from execution_tracer.scripts.run_evaluation import (
    _is_anthropic,
    aggregate,
    evaluate_one,
)


HUB_ORG = "JetBrains-Research"
BENCHMARK_DS = f"{HUB_ORG}/cwm-benchmarks-dl4c-benchmark"

_HOT_SUBTASKS = (
    "hot_methods_time", "hot_methods_alloc", "hot_lines_time", "hot_lines_alloc",
)

# Headline metric printed per sub-task in the summary (matches run_evaluation).
_HEADLINE = {
    "outcome": "f1",
    "peak_rss": "log10_mae",
    "wall_time": "log10_mae",
    "hot_methods_time": "ndcg_at_5",
    "hot_methods_alloc": "ndcg_at_5",
    "hot_lines_time": "ndcg_at_5",
    "hot_lines_alloc": "ndcg_at_5",
}


def _print(*a, **k):
    k.setdefault("flush", True)
    print(*a, **k)


def _parse_values(raw) -> dict:
    """The values_* columns are JSON strings; decode defensively."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}


def row_to_sample(row: dict) -> dict:
    """Rebuild the sample dict shape run_evaluation.evaluate_one expects from a
    published benchmark row (reversing build_hf_datasets.build_benchmark's flattening)."""
    ground_truth = {
        "outcome": {
            "outcome": row.get("ground_truth_outcome") or None,
            "failure_line": row.get("ground_truth_failure_line"),
            "exception_type": row.get("ground_truth_exception_type") or None,
        },
        "peak_bytes": int(row.get("ground_truth_peak_bytes") or 0),
        "wall_ms": float(row.get("ground_truth_wall_ms") or 0.0),
        "hot_methods_time": list(row.get("ground_truth_hot_methods_time") or []),
        "hot_methods_alloc": list(row.get("ground_truth_hot_methods_alloc") or []),
        "hot_lines_time": list(row.get("ground_truth_hot_lines_time") or []),
        "hot_lines_alloc": list(row.get("ground_truth_hot_lines_alloc") or []),
    }
    values_by_subtask = {
        sub: _parse_values(row.get(f"values_{sub}")) for sub in _HOT_SUBTASKS
    }
    return {
        "sample_id": row["sample_id"],
        "task": row.get("task") or "combined",
        "instance_id": row["instance_id"],
        "test_nodeid": row["test_nodeid"],
        "repo": row.get("repo", ""),
        "base_commit": row.get("base_commit", ""),
        "system_prompt": row["system_prompt"],
        "user_prompt": row["user_prompt"],
        "ground_truth": ground_truth,
        "metric": "combined_task",
        # k_list is carried for parity with the published samples; the combined
        # scorer accepts it but uses the module-level NDCG_K/RECALL_K constants.
        "metric_args": {"k_list": [1, 5, 20], "values_by_subtask": values_by_subtask},
        "metadata": {"side": row.get("side")},
    }


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--model", required=True, help="Model id (the only required parameter).")
    p.add_argument("--out_dir", default="data/reproduction/eval_results",
                   help="Results root; per-model dir created underneath.")
    p.add_argument("--base_url", default=None,
                   help="OpenAI-compatible base URL (Nebius, vLLM, …). Default = OpenAI.")
    p.add_argument("--api_key_env", default=None,
                   help="Env var holding the API key. Defaults to ANTHROPIC_API_KEY "
                        "for claude-*, OPENAI_API_KEY otherwise.")
    p.add_argument("--max_tokens", type=int, default=4096)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--max_samples", type=int, default=None,
                   help="Cap number of samples (smoke tests).")
    p.add_argument("--resume", action="store_true",
                   help="Skip samples that already have a response file.")
    args = p.parse_args()

    key_env = args.api_key_env or (
        "ANTHROPIC_API_KEY" if _is_anthropic(args.model) else "OPENAI_API_KEY"
    )
    api_key = os.environ.get(key_env)
    if not api_key:
        _print(f"ERROR: ${key_env} not set")
        sys.exit(1)

    _print(f"Loading benchmark dataset {BENCHMARK_DS} …")
    ds = load_dataset(BENCHMARK_DS, split="train")
    samples = [row_to_sample(dict(r)) for r in ds]
    if args.max_samples:
        samples = samples[: args.max_samples]
    _print(f"Loaded {len(samples)} samples")

    out_dir = Path(args.out_dir) / args.model.replace("/", "_")
    (out_dir / "responses").mkdir(parents=True, exist_ok=True)

    if args.resume:
        existing = {p.stem for p in (out_dir / "responses").glob("*.json")}
        before = len(samples)
        samples = [s for s in samples if s["sample_id"] not in existing]
        _print(f"Resume: skipping {before - len(samples)} already-done")

    lock = threading.Lock()
    done = [0]

    def worker(s: dict) -> dict:
        rec = evaluate_one(s, args.model, args.base_url, api_key, max_tokens=args.max_tokens)
        (out_dir / "responses" / f"{rec['sample_id']}.json").write_text(
            json.dumps(rec, indent=2)
        )
        with lock:
            done[0] += 1
            if done[0] % 25 == 0 or done[0] == len(samples):
                _print(f"  {done[0]}/{len(samples)} done")
        return rec

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for fut in as_completed(ex.submit(worker, s) for s in samples):
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                _print(f"Worker error: {e}")

    # Re-load every response (including resumed ones) for aggregation.
    all_results: list[dict] = []
    for f in sorted((out_dir / "responses").glob("*.json")):
        try:
            all_results.append(json.loads(f.read_text()))
        except Exception:  # noqa: BLE001
            continue

    agg = aggregate(all_results)
    summary = {
        "model": args.model,
        "base_url": args.base_url,
        "dataset": BENCHMARK_DS,
        "n_samples_evaluated": len(all_results),
        "tasks": agg,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    _print(f"\nWrote summary to {out_dir / 'summary.json'}")
    for task, info in sorted(agg.items()):
        line = (f"  {task:18s} n={info.get('n', 0):4d}  valid={info.get('n_valid', 0):4d}  "
                f"parse_fail={info.get('n_parse_failure', 0):3d}  "
                f"api_err={info.get('n_api_error', 0):3d}")
        hk = _HEADLINE.get(task)
        if hk and info.get(hk) is not None:
            line += f"  {hk}={info[hk]:.3f}"
        _print(line)


if __name__ == "__main__":
    main()
