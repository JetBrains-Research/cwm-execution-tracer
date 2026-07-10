"""Reproduce the dl4c trace set with FOUR complementary tracers.

A single heavy line-level + memory tracer inflates wall time and per-method
timing by ~10-100x (settrace/sys.monitoring + tracemalloc overhead), so using it
as the source of truth for *every* signal is wrong. Each runtime property is
best measured by the lightest tracer that can capture it. This entry point mines
all four, each into its own subdirectory under ``--out_dir``:

  * ``walltime`` — clean test-level wall time, no tracer overhead
                   (:mod:`execution_tracer.scripts.run_batch_walltime`)
  * ``cprofile`` — method-level time via cProfile
                   (:mod:`execution_tracer.scripts.run_batch_cprofile`)
  * ``memprof``  — function-level peak memory via tracemalloc
                   (:mod:`execution_tracer.scripts.run_batch_memprof`)
  * ``heavy``    — line-level + memory, the reference run used for hot-line
                   ranking (:mod:`execution_tracer.scripts.run_batch_traced`)

Then, for the heavy run only, it:

  * Extracts a reproduced 435-row trace table (one row per benchmark sample),
    reusing the exact per-sample extraction that built the published dataset
    (:mod:`execution_tracer.scripts.build_hf_datasets`).
  * Compares that table against the published ``-traces`` dataset.

Every tracer is **idempotent / resumable**: each skips instances it has already
produced output for, so re-running never repeats finished work. In particular,
the heavy tracer skips any instance that already has ``trace_output.*`` +
``repo_snapshot/`` under ``<out_dir>/traces`` — so if you have already run it,
running this script again will NOT re-mine it. To skip the heavy pass entirely,
pass ``--tracers walltime cprofile memprof``.

The heavy lifting (image pull, container run, tracer injection, snapshot,
grading, resume) is delegated to the already-tested batch scripts. Mining needs
Docker; extraction/comparison does not.

Usage
-----
    # All four tracers (heavy resumes / is skipped if already mined):
    uv run python reproduction/reproduce_traces.py --out_dir data/reproduction_server

    # Only the three light tracers (never touches the heavy pass):
    uv run python reproduction/reproduce_traces.py \
        --out_dir data/reproduction_server --tracers walltime cprofile memprof

    # Parallelize mining across 4 processes (disjoint, resume-safe shards),
    # then build the heavy table + comparison once:
    for i in 0 1 2 3; do
        uv run python reproduction/reproduce_traces.py \
            --out_dir data/reproduction_server --tracers walltime cprofile memprof \
            --shard $i/4 &
    done; wait
    uv run python reproduction/reproduce_traces.py \
        --out_dir data/reproduction_server --skip_trace

    # Just re-extract + compare the heavy table (no Docker):
    uv run python reproduction/reproduce_traces.py --skip_trace

    # Smoke test one instance across all tracers:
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
import subprocess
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
from execution_tracer.scripts import (
    run_batch_traced,
    run_batch_walltime,
    run_batch_cprofile,
    run_batch_memprof,
)


def _install_racefree_list_images() -> None:
    """Replace swebench's ``list_images`` with a concurrency-safe variant.

    Upstream ``list_images`` does ``client.images.list(all=True)``, which lists
    image IDs and then calls ``inspect_image`` on each. Under parallel mining
    another process can remove an image between the list and the inspect,
    raising ``404 ImageNotFound`` — and because the light tracers call this at
    STARTUP (before the per-instance loop), it aborts the entire pass. Upstream
    even warns "don't use this in multi-threaded context".

    The low-level ``client.api.images(all=True)`` returns ``RepoTags`` in a
    single call with no follow-up inspect, so it cannot race. We patch the name
    both at its source and in each already-imported in-process harness module
    (the three light tracers run in-process; heavy runs as a subprocess and is
    per-instance isolated, so a race there fails only one instance).
    """
    def _safe(client):
        return {
            tag
            for img in client.api.images(all=True)
            for tag in (img.get("RepoTags") or [])
            if tag and tag != "<none>:<none>"
        }

    try:
        import swebench.harness.docker_utils as _du
        _du.list_images = _safe
    except Exception:  # noqa: BLE001 — best effort; fall back to upstream
        pass
    for modname in (
        "execution_tracer.legacy_swebench_harness.run_walltime",
        "execution_tracer.legacy_swebench_harness.run_cprofile",
        "execution_tracer.legacy_swebench_harness.run_memprof",
        "execution_tracer.legacy_swebench_harness.run_traced",
    ):
        mod = sys.modules.get(modname)
        if mod is not None and hasattr(mod, "list_images"):
            mod.list_images = _safe


_install_racefree_list_images()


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


def _reap_stale_containers(instance_ids: list[str]) -> int:
    """Force-remove leftover SWE-bench eval containers for owned instances.

    SWE-bench names eval containers ``sweb.eval.<instance_id>.<run_id>`` (every
    tracer embeds the instance id: heavy is ``…​.trace_single_<iid>``, the light
    three are ``…​.<tracer>``). If a pass is interrupted (kill / OOM / crash) the
    container is left behind — often still **running**, since a killed client
    doesn't stop its container — and the next attempt fails to re-create the
    name with a ``409 Conflict``.

    We ``docker rm -f`` every container whose name starts with
    ``sweb.eval.<owned_id>.``, running or not: the name is deterministic and any
    pre-existing one will block creation. This is safe because it only touches
    instances THIS invocation owns, and it runs *before* any container of ours
    is created — so with disjoint ``--shard`` instances a matching running
    container can only be an orphan from a killed run, never a live peer shard.
    (Do not run overlapping, non-sharded invocations over the same instances;
    they would fight over these names regardless.)
    """
    owned = tuple(f"sweb.eval.{iid}." for iid in instance_ids)
    try:
        res = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as e:  # noqa: BLE001 — docker missing / daemon down
        _print(f"      (skipping container reap: {e})")
        return 0
    if res.returncode != 0:
        return 0
    names = [n.strip() for n in res.stdout.splitlines()
             if n.strip().startswith(owned)]
    for name in names:
        subprocess.run(["docker", "rm", "-f", name],
                       capture_output=True, text=True, timeout=60)
    if names:
        _print(f"      reaped {len(names)} leftover container(s) for owned "
               f"instances (incl. running orphans)")
    return len(names)


def _parse_shard(spec: str) -> tuple[int, int]:
    """Parse an 'I/N' shard spec into (i, n) with 0 <= i < n."""
    try:
        i_str, n_str = spec.split("/", 1)
        i, n = int(i_str), int(n_str)
    except (ValueError, AttributeError):
        raise SystemExit(f"--shard must look like 'I/N' (got {spec!r})")
    if n < 1 or not (0 <= i < n):
        raise SystemExit(f"--shard I/N needs 0 <= I < N and N >= 1 (got {spec!r})")
    return i, n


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
# Step 2 — re-mine traces with four tracers (delegated to the batch scripts)
# ---------------------------------------------------------------------------

# Ordered lightest → heaviest. Each name maps to (subdir under out_dir, one-line
# description). The heavy pass keeps the "traces" subdir so its layout matches
# the published data/dl4c/traces and the downstream extraction (steps 3/4).
TRACERS: dict[str, tuple[str, str]] = {
    "walltime": ("walltime", "clean test-level wall time (no tracer overhead)"),
    "cprofile": ("cprofile", "cProfile method-level time"),
    "memprof":  ("memprof",  "function-level peak memory (tracemalloc)"),
    "heavy":    ("traces",   "line-level + memory (the heavy reference run)"),
}
TRACER_NAMES = list(TRACERS)


def _invoke(module, argv: list[str]) -> None:
    """Run a batch script's argparse ``main()`` with a synthesized argv.

    The batch scripts are argparse-driven, so we swap sys.argv the same way the
    rest of this file drives sub-tools. Each script is idempotent — it skips
    instances whose output already exists — so this resumes cleanly.
    """
    old_argv = sys.argv
    sys.argv = argv
    try:
        module.main()
    finally:
        sys.argv = old_argv


def mine_walltime(out_dir: Path, ids: list[str], workers: int, timeout: int) -> None:
    _invoke(run_batch_walltime, [
        "run_batch_walltime",
        "--run_id", TRACERS["walltime"][0],
        "--walltime_output_dir", str(out_dir),
        "--dataset_name", "SWE-bench/SWE-bench_Verified", "--split", "test",
        "--workers", str(workers), "--timeout", str(timeout),
        "--instance_ids", *ids,
    ])


def mine_cprofile(out_dir: Path, ids: list[str], workers: int, timeout: int) -> None:
    _invoke(run_batch_cprofile, [
        "run_batch_cprofile",
        "--run_id", TRACERS["cprofile"][0],
        "--profile_output_dir", str(out_dir),
        "--dataset_name", "SWE-bench/SWE-bench_Verified", "--split", "test",
        "--workers", str(workers), "--timeout", str(timeout),
        "--instance_ids", *ids,
    ])


def mine_memprof(out_dir: Path, ids: list[str], workers: int, timeout: int) -> None:
    _invoke(run_batch_memprof, [
        "run_batch_memprof",
        "--run_id", TRACERS["memprof"][0],
        "--memprof_output_dir", str(out_dir),
        "--dataset_name", "SWE-bench/SWE-bench_Verified", "--split", "test",
        "--workers", str(workers), "--timeout", str(timeout),
        "--instance_ids", *ids,
    ])


def mine_heavy(out_dir: Path, ids: list[str], workers: int, timeout: int) -> None:
    """The heavy line-level + memory pass — same paper settings as before.

    Idempotent via run_batch_traced.get_traced_instances: any instance already
    carrying trace_output.* + repo_snapshot/ under <out_dir>/traces is skipped,
    so a completed heavy run is never re-mined.
    """
    _invoke(run_batch_traced, [
        "run_batch_traced",
        "--mode", "all",
        "--dataset_name", "SWE-bench/SWE-bench_Verified", "--split", "test",
        "--trace_output_dir", str(out_dir / TRACERS["heavy"][0]),
        "--trace_level", "line", "--memory_tracking", "both",
        "--dual_trace", "--compress",
        "--max_workers", str(workers), "--timeout", str(timeout),
        "--instance_ids", *ids,
    ])


_MINERS = {
    "walltime": mine_walltime,
    "cprofile": mine_cprofile,
    "memprof": mine_memprof,
    "heavy": mine_heavy,
}


def _heavy_already_traced(out_dir: Path, ids: list[str]) -> int:
    """How many of `ids` the heavy pass has already produced (and will skip)."""
    done = run_batch_traced.get_traced_instances(str(out_dir / TRACERS["heavy"][0]))
    return sum(1 for i in ids if i in done)


def mine_selected(
    out_dir: Path, tracers: list[str], instance_ids: list[str],
    max_workers: int, timeout: int,
) -> None:
    """Run each selected tracer in turn (lightest first)."""
    for name in tracers:
        subdir, desc = TRACERS[name]
        _print(f"    → [{name}] {desc}")
        if name == "heavy":
            n_done = _heavy_already_traced(out_dir, instance_ids)
            _print(f"       {n_done}/{len(instance_ids)} already mined under "
                   f"{out_dir / subdir} — those are skipped (no re-trace)")
        _MINERS[name](out_dir, instance_ids, max_workers, timeout)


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
                   help="Output root. Each tracer writes its own subdir "
                        "(<out_dir>/{walltime,cprofile,memprof,traces}), all kept "
                        "separate from the published data/dl4c/traces. Point this "
                        "at wherever your existing heavy run lives (e.g. "
                        "data/reproduction_server) so it is recognized and skipped.")
    p.add_argument("--tracers", nargs="+", choices=TRACER_NAMES, default=TRACER_NAMES,
                   help="Which tracers to mine (default: all four). Use "
                        "'--tracers walltime cprofile memprof' to skip the heavy "
                        "pass entirely.")
    p.add_argument("--max_workers", type=int, default=1,
                   help="Parallel container workers WITHIN this process (passed "
                        "to each batch tracer).")
    p.add_argument("--shard", default=None, metavar="I/N",
                   help="Process only instance shard I of N (0-based), e.g. "
                        "'0/4'. Launch N copies with 0/N…(N-1)/N to parallelize "
                        "mining across processes; shards are disjoint and every "
                        "tracer resumes, so concurrent runs never repeat work.")
    p.add_argument("--reap_stale", action=argparse.BooleanOptionalAction, default=True,
                   help="Before mining, force-remove leftover SWE-bench containers "
                        "(sweb.eval.<owned-instance>.*) from interrupted runs — "
                        "including still-running orphans — which otherwise cause "
                        "'409 container name already in use'. Only touches instances "
                        "this invocation owns and runs before any of ours start, so "
                        "it is safe under --shard (disjoint instances).")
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
    traces_dir = out_dir / TRACERS["heavy"][0]
    out_dir.mkdir(parents=True, exist_ok=True)

    # Step 1
    _print("[1/4] Recovering instance + sample set from the environments dataset …")
    instance_ids = args.instance_ids or load_environment_instances()
    if args.max_instances:
        instance_ids = instance_ids[: args.max_instances]
    if args.shard:
        shard_i, shard_n = _parse_shard(args.shard)
        instance_ids = instance_ids[shard_i::shard_n]
        _print(f"      shard {shard_i}/{shard_n}: this process handles "
               f"{len(instance_ids)} of the instances")
    _print(f"      {len(instance_ids)} instances to reproduce")

    benchmark_index = load_benchmark_index()
    _print(f"      {len(benchmark_index)} benchmark samples to reconstruct")

    # Step 2
    if args.skip_trace:
        _print(f"[2/4] --skip_trace set; using traces already under {out_dir}")
    else:
        if args.reap_stale:
            _reap_stale_containers(instance_ids)
        _print(f"[2/4] Mining {len(args.tracers)} tracer(s) into {out_dir} "
               f"(needs Docker): {', '.join(args.tracers)}")
        mine_selected(out_dir, args.tracers, instance_ids,
                      args.max_workers, args.timeout)

    # When sharding, steps 3/4 are a GLOBAL post-process over all instances —
    # running them per shard would race on traces_reproduced.jsonl and each see
    # only its subset. Mine here; build the table + comparison once afterwards
    # with a single `--skip_trace` pass.
    if args.shard and not args.skip_trace:
        _print(f"[3/4] --shard set; skipping the global table + comparison. "
               f"After all shards finish, run once:\n"
               f"      uv run python reproduction/reproduce_traces.py "
               f"--out_dir {args.out_dir} --skip_trace")
        return

    # Steps 3/4 describe the HEAVY run specifically (the published -traces
    # dataset is heavy line-level data). Skip them when there is no heavy run
    # to read — e.g. '--tracers walltime cprofile memprof' with no prior heavy
    # traces on disk.
    if not traces_dir.exists():
        _print(f"[3/4] No heavy traces under {traces_dir}; skipping the "
               f"heavy trace table + comparison (light tracers mined above).")
        return

    # Step 3
    _print("[3/4] Building reproduced heavy trace table …")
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
