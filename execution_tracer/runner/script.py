"""Shell-script construction for a tracer-wrapped run.

The script that goes into `docker run -c <script>` for tracing is the
same as cwm-benchmarks' wrapped command — `git apply` the state's patch
(when present), then the user's test command — with one extra block
prepended that activates the tracer (PYTHONPATH/PYTEST_PLUGINS).

Patch-application env vars and the `exit 99` sentinel are inherited from
`cwm_benchmarks.execution.wrap_command` so the docker_runner's
`PatchApplyFailed` detection still fires.
"""

from __future__ import annotations

import re

from cwm_benchmarks.execution import wrap_command
from cwm_benchmarks.schema import StateDatapoint

from execution_tracer.runner.spec import TracerSpec

CONTAINER_BUNDLE_DIR = "/cwm-tracing"
CONTAINER_OUT_DIR = "/cwm-tracing-out"


_DIFF_PATH_RE = re.compile(r"^diff --git a/(\S+) b/\S+", re.MULTILINE)


def extract_patch_dirs(*patches: str | None) -> list[str]:
    """Top-level directories touched by any of the given diffs.

    Used to scope the tracer's instrumentation to the part of the repo
    being modified. A diff line is `diff --git a/<path> b/<path>`; we
    take the first segment of each `<path>`.
    """
    dirs: set[str] = set()
    for patch in patches:
        if not patch:
            continue
        for match in _DIFF_PATH_RE.finditer(patch):
            path = match.group(1)
            top = path.split("/", 1)[0] if "/" in path else path
            if top:
                dirs.add(top)
    return sorted(dirs)


def build_tracer_script(
    datapoint: StateDatapoint,
    *,
    spec: TracerSpec,
    repo_dir: str,
    trace_paths: list[str] | None = None,
) -> str:
    """Return the full `docker run -c` script for one (state, tracer).

    The exports at the top activate the tracer (the bind-mounted bundle
    is at `/cwm-tracing/`; trace JSON lands in `/cwm-tracing-out/`).
    Patch application and the user's command are produced by reusing
    cwm-benchmarks' `wrap_command`: the state's `patch` is `git apply`'d
    first (when present), so the `exit 99` patch-apply sentinel still
    flows through `docker_runner.PatchApplyFailed`.
    """
    body = wrap_command(datapoint.command, has_patch=datapoint.patch is not None)

    output_path_in_container = f"{CONTAINER_OUT_DIR}/{spec.output_filename}"
    env = spec.env_vars(
        output_path_in_container=output_path_in_container,
        repo_dir=repo_dir,
        trace_paths=trace_paths,
    )

    exports = [
        f"export PYTHONPATH={CONTAINER_BUNDLE_DIR}:${{PYTHONPATH:-}}",
        "export PYTEST_PLUGINS=cwm_tracer_plugin",
    ]
    for key, value in env.items():
        exports.append(f"export {key}={_sh_quote(value)}")
    return "; ".join(exports) + "; " + body


_SAFE_RE = re.compile(r"^[A-Za-z0-9_./:,=+-]+$")


def _sh_quote(value: str) -> str:
    """Cheap POSIX-sh quoting good enough for env-var values we control."""
    if _SAFE_RE.match(value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"
