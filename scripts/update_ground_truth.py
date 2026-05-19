"""Re-mine ground_truth fields in benchmark_samples from
the freshly collected memprof_results / walltime_results / cprofile_results data.

For each combined sample (pre + post):
  * wall_ms           ← walltime_results  (tests[nodeid].wall_time_s * 1000)
  * peak_bytes        ← memprof_results   (max(peak_traced-start_traced, peak_rss-start_rss))
  * hot_methods_time  ← cprofile_results     (top-20 functions by exclusive_time_s)
  * hot_methods_alloc ← memprof_results   (top-20 by max(exclusive_alloc_peak_sum,
                                       exclusive_rss_delta_sum))

Also refreshes the matching `metric_args.values_by_subtask` lookups for
hot_methods_time / hot_methods_alloc so NDCG scoring uses the new values.
Leaves hot_lines_* untouched (no new line-level data was mined).

Updates the sample JSON files in place. Records per-sample status to stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


TOP_K = 20

ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = ROOT / "benchmark_samples" / "combined"
MEMPROF_DIR = ROOT / "memprof_results"
WALLTIME_DIR = ROOT / "walltime_results"
CPROF_DIR = ROOT / "cprofile_results"


def _load_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    with path.open() as f:
        return json.load(f)


def _side_filename(side: str, base: str, ext: str) -> str:
    return f"{base}_pre.{ext}" if side == "pre" else f"{base}.{ext}"


def _excl_mem(rec: dict) -> int:
    """Combined per-method memory: max(alloc peak summed, RSS delta summed)."""
    a = int(rec.get("exclusive_alloc_peak_sum", 0) or 0)
    r = int(rec.get("exclusive_rss_delta_sum", 0) or 0)
    return a if a >= r else r


def compute_peak_bytes(mem_test: dict) -> int:
    """Peak headroom needed during the test, in bytes.

    Takes the max of three complementary lower bounds:

      1. `peak_traced - start_traced` — tracemalloc rise above the test's
         entry baseline. Captures Python-heap growth (lists, dicts, ...).
      2. `peak_rss - start_rss` — process-RSS rise above entry. Captures
         large numpy / C-extension buffers that bypass pymalloc.
      3. `max(inclusive_alloc_peak_max)` across project methods — the
         biggest single moment of memory growth seen during any one
         method call.

    (3) catches a subtle case where (1) undercounts: when the test holds
    setup-allocated objects at entry, frees some of them mid-test, then a
    method allocates new memory — the method's transient peak above its
    own entry baseline can exceed the test's "peak above start" delta,
    because absolute memory never re-crosses the pre-freed level. The
    headroom the OS must have free is still the method's peak, not the
    test-relative delta.

    Pre-v0.2.1 traces (no per-method `inclusive_alloc_peak_max`) and
    sessions with no in-project method records degrade gracefully to
    the first two signals.
    """
    peak_traced  = int(mem_test.get("peak_traced_bytes")  or 0)
    start_traced = int(mem_test.get("start_traced_bytes") or 0)
    peak_rss     = int(mem_test.get("peak_rss_bytes")     or 0)
    start_rss    = int(mem_test.get("start_rss_bytes")    or 0)
    funcs = (mem_test.get("functions") or {}).values()
    max_method_peak = max(
        (int(f.get("inclusive_alloc_peak_max") or 0) for f in funcs),
        default=0,
    )
    return max(
        max(0, peak_traced - start_traced),
        max(0, peak_rss    - start_rss),
        max_method_peak,
    )


def hot_methods_time_from_cprof(cp_test: dict) -> tuple[list[str], dict[str, float]]:
    funcs = cp_test.get("functions") or {}
    items = [(name, float(rec.get("exclusive_time_s") or 0.0))
             for name, rec in funcs.items()]
    items.sort(key=lambda x: -x[1])
    ranked = [name for name, v in items if v > 0][:TOP_K]
    lookup = {name: v for name, v in items if v > 0}
    return ranked, lookup


def hot_methods_alloc_from_memprof(mp_test: dict) -> tuple[list[str], dict[str, int]]:
    funcs = mp_test.get("functions") or {}
    items = [(name, _excl_mem(rec)) for name, rec in funcs.items()]
    items.sort(key=lambda x: -x[1])
    ranked = [name for name, v in items if v > 0][:TOP_K]
    lookup = {name: v for name, v in items if v > 0}
    return ranked, lookup


def update_sample(sample_path: Path, *, dry_run: bool = False) -> dict:
    """Return a status dict for one sample file."""
    sample = _load_json(sample_path)
    if sample is None:
        return {"path": str(sample_path), "status": "missing_sample"}

    instance_id = sample["instance_id"]
    test_nodeid = sample["test_nodeid"]
    side = sample.get("metadata", {}).get("side") or sample["sample_id"].rsplit("::", 1)[1]

    mp = _load_json(MEMPROF_DIR / instance_id / _side_filename(side, "memprof_output", "json"))
    wt = _load_json(WALLTIME_DIR / instance_id / _side_filename(side, "walltime_output", "json"))
    cp = _load_json(CPROF_DIR / instance_id / _side_filename(side, "cprofile_output", "json"))

    missing = []
    if mp is None: missing.append("memprof")
    if wt is None: missing.append("walltime")
    if cp is None: missing.append("cprof")
    if missing:
        return {"path": str(sample_path), "status": f"missing_{'+'.join(missing)}"}

    mp_test = (mp.get("tests") or {}).get(test_nodeid)
    wt_test = (wt.get("tests") or {}).get(test_nodeid)
    cp_test = (cp.get("tests") or {}).get(test_nodeid)

    missing = []
    if mp_test is None: missing.append("memprof")
    if wt_test is None: missing.append("walltime")
    if cp_test is None: missing.append("cprof")
    if missing:
        return {
            "path": str(sample_path),
            "status": f"no_test_in_{'+'.join(missing)}",
            "test_nodeid": test_nodeid,
        }

    gt = sample.setdefault("ground_truth", {})
    metric_args = sample.setdefault("metric_args", {})
    vbs = metric_args.setdefault("values_by_subtask", {})

    old_wall_ms = gt.get("wall_ms")
    old_peak_bytes = gt.get("peak_bytes")
    old_hmt = list(gt.get("hot_methods_time") or [])
    old_hma = list(gt.get("hot_methods_alloc") or [])

    new_wall_ms = float(wt_test.get("wall_time_s") or 0.0) * 1000.0
    new_peak_bytes = compute_peak_bytes(mp_test)
    new_hmt, new_hmt_lookup = hot_methods_time_from_cprof(cp_test)
    new_hma, new_hma_lookup = hot_methods_alloc_from_memprof(mp_test)

    gt["wall_ms"] = new_wall_ms
    gt["peak_bytes"] = new_peak_bytes
    gt["hot_methods_time"] = new_hmt
    gt["hot_methods_alloc"] = new_hma

    vbs["hot_methods_time"] = new_hmt_lookup
    vbs["hot_methods_alloc"] = new_hma_lookup

    if not dry_run:
        with sample_path.open("w") as f:
            json.dump(sample, f, indent=2)

    return {
        "path": sample_path.name,
        "status": "updated",
        "test_nodeid": test_nodeid,
        "wall_ms": (old_wall_ms, new_wall_ms),
        "peak_bytes": (old_peak_bytes, new_peak_bytes),
        "hot_methods_time_len": (len(old_hmt), len(new_hmt)),
        "hot_methods_alloc_len": (len(old_hma), len(new_hma)),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples_dir", default=str(BENCH_DIR.parent),
                    help=("Benchmark samples root (defaults to "
                          "benchmark_samples). The script "
                          "looks for combined/*.json under it."))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0,
                    help="Stop after N samples (0 = all).")
    ap.add_argument("--verbose", action="store_true",
                    help="Print one line per sample.")
    args = ap.parse_args()

    bench_dir = Path(args.samples_dir) / "combined"
    if not bench_dir.is_dir():
        print(f"ERROR: {bench_dir} not found", file=sys.stderr)
        return 1
    sample_paths = sorted(bench_dir.glob("*.json"))
    if args.limit:
        sample_paths = sample_paths[:args.limit]
    print(f"Updating GT in {bench_dir} ({len(sample_paths)} samples)")

    status_counts: dict[str, int] = {}
    for p in sample_paths:
        r = update_sample(p, dry_run=args.dry_run)
        s = r["status"]
        status_counts[s] = status_counts.get(s, 0) + 1
        if args.verbose or s != "updated":
            print(json.dumps(r, default=str))

    print(f"\n=== summary ({len(sample_paths)} samples) ===")
    for s, c in sorted(status_counts.items()):
        print(f"  {s}: {c}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
