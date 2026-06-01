"""Pytest plugin shim imported via the PYTEST_PLUGINS env var.

Pytest's plugin discovery imports this module by name and harvests any
top-level `pytest_*` hook implementations from it. Those hooks live in
the sibling `tracer.py`, already imported as `cwm_tracer` by
`sitecustomize.py` at interpreter startup; we re-export them here so
pytest can find them on this module.

If `cwm_tracer` isn't loaded (e.g. sitecustomize didn't run because
PYTHONPATH was scrubbed), this module is a harmless no-op rather than a
hard failure.
"""
import sys

_tracer = sys.modules.get("cwm_tracer")

if _tracer is not None:
    for _name in dir(_tracer):
        if _name.startswith("pytest_"):
            globals()[_name] = getattr(_tracer, _name)
