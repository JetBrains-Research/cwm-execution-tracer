from cwm_benchmarks.schema import StateDatapoint

from execution_tracer.runner.script import (
    CONTAINER_BUNDLE_DIR,
    CONTAINER_OUT_DIR,
    build_tracer_script,
    extract_patch_dirs,
)
from execution_tracer.runner.spec import TRACE

_AUG_PATCH = "diff --git a/src/foo.py b/src/foo.py\n--- a/src/foo.py\n+++ b/src/foo.py\n@@\n-1\n+2\n"


def _make_datapoint(**overrides) -> StateDatapoint:
    payload = {
        "instance_id": "demo__abcd",
        "repo": "demo/demo",
        "base_commit": "0" * 40,
        "patch": None,
        "container": "demo:latest",
        "command": "/app/.venv/bin/pytest -q",
    }
    payload.update(overrides)
    return StateDatapoint.model_validate(payload)


def test_extract_patch_dirs_top_levels() -> None:
    patch = (
        "diff --git a/src/foo.py b/src/foo.py\n"
        "diff --git a/tests/test_foo.py b/tests/test_foo.py\n"
        "diff --git a/README.md b/README.md\n"
    )
    assert extract_patch_dirs(patch) == ["README.md", "src", "tests"]


def test_extract_patch_dirs_handles_multiple_patches_and_none() -> None:
    patch_a = "diff --git a/src/a.py b/src/a.py\n"
    patch_b = "diff --git a/lib/b.py b/lib/b.py\n"
    assert extract_patch_dirs(patch_a, patch_b, None) == ["lib", "src"]


def test_build_tracer_script_base_applies_no_patch() -> None:
    dp = _make_datapoint(patch=None)
    script = build_tracer_script(dp, spec=TRACE, repo_dir="/app")
    # tracer activation exports come first
    assert script.index("export PYTHONPATH=") < script.index("/app/.venv/bin/pytest")
    assert f"export PYTHONPATH={CONTAINER_BUNDLE_DIR}:" in script
    assert "export PYTEST_PLUGINS=cwm_tracer_plugin" in script
    assert f"export SWEBENCH_TRACE_OUTPUT={CONTAINER_OUT_DIR}/trace_output.json" in script
    assert "export SWEBENCH_TRACE_MODE=pytest" in script
    assert "export SWEBENCH_REPO_DIR=/app" in script
    # base state carries no patch -> no apply line
    assert "/work/patch.diff" not in script
    # user command still present at end
    assert script.endswith("/app/.venv/bin/pytest -q")


def test_build_tracer_script_augmented_applies_patch_before_command() -> None:
    dp = _make_datapoint(patch=_AUG_PATCH)
    script = build_tracer_script(dp, spec=TRACE, repo_dir="/app")
    # the state's patch is git-applied before the user command runs
    i_patch = script.index("/work/patch.diff")
    i_cmd = script.index("/app/.venv/bin/pytest")
    assert i_patch < i_cmd


def test_build_tracer_script_writes_patch_dirs_into_paths_env() -> None:
    dp = _make_datapoint()
    script = build_tracer_script(
        dp, spec=TRACE, repo_dir="/app", trace_paths=["src", "tests"]
    )
    assert "export SWEBENCH_TRACE_PATHS=src,tests" in script
