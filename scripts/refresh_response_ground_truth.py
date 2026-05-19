"""Refresh each evaluation response file's `ground_truth`, `metric_args`,
and `metrics` from the (now updated) benchmark samples, then regenerate
the per-model `summary.json`.

For every responses/*.json file under the given eval root, look up the
matching benchmark sample by filename (they're 1:1), overwrite the
record's `ground_truth` and `metric_args`, and re-run scoring with the
current `score_combined_task` implementation. After all files for a
model are processed, re-aggregate them into `summary.json` (same shape
as `run_evaluation.py` writes).

Other response-file fields (prediction, raw_response, model,
duration_s, prompt/completion_tokens, error, …) are left untouched.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Make `swebench_tracing` importable when invoked directly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from swebench_tracing.benchmark.scoring import (  # noqa: E402
    aggregate_combined,
    score_combined_task,
)


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BENCH_ROOT = ROOT / "benchmark_samples"
# Mutable: actual lookup dir. Set by `main()` from --samples_dir.
BENCH_DIR = DEFAULT_BENCH_ROOT / "combined"


def _load(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def _rescore(rec: dict) -> dict:
    pred = rec.get("prediction")
    gt = rec.get("ground_truth") or {}
    args = rec.get("metric_args") or {}
    metrics = score_combined_task(
        pred, gt,
        k_list=args.get("k_list"),
        values_by_subtask=args.get("values_by_subtask"),
    )
    metrics["valid_pred"] = 1 if pred is not None else 0
    return metrics


def refresh_file(resp_path: Path, dry_run: bool = False) -> tuple[str, dict | None]:
    resp = _load(resp_path)
    if resp is None:
        return "load_failed", None
    sample = _load(BENCH_DIR / resp_path.name)
    if sample is None:
        return "sample_missing", None

    resp["ground_truth"] = sample.get("ground_truth")
    resp["metric_args"] = sample.get("metric_args")
    resp["metrics"] = _rescore(resp)

    if not dry_run:
        with resp_path.open("w") as f:
            json.dump(resp, f, indent=2)
    return "updated", resp


def aggregate_model(records: list[dict], samples_dir: Path, model: str,
                    base_url: str | None) -> dict:
    by_task: dict[str, list[dict]] = {}
    for r in records:
        by_task.setdefault(r.get("task") or "combined", []).append(r)
    tasks: dict[str, dict] = {}
    for task, recs in by_task.items():
        if task == "combined":
            tasks.update(aggregate_combined(recs))
        else:
            n = len(recs)
            n_valid = sum(1 for r in recs
                          if (r.get("metrics") or {}).get("valid_pred"))
            n_api_error = sum(1 for r in recs if r.get("error"))
            n_parse_failure = max(0, n - n_valid - n_api_error)
            tasks[task] = {
                "n": n,
                "n_valid": n_valid,
                "n_parse_failure": n_parse_failure,
                "n_api_error": n_api_error,
                "parse_failure_rate": (n_parse_failure / n) if n else 0.0,
                "api_error_rate": (n_api_error / n) if n else 0.0,
                "valid_pred_rate": (n_valid / n) if n else 0.0,
            }
    return {
        "model": model,
        "base_url": base_url,
        "samples_dir": str(samples_dir),
        "n_samples_evaluated": len(records),
        "tasks": tasks,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="eval_results",
                    help="Eval results root containing <model>/responses/*.json")
    ap.add_argument("--samples_dir", default="benchmark_samples",
                    help=("Benchmark samples root used both as the lookup "
                          "source (combined/*.json under it) and as the "
                          "string recorded in each model's summary.json."))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = Path(args.root)
    if not root.exists():
        print(f"{root} not found", file=sys.stderr)
        return 1

    samples_dir = Path(args.samples_dir)
    # Point the lookup at the requested dataset. `refresh_file` reads
    # `BENCH_DIR` at call time so reassigning here takes effect.
    global BENCH_DIR
    BENCH_DIR = samples_dir / "combined"
    if not BENCH_DIR.is_dir():
        print(f"ERROR: {BENCH_DIR} not found", file=sys.stderr)
        return 1
    print(f"Refreshing responses under {root} against {BENCH_DIR}")

    grand_total = 0
    for model_dir in sorted(root.iterdir()):
        if not model_dir.is_dir() or model_dir.name == "logs":
            continue
        rdir = model_dir / "responses"
        if not rdir.is_dir():
            continue
        counts: dict[str, int] = {}
        records: list[dict] = []
        for resp_path in sorted(rdir.glob("*.json")):
            s, rec = refresh_file(resp_path, dry_run=args.dry_run)
            counts[s] = counts.get(s, 0) + 1
            if rec is not None:
                records.append(rec)
            grand_total += 1

        # Try to preserve the original base_url from the existing summary.
        existing_summary = _load(model_dir / "summary.json") or {}
        base_url = existing_summary.get("base_url")
        model_name = existing_summary.get("model") or model_dir.name

        summary = aggregate_model(records, samples_dir, model_name, base_url)
        if not args.dry_run:
            (model_dir / "summary.json").write_text(json.dumps(summary, indent=2))

        print(f"{model_dir.name}: {counts}  → summary.json refreshed")

    print(f"\nTotal response files processed: {grand_total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
