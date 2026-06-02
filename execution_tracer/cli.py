"""Typer CLI for cwm-execution-tracer.

Three subcommands:

  cwm-execution-tracer trace
      --in <partial.jsonl> --out-dir <traces/>
      [--tracer <name>] [--sides base,augmented] [--repo-dir /app]
      [--timeout 1800]
      (default: run all tracers per side and merge into trace_output.json;
       --tracer <name> runs a single tracer without merging)

  cwm-execution-tracer adapt-swebench
      --dataset SWE-bench/SWE-bench_Verified [--split test]
      [--instance-ids id1,id2,...] --out <partial.jsonl>

  cwm-execution-tracer build-samples
      --in <filled.jsonl> --traces <traces/> --out-dir <samples/>
      [--outcomes auto|datapoint] [--context-strategy smart|oracle]
      [--sides base,augmented] [--repo-dir /testbed] [--tasks ...]
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable
from pathlib import Path

import typer
from cwm_benchmarks.schema import Datapoint
from pydantic import ValidationError

from execution_tracer.runner import BY_NAME as TRACER_BY_NAME
from execution_tracer.runner import trace_one

logger = logging.getLogger("cwm-execution-tracer")

app = typer.Typer(add_completion=False, no_args_is_help=True)


def _iter_jsonl_rows(path: Path) -> Iterable[tuple[int, dict]]:
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError as exc:
                logger.warning("line %d: invalid JSON (%s); skipping", line_number, exc)
                continue
            if not isinstance(payload, dict):
                logger.warning("line %d: not an object; skipping", line_number)
                continue
            yield line_number, payload


def _parse_sides(value: str) -> tuple[str, ...]:
    parts = tuple(s.strip() for s in value.split(",") if s.strip())
    allowed = {"base", "augmented"}
    invalid = [p for p in parts if p not in allowed]
    if invalid:
        raise typer.BadParameter(
            f"unknown side(s) {invalid!r}; pick from {sorted(allowed)}"
        )
    if not parts:
        raise typer.BadParameter("--sides may not be empty")
    return parts


@app.command()
def trace(
    in_path: Path = typer.Option(..., "--in", help="cwm-benchmarks-style partial/filled JSONL."),
    out_dir: Path = typer.Option(..., "--out-dir", help="Where trace JSONs land (one subdir per instance)."),
    tracer: str | None = typer.Option(
        None,
        "--tracer",
        help=(
            "Run a single tracer without merging "
            f"(one of {sorted(TRACER_BY_NAME)}). "
            "Default: run all tracers per side and merge into trace_output.json."
        ),
    ),
    sides: str = typer.Option("base,augmented", "--sides", help="Comma-separated sides to run."),
    repo_dir: str = typer.Option("/app", "--repo-dir", help="Container path to the repo root (used to scope tracing)."),
    timeout: int = typer.Option(1800, "--timeout", help="Per-side docker run timeout in seconds."),
) -> None:
    """Trace every Datapoint in `--in` and write JSONs into `--out-dir`.

    By default runs every tracer (trace, walltime, memprof, cprofile) per side,
    then merges their outputs into a single enriched `trace_output.json` — the
    only file `build-samples` needs. Pass `--tracer <name>` to run just one
    tracer and skip merging.
    """
    from execution_tracer.traces import merge_trace_outputs

    if tracer is not None:
        if tracer not in TRACER_BY_NAME:
            raise typer.BadParameter(f"unknown tracer {tracer!r}; pick from {sorted(TRACER_BY_NAME)}")
        specs = [TRACER_BY_NAME[tracer]]
        do_merge = False
    else:
        specs = list(TRACER_BY_NAME.values())
        do_merge = True

    selected_sides = _parse_sides(sides)
    out_dir.mkdir(parents=True, exist_ok=True)

    ok = fail = 0
    for line_number, payload in _iter_jsonl_rows(in_path):
        try:
            dp = Datapoint.model_validate(payload)
        except ValidationError as exc:
            logger.warning("line %d: schema invalid; skipping (%s)", line_number, exc)
            fail += 1
            continue

        row_ok = True
        for spec in specs:
            logger.info("tracing instance=%s tracer=%s", dp.instance_id, spec.name)
            result = trace_one(
                dp,
                tracer_spec=spec,
                out_dir=out_dir,
                timeout=timeout,
                sides=selected_sides,
                repo_dir=repo_dir,
            )
            if result.ok:
                logger.info("ok instance=%s tracer=%s", dp.instance_id, spec.name)
            else:
                row_ok = False
                errs = ", ".join(f"{s}={sr.error}" for s, sr in result.sides.items() if sr.error)
                logger.warning("fail instance=%s tracer=%s %s", dp.instance_id, spec.name, errs)

        if do_merge:
            for side in selected_sides:
                side_dir = out_dir / dp.instance_id / side
                try:
                    n = merge_trace_outputs(side_dir)
                    logger.info("merged %s/%s (%d tests)", dp.instance_id, side, n)
                except FileNotFoundError as exc:
                    logger.warning("skip merge %s/%s: %s", dp.instance_id, side, exc)

        if row_ok:
            ok += 1
            logger.info("ok instance=%s", dp.instance_id)
        else:
            fail += 1
            logger.warning("fail instance=%s", dp.instance_id)

    typer.echo(f"done: ok={ok} fail={fail}", err=True)
    raise typer.Exit(code=0 if fail == 0 else 1)


@app.command("adapt-swebench")
def adapt_swebench(
    dataset_name: str = typer.Option(
        "SWE-bench/SWE-bench_Verified",
        "--dataset",
        help="Hugging Face dataset reference.",
    ),
    split: str = typer.Option("test", "--split", help="Dataset split to read."),
    instance_ids: str | None = typer.Option(
        None,
        "--instance-ids",
        help="Comma-separated instance_ids to keep; default: all.",
    ),
    out_path: Path = typer.Option(..., "--out", help="Output cwm-benchmarks-style JSONL path."),
    namespace: str = typer.Option(
        "swebench",
        "--namespace",
        help="Docker namespace for the eval image (\"swebench\" → Hub image; empty → local build).",
    ),
) -> None:
    """Convert a SWE-bench Verified split into a cwm-benchmarks JSONL.

    Requires `pip install 'cwm-execution-tracer[swebench]'`.
    """
    try:
        from execution_tracer.adapters.swebench import adapt_swebench_dataset
    except ImportError as exc:  # pragma: no cover
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    wanted: list[str] | None = None
    if instance_ids:
        wanted = [s.strip() for s in instance_ids.split(",") if s.strip()]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    ns_arg: str | None = namespace if namespace else None
    with out_path.open("w", encoding="utf-8") as handle:
        for dp in adapt_swebench_dataset(
            dataset_name, split=split, instance_ids=wanted, namespace=ns_arg
        ):
            handle.write(dp.model_dump_json() + "\n")
            count += 1
    typer.echo(f"wrote {count} rows to {out_path}", err=True)


# ── build-samples ──────────────────────────────────────────────────────────


def _resolve_provider(name: str, dp: Datapoint):
    """Pick an OutcomeProvider for a single Datapoint.

    `auto` (default) → `FilledDatapointOutcomes` when the row carries
    `*_passed_tests`/`*_failed_tests`. `swebench-log` is reserved for a
    follow-up that persists run logs alongside the trace JSON.
    """
    from execution_tracer.outcomes import FilledDatapointOutcomes

    if name in ("auto", "datapoint"):
        return FilledDatapointOutcomes()
    raise typer.BadParameter(
        f"--outcomes={name!r} is not supported yet; use 'auto' or 'datapoint' "
        "(swebench-log support requires run-log persistence in `trace`)."
    )


def _locate_trace(traces_dir: Path, instance_id: str, side: str) -> Path | None:
    """Find `<traces>/<instance>/<side>/<tracer>_output.json[.gz]`. Returns the
    first match for any tracer (build-samples is tracer-agnostic).
    """
    side_dir = traces_dir / instance_id / side
    if not side_dir.is_dir():
        return None
    for entry in sorted(side_dir.iterdir()):
        if entry.is_file() and (entry.suffix == ".json" or entry.name.endswith(".json.gz")):
            return entry
    return None


def _trace_file_paths(trace: dict) -> set[str]:
    """Collect repo-relative file paths referenced by any test's functions."""
    out: set[str] = set()
    for test in (trace.get("tests") or {}).values():
        for fn in test.get("functions") or []:
            fp = fn.get("file")
            if isinstance(fp, str) and fp:
                out.add(fp)
        # Test files themselves; the builder also wants these in the snapshot.
        for fname in (test.get("lines") or {}).keys():
            if isinstance(fname, str) and fname:
                out.add(fname)
    return out


def _instance_meta_from_datapoint(dp: Datapoint) -> dict:
    """Bridge Datapoint → the dict shape `build_samples_for_trace` expects."""
    f2p = dp.flipped_tests or dp.base_failed_tests or []
    return {
        "instance_id": dp.instance_id,
        "repo": dp.repo,
        "base_commit": dp.base_commit,
        "problem_statement": "",
        "FAIL_TO_PASS": list(f2p),
    }


@app.command("build-samples")
def build_samples(
    in_path: Path = typer.Option(..., "--in", help="Filled cwm-benchmarks-style JSONL."),
    traces_dir: Path = typer.Option(..., "--traces", help="Directory produced by `trace`."),
    out_dir: Path = typer.Option(..., "--out-dir", help="Where benchmark samples land."),
    outcomes: str = typer.Option(
        "auto",
        "--outcomes",
        help="Outcome provider: auto|datapoint (swebench-log not yet supported here).",
    ),
    context_strategy: str = typer.Option(
        "smart",
        "--context-strategy",
        help="Builder context strategy: smart (default) or oracle.",
    ),
    sides: str = typer.Option("base,augmented", "--sides", help="Comma-separated sides."),
    repo_dir: str = typer.Option(
        "/testbed",
        "--repo-dir",
        help="Container path to the repo root, used to cp source files out.",
    ),
    tasks: str | None = typer.Option(
        None,
        "--tasks",
        help="Comma-separated subset of benchmark tasks; default: all known tasks.",
    ),
    timeout: int = typer.Option(
        600, "--timeout", help="Per-side `fetch_sources` docker run timeout."
    ),
) -> None:
    """Assemble benchmark samples from filled Datapoints + trace JSONs.

    For each (datapoint, side):
      1. Pick the trace JSON in `<traces>/<instance>/<side>/`.
      2. Merge per-test outcomes from the chosen provider.
      3. Fetch source files referenced by the trace from the container.
      4. Call `build_samples_for_trace` and write the resulting samples.
    """
    from execution_tracer.benchmark.builder import build_samples_for_trace
    from execution_tracer.benchmark.samples import TASKS, write_sample
    from execution_tracer.outcomes import merge_outcomes_into_trace
    from execution_tracer.sources import fetch_sources, materialize_to_dir

    SIDE_TO_BUILDER = {"base": "pre", "augmented": "post"}

    selected_sides = _parse_sides(sides)
    chosen_tasks: list[str] | None = None
    if tasks is not None:
        chosen_tasks = [t.strip() for t in tasks.split(",") if t.strip()]
        unknown = [t for t in chosen_tasks if t not in TASKS]
        if unknown:
            raise typer.BadParameter(
                f"unknown task(s) {unknown!r}; pick from {TASKS}"
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    ok = fail = total_samples = 0
    per_task: dict[str, int] = {}

    import tempfile

    for line_number, payload in _iter_jsonl_rows(in_path):
        try:
            dp = Datapoint.model_validate(payload)
        except ValidationError as exc:
            logger.warning("line %d: schema invalid; skipping (%s)", line_number, exc)
            fail += 1
            continue

        provider = _resolve_provider(outcomes, dp)
        meta = _instance_meta_from_datapoint(dp)

        with tempfile.TemporaryDirectory(prefix="cwm_snap_") as tmp_root:
            tmp_root_path = Path(tmp_root)
            row_samples = 0
            for side in selected_sides:
                trace_path = _locate_trace(traces_dir, dp.instance_id, side)
                if trace_path is None:
                    logger.info("no trace for %s side=%s; skipping", dp.instance_id, side)
                    continue

                try:
                    side_outcomes = provider.outcomes_for(dp, side)
                except ValueError as exc:
                    logger.warning(
                        "%s side=%s: provider failed: %s; skipping",
                        dp.instance_id, side, exc,
                    )
                    continue

                merge_outcomes_into_trace(trace_path, side_outcomes)

                trace_obj = json.loads(
                    trace_path.read_text(encoding="utf-8")
                ) if trace_path.suffix != ".gz" else None
                if trace_obj is None:
                    import gzip
                    with gzip.open(trace_path, "rt", encoding="utf-8") as handle:
                        trace_obj = json.load(handle)
                paths = _trace_file_paths(trace_obj)

                fetched = fetch_sources(
                    dp, side, paths, repo_dir=repo_dir, timeout=timeout
                )
                snapshot_dir = tmp_root_path / side
                materialize_to_dir(fetched, snapshot_dir)

                samples = build_samples_for_trace(
                    trace_path,
                    snapshot_dir,
                    meta,
                    tasks=chosen_tasks,
                    side=SIDE_TO_BUILDER[side],
                    context_strategy=context_strategy,
                )
                for s in samples:
                    write_sample(s, out_dir)
                    per_task[s.task] = per_task.get(s.task, 0) + 1
                row_samples += len(samples)

        total_samples += row_samples
        if row_samples:
            ok += 1
            logger.info("ok instance=%s samples=%d", dp.instance_id, row_samples)
        else:
            fail += 1
            logger.info("no samples produced for instance=%s", dp.instance_id)

    manifest = {
        "input": str(in_path),
        "traces": str(traces_dir),
        "context_strategy": context_strategy,
        "tasks": per_task,
        "total_samples": total_samples,
        "instances_ok": ok,
        "instances_fail": fail,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))
    typer.echo(
        f"done: ok={ok} fail={fail} total_samples={total_samples}", err=True
    )
    raise typer.Exit(code=0 if total_samples > 0 else 1)


@app.command("merge-traces")
def merge_traces(
    traces_dir: Path = typer.Option(
        ..., "--traces", help="Root traces directory (<traces>/<instance>/<side>/)."
    ),
) -> None:
    """Merge walltime + memprof outputs into each trace_output.json in-place.

    Scans every `<instance>/<side>/` directory under `--traces`, enriches
    `trace_output.json` with per-test tracemalloc fields (from memprof) and a
    clean `wall_time_s` (from walltime), and overwrites the file. Run this once
    after collecting all four tracer passes; `build-samples` then has everything
    it needs for all tasks including `peak_rss` and `hot_methods_alloc`.
    """
    from execution_tracer.traces import merge_trace_outputs

    ok = fail = 0
    for instance_dir in sorted(traces_dir.iterdir()):
        if not instance_dir.is_dir():
            continue
        for side_dir in sorted(instance_dir.iterdir()):
            if not side_dir.is_dir():
                continue
            try:
                n = merge_trace_outputs(side_dir)
                logger.info("merged %s/%s (%d tests)", instance_dir.name, side_dir.name, n)
                ok += 1
            except FileNotFoundError as exc:
                logger.warning("skip %s/%s: %s", instance_dir.name, side_dir.name, exc)
                fail += 1

    typer.echo(f"done: ok={ok} fail={fail}", err=True)
    raise typer.Exit(code=0 if fail == 0 else 1)


@app.command()
def inspect(
    traces_dir: Path = typer.Option(
        ..., "--traces", help="Root traces directory (<traces>/<instance>/<side>/)."
    ),
    out_path: Path = typer.Option(
        None,
        "--out",
        help="Output HTML file (default: <traces>/report.html).",
    ),
    open_browser: bool = typer.Option(
        False, "--open", help="Open the report in a browser when done."
    ),
) -> None:
    """Build a self-contained HTML report for browsing collected traces.

    Walks every `<instance>/<side>/trace_output.json` under `--traces`, embeds
    them into a single HTML file, and writes it to `--out`. The report lets you
    navigate by instance and side, inspect per-test timing/memory/function
    stats, and step through the full call sequence.
    """
    from execution_tracer.inspector import write_report

    if not traces_dir.is_dir():
        raise typer.BadParameter(f"{traces_dir} is not a directory")

    output = out_path or (traces_dir / "report.html")
    n_inst, n_sides, n_tests, warnings = write_report(traces_dir, output)
    for warning in warnings:
        logger.warning(warning)
    if n_inst == 0:
        typer.echo(f"error: no trace_output.json files found under {traces_dir}", err=True)
        raise typer.Exit(code=1)

    typer.echo(
        f"wrote {output} — {n_inst} instance(s), {n_sides} side(s), {n_tests} test(s)",
        err=True,
    )
    if open_browser:
        import webbrowser

        webbrowser.open(output.resolve().as_uri())


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
