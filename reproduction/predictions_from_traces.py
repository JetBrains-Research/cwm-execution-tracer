"""Turn an *additional 4-tracer run* into model-style predictions.

This is the bridge between :mod:`reproduce_traces` (which re-mines runtime
traces with four complementary tracers into ``<run_dir>/{walltime,cprofile,
memprof,traces}``) and the regular evaluation metrics. Instead of asking a
language model to *predict* runtime behavior, we read what the reproduction run
actually *measured* and dress those measurements up in the exact shape a model
response would produce. Scoring them with the standard scorer then quantifies
**run-to-run consistency** of the tracer with the paper's metric set:

  * outcome          → precision / recall / F1
  * peak_rss         → log10 MAE (memory)
  * wall_time        → log10 MAE (time)
  * hot_methods_*    → NDCG@5 / Recall@5  (top-20 hottest methods)
  * hot_lines_*      → NDCG@5 / Recall@5  (top-20 hottest lines)

Predictions are computed from FOUR tracer runs, merged
-----------------------------------------------------
No single tracer measures every signal well: the heavy line-level + memory pass
inflates wall time and per-method timing by ~10-100x (settrace/sys.monitoring +
tracemalloc overhead). The published benchmark was therefore built by *merging*
four passes into one enriched trace, and each prediction here reproduces that
merge in memory before extracting (via :func:`builder.gt_combined`):

  * ``wall_time_s`` per test          ← walltime  (clean, no profiler)
  * ``exclusive_time_s`` per function ← cprofile  (drives wall_ms + hot_methods_time)
  * ``peak_traced_bytes`` per test    ← memprof   (drives peak_rss)
  * ``exclusive_alloc_bytes`` per fn  ← memprof   (drives hot_methods_alloc)
  * ``lines`` (line-level events)     ← heavy     (drives hot_lines_*)

The merge is exactly ``execution_tracer.traces.merge_trace_outputs`` (which the
main pipeline used before the native-benchmark code was dropped), lifted to
operate per-test and read the four tracer output trees. A missing auxiliary
tracer is skipped — that signal falls back to the heavy value and the sample is
counted as under-enriched in the summary.

Reference = the published benchmark ground truth
-------------------------------------------------
The reference side (ground truth + the per-name ``values_by_subtask`` tables the
ranked metrics score against) is the HF benchmark dataset's stored
``ground_truth_*`` — which is itself the *merged* original run. Because BOTH
sides are now the merged 4-tracer result, the comparison is apples-to-apples.
(Scoring the raw heavy trace against this reference was the ~10x error we saw
earlier: heavy wall time is seconds, the merged/cProfile reference is
sub-millisecond.)

Output layout mirrors ``reproduce_evaluation.py`` so ``build_report`` and any
tool that reads ``<model>/summary.json`` + ``<model>/responses/*.json`` works
unchanged.

Usage
-----
    # Server reproduction run (root holding traces/ walltime/ cprofile/ memprof/):
    uv run python reproduction/predictions_from_traces.py \
        --run_dir data/reproduction_server --processes 8

    # Smoke test:
    uv run python reproduction/predictions_from_traces.py \
        --run_dir data/reproduction_server --max_samples 10

No Docker and no API key required — this reads trace files already on disk.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

# Make the repo root and this reproduction/ dir importable when run directly.
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))

from datasets import load_dataset

from reproduce_evaluation import row_to_sample, _HEADLINE

# The identical extractors + trace-file locators that built the published set.
from execution_tracer.benchmark.builder import gt_combined, TOP_K
from execution_tracer.scripts.build_hf_datasets import (
    _find_trace_file,
    _get_test_data,
    _load_json,
)
from execution_tracer.scripts.run_evaluation import aggregate, score_one


HUB_ORG = "JetBrains-Research"
BENCHMARK_DS = f"{HUB_ORG}/cwm-benchmarks-dl4c-benchmark"

# Per-tracer subdir under the run root (matches reproduce_traces.TRACERS).
HEAVY_SUBDIR = "traces"
LIGHT_TRACERS = {
    "walltime": ("walltime", "walltime_output"),
    "cprofile": ("cprofile", "cprofile_output"),
    "memprof":  ("memprof",  "memprof_output"),
}


def _print(*a, **k):
    k.setdefault("flush", True)
    print(*a, **k)


# ---------------------------------------------------------------------------
# Trace loading — one per-test record per tracer, from the four output trees
# ---------------------------------------------------------------------------

def _find_light(d: Path, stem: str, side: str) -> Path | None:
    suffix = "_pre" if side == "pre" else ""
    for ext in (".json.gz", ".json"):
        p = d / f"{stem}{suffix}{ext}"
        if p.exists():
            return p
    return None


def _load_heavy_test(run_dir: Path, iid: str, side: str, nodeid: str) -> dict | None:
    inst_dir = run_dir / HEAVY_SUBDIR / f"trace_single_{iid}" / iid
    if not inst_dir.is_dir():
        return None
    f = _find_trace_file(inst_dir, side)
    if not f:
        return None
    try:
        return _get_test_data(_load_json(f), nodeid)
    except Exception:  # noqa: BLE001
        return None


def _load_light_test(run_dir: Path, subdir: str, stem: str,
                     iid: str, side: str, nodeid: str) -> dict | None:
    inst_dir = run_dir / subdir / iid
    if not inst_dir.is_dir():
        return None
    f = _find_light(inst_dir, stem, side)
    if not f:
        return None
    try:
        return _get_test_data(_load_json(f), nodeid)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Merge — per-test analogue of execution_tracer.traces.merge_trace_outputs
# ---------------------------------------------------------------------------

def merge_test_record(heavy: dict, walltime: dict | None,
                      cprofile: dict | None, memprof: dict | None) -> dict:
    """Enrich the heavy per-test record in place with the light tracers'
    cleaner measurements, mirroring the published merge exactly.

    Only fields present in an auxiliary tracer are overwritten; a missing
    tracer leaves the heavy value untouched.
    """
    t = heavy  # loaded fresh per sample, safe to mutate

    # walltime → clean per-test wall_time_s (no profiler overhead).
    if walltime and walltime.get("wall_time_s") is not None:
        t["wall_time_s"] = walltime["wall_time_s"]

    # cprofile → per-function exclusive_time_s (setprofile: far lower overhead
    # than settrace). Drives both wall_ms (Σ exclusive) and hot_methods_time.
    if cprofile:
        cp_funcs = cprofile.get("functions") or {}
        for f in t.get("functions") or []:
            fn = f.get("func")
            if fn and fn in cp_funcs and cp_funcs[fn].get("exclusive_time_s") is not None:
                f["exclusive_time_s"] = cp_funcs[fn]["exclusive_time_s"]

    # memprof → test-level tracemalloc baseline/peak + per-function alloc.
    if memprof:
        for field in ("start_traced_bytes", "peak_traced_bytes"):
            if memprof.get(field) is not None:
                t[field] = memprof[field]
        mp_funcs = memprof.get("functions") or {}
        for f in t.get("functions") or []:
            fn = f.get("func")
            if fn and fn in mp_funcs:
                f["exclusive_alloc_bytes"] = mp_funcs[fn].get("exclusive_alloc_peak_sum") or 0

    return t


def build_prediction(run_dir: Path, iid: str, side: str, nodeid: str) -> tuple[dict | None, dict]:
    """Merge the four reproduction tracers for one sample and extract the
    combined-task prediction. Returns (prediction | None, presence), where
    `presence` flags which tracers contributed (heavy is the required base)."""
    heavy = _load_heavy_test(run_dir, iid, side, nodeid)
    presence = {"heavy": heavy is not None,
                "walltime": False, "cprofile": False, "memprof": False}
    if heavy is None:
        return None, presence

    wt = _load_light_test(run_dir, *LIGHT_TRACERS["walltime"], iid, side, nodeid)
    cp = _load_light_test(run_dir, *LIGHT_TRACERS["cprofile"], iid, side, nodeid)
    mp = _load_light_test(run_dir, *LIGHT_TRACERS["memprof"], iid, side, nodeid)
    presence.update(walltime=wt is not None, cprofile=cp is not None, memprof=mp is not None)

    merged = merge_test_record(heavy, wt, cp, mp)
    try:
        return gt_combined(merged), presence
    except Exception:  # noqa: BLE001
        return None, presence


# ---------------------------------------------------------------------------
# Per-sample scoring worker (top-level so ProcessPoolExecutor can pickle it)
# ---------------------------------------------------------------------------

def _compact_prediction(rec: dict) -> dict:
    """One line for predictions.jsonl — prediction (reproduction) next to the
    reference (published) for the scalar fields, plus which tracers merged."""
    p = rec.get("prediction") or {}
    g = rec.get("ground_truth") or {}
    po = p.get("outcome") or {}
    go = g.get("outcome") or {}
    return {
        "sample_id": rec["sample_id"],
        "instance_id": rec["instance_id"],
        "test_nodeid": rec["test_nodeid"],
        "side": rec["side"],
        "covered": rec["error"] is None,
        "tracers": rec.get("_presence"),
        "outcome_pred": po.get("outcome"),
        "outcome_ref": go.get("outcome"),
        "wall_ms_pred": p.get("wall_ms"),
        "wall_ms_ref": g.get("wall_ms"),
        "peak_bytes_pred": p.get("peak_bytes"),
        "peak_bytes_ref": g.get("peak_bytes"),
        "hot_methods_time": p.get("hot_methods_time") or [],
        "hot_methods_alloc": p.get("hot_methods_alloc") or [],
        "hot_lines_time": p.get("hot_lines_time") or [],
        "hot_lines_alloc": p.get("hot_lines_alloc") or [],
    }


# Module-level config the worker reads (set once in main before dispatch so it
# need not be pickled per task with every payload).
_WORKER: dict = {}


def _init_worker(run_dir: str, responses_dir: str, run_name: str) -> None:
    _WORKER["run_dir"] = Path(run_dir)
    _WORKER["responses_dir"] = Path(responses_dir)
    _WORKER["run_name"] = run_name


def _score_sample(entry: dict) -> dict:
    """Build + score one sample, write its response file, return a lean record."""
    run_dir: Path = _WORKER["run_dir"]
    pred, presence = build_prediction(
        run_dir, entry["instance_id"], entry["side"], entry["test_nodeid"])
    covered = pred is not None

    sample = {
        "metric": "combined_task",
        "ground_truth": entry["ground_truth"],
        "metric_args": {"k_list": [1, 5, 20],
                        "values_by_subtask": entry["values_by_subtask"]},
    }
    metrics = score_one(sample, pred)

    rec = {
        "sample_id": entry["sample_id"],
        "task": "combined",
        "instance_id": entry["instance_id"],
        "test_nodeid": entry["test_nodeid"],
        "side": entry["side"],
        "model": _WORKER["run_name"],
        "error": None if covered else "missing_reproduced_trace",
        "prediction": pred,
        "ground_truth": entry["ground_truth"],
        "metric": "combined_task",
        "metric_args": sample["metric_args"],
        "metrics": metrics,
        "_presence": presence,
    }
    (_WORKER["responses_dir"] / f"{entry['sample_id']}.json").write_text(
        json.dumps({k: v for k, v in rec.items() if k != "_presence"}, indent=2)
    )
    # Lean record returned to the parent for aggregation (drops the big
    # ground_truth / prediction payloads; keeps what aggregate/summary need).
    return {
        "sample_id": entry["sample_id"],
        "task": "combined",
        "side": entry["side"],
        "error": rec["error"],
        "metrics": metrics,
        "presence": presence,
        "compact": _compact_prediction(rec),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def load_reference_entries(max_samples: int | None) -> list[dict]:
    """Lean per-sample reference entries from the published benchmark dataset:
    ids + merged-original ground truth + values_by_subtask (no prompts, so the
    payloads pickle cheaply to worker processes)."""
    ds = load_dataset(BENCHMARK_DS, split="train")
    entries = []
    for row in ds:
        s = row_to_sample(dict(row))
        entries.append({
            "sample_id": s["sample_id"],
            "instance_id": s["instance_id"],
            "test_nodeid": s["test_nodeid"],
            "side": (s.get("metadata") or {}).get("side"),
            "ground_truth": s["ground_truth"],
            "values_by_subtask": s["metric_args"]["values_by_subtask"],
        })
    return entries[:max_samples] if max_samples else entries


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--run_dir", required=True, type=Path,
                   help="Reproduction run root containing the four tracer "
                        "subdirs (traces/ walltime/ cprofile/ memprof/), e.g. "
                        "data/reproduction_server.")
    p.add_argument("--out_dir", default="data/reproduction/eval_results",
                   help="Results root; a per-run dir is created underneath "
                        "(same layout as reproduce_evaluation).")
    p.add_argument("--run_name", default=None,
                   help="Name for this pseudo-model's result dir. Default: "
                        "'tracer_<run_dir name>'.")
    p.add_argument("--processes", type=int, default=1,
                   help="Worker processes for scoring (default 1). Each sample "
                        "is independent, so this scales near-linearly.")
    p.add_argument("--max_samples", type=int, default=None,
                   help="Cap number of samples (smoke tests).")
    args = p.parse_args()

    run_dir: Path = args.run_dir
    if not run_dir.exists():
        _print(f"ERROR: run_dir does not exist: {run_dir}")
        sys.exit(1)
    if not (run_dir / HEAVY_SUBDIR).is_dir():
        _print(f"ERROR: no heavy traces under {run_dir / HEAVY_SUBDIR}; "
               f"run reproduce_traces.py first (the heavy pass is the base).")
        sys.exit(1)

    run_name = args.run_name or f"tracer_{run_dir.resolve().name}"
    procs = max(1, args.processes)

    _print(f"Loading benchmark reference (merged-original GT) from {BENCHMARK_DS} …")
    entries = load_reference_entries(args.max_samples)
    _print(f"Loaded {len(entries)} samples")
    _print(f"Predictions merged from 4 tracers under {run_dir}")
    _print(f"  {', '.join([HEAVY_SUBDIR] + [v[0] for v in LIGHT_TRACERS.values()])}")
    _print(f"Scoring with {procs} process(es); hot lists use top-{TOP_K}.\n")

    out_dir = Path(args.out_dir) / run_name
    responses_dir = out_dir / "responses"
    responses_dir.mkdir(parents=True, exist_ok=True)

    _init_worker(str(run_dir), str(responses_dir), run_name)

    results: list[dict] = []
    if procs == 1:
        for i, e in enumerate(entries, 1):
            results.append(_score_sample(e))
            if i % 50 == 0 or i == len(entries):
                _print(f"  {i}/{len(entries)} scored")
    else:
        with ProcessPoolExecutor(
            max_workers=procs,
            initializer=_init_worker,
            initargs=(str(run_dir), str(responses_dir), run_name),
        ) as ex:
            futs = [ex.submit(_score_sample, e) for e in entries]
            for i, fut in enumerate(as_completed(futs), 1):
                results.append(fut.result())
                if i % 50 == 0 or i == len(entries):
                    _print(f"  {i}/{len(entries)} scored")

    # Coverage + enrichment stats.
    n_covered = sum(1 for r in results if r["error"] is None)
    enrich = {name: sum(1 for r in results if r["presence"].get(name))
              for name in ("heavy", "walltime", "cprofile", "memprof")}

    # Compact, inspectable predictions view (deterministic order).
    results.sort(key=lambda r: r["sample_id"])
    pred_path = out_dir / "predictions.jsonl"
    with pred_path.open("w") as f:
        for r in results:
            f.write(json.dumps(r["compact"]) + "\n")

    agg = aggregate(results)
    summary = {
        "run_name": run_name,
        "run_dir": str(run_dir),
        "dataset": BENCHMARK_DS,
        "note": ("Predictions merge four reproduction tracer runs (walltime, "
                 "cprofile, memprof, heavy) the same way the published benchmark "
                 "was built; ground truth is the published merged-original run. "
                 "Scores measure run-to-run consistency, not model skill."),
        "n_samples": len(results),
        "n_covered": n_covered,
        "coverage": round(n_covered / len(results), 4) if results else 0.0,
        "tracer_enrichment": {k: f"{v}/{len(results)}" for k, v in enrich.items()},
        "top_k_hot": TOP_K,
        "tasks": agg,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))

    _print(f"\nWrote {len(results)} records → {responses_dir}")
    _print(f"Predictions   → {pred_path}")
    _print(f"Summary       → {out_dir / 'summary.json'}")
    _print(f"\n=== Run-to-run consistency ({run_name}) ===")
    _print(f"  coverage: {n_covered}/{len(results)} "
           f"({summary['coverage'] * 100:.1f}%)")
    _print("  tracer enrichment: "
           + ", ".join(f"{k}={v}" for k, v in summary["tracer_enrichment"].items()))
    for task, info in sorted(agg.items()):
        line = (f"  {task:18s} n={info.get('n', 0):4d}  "
                f"valid={info.get('n_valid', 0):4d}  "
                f"missing={info.get('n_api_error', 0):3d}")
        hk = _HEADLINE.get(task)
        if hk and info.get(hk) is not None:
            line += f"  {hk}={info[hk]:.3f}"
        _print(line)

    _print("\nTo view alongside the models in the HTML report:")
    _print("  uv run python -m execution_tracer.scripts.build_report \\")
    _print(f"      --root data/dl4c/eval_results {args.out_dir} \\")
    _print("      --labels models tracer_repro \\")
    _print("      --out docs/experiment_report.html")


if __name__ == "__main__":
    main()
