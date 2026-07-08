"""Reproduce the dl4c trace set (the 435 rows in ``cwm-benchmarks-dl4c-traces``).

This is a single, turn-key entry point that:

  1. Loads ``JetBrains-Research/cwm-benchmarks-dl4c-environments`` to recover the
     exact set of SWE-bench instances that underlie the 435 benchmark samples.
  2. Re-mines traces for those instances with the *same* settings the paper used
     (``trace_level=line``, ``memory_tracking=both``, dual-sided pre+post,
     gold patch), into a *separate* output directory so the published
     ``data/dl4c/traces`` is never mutated.
  3. Extracts a reproduced 435-row trace table (one row per benchmark sample),
     reusing the exact per-sample extraction logic that built the published
     dataset (:mod:`execution_tracer.scripts.build_hf_datasets`).
  4. Compares the reproduced table against the published ``-traces`` dataset and
     writes a comparison report for analysis.

The heavy lifting (image pull, container run, tracer injection, snapshot,
grading, resume) is delegated to the already-tested
:mod:`execution_tracer.scripts.run_batch_traced`. Step 2 needs Docker; steps
1/3/4 do not.

Usage
-----
    # Full reproduction (needs Docker):
    uv run python reproduction/reproduce_traces.py

    # Just re-extract + compare against traces already mined earlier:
    uv run python reproduction/reproduce_traces.py --skip_trace

    # Smoke test one instance end-to-end:
    uv run python reproduction/reproduce_traces.py --max_instances 1

Note on tolerances
------------------
``outcome`` and the set of covered samples are expected to match the published
dataset exactly. Timing (``wall_time_s``) and memory (``peak_rss_bytes`` /
``peak_traced_bytes``) are inherently run-dependent, so the comparison reports
distributions and "within 2x" rates rather than equality.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from statistics import median

# Make the repo root importable when this file is run directly
# (`uv run python reproduction/reproduce_traces.py`): the package is resolved
# from the working tree rather than a site-packages install.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datasets import load_dataset

# Reuse the exact per-sample trace extraction used to build the published set.
from execution_tracer.scripts.build_hf_datasets import (
    _find_trace_file,
    _get_test_data,
    _load_json,
)
from execution_tracer.scripts import run_batch_traced


HUB_ORG = "JetBrains-Research"
ENVIRONMENTS_DS = f"{HUB_ORG}/cwm-benchmarks-dl4c-environments"
BENCHMARK_DS = f"{HUB_ORG}/cwm-benchmarks-dl4c-benchmark"
TRACES_DS = f"{HUB_ORG}/cwm-benchmarks-dl4c-traces"

# Fields the published -traces dataset carries per row (see build_hf_datasets.build_traces).
_GLOBAL_META_KEYS = (
    "tracer_version", "trace_level", "memory_tracking", "backend", "python_version",
)


def _print(*a, **k):
    k.setdefault("flush", True)
    print(*a, **k)


# ---------------------------------------------------------------------------
# Step 1 — recover the instance / sample set
# ---------------------------------------------------------------------------

def load_environment_instances() -> list[str]:
    """Unique instance_ids that make up the published environment set."""
    ds = load_dataset(ENVIRONMENTS_DS, split="train")
    seen: set[str] = set()
    order: list[str] = []
    for row in ds:
        iid = row["instance_id"]
        if iid not in seen:
            seen.add(iid)
            order.append(iid)
    return order


def load_benchmark_index() -> list[dict]:
    """One entry per benchmark sample: sample_id, instance_id, test_nodeid, side."""
    ds = load_dataset(BENCHMARK_DS, split="train")
    return [
        {
            "sample_id": r["sample_id"],
            "instance_id": r["instance_id"],
            "test_nodeid": r["test_nodeid"],
            "side": r["side"],
        }
        for r in ds
    ]


# ---------------------------------------------------------------------------
# Step 2 — re-mine traces (delegated to run_batch_traced)
# ---------------------------------------------------------------------------

def mine_traces(
    trace_output_dir: Path,
    instance_ids: list[str],
    max_workers: int,
    timeout: int,
) -> None:
    """Drive run_batch_traced.main for exactly `instance_ids` with paper settings.

    run_batch_traced.main() is argparse-driven, so we build argv and invoke it.
    It is idempotent: instances already carrying trace_output + repo_snapshot
    are skipped, so re-running resumes cleanly.
    """
    argv = [
        "run_batch_traced",
        "--mode", "all",
        "--dataset_name", "SWE-bench/SWE-bench_Verified",
        "--split", "test",
        "--trace_output_dir", str(trace_output_dir),
        "--trace_level", "line",
        "--memory_tracking", "both",
        "--dual_trace",
        "--compress",
        "--max_workers", str(max_workers),
        "--timeout", str(timeout),
        "--instance_ids", *instance_ids,
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        run_batch_traced.main()
    finally:
        sys.argv = old_argv


# ---------------------------------------------------------------------------
# Step 3 — build the reproduced 435-row trace table
# ---------------------------------------------------------------------------

def build_reproduced_table(
    benchmark_index: list[dict],
    traces_dir: Path,
) -> list[dict]:
    """For every benchmark sample, read the freshly-mined trace file and pull
    the per-test observables — mirroring build_hf_datasets.build_traces."""
    rows: list[dict] = []
    missing = 0
    for entry in benchmark_index:
        iid = entry["instance_id"]
        side = entry["side"]
        test_nodeid = entry["test_nodeid"]

        trace_inst_dir = traces_dir / f"trace_single_{iid}" / iid
        trace_file = (
            _find_trace_file(trace_inst_dir, side) if trace_inst_dir.exists() else None
        )
        manifest: dict = {}
        if trace_inst_dir.exists():
            mp = trace_inst_dir / "snapshot_manifest.json"
            if mp.exists():
                manifest = json.loads(mp.read_text())

        test_data: dict = {}
        global_meta: dict = {}
        if trace_file:
            try:
                trace_data = _load_json(trace_file)
                global_meta = {k: trace_data[k] for k in _GLOBAL_META_KEYS if k in trace_data}
                td = _get_test_data(trace_data, test_nodeid)
                if td:
                    test_data = td
            except Exception as e:  # noqa: BLE001
                _print(f"  WARN: could not load trace for {iid}/{side}: {e}")
                missing += 1
        else:
            missing += 1

        rows.append(
            {
                "sample_id": entry["sample_id"],
                "env_id": f"{iid}::{side}",
                "instance_id": iid,
                "test_nodeid": test_nodeid,
                "side": side,
                "found": bool(trace_file and test_data),
                "tracer_version": global_meta.get("tracer_version", ""),
                "trace_level": global_meta.get("trace_level", ""),
                "memory_tracking": global_meta.get("memory_tracking", ""),
                "backend": global_meta.get("backend", ""),
                "python_version": global_meta.get("python_version", ""),
                "outcome": test_data.get("outcome", ""),
                "wall_time_s": float(test_data.get("wall_time_s", 0.0)),
                "setup_time_s": float(test_data.get("setup_time_s", 0.0)),
                "call_time_s": float(test_data.get("call_time_s", 0.0)),
                "teardown_time_s": float(test_data.get("teardown_time_s", 0.0)),
                "start_rss_bytes": int(test_data.get("start_rss_bytes", 0)),
                "peak_rss_bytes": int(test_data.get("peak_rss_bytes", 0)),
                "start_traced_bytes": int(test_data.get("start_traced_bytes", 0)),
                "peak_traced_bytes": int(test_data.get("peak_traced_bytes", 0)),
                "total_call_events": int(test_data.get("total_call_events", 0)),
                "functions": json.dumps(test_data.get("functions", [])),
                "lines": json.dumps(test_data.get("lines", {})),
                "traced_files": manifest.get("traced_files", []),
                "test_files": manifest.get("test_files", []),
            }
        )

    if missing:
        _print(f"  NOTE: {missing}/{len(benchmark_index)} samples had no reproduced trace")
    return rows


# ---------------------------------------------------------------------------
# Step 4 — compare against the published -traces dataset
# ---------------------------------------------------------------------------

def _log_ratio(repro: float, ref: float) -> float | None:
    """log10(repro/ref); None when either side is non-positive."""
    if repro > 0 and ref > 0:
        return math.log10(repro / ref)
    return None


def compare(reproduced: list[dict], reference: list[dict]) -> dict:
    ref_by_id = {r["sample_id"]: r for r in reference}
    repro_by_id = {r["sample_id"]: r for r in reproduced}

    n_ref = len(ref_by_id)
    n_repro_found = sum(1 for r in reproduced if r["found"])
    common = [sid for sid in ref_by_id if sid in repro_by_id and repro_by_id[sid]["found"]]

    outcome_match = 0
    outcome_total = 0
    numeric: dict[str, list[float]] = {
        "wall_time_s": [], "peak_rss_bytes": [], "peak_traced_bytes": [],
    }
    for sid in common:
        rp = repro_by_id[sid]
        rf = ref_by_id[sid]
        ro, fo = (rf.get("outcome") or ""), (rp.get("outcome") or "")
        if ro:
            outcome_total += 1
            if ro == fo:
                outcome_match += 1
        for field in numeric:
            lr = _log_ratio(float(rp.get(field, 0) or 0), float(rf.get(field, 0) or 0))
            if lr is not None:
                numeric[field].append(lr)

    def _band(vals: list[float]) -> dict:
        if not vals:
            return {"n": 0}
        within_2x = sum(1 for v in vals if abs(v) <= math.log10(2)) / len(vals)
        within_10x = sum(1 for v in vals if abs(v) <= 1.0) / len(vals)
        return {
            "n": len(vals),
            "median_log10_ratio": round(median(vals), 4),
            "mean_abs_log10_ratio": round(sum(abs(v) for v in vals) / len(vals), 4),
            "within_2x": round(within_2x, 4),
            "within_10x": round(within_10x, 4),
        }

    return {
        "reference_rows": n_ref,
        "reproduced_rows_found": n_repro_found,
        "coverage": round(n_repro_found / n_ref, 4) if n_ref else 0.0,
        "compared_rows": len(common),
        "outcome_match_rate": round(outcome_match / outcome_total, 4) if outcome_total else None,
        "outcome_compared": outcome_total,
        "wall_time_s": _band(numeric["wall_time_s"]),
        "peak_rss_bytes": _band(numeric["peak_rss_bytes"]),
        "peak_traced_bytes": _band(numeric["peak_traced_bytes"]),
        "missing_sample_ids": sorted(
            sid for sid in ref_by_id
            if sid not in repro_by_id or not repro_by_id[sid]["found"]
        )[:50],
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--out_dir", default="data/reproduction",
                   help="Output root. Traces go to <out_dir>/traces (kept separate "
                        "from the published data/dl4c/traces).")
    p.add_argument("--max_workers", type=int, default=1,
                   help="Parallel mining workers (passed to run_batch_traced).")
    p.add_argument("--timeout", type=int, default=900, help="Per-instance trace timeout (s).")
    p.add_argument("--max_instances", type=int, default=None,
                   help="Cap the number of instances mined (smoke tests).")
    p.add_argument("--instance_ids", nargs="+", default=None,
                   help="Restrict to these instance ids (default: all from environments).")
    p.add_argument("--skip_trace", action="store_true",
                   help="Skip mining; only extract + compare from <out_dir>/traces.")
    p.add_argument("--no_compare", action="store_true",
                   help="Skip the comparison against the published -traces dataset.")
    args = p.parse_args()

    out_dir = Path(args.out_dir)
    traces_dir = out_dir / "traces"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Step 1
    _print("[1/4] Recovering instance + sample set from the environments dataset …")
    instance_ids = args.instance_ids or load_environment_instances()
    if args.max_instances:
        instance_ids = instance_ids[: args.max_instances]
    _print(f"      {len(instance_ids)} instances to reproduce")

    benchmark_index = load_benchmark_index()
    _print(f"      {len(benchmark_index)} benchmark samples to reconstruct")

    # Step 2
    if args.skip_trace:
        _print("[2/4] --skip_trace set; using traces already in "
               f"{traces_dir}")
    else:
        _print(f"[2/4] Mining traces into {traces_dir} (needs Docker) …")
        traces_dir.mkdir(parents=True, exist_ok=True)
        mine_traces(traces_dir, instance_ids, args.max_workers, args.timeout)

    # Step 3
    _print("[3/4] Building reproduced trace table …")
    reproduced = build_reproduced_table(benchmark_index, traces_dir)
    table_path = out_dir / "traces_reproduced.jsonl"
    with table_path.open("w") as f:
        for row in reproduced:
            f.write(json.dumps(row) + "\n")
    n_found = sum(1 for r in reproduced if r["found"])
    _print(f"      wrote {len(reproduced)} rows ({n_found} with traces) → {table_path}")

    # Step 4
    if args.no_compare:
        _print("[4/4] --no_compare set; skipping comparison")
        return
    _print("[4/4] Comparing against the published -traces dataset …")
    reference = list(load_dataset(TRACES_DS, split="train"))
    report = compare(reproduced, reference)
    report_path = out_dir / "trace_comparison.json"
    report_path.write_text(json.dumps(report, indent=2))

    _print("\n=== Trace reproduction summary ===")
    _print(f"  coverage           : {report['reproduced_rows_found']}/{report['reference_rows']} "
           f"({report['coverage']*100:.1f}%)")
    _print(f"  outcome match      : {report['outcome_match_rate']} "
           f"(over {report['outcome_compared']} rows)")
    for field in ("wall_time_s", "peak_rss_bytes", "peak_traced_bytes"):
        b = report[field]
        if b.get("n"):
            _print(f"  {field:18s}: median log10 ratio {b['median_log10_ratio']:+.3f}, "
                   f"within 2x {b['within_2x']*100:.0f}%, within 10x {b['within_10x']*100:.0f}% "
                   f"(n={b['n']})")
    _print(f"\n  report → {report_path}")


if __name__ == "__main__":
    main()
