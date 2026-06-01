"""End-to-end driver: trace one Datapoint, both sides, one tracer."""

from __future__ import annotations

import gzip
import logging
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from cwm_benchmarks.docker_runner import DockerError, RunResult
from cwm_benchmarks.schema import Datapoint

from execution_tracer.bootstrap import PYTEST_PLUGIN, SITECUSTOMIZE
from execution_tracer.runner.docker import run_with_tracer
from execution_tracer.runner.script import (
    build_tracer_script,
    extract_patch_dirs,
)
from execution_tracer.runner.spec import TracerSpec

logger = logging.getLogger(__name__)

Side = Literal["base", "augmented"]


@dataclass
class SideResult:
    side: Side
    run_result: RunResult
    trace_path: Path | None
    error: str | None = None


@dataclass
class TraceResult:
    instance_id: str
    tracer: str
    sides: dict[Side, SideResult] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(sr.error is None for sr in self.sides.values())


def _stage_bundle(spec: TracerSpec, dest: Path) -> None:
    """Copy bootstrap files + the chosen tracer (renamed `tracer.py`) into `dest`."""
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(SITECUSTOMIZE, dest / "sitecustomize.py")
    shutil.copy(PYTEST_PLUGIN, dest / "cwm_tracer_plugin.py")
    shutil.copy(spec.source_file, dest / "tracer.py")


def _collect_trace_artifact(
    *,
    output_dir: Path,
    filename: str,
    dest_dir: Path,
) -> Path | None:
    """Move the tracer's JSON (or `.gz`) out of the side-local output dir.

    Returns the destination path on success, `None` if the tracer
    produced nothing (e.g. the test command failed before any test ran).
    """
    candidates = [output_dir / filename, output_dir / (filename + ".gz")]
    for src in candidates:
        if src.exists():
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = dest_dir / src.name
            shutil.move(str(src), str(target))
            return target
    return None


def trace_one(
    datapoint: Datapoint,
    *,
    tracer_spec: TracerSpec,
    out_dir: Path,
    timeout: int,
    sides: Iterable[Side] = ("base", "augmented"),
    repo_dir: str = "/app",
    trace_paths: list[str] | None = None,
) -> TraceResult:
    """Run `datapoint`'s test command with `tracer_spec` enabled, once per side.

    Trace JSONs are written to `out_dir/<side>/<spec.output_filename>[.gz]`.
    Patches are staged into a tempdir and bind-mounted at the standard
    cwm-benchmarks paths; the tracer bundle is bind-mounted at
    `/cwm-tracing/` and the trace-output dir at `/cwm-tracing-out/`.

    `trace_paths` defaults to directories touched by `patch` /
    `test_patch` (the same heuristic the legacy harness used).
    """
    result = TraceResult(instance_id=datapoint.instance_id, tracer=tracer_spec.name)
    paths = trace_paths if trace_paths is not None else extract_patch_dirs(
        datapoint.patch, datapoint.test_patch
    )

    with tempfile.TemporaryDirectory(prefix="cwm_trace_") as tmp:
        tmp_dir = Path(tmp)
        bundle_dir = tmp_dir / "tracing"
        _stage_bundle(tracer_spec, bundle_dir)

        patch_path = tmp_dir / "patch.diff"
        patch_path.write_text(datapoint.patch, encoding="utf-8")

        test_patch_path: Path | None = None
        if datapoint.test_patch is not None:
            test_patch_path = tmp_dir / "test_patch.diff"
            test_patch_path.write_text(datapoint.test_patch, encoding="utf-8")

        for side in sides:
            side_root = tmp_dir / f"{side}_out"
            side_results = side_root / "results"
            side_trace = side_root / "trace"
            side_results.mkdir(parents=True)
            side_trace.mkdir(parents=True)

            script = build_tracer_script(
                datapoint,
                side=side,
                spec=tracer_spec,
                repo_dir=repo_dir,
                trace_paths=paths,
            )

            try:
                run_result = run_with_tracer(
                    image=datapoint.container,
                    script=script,
                    host_results=side_results,
                    patch_path=patch_path if side == "augmented" else None,
                    test_patch_path=test_patch_path,
                    bundle_dir=bundle_dir,
                    trace_output_dir=side_trace,
                    timeout=timeout,
                )
            except DockerError as exc:
                logger.warning(
                    "trace_one: %s side=%s docker error: %s",
                    datapoint.instance_id, side, exc,
                )
                result.sides[side] = SideResult(
                    side=side,
                    run_result=RunResult(exit_code=-1, stdout=exc.stdout, stderr=exc.stderr),
                    trace_path=None,
                    error=type(exc).__name__,
                )
                continue

            dest_dir = out_dir / datapoint.instance_id / side
            trace_path = _collect_trace_artifact(
                output_dir=side_trace,
                filename=tracer_spec.output_filename,
                dest_dir=dest_dir,
            )
            result.sides[side] = SideResult(
                side=side,
                run_result=run_result,
                trace_path=trace_path,
                error=None if trace_path is not None else "no_trace_output",
            )

    return result


def decompress_trace(path: Path) -> Path:
    """Convenience: if `path` is `.gz`, write the decompressed sibling and return it."""
    if path.suffix != ".gz":
        return path
    target = path.with_suffix("")
    with gzip.open(path, "rb") as src, target.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    return target
