"""SWE-bench Verified → cwm-benchmarks Datapoint adapter.

A one-shot conversion: feed a Verified row in, get a `Datapoint` out.
The output JSONL is a first-class cwm-benchmarks artifact — the rest of
the tracer (runner, CLI, outcome providers) treats SWE-bench-origin and
hand-written rows identically.

`swebench` is imported lazily so this module can be referenced from
modules loaded without the `[swebench]` extra; calling any function
here without the extra installed raises a clear error.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from cwm_benchmarks.schema import Datapoint

_SWEBENCH_INSTALL_HINT = (
    "swebench is required for SWE-bench adapter use. "
    "Install with: pip install 'cwm-execution-tracer[swebench]'"
)


def _import_swebench():
    try:
        from swebench.harness import constants as _const
        from swebench.harness.test_spec.test_spec import make_test_spec
    except ImportError as exc:  # pragma: no cover - tested separately via monkeypatch
        raise ImportError(_SWEBENCH_INSTALL_HINT) from exc
    return _const, make_test_spec


def _extract_test_command(eval_script: str, start_marker: str, end_marker: str) -> str:
    """Pull the test invocation out of swebench's `eval_script`.

    swebench frames the test command between literal sentinel lines
    `: '>>>>> Start Test Output'` and `: '>>>>> End Test Output'`. Anything
    before is environment + patch setup; anything after is cleanup. We
    keep the body between markers verbatim — typically one or two lines.
    """
    lines = eval_script.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if start_marker in ln)
        end = next(i for i, ln in enumerate(lines) if i > start and end_marker in ln)
    except StopIteration as exc:
        raise ValueError(
            f"swebench eval_script did not contain expected markers "
            f"({start_marker!r} / {end_marker!r})"
        ) from exc
    body = "\n".join(lines[start + 1 : end]).strip()
    if not body:
        raise ValueError("swebench eval_script: test command body is empty")
    return body


def _instance_image_ref(spec) -> str:
    """Best-effort: pull the canonical eval image ref off a swebench TestSpec."""
    for attr in ("instance_image_key", "instance_image_tag"):
        value = getattr(spec, attr, None)
        if value:
            return value
    raise AttributeError("TestSpec has no instance_image_key / instance_image_tag")


def adapt_swebench_row(row: dict, *, namespace: str | None = "swebench") -> Datapoint:
    """Convert one SWE-bench Verified dataset row into a `Datapoint`.

    The row's `repo`, `base_commit`, `patch`, `test_patch`, and
    `instance_id` are carried through verbatim. `container` is the
    canonical swebench eval image ref. `command` is the body between
    swebench's Start/End Test Output markers — `cd /testbed` is
    *prepended* (the markers' line is inside the script that already
    `cd`s) so cwm-benchmarks' patch-application + run contract works
    unchanged.

    `namespace` controls the image form: with `"swebench"` (default)
    you get the Docker Hub-published ref
    (`swebench/sweb.eval.x86_64.<inst_with_1776>:latest`); pass `None`
    for the local-build form (`sweb.eval.x86_64.<inst>:latest`).

    The outcome list fields are left as `None`; outcomes for swebench
    rows are produced post-run by `outcomes.from_swebench_log` rather
    than baked into the row.
    """
    const, make_test_spec = _import_swebench()
    spec = make_test_spec(row, namespace=namespace)
    test_command = _extract_test_command(
        spec.eval_script, const.START_TEST_OUTPUT, const.END_TEST_OUTPUT
    )
    # SWE-bench eval images ship a `testbed` conda env that the eval
    # script activates before running tests. The body between the
    # Start/End markers assumes that env is active, so we mirror it
    # here when wrapping the command for cwm-benchmarks.
    # The eval container runs commands under `/bin/sh`, where `source`
    # is not a builtin; use POSIX `.` to load conda's profile.
    command = (
        ". /opt/miniconda3/etc/profile.d/conda.sh && "
        "conda activate testbed && "
        "cd /testbed && " + test_command
    )

    return Datapoint(
        instance_id=row["instance_id"],
        repo=row["repo"],
        base_commit=row["base_commit"],
        patch=row["patch"],
        test_patch=row.get("test_patch") or None,
        container=_instance_image_ref(spec),
        command=command,
    )


def adapt_swebench_dataset(
    dataset_name: str = "SWE-bench/SWE-bench_Verified",
    *,
    split: str = "test",
    instance_ids: Iterable[str] | None = None,
    namespace: str | None = "swebench",
) -> Iterator[Datapoint]:
    """Stream `Datapoint`s out of a Hugging Face SWE-bench split.

    `instance_ids` (optional) filters the stream; iteration order
    matches the dataset's natural order. Each `Datapoint` is yielded
    eagerly — the caller writes them line-by-line into a JSONL.
    """
    try:
        from datasets import load_dataset
    except ImportError as exc:
        raise ImportError(_SWEBENCH_INSTALL_HINT) from exc

    wanted: set[str] | None = set(instance_ids) if instance_ids is not None else None
    ds = load_dataset(dataset_name, split=split)
    for row in ds:
        if wanted is not None and row["instance_id"] not in wanted:
            continue
        yield adapt_swebench_row(dict(row), namespace=namespace)
