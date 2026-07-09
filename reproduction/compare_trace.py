#!/usr/bin/env python
"""Compare freshly reproduced traces against the published dl4c traces.

Loads each instance's ``trace_output.json[.gz]`` from both the published dataset
(``data/dl4c/traces``) and the reproduction run (``data/reproduction/traces``),
prints a per-instance diff (scope / functions / memory / runtime), and renders
old-vs-new log-log scatter plots at three granularities:

  * test-level   -- ONE png across all processed traces; point = (instance, test).
                    fields: wall_time_s, peak_rss_bytes, peak_traced_bytes.
  * method-level -- one png PER trace; point = (test, method).
                    fields: total_time_s, exclusive_time_s,
                            total_alloc_bytes, max_alloc_bytes.
  * line-level   -- one png PER trace; point = (test, file:lineno).
                    fields: time_ns, alloc_bytes.

Each point compares the same entity across the two runs; the dashed y=x line is
perfect reproduction. Wall time / RSS are host-dependent (expect jitter around
y=x); tracemalloc byte counters are deterministic (expect points on y=x).

Run (matplotlib is not a project dep):

    uv run --with matplotlib python reproduction/compare_trace.py
    uv run --with matplotlib python reproduction/compare_trace.py astropy__astropy-12907
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OLD_ROOT = REPO_ROOT / "data" / "dl4c" / "traces"
# NEW_ROOT = REPO_ROOT / "data" / "reproduction" / "traces"
NEW_ROOT = REPO_ROOT / "data" / "reproduction_server" / "traces"
# OUT_DIR = REPO_ROOT / "data" / "reproduction" / "trace_compare"
OUT_DIR = REPO_ROOT / "data" / "reproduction_server" / "trace_compare_server"

TEST_FIELDS = ["wall_time_s", "peak_rss_bytes", "peak_traced_bytes"]
METHOD_FIELDS = ["total_time_s", "exclusive_time_s",
                 "total_alloc_bytes", "max_alloc_bytes"]
LINE_FIELDS = ["time_ns", "alloc_bytes"]


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def _trace_name(side: str) -> str:
    return "trace_output_pre.json" if side == "pre" else "trace_output.json"


def _load_trace(root: Path, instance_id: str, side: str) -> dict | None:
    inst_dir = root / f"trace_single_{instance_id}" / instance_id
    base = _trace_name(side)
    for name in (base + ".gz", base):
        p = inst_dir / name
        if p.exists():
            opener = gzip.open if p.suffix == ".gz" else open
            with opener(p, "rt") as fh:
                return json.load(fh)
    return None


def _discover(old_root: Path, new_root: Path, side: str) -> list[str]:
    """Instance ids that have a trace on the requested side in BOTH roots."""
    base = _trace_name(side)
    found = []
    for d in sorted(new_root.glob("trace_single_*")):
        inst = d.name[len("trace_single_"):]
        has_new = any((d / inst / (base + ext)).exists() for ext in (".gz", ""))
        has_old = any((old_root / d.name / inst / (base + ext)).exists()
                      for ext in (".gz", ""))
        if has_new and has_old:
            found.append(inst)
    return found


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def _fmt_bytes(n: float | None) -> str:
    if n is None:
        return "n/a"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024 or unit == "GiB":
            return f"{int(n):,}B" if unit == "B" else f"{n:,.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GiB"


def _pct(old: float | None, new: float | None) -> str:
    if not old:
        return "  n/a"
    return f"{(new - old) / old * 100:+6.1f}%"


def _funcs_by_name(test: dict) -> dict[str, dict]:
    return {f["func"]: f for f in test.get("functions", [])}


# --------------------------------------------------------------------------- #
# Per-instance console diff
# --------------------------------------------------------------------------- #
def diff_instance(inst: str, old: dict, new: dict) -> None:
    print("#" * 78)
    print(f"# {inst}")
    print(f"#   tracer {old.get('tracer_version')} -> {new.get('tracer_version')}"
          f"   python {old.get('python_version','?').splitlines()[0]!r}")
    print("#" * 78)

    old_t, new_t = set(old.get("tests", {})), set(new.get("tests", {}))
    print(f"  scope: old test_count={old.get('test_count')} new={new.get('test_count')}"
          f"  recorded old={len(old_t)} new={len(new_t)}"
          + ("  [identical target set]" if old_t == new_t
             else f"  [DIFFER old-only={sorted(old_t-new_t)} new-only={sorted(new_t-old_t)}]"))

    for nid in sorted(old_t & new_t):
        ot, nt = old["tests"][nid], new["tests"][nid]
        o, n = _funcs_by_name(ot), _funcs_by_name(nt)
        of, nf = set(o), set(n)
        print(f"  - {nid}")
        print(f"      funcs old={len(of)} new={len(nf)} shared={len(of & nf)}"
              + (f"  old-only={sorted(of-nf)}" if of - nf else "")
              + (f"  new-only={sorted(nf-of)}" if nf - of else ""))
        drift = [(f, o[f]["call_count"], n[f]["call_count"]) for f in of & nf
                 if o[f]["call_count"] != n[f]["call_count"]]
        print(f"      call_count: {'identical on all shared' if not drift else drift}")
        print(f"      wall_time_s {ot.get('wall_time_s')} -> {nt.get('wall_time_s')}"
              f" ({_pct(ot.get('wall_time_s'), nt.get('wall_time_s'))})"
              f"   peak_rss {_fmt_bytes(ot.get('peak_rss_bytes'))} ->"
              f" {_fmt_bytes(nt.get('peak_rss_bytes'))}"
              f" ({_pct(ot.get('peak_rss_bytes'), nt.get('peak_rss_bytes'))})"
              f"   peak_traced {_fmt_bytes(ot.get('peak_traced_bytes'))} ->"
              f" {_fmt_bytes(nt.get('peak_traced_bytes'))}"
              f" ({_pct(ot.get('peak_traced_bytes'), nt.get('peak_traced_bytes'))})")
    print()


# --------------------------------------------------------------------------- #
# Point extraction (each returns (old, new, label) triples with positive values)
# --------------------------------------------------------------------------- #
def _pos(ov, nv) -> bool:
    return isinstance(ov, (int, float)) and isinstance(nv, (int, float)) \
        and ov > 0 and nv > 0


def test_points(pairs: list[tuple[str, dict, dict]], field: str):
    pts = []
    for inst, o, n in pairs:
        for nid in set(o["tests"]) & set(n["tests"]):
            ov, nv = o["tests"][nid].get(field), n["tests"][nid].get(field)
            if _pos(ov, nv):
                pts.append((ov, nv, f"{inst}:{nid.split('::')[-1]}"))
    return pts


def method_points(old: dict, new: dict, field: str):
    pts = []
    for nid in set(old["tests"]) & set(new["tests"]):
        o, n = _funcs_by_name(old["tests"][nid]), _funcs_by_name(new["tests"][nid])
        for func in set(o) & set(n):
            ov, nv = o[func].get(field), n[func].get(field)
            if _pos(ov, nv):
                pts.append((ov, nv, func))
    return pts


def line_points(old: dict, new: dict, field: str):
    pts = []
    for nid in set(old["tests"]) & set(new["tests"]):
        ol = old["tests"][nid].get("lines") or {}
        nl = new["tests"][nid].get("lines") or {}
        for f in set(ol) & set(nl):
            for ln in set(ol[f]) & set(nl[f]):
                ov, nv = ol[f][ln].get(field), nl[f][ln].get(field)
                if _pos(ov, nv):
                    pts.append((ov, nv, f"{f}:{ln}"))
    return pts


def _report_ratios(field: str, pts) -> None:
    if not pts:
        print(f"      {field:20s}: no positive paired points")
        return
    ratios = sorted(math.log10(nv / ov) for ov, nv, _ in pts)
    med = ratios[len(ratios) // 2]
    within2 = sum(abs(r) <= math.log10(2) for r in ratios) / len(ratios)
    within10 = sum(abs(r) <= 1.0 for r in ratios) / len(ratios)
    print(f"      {field:20s}: n={len(pts):4d}  median log10(new/old)={med:+.3f}"
          f"  within2x={within2:5.0%}  within10x={within10:5.0%}")


# --------------------------------------------------------------------------- #
# Plotting
# --------------------------------------------------------------------------- #
def plot_grid(title: str, panels: list[tuple[str, list]], out_png: Path) -> None:
    """panels = list of (field_label, points). Renders a log-log scatter grid."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ncols = 2 if len(panels) > 1 else 1
    nrows = math.ceil(len(panels) / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.5 * ncols, 5.0 * nrows),
                             squeeze=False)
    fig.suptitle(title, fontsize=12)

    for ax, (field, pts) in zip(axes.flat, panels):
        if not pts:
            ax.set_title(f"{field}\n(no data)")
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        ax.scatter(xs, ys, s=28, alpha=0.6, edgecolor="k", linewidth=0.3)
        lo, hi = min(min(xs), min(ys)), max(max(xs), max(ys))
        ax.plot([lo, hi], [lo, hi], "--", color="gray", linewidth=1)
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlabel(f"old  ({field})")
        ax.set_ylabel(f"new  ({field})")
        ax.set_title(f"{field}   n={len(pts)}")
        ax.grid(True, which="both", alpha=0.25)

    for ax in axes.flat[len(panels):]:
        ax.set_visible(False)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=130)
    plt.close(fig)
    print(f"    wrote {out_png}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("instance_ids", nargs="*",
                    help="instances to compare (default: all shared in both roots)")
    ap.add_argument("--side", choices=["post", "pre"], default="post")
    ap.add_argument("--old_root", type=Path, default=OLD_ROOT)
    ap.add_argument("--new_root", type=Path, default=NEW_ROOT)
    ap.add_argument("--out_dir", type=Path, default=OUT_DIR)
    ap.add_argument("--levels", nargs="+", default=["test", "method", "line"],
                    choices=["test", "method", "line"])
    args = ap.parse_args()

    insts = args.instance_ids or _discover(args.old_root, args.new_root, args.side)
    if not insts:
        raise SystemExit("no instances with a trace on both sides found")
    print(f"comparing {len(insts)} instance(s) [side={args.side}]: {', '.join(insts)}\n")

    pairs: list[tuple[str, dict, dict]] = []
    for inst in insts:
        old = _load_trace(args.old_root, inst, args.side)
        new = _load_trace(args.new_root, inst, args.side)
        if old is None or new is None:
            print(f"!! skipping {inst}: missing trace (old={old is not None} "
                  f"new={new is not None})\n")
            continue
        pairs.append((inst, old, new))
        diff_instance(inst, old, new)

    if not pairs:
        raise SystemExit("no loadable pairs")

    # ---- test-level: single combined png across all processed traces ------- #
    if "test" in args.levels:
        print("test-level (all traces combined):")
        for f in TEST_FIELDS:
            _report_ratios(f, test_points(pairs, f))
        plot_grid(f"test-level: old dl4c vs reproduced [{args.side}]  "
                  f"({len(pairs)} instances)  point=(instance,test)",
                  [(f, test_points(pairs, f)) for f in TEST_FIELDS],
                  args.out_dir / f"test_level_{args.side}.png")
        print()

    # ---- method-level & line-level: one png per trace ---------------------- #
    for inst, old, new in pairs:
        if "method" in args.levels:
            print(f"method-level [{inst}]:")
            for f in METHOD_FIELDS:
                _report_ratios(f, method_points(old, new, f))
            plot_grid(f"method-level: {inst} [{args.side}]  point=(test,method)",
                      [(f, method_points(old, new, f)) for f in METHOD_FIELDS],
                      args.out_dir / f"method_{inst}_{args.side}.png")
        if "line" in args.levels:
            print(f"line-level [{inst}]:")
            for f in LINE_FIELDS:
                _report_ratios(f, line_points(old, new, f))
            plot_grid(f"line-level: {inst} [{args.side}]  point=(test,file:line)",
                      [(f, line_points(old, new, f)) for f in LINE_FIELDS],
                      args.out_dir / f"line_{inst}_{args.side}.png")
        print()


if __name__ == "__main__":
    main()
