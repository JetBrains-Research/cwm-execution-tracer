# cwm-execution-tracer — refactor plan

This is the companion to [`CURRENT_DESIGN.md`](CURRENT_DESIGN.md). It
describes how `cwm-execution-tracer` should be refactored so that the
tracing library runs on top of the environments that
[`cwm-benchmarks`](../../cwm_benchmarks) already prepares — **without
dropping support** for the existing SWE-bench Verified workflow.

The goal is to **unify the runner around a single contract**: today
the tracer drives a swebench harness end-to-end; after the refactor it
consumes a `cwm-benchmarks` `Datapoint` row (image + patches + command)
and attaches tracing to that two-state run, *and* SWE-bench Verified
rows feed into the same pipeline via a thin adapter.

The four single-file, dependency-free tracers (`tracers/*.py`) are
preserved verbatim. Everything around them gets thinner.

---

## 1. What the contract becomes

Today (SWE-bench Verified):

```
dataset row ─► swebench.harness.make_test_spec ─► eval_script
                                                  + tracer injection
                                                  + run + grade + extract
```

After refactor (unified):

```
                                  ┌─ cwm-benchmarks JSONL row ───────────────┐
                                  │  (Datapoint as-is)                       │
                                  │                                          │
SWE-bench Verified dataset row ───┴─► swebench → Datapoint adapter ──────────┴─►
                                                                              │
                            unified Datapoint stream                          │
                                            │                                 │
                                            ▼                                 │
                              docker run <image> <wrapped command>            │
                                  (base, then augmented)                      │
                                            │                                 │
                                            ├─► tracer auto-activates,        │
                                            │   writes JSON to bind-mounted   │
                                            │   output dir                    │
                                            │                                 │
                                            └─► outcomes:                     │
                                                  cwm-benchmarks rows:  read  │
                                                    from filled Datapoint     │
                                                  swebench rows:  call        │
                                                    swebench.get_eval_report  │
                                                    on the captured log       │
```

The tracer becomes a side-effect of running the same `command` that
`cwm-benchmarks build` would run — same image, same `test_patch` /
`patch` semantics, same workdir. The differences vs `cwm-benchmarks
build` are:

1. An additional read-only bind-mount supplying tracer source.
2. A handful of `export` lines prepended to the script telling the
   tracer what to do and where to drop its JSON.
3. An additional bind-mount for the trace output directory.

That's the whole contract for **execution**. SWE-bench Verified rows
satisfy the same contract once they pass through a small adapter
(§4.4) that converts a Verified row into a `Datapoint`:

- `container` ← `swebench/sweb.eval.x86_64.<instance>:latest`
- `command` ← the test-invocation lines extracted from
  `make_test_spec(row).eval_script` (the `git apply` / revert
  wrappers are stripped — cwm-benchmarks' runner handles patches
  uniformly).
- `patch`, `test_patch`, `instance_id`, `repo`, `base_commit` ← copied
  verbatim from the dataset row.

No SWE-bench-specific code path exists in the runner. Whatever
divergence remains lives in a **separate** outcome-provider abstraction
(§5.1) so that SWE-bench's grading (`get_eval_report` on raw test
logs) can be invoked side-by-side with the cwm-benchmarks "read
outcomes from the filled JSONL" path.

---

## 2. Target module layout

```
src/cwm_execution_tracer/
├── pyproject.toml                  # name: cwm-execution-tracer
│                                   # required deps: docker, pydantic, cwm-benchmarks
│                                   # optional dep group [swebench]: swebench>=3
├── execution_tracer/
│   ├── tracers/                    # UNCHANGED tracer source files
│   │   ├── injectable_tracer.py
│   │   ├── memory_test_profiler.py
│   │   ├── cprofile_test_profiler.py
│   │   └── test_timer.py
│   │
│   ├── bootstrap/                  # NEW: how a tracer is activated inside a container
│   │   ├── sitecustomize.py        # auto-imported via PYTHONPATH;
│   │   │                           #   imports the selected tracer
│   │   └── cwm_tracer_plugin.py    # pytest plugin shim (loaded via PYTEST_PLUGINS);
│   │                               #   imports the selected tracer
│   │
│   ├── runner/                     # NEW: replaces harness/
│   │   ├── spec.py                 # TracerSpec: name, source file, env vars, output filename
│   │   ├── script.py               # wrap_command_*() — analogue of cwm_benchmarks.builder
│   │   ├── docker.py               # thin wrapper that delegates to
│   │   │                           #   cwm_benchmarks.docker_runner.run_state
│   │   │                           #   (with extra_mounts + extra_env passthrough)
│   │   └── runner.py               # trace_one(datapoint, tracer_spec, out_dir, side)
│   │
│   ├── adapters/                   # NEW: source-format adapters
│   │   ├── __init__.py
│   │   └── swebench.py             # SWE-bench Verified row → Datapoint
│   │                               # (optional import; only loaded when
│   │                               #  `pip install cwm-execution-tracer[swebench]`)
│   │
│   ├── outcomes/                   # NEW: per-row test-outcome providers
│   │   ├── __init__.py
│   │   ├── from_datapoint.py       # read base_*/augmented_* lists from filled JSONL
│   │   └── from_swebench_log.py    # call swebench.get_eval_report on captured log
│   │
│   ├── benchmark/                  # UNCHANGED in scope; consumes outcomes via the
│   │                               # provider abstraction above
│   │
│   └── cli.py                      # `cwm-execution-tracer trace` entrypoint;
│                                   # `cwm-execution-tracer adapt-swebench` for
│                                   # one-shot dataset → JSONL conversion
│
├── docs/
│   ├── CURRENT_DESIGN.md           # the "before" picture
│   └── REFACTOR_PLAN.md            # this file
└── tests/
    ├── tracers/                    # unit tests for tracer source files (preserved)
    ├── runner/                     # new — Docker-free unit tests on script wrapping + spec
    ├── adapters/                   # new — swebench-row → Datapoint conversion tests
    └── integration/                # opt-in @pytest.mark.docker; runs against a tiny image
```

What disappears in Phase 2 (not Phase 1):
`execution_tracer/harness/*.py` (the swebench-coupled `run_traced.py` /
`run_memprof.py` / `run_cprofile.py` / `run_walltime.py`) and the
`scripts/run_batch_*.py` argparse drivers. Their non-swebench
content (string copy, file extraction, gzip handling) collapses into
`runner/`. In Phase 1 they remain present (under
`execution_tracer/legacy_swebench_harness/`) so the existing
data-mining workflow keeps working untouched.

What stays bit-for-bit identical: every file under `tracers/`. The
trace JSON shapes documented in `CURRENT_DESIGN.md §3.1` keep working
so that the existing `benchmark/` and any already-collected data are
still loadable.

---

## 3. Tracer activation, end-to-end

The tracer file is shipped *as source* into the container the way it was
before — but instead of `docker cp`-ing it as `/testbed/conftest.py`,
we bind-mount a small bootstrap directory and let Python pick it up
through standard discovery mechanisms. This avoids two SWE-bench
assumptions: that the workdir is `/testbed`, and that we can clobber
whatever `conftest.py` already lives at the workdir root.

### 3.1 Bind-mount layout

```
host: <tmpdir>/tracing/                container: /cwm-tracing/   (read-only)
  ├── tracer.py                          ├── tracer.py
  ├── sitecustomize.py                   ├── sitecustomize.py
  └── cwm_tracer_plugin.py               └── cwm_tracer_plugin.py
host: <tmpdir>/results/                container: /cwm-tracing-out/   (read-write)
                                           (target for trace JSON)
```

`tracer.py` is whichever of the four tracer files (`injectable_tracer.py`
/ `memory_test_profiler.py` / `cprofile_test_profiler.py` /
`test_timer.py`) the run is configured to use, copied verbatim under a
neutral name.

The `/cwm-tracing/` mount point is fixed so the bootstrap files can refer
to it. No assumption about the container's workdir; `cwm-benchmarks`'
contract guarantees the workdir is the repo root, but the tracer doesn't
need to live there anymore.

### 3.2 Two-path activation

Python automatically imports `sitecustomize` on startup from any directory
on `sys.path`. By prepending `/cwm-tracing` to `PYTHONPATH`, the
`sitecustomize.py` shim is loaded **before** the test command's own code
runs.

```python
# sitecustomize.py
import importlib.util, pathlib
spec = importlib.util.spec_from_file_location(
    "cwm_tracer", str(pathlib.Path(__file__).parent / "tracer.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
# mod is now imported under name "cwm_tracer" in sys.modules
import sys
sys.modules["cwm_tracer"] = mod
```

That import has two effects, depending on which tracer file was placed
under `tracer.py`:

- **Unittest-style runners (Django `runtests.py`, sympy `bin/test`, raw
  `python -m unittest …`):** the tracer's at-import-time code monkey-patches
  `unittest.TestCase.run`. `sitecustomize.py` is enough — no command
  rewriting needed.
- **Pytest:** pytest discovers plugins via two channels. `conftest.py`
  files at the rootdir, *and* the `PYTEST_PLUGINS` environment variable.
  Setting `PYTEST_PLUGINS=cwm_tracer_plugin` makes pytest import that
  module as a plugin and register its `pytest_runtest_*` hooks.
  `cwm_tracer_plugin.py` is a one-liner shim:

  ```python
  # cwm_tracer_plugin.py — imported by pytest as a plugin
  from cwm_tracer import *  # noqa
  ```

  This works because pytest plugin discovery imports the module and
  collects top-level functions decorated with `@pytest.hookimpl` (which
  the tracer source already defines). The `sitecustomize.py` import has
  already populated `sys.modules["cwm_tracer"]`.

Setting both `PYTHONPATH` and `PYTEST_PLUGINS` is safe regardless of
runner: `PYTEST_PLUGINS` is ignored when pytest isn't loaded, and
`sitecustomize.py` is harmless when pytest is loaded (the tracer source
already gates its activation on `SWEBENCH_TRACE_MODE` / `…_MODE`).

### 3.3 The wrapped command

The cwm-benchmarks `wrap_command_*` shape is preserved, with one extra
`export` block prepended:

```sh
# tracer activation
export PYTHONPATH=/cwm-tracing:${PYTHONPATH:-}
export PYTEST_PLUGINS=cwm_tracer_plugin
export CWM_TRACE_OUTPUT=/cwm-tracing-out/trace_output.json
export CWM_TRACE_MODE=pytest        # or "unittest"
export CWM_TRACE_LEVEL=line         # tracer-specific knobs
export CWM_TRACE_PATHS=src/foo,src/bar
…

# (cwm-benchmarks contract continues here, unchanged)
if ! git apply --whitespace=nowarn /work/test_patch.diff; then exit 99; fi
if ! git apply --whitespace=nowarn /work/patch.diff; then exit 99; fi  # augmented only
<command>
```

`CWM_TRACE_*` is the new neutral environment-variable family. For zero
churn in `tracers/*.py`, each tracer reads either `CWM_TRACE_*` or its
legacy `SWEBENCH_<TOOL>_*` var (one-line `os.environ.get` with two
fallbacks); existing trace outputs and existing on-disk artifacts remain
loadable.

`CWM_TRACE_PATHS` defaults to the directories touched by `patch` (and
`test_patch`), which keeps the "instrument only the code being changed"
property that `_extract_patch_dirs` provides today. The runner derives
this list directly from the Datapoint's `patch` / `test_patch` fields,
using the same regex SWE-bench uses, with no further dataset knowledge
required.

### 3.4 Interaction with cwm-benchmarks' test-command sources

`cwm-benchmarks` currently keeps the test command in three places for
any given instance, and the [skill
doc](../../../.claude/skills/create-partial-example/SKILL.md) calls out
that they must be kept in sync:

1. `Datapoint.command` — the field actually executed by `docker run`.
2. `src/cwm_benchmarks/test_runner_registry.py` —
   `DEFAULT_RUN_TESTS_COMMAND_REGISTRY[instance_id]`, a Python-side
   reference used by partial-row builders.
3. `environments/<instance_id>/run_tests.sh` — a shell-script
   reference next to the Dockerfile.

The tracer only ever sees (1); it does not read (2) or (3). That keeps
the tracer trivially compatible with any future migration in either
direction (registry-only, scripts-only, or both). No change is required
here.

Two practical consequences of the current command shapes (e.g.
`mkdir -p /results && cd /app && /app/.venv/bin/pytest tests/
--junit-xml=/results/results.xml`):

- **pytest is typically invoked through the venv's binary**
  (`/app/.venv/bin/pytest`). That's an entry-point script that
  `exec`s the venv's `python`; `PYTHONPATH` and `PYTEST_PLUGINS` are
  inherited normally, so the bootstrap from §3.2 still activates.
- **`cd /app` happens inside the command itself**, so the rootdir
  pytest sees is the repo root regardless of the container's WORKDIR.
  The tracer doesn't need to know the workdir — file paths in the
  trace JSON are absolute (from `frame.f_code.co_filename`), so any
  later context-extraction step is workdir-independent.

---

## 4. The runner module

### 4.1 `TracerSpec`

```python
@dataclass(frozen=True)
class TracerSpec:
    name: str                       # "trace" | "memprof" | "cprofile" | "walltime"
    source_filename: str            # e.g. "injectable_tracer.py"
    output_filename: str            # e.g. "trace_output.json"
    extra_env: dict[str, str] = {}  # tracer-specific knobs (level, memory_mode, etc.)
```

Four predefined specs ship with the package (`TRACE`, `MEMPROF`,
`CPROFILE`, `WALLTIME`). Each is one tracer file under `tracers/` and a
small env-var dict. Adding a fifth tracer is one file + one dict; no
new harness script.

### 4.2 `trace_one`

```python
def trace_one(
    datapoint: Datapoint,
    *,
    tracer_spec: TracerSpec,
    out_dir: Path,               # host dir where {base,augmented}/<output_filename> land
    timeout: int,
    sides: Iterable[Side] = ("base", "augmented"),
) -> TraceResult:
    ...
```

Per call:

1. Stage the tracer bundle (tracer file + sitecustomize.py + plugin
   shim) into a tempdir.
2. Write `patch.diff` / `test_patch.diff` to the same tempdir
   (mirroring cwm-benchmarks' staging).
3. For each requested side, build the wrapped command (`§3.3`) and
   invoke `cwm_benchmarks.docker_runner.run_state` with `extra_mounts`
   (tracer bundle ro, trace-output rw) and `extra_env`
   (`CWM_TRACE_*`). Patch / test_patch mounts are handled by
   `run_state` itself.
4. Trace JSON (or its `.gz` form) is read out of the side's host
   output dir, written to `out_dir/<side>/`, and returned in the
   result. No snapshot pass — paths in the trace JSON are absolute
   and can be `cat`-ed on demand later (§5.1).

The pre-side / post-side split that `dual_trace` used to express
maps cleanly onto `cwm-benchmarks`' base / augmented split — same
container is *not* reused across sides (cwm-benchmarks contract), but
the data shapes are identical to today's `_pre` vs `` split, so
downstream `benchmark/` code continues to work unchanged.

### 4.3 What changes vs the swebench harness

- The hard dependency on the `swebench` package moves to an **optional
  extra**. It's imported only by `adapters/swebench.py` and
  `outcomes/from_swebench_log.py`. Installing
  `cwm-execution-tracer` without `[swebench]` produces a fully
  functional tool that just refuses to load swebench dataset rows.
- `make_test_spec` and `eval_script` patching are no longer in the
  hot path. They live inside the adapter (§4.4) as a one-shot
  conversion to `Datapoint`.
- Per-repo log parser (`MAP_REPO_TO_PARSER`) is **kept**, but only
  inside `outcomes/from_swebench_log.py`. The runner itself doesn't
  know about it.
- `extract_repo_snapshot` is **dropped from the trace-time path**.
  Trace JSON stores absolute container paths
  (`frame.f_code.co_filename`); the benchmark layer fetches file
  content **on demand** when it needs to build context, by re-running
  the same image with patches applied and `cat`-ing the path. See
  §5.1 for the on-demand extractor. Net effect: tracing produces less
  data and finishes faster; the snapshot step only runs for files
  the benchmark sample actually references.
- The Django/sympy `_trace_wrapper.py` runpy shim and
  `SWEBENCH_TRACE_SESSION_TEST_DETECT` glue. Reason: the bootstrap
  from §3 covers both pytest and unittest entry points. The shim is
  retained inside the swebench adapter for instances that genuinely
  need it (Django's `runtests.py`, sympy's `bin/test`); the adapter
  injects a wrapper script into the converted `Datapoint.command` so
  the runner never has to special-case it.

### 4.4 SWE-bench Verified → Datapoint adapter

`adapters/swebench.py` is a small, swebench-only module:

```python
def adapt_swebench_row(row: dict) -> Datapoint:
    """Convert a SWE-bench Verified dataset row into a cwm-benchmarks Datapoint.

    Side-effects:
      - Builds the swebench TestSpec to access eval_script, FAIL_TO_PASS,
        and the canonical image reference.
      - Strips the git-apply/revert wrappers out of eval_script; what
        remains is the test invocation that goes into Datapoint.command.
      - For Django/sympy: injects the `_trace_wrapper.py` shim via a
        small prelude on Datapoint.command so the tracer can attach
        to non-pytest runners.
    """

def adapt_swebench_dataset(
    dataset_name: str = "SWE-bench/SWE-bench_Verified",
    split: str = "test",
    instance_ids: list[str] | None = None,
) -> Iterator[Datapoint]:
    ...
```

Exposed via the CLI as a one-shot conversion:

```
cwm-execution-tracer adapt-swebench \
    --dataset_name SWE-bench/SWE-bench_Verified \
    --split test \
    --instance_ids django__django-14238 ... \
    --out partial.jsonl
```

The output is a normal cwm-benchmarks partial JSONL — every row
satisfies `Datapoint`, no SWE-bench-specific fields leak through. The
runner consumes it the same way as a hand-written cwm-benchmarks JSONL.

Why a one-shot conversion (rather than adapting on-the-fly on every
run): the converted JSONL becomes a first-class artifact — you can
diff it, edit one row's `command`, share it, and the same downstream
tracer doesn't care whether the row started life as SWE-bench or
hand-written. Re-running the conversion is cheap (it touches the
dataset but no Docker).

### 4.5 Outcome providers

The benchmark builder (§5) and the post-run trace merge (today's
`_merge_outcomes_into_trace`) both need a `{test_id: outcome}` map per
side. That map comes from a small protocol:

```python
class OutcomeProvider(Protocol):
    def outcomes_for(
        self, datapoint: Datapoint, side: Side, run_artifacts: RunArtifacts,
    ) -> dict[str, str]:
        ...
```

Two implementations ship with Phase 1:

- `from_datapoint.FilledDatapointOutcomes` — looks up
  `base_passed_tests` / `base_failed_tests` (or
  `augmented_passed_tests` / `augmented_failed_tests`) on a row that
  has already been filled by `cwm-benchmarks build`. Pure dict
  manipulation, no I/O.
- `from_swebench_log.SweBenchLogOutcomes` — calls
  `swebench.harness.grading.get_eval_report` (post-side) or
  `MAP_REPO_TO_PARSER[repo]` (pre-side) on the captured stdout in
  `run_artifacts.log_path`. Only importable when the `[swebench]`
  extra is installed.

The CLI exposes `--outcomes datapoint|swebench-log|auto`. `auto`
inspects the row: if all six outcome lists are populated it picks
`datapoint`; if the row carries SWE-bench-flavored metadata
(`instance_id` matches `<repo>__<repo>-<num>` and the image is a
swebench image) it picks `swebench-log`; otherwise it falls back to
"outcomes come from the tracer JSON itself" (tracer's per-test
`outcome` field, populated by pytest's hook).

This decoupling lets us add an `outcomes/from_junit_xml.py` later
without touching the runner.

---

## 5. Benchmark / scoring layer

`benchmark/builder.py` and `benchmark/scoring.py` stay where they are.
The only input that changes is *where outcomes come from*. Today:

```
trace_output.json + report.json (swebench grading) → BenchmarkSample
```

After:

```
trace_output.json + OutcomeProvider.outcomes_for(...) → BenchmarkSample
```

where `OutcomeProvider` is the §4.5 abstraction. The merger that
lives in `_merge_outcomes_into_trace` becomes a thin caller:

```python
outcomes = provider.outcomes_for(datapoint, side, artifacts)
_merge_outcomes_dict_into_trace(trace_file, outcomes, ...)
```

The two production providers (filled Datapoint, SWE-bench log) both
produce the same `{test_id: outcome}` shape, so the benchmark layer's
two interesting parts — eligibility filters and context strategies
(`oracle` / `smart` / `essential`) — stay unchanged. Already-collected
SWE-bench traces (with outcomes pre-merged via the legacy harness)
keep loading; the new path just rebuilds the equivalent dict from
fresh runs.

### 5.1 On-demand source extraction

Today's `extract_repo_snapshot` captures every file touched by a
trace at run time. The refactor moves this to **on-demand** at
benchmark-build time:

```python
def fetch_sources(
    datapoint: Datapoint,
    side: Side,
    paths: Iterable[str],            # absolute container paths from trace JSON
) -> dict[str, str]:
    """Spin up <datapoint.container>, apply test_patch (and patch for
    augmented), `cat` each path, return {path: content}."""
```

One `docker run` per (datapoint, side) batches all requested files;
results are cached on disk so repeated benchmark builds are cheap.
Net effects:

- The trace step itself stops producing `repo_snapshot/` directories.
- For SWE-bench rows, the same mechanism works — the converted
  `Datapoint.container` is the swebench eval image, which `cat`s its
  files just like cwm-benchmarks images do. No swebench-specific
  snapshot code remains.
- If a path in the trace JSON is outside the repo (a stdlib or
  third-party file), `fetch_sources` records it as missing rather
  than failing. The benchmark layer already filters those out.

---

## 6. CLI shape

One Typer app, three subcommands. The shape mirrors `cwm-benchmarks build`.

### 6.1 `trace` — the hot path

```
cwm-execution-tracer trace \
    --in partial.jsonl \                # cwm-benchmarks-style JSONL
    --out-dir traces/ \                 # one subdir per (instance, side, tracer)
    --tracer trace [trace|memprof|cprofile|walltime] \
    --sides base,augmented \
    --outcomes auto [datapoint|swebench-log|auto] \
    --timeout 1800
```

`--in` is *always* a cwm-benchmarks JSONL. SWE-bench Verified rows go
through `adapt-swebench` first (§6.2). The tracer never reads a
Hugging Face dataset directly — that responsibility is pushed into
the adapter so the runner has a single input shape.

`--outcomes` selects the §4.5 provider:
- `datapoint` (default for rows where every `*_passed_tests` /
  `*_failed_tests` field is populated): no extra grading work, the
  runner just reads the row.
- `swebench-log`: invoke `swebench.get_eval_report` /
  `MAP_REPO_TO_PARSER[repo]` on the captured stdout. Requires the
  `[swebench]` extra.
- `auto` (default): inspect the row, pick `datapoint` if outcomes are
  filled, `swebench-log` if the row carries swebench-flavored
  metadata, otherwise fall back to the tracer JSON's per-test
  `outcome` field.

Output layout:

```
traces/
└── <instance_id>/
    ├── base/
    │   └── <tracer_name>_output.json[.gz]
    └── augmented/
        └── <tracer_name>_output.json[.gz]
```

This sits beside the cwm-benchmarks `<out>.failures/` convention and
uses the same JSONL discipline (line-by-line, resumable, append-only).
No `repo_snapshot/` directory is written; source code is fetched
on demand by the benchmark builder (§5.1).

### 6.2 `adapt-swebench` — one-shot dataset → JSONL

```
cwm-execution-tracer adapt-swebench \
    --dataset_name SWE-bench/SWE-bench_Verified \
    --split test \
    --instance_ids django__django-14238,sympy__sympy-20154 \  # optional
    --out partial.jsonl
```

Pure dataset I/O (no Docker). Produces a cwm-benchmarks partial
JSONL where every row is a valid `Datapoint`. Re-running is cheap;
the output is a first-class artifact that can be diffed, hand-edited,
or shared. Only available when `pip install "cwm-execution-tracer[swebench]"`.

### 6.3 `build-samples` — benchmark assembly

Runs the benchmark builder against a filled `cwm-benchmarks` JSONL +
a traces directory. Same `--outcomes` flag as `trace` (the merger
needs the same `{test_id: outcome}` map). Unchanged in spirit from
today's `benchmark/build_hf_datasets.py`.

**Landed (§5 pass).** For each (datapoint, side) the command:

1. locates `<traces>/<instance>/<side>/<tracer>_output.json[.gz]`,
2. resolves the `OutcomeProvider` (`auto` → `FilledDatapointOutcomes`;
   `swebench-log` is reserved until `trace` persists run logs),
3. merges per-test outcomes into the trace via
   `outcomes.merge_outcomes_into_trace`,
4. collects file paths from `trace["tests"][*]["functions"][*]["file"]`
   plus `lines` keys and fetches them with
   `sources.fetch_sources(datapoint, side, paths, repo_dir=...)`,
5. calls `benchmark.builder.build_samples_for_trace` against a
   freshly-materialized snapshot dir and writes the resulting
   samples plus a `manifest.json`.

`build_samples_for_trace` itself is untouched — the refactor's
contract change happens at its caller, not in the builder. The
`snapshot_dir` it consumes is now a tempdir populated on the fly via
`sources.materialize_to_dir`, replacing the legacy harness's
`extract_repo_snapshot` step at trace time.

Gaps deferred to a follow-up:
- `Datapoint` has no `problem_statement` field. The CLI passes an
  empty string; prompts that reference issue text degrade gracefully.
- `swebench-log` outcomes need `trace_one` to write `run.stdout.log`
  alongside the trace JSON — small change, not in this pass.

---

## 7. Touch points in `cwm-benchmarks` (the rest of the repo)

The user asked to avoid changes to the rest of the repo unless they
*greatly* simplify the integration. There is exactly one such change,
**accepted for Phase 1**:

**Mount + env passthrough in `docker_runner.run_state`.** Today
`run_state` accepts fixed mounts (`/results`, `/work/patch.diff`,
`/work/test_patch.diff`) plus a script. The 3-line additive change is:

```python
def run_state(
    …,
    extra_mounts: list[tuple[Path, str, bool]] = (),   # (src, dst, ro)
    extra_env: dict[str, str] | None = None,
) -> RunResult:
    ...
```

The new kwargs default to empty so every existing call site
(`builder.py`, tests) is unaffected — pure superset. The tracer then
calls `cwm_benchmarks.docker_runner.run_state` directly, inheriting:

- the `--rm` / `--init` invocation shape,
- the timeout semantics (`DockerTimeout`),
- the exit-code-99 → `PatchApplyFailed` sentinel,
- the failure-log capture under `<out>.failures/`,
- the `/work/patch.diff` and `/work/test_patch.diff` mount conventions.

This single change keeps the docker contract in one place and removes
the only meaningful duplication the tracer would otherwise introduce.

`runner/docker.py` in the submodule becomes a ~15-line wrapper that
just maps `TracerSpec` → `extra_mounts`/`extra_env` and forwards.

No other cwm-benchmarks files are modified in Phase 1. Specifically:
- `Datapoint` schema (`schema.py`) is **not** touched — the tracer
  reads `command`, `container`, `patch`, `test_patch`, `instance_id`
  and the six outcome lists; that's already the public surface.
- `builder.py` is **not** touched — building filled JSONLs and
  tracing are separate operations.
- `test_runner_registry.py` is **not** touched — the tracer reads
  `Datapoint.command`, not the registry.
- `parsers/registry.py` is **not** touched — the tracer doesn't parse
  parser output; outcomes come from §4.5 providers.

---

## 8. Migration strategy

Two-phase rollout inside this submodule, no big-bang flag day. The
key invariant across both phases: **SWE-bench Verified data mining
keeps working.** Phase 1 keeps the legacy harness as a parallel
entry point; Phase 2 removes only the legacy harness, *not* the
swebench integration as a whole (the adapter + log-grading
outcome provider remain forever — that's how SWE-bench rows feed
into the unified pipeline).

### Phase 1 — additive (this pass)

What lands:
- `bootstrap/`, `runner/`, `adapters/`, `outcomes/`, `cli.py` + tests.
- `cwm_benchmarks.docker_runner.run_state` gains the
  `extra_mounts` / `extra_env` kwargs (§7).
- The existing harness moves to `execution_tracer/legacy_swebench_harness/`
  so today's `scripts/run_batch_*.py` keeps working byte-identically
  for anyone currently running it.

What stays optional and stays forever:
- `swebench>=3.0.0` lives in a `[swebench]` extra. Required when
  doing data mining against SWE-bench Verified; not required for
  cwm-benchmarks environments. `adapters/swebench.py` and
  `outcomes/from_swebench_log.py` are the only modules that import
  it; both lazy-import so `cwm-execution-tracer` without the extra
  is still functional.

`tests/test_harness.py` is rewritten in Phase 1 to target `runner/`;
the old test stays under `tests/legacy/` until Phase 2.

### Phase 2 — pruning the legacy harness (a later pass)

Triggers, all required:
- The cwm-benchmarks-driven path has run end-to-end against the
  rows in `cwm-benchmarks/environments/` and produced a benchmark
  HF dataset matching what the legacy harness produces today on
  the same rows after `adapt-swebench`.
- The benchmark builder has been re-pointed at filled Datapoints +
  trace JSONs (§5) and the existing dataset export reproduces.

What gets deleted in Phase 2:
- `legacy_swebench_harness/run_*.py` and `scripts/run_batch_*.py`
  — everything they did is covered by `cwm-execution-tracer trace`
  on the output of `cwm-execution-tracer adapt-swebench`.
- `tests/legacy/`.
- `openai` and `anthropic` dependencies (only the legacy
  `run_traced.py` referenced them, for the LLM-driven smoke runs;
  they are not part of the tracing contract).

What does **not** get deleted in Phase 2:
- The `[swebench]` extra, `adapters/swebench.py`, and
  `outcomes/from_swebench_log.py`. SWE-bench Verified remains a
  first-class input source via the adapter.
- The four tracer source files in `tracers/`.
- Anything under `benchmark/` (only its input source changes).

---

## 9. What we preserve

Echoing `CURRENT_DESIGN.md §10`, all the load-bearing properties stay:

- Four tracing strategies, each a **single-file, dependency-free Python
  module** dropped into a container.
- **One-pass-per-observable** discipline (one tracer per run).
- **Same JSON output shapes** for every tracer — existing
  `benchmark/builder.py` and `scoring.py` keep working on already-
  collected data.
- **`(instance_id, side)` as join key**. The "source the test ran
  against" is reconstructed on demand at benchmark-build time from
  the image + patches (§5.1) instead of being captured eagerly.

What we add: a clear separation between **tracer source**,
**bootstrap** (how it gets activated), **runner** (how the container
is driven), and **CLI** — currently all muddled inside
`harness/run_<X>.py`.

---

## 10. Sharp edges (decisions)

- **`env -i` / unset `PYTHONPATH` in a row's `command`.** Accepted
  limitation. If a row strips the environment, the bootstrap won't
  activate; recorded here so we can revisit with a workaround later
  (candidates: a wrapper script that re-exports, or rewriting the
  command at runner-build time).
- **Pytest version.** Python ≥ 3.5 / pytest ≥ 3.0 is expected.
  `PYTEST_PLUGINS` works there; nothing older is in scope.
- **`/cwm-tracing-out/` reservation.** Treated as reserved. No row
  in `cwm-benchmarks/environments/` writes there today; if a future
  row needs that path, it can pick a different one. No defensive
  code in the runner.
- **WORKDIR / snapshot path resolution.** No longer a concern: the
  trace JSON stores absolute container paths
  (`frame.f_code.co_filename`), so the tracer is workdir-agnostic.
  `CWM_TRACE_REPO_DIR` is **not** introduced. The on-demand
  source-fetch step (§5.1) `cat`s absolute paths directly; no
  resolution against any workdir.
- **SWE-bench rows.** Continue to be a first-class input via
  `adapt-swebench` (§4.4) + on-demand source fetch (§5.1). The
  swebench eval image responds to `cat` the same way cwm-benchmarks
  images do, so there's no special-case path in the runner or in
  the source extractor.
- **Command shapes.** Most current rows go through `/app/.venv/bin/pytest`
  (cwm-toy-repo, dlt, rich, tenacity, spotify-downloader, flask-wtf,
  hvac) or `python ./devscripts/run_tests.py` (yt-dlp). All inherit
  `PYTHONPATH` / `PYTEST_PLUGINS` normally. `hvac__09902dea` is the
  one Poetry-based instance — `poetry install --with dev,docs`
  lands packages in `/app/.venv` exactly like the uv-based images,
  so no special-casing is needed.
