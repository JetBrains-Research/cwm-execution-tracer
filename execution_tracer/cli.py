"""Typer CLI for cwm-execution-tracer.

Two Phase 1 subcommands:

  cwm-execution-tracer trace
      --in <partial.jsonl> --out-dir <traces/> --tracer <name>
      [--sides base,augmented] [--repo-dir /app] [--timeout 1800]

  cwm-execution-tracer adapt-swebench
      --dataset SWE-bench/SWE-bench_Verified [--split test]
      [--instance-ids id1,id2,...] --out <partial.jsonl>

The `build-samples` subcommand (benchmark assembly) is planned for a
follow-up: it depends on the benchmark/ refactor in §5 of REFACTOR_PLAN.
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
    tracer: str = typer.Option("trace", "--tracer", help=f"Tracer name; one of {sorted(TRACER_BY_NAME)}."),
    sides: str = typer.Option("base,augmented", "--sides", help="Comma-separated sides to run."),
    repo_dir: str = typer.Option("/app", "--repo-dir", help="Container path to the repo root (used to scope tracing)."),
    timeout: int = typer.Option(1800, "--timeout", help="Per-side docker run timeout in seconds."),
) -> None:
    """Trace every Datapoint in `--in` and write JSONs into `--out-dir`."""
    if tracer not in TRACER_BY_NAME:
        raise typer.BadParameter(f"unknown tracer {tracer!r}; pick from {sorted(TRACER_BY_NAME)}")
    spec = TRACER_BY_NAME[tracer]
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
            ok += 1
            logger.info("ok instance=%s", dp.instance_id)
        else:
            fail += 1
            errs = ", ".join(f"{s}={sr.error}" for s, sr in result.sides.items() if sr.error)
            logger.warning("fail instance=%s %s", dp.instance_id, errs)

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
    with out_path.open("w", encoding="utf-8") as handle:
        for dp in adapt_swebench_dataset(dataset_name, split=split, instance_ids=wanted):
            handle.write(dp.model_dump_json() + "\n")
            count += 1
    typer.echo(f"wrote {count} rows to {out_path}", err=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
