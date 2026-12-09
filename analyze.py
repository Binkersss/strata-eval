#!/usr/bin/env python3
"""Summarise a run.py results directory into tables and figures.

    ./analyze.py results/<timestamp> [--out DIR] [--boot N]

Reads runs.jsonl (and series/*.csv) and writes to DIR (default:
results/<timestamp>/analysis):

  summary.csv / summary.tex   per point and config: median kernel time,
                              overhead vs NEAR with a 95% bootstrap CI
  decomposition.csv / .tex    FAR-LOCAL - NEAR (runtime mechanism) and
                              FAR-REMOTE - FAR-LOCAL (interconnect), per point
  gc.csv                      median GC phase times and far counters per
                              point and config, from the trace runs
  overhead.png                kernel-time overhead vs NEAR, per point
  gc_breakdown.png            where GC time goes (far migration, far defrag,
                              compaction forwarding, minor GC, ...)
  pause_vs_heap.png           compaction pause vs heap size (old_into_far)
  edges_vs_rate.png           far-to-near edges and far promotion vs store
                              rate (boxed_store)
  access.png                  bandwidth / latency / misses (stream, gather,
                              chase_*)
  marking.png                 NEAR vs STOCK: cost of the marking check
  occupancy_<bench>.png       near vs far live heap over time

With run.py --suite migration (migrating vs direct-to-far old_into_far):
  migration.csv / .tex        per point and far config: migrating vs direct
                              kernel/GC/access time, compactions, empty
                              compactions, migrated / far-reachable words
  migration_overhead.png      time migrating adds over the no-migration
                              oracle, split into far_migrate, the rest of
                              compaction, and unattributed
  migration_per_compaction.png words moved per compaction, relative to one
                              round's list (1.0 = each value moved once)
  migration_access.png        steady-state reads after migration vs direct

Medians and CIs are over the timing runs; GC figures use the trace runs.
Runs that failed, and trace runs with trace.read_errors=1, are dropped (and
counted in the report). Tables need only the Python standard library;
figures need matplotlib (skipped with a warning without it).
"""

import argparse
import collections
import csv
import json
import os
import random
import statistics
import sys

# Reference palette (dataviz skill, light mode), categorical slots in order.
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]
TEXT, TEXT2, GRID = "#191919", "#666666", "#e5e5e5"
# Colour follows the config, never its rank or which configs are present.
CONFIG_COLOR = {"NEAR": SERIES[0], "FAR-LOCAL": SERIES[1],
                "FAR-REMOTE": SERIES[2], "STOCK": SERIES[3]}
CONFIG_ORDER = ["STOCK", "NEAR", "FAR-LOCAL", "FAR-REMOTE"]


# ---------------------------------------------------------------- loading

def load(resdir):
    runs, dropped = [], collections.Counter()
    with open(os.path.join(resdir, "runs.jsonl")) as f:
        for line in f:
            r = json.loads(line)
            if r.get("returncode") != 0:
                dropped["failed"] += 1
            elif r["mode"] == "trace" and r.get("trace.read_errors", 0):
                dropped["trace read error"] += 1
            else:
                runs.append(r)
    with open(os.path.join(resdir, "meta.json")) as f:
        meta = json.load(f)
    return runs, dropped, meta


def point_key(r):
    """A benchmark point: bench + params (f is separate)."""
    return (r["bench"], json.dumps(r["params"], sort_keys=True))


def label_points(keys):
    """Short labels: the bench name plus the params that vary within it."""
    by_bench = collections.defaultdict(list)
    for b, p in keys:
        by_bench[b].append(json.loads(p))
    labels = {}
    for b, p in keys:
        ps = by_bench[b]
        params = json.loads(p)
        varying = [k for k in params
                   if len({json.dumps(q.get(k)) for q in ps}) > 1]
        parts = []
        for k in varying:
            v = params.get(k)
            if k == "size":
                v = f"2^{v.bit_length() - 1}" if v and v & (v - 1) == 0 else v
            if k == "ballast":
                v = f"{v}MB"
            if k == "compact":
                if v:
                    parts.append("compact")
                continue
            parts.append(f"{k}={v}")
        labels[(b, p)] = b + (" " + " ".join(parts) if parts else "")
    return labels


# ----------------------------------------------------------------- stats

def median(xs):
    return statistics.median(xs) if xs else float("nan")


def boot_ratio_ci(a, b, n, rng):
    """95% bootstrap CI of median(a)/median(b) - 1."""
    if len(a) < 2 or len(b) < 2:
        return float("nan"), float("nan")
    stats = []
    for _ in range(n):
        ma = statistics.median(rng.choices(a, k=len(a)))
        mb = statistics.median(rng.choices(b, k=len(b)))
        stats.append(ma / mb - 1 if mb else float("nan"))
    stats.sort()
    return stats[int(0.025 * n)], stats[int(0.975 * n) - 1]


def group(runs, mode, metric):
    """{(point, config, f): [metric values]}. NEAR and STOCK ignore f."""
    g = collections.defaultdict(list)
    for r in runs:
        if r["mode"] != mode or metric not in r:
            continue
        f = r["f"] if r["config"].startswith("FAR") else None
        g[(point_key(r), r["config"], f)].append(r[metric])
    return g


def thresholds(runs):
    return sorted({r["f"] for r in runs if r["config"].startswith("FAR")}) \
        or [None]


# ---------------------------------------------------------------- tables

def write_csv(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def fmt(x, nd=3):
    if x is None or x != x:
        return "--"
    return f"{x:.{nd}g}"


def write_tex(path, header, rows, caption):
    tex_escape = str.maketrans({"_": r"\_", "%": r"\%", "^": r"\^{}",
                                "&": r"\&", "#": r"\#"})
    with open(path, "w") as f:
        f.write("% generated by analyze.py; needs \\usepackage{booktabs}\n")
        f.write("\\begin{table}\n\\centering\\small\n")
        f.write("\\begin{tabular}{" + "l" * 2 + "r" * (len(header) - 2)
                + "}\n\\toprule\n")
        f.write(" & ".join(h.translate(tex_escape) for h in header)
                + " \\\\\n\\midrule\n")
        for row in rows:
            f.write(" & ".join(str(c).translate(tex_escape) for c in row)
                    + " \\\\\n")
        f.write("\\bottomrule\n\\end{tabular}\n")
        f.write(f"\\caption{{{caption.translate(tex_escape)}}}\n")
        f.write("\\end{table}\n")


def summary(runs, labels, nboot, rng, outdir):
    g = group(runs, "timing", "kernel_s")
    fs = thresholds(runs)
    rows, overhead = [], {}
    for pk in sorted(labels, key=lambda k: labels[k]):
        near = g.get((pk, "NEAR", None), [])
        for cfg in CONFIG_ORDER:
            for f in (fs if cfg.startswith("FAR") else [None]):
                xs = g.get((pk, cfg, f))
                if not xs:
                    continue
                m = median(xs)
                if cfg != "NEAR" and near:
                    ov = m / median(near) - 1
                    lo, hi = boot_ratio_ci(xs, near, nboot, rng)
                else:
                    ov = lo = hi = float("nan")
                overhead[(pk, cfg, f)] = (ov, lo, hi)
                rows.append([labels[pk], cfg, "" if f is None else f, len(xs),
                             m, ov * 100, lo * 100, hi * 100])
    header = ["point", "config", "f", "n", "median_kernel_s",
              "overhead_pct", "ci_lo_pct", "ci_hi_pct"]
    write_csv(os.path.join(outdir, "summary.csv"), header, rows)
    write_tex(os.path.join(outdir, "summary.tex"),
              ["point", "config", "f", "n", "kernel s", "vs NEAR %",
               "95% CI"],
              [[r[0], r[1], r[2], r[3], fmt(r[4]),
                fmt(r[5], 2), f"[{fmt(r[6], 2)}, {fmt(r[7], 2)}]"]
               for r in rows],
              "Median kernel time and overhead relative to NEAR "
              "(bootstrap 95% CI of the ratio of medians).")
    return overhead


def decomposition(runs, labels, outdir):
    """Mechanism = FAR-LOCAL - NEAR; interconnect = FAR-REMOTE - FAR-LOCAL."""
    g = group(runs, "timing", "kernel_s")
    rows = []
    for pk in sorted(labels, key=lambda k: labels[k]):
        near = median(g.get((pk, "NEAR", None), []))
        for f in thresholds(runs):
            local = median(g.get((pk, "FAR-LOCAL", f), []))
            remote = median(g.get((pk, "FAR-REMOTE", f), []))
            if local != local:
                continue
            rows.append([labels[pk], "" if f is None else f, near,
                         local - near, remote - local,
                         (local - near) / near * 100 if near else None,
                         (remote - local) / near * 100 if near else None])
    header = ["point", "f", "near_s", "mechanism_s", "interconnect_s",
              "mechanism_pct", "interconnect_pct"]
    write_csv(os.path.join(outdir, "decomposition.csv"), header, rows)
    write_tex(os.path.join(outdir, "decomposition.tex"),
              ["point", "f", "NEAR s", "mechanism s", "interconnect s",
               "mech. %", "inter. %"],
              [[r[0], r[1]] + [fmt(x) for x in r[2:5]]
               + [fmt(x, 2) for x in r[5:]] for r in rows],
              "Cost of far placement: runtime mechanism (FAR-LOCAL $-$ "
              "NEAR) and interconnect (FAR-REMOTE $-$ FAR-LOCAL), medians.")
    return rows


# Disjoint GC time buckets, built from nested spans (see runtime_events.mli):
# far_migrate and compaction_evacuate_far are inside compaction_evacuate,
# which with compaction_forward/_release is inside compaction.
GC_BUCKETS = [
    ("minor GC", lambda t: t("minor")),
    ("major slices", lambda t: t("major_slice")),
    ("far migration", lambda t: t("far_migrate")),
    ("far defrag", lambda t: t("compaction_evacuate_far")),
    ("near evacuation", lambda t: max(0.0, t("compaction_evacuate")
                                      - t("far_migrate")
                                      - t("compaction_evacuate_far"))),
    ("compaction forwarding", lambda t: t("compaction_forward")
     + t("compaction_release")),
]
GC_COUNTERS = ["far_edges", "far_edges_recorded", "far_edges_overflow",
               "far_migrated_words", "far_migrated_blocks",
               "far_promoted_words", "far_migrate_seeds"]


def gc_table(runs, labels, outdir):
    acc = collections.defaultdict(lambda: collections.defaultdict(list))
    for r in runs:
        if r["mode"] != "trace":
            continue
        k = (point_key(r), r["config"],
             r["f"] if r["config"].startswith("FAR") else None)
        t = lambda ph: r.get(f"trace.{ph}.total_s", 0.0)  # noqa: E731
        for name, fn in GC_BUCKETS:
            acc[k][name].append(fn(t))
        acc[k]["compactions"].append(r.get("trace.compaction.count", 0))
        acc[k]["compaction max s"].append(r.get("trace.compaction.max_s", 0))
        acc[k]["top heap MB"].append(r.get("gc_top_heap_words", 0) * 8 / 2**20)
        for c in GC_COUNTERS:
            acc[k][c].append(r.get(f"trace.{c}.sum", 0))
        acc[k]["far_edges_overflow"][-1] = r.get(
            "trace.far_edges_overflow.max", 0)
    cols = [b for b, _ in GC_BUCKETS] + ["compactions", "compaction max s",
                                         "top heap MB"] + GC_COUNTERS
    rows = []
    out = {}
    for (pk, cfg, f), d in sorted(acc.items(),
                                  key=lambda kv: (labels[kv[0][0]],
                                                  CONFIG_ORDER.index(kv[0][1]),
                                                  kv[0][2] or 0)):
        med = {c: median(d[c]) for c in cols}
        out[(pk, cfg, f)] = med
        rows.append([labels[pk], cfg, "" if f is None else f, len(d["minor GC"])]
                    + [med[c] for c in cols])
    write_csv(os.path.join(outdir, "gc.csv"),
              ["point", "config", "f", "n"] + cols, rows)
    return out


# --------------------------------------------------------------- figures

def mpl():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.ticker  # noqa: F401  (plt.matplotlib.ticker)
    except ImportError:
        return None
    plt.rcParams.update({
        "pdf.fonttype": 42, "ps.fonttype": 42,
        "font.size": 9, "axes.titlesize": 10, "axes.labelsize": 9,
        "text.color": TEXT, "axes.labelcolor": TEXT2,
        "xtick.color": TEXT2, "ytick.color": TEXT2,
        "axes.edgecolor": GRID, "axes.grid": True, "grid.color": GRID,
        "grid.linewidth": 0.6, "axes.axisbelow": True,
        "axes.spines.top": False, "axes.spines.right": False,
        "legend.frameon": False, "lines.linewidth": 1.5,
        "figure.dpi": 150, "savefig.bbox": "tight",
    })
    return plt


def save(fig, outdir, name, made):
    fig.savefig(os.path.join(outdir, name), dpi=800)
    made.append(name)


def fig_overhead(plt, overhead, labels, fs, outdir, made):
    """Horizontal bars: overhead vs NEAR per point, one bar per far config."""
    series = [(c, f) for c in ("FAR-LOCAL", "FAR-REMOTE") for f in fs
              if any(k[1] == c and k[2] == f for k in overhead)]
    pts = sorted({k[0] for k in overhead
                  if k[1].startswith("FAR")}, key=lambda k: labels[k])
    if not pts or not series:
        return
    fig, ax = plt.subplots(figsize=(6.4, 0.32 * len(pts) * len(series) + 1))
    h = 0.8 / len(series)
    for i, (c, f) in enumerate(series):
        ys, xs, err = [], [], [[], []]
        for j, pk in enumerate(pts):
            ov, lo, hi = overhead.get((pk, c, f), (float("nan"),) * 3)
            ys.append(j + (i - (len(series) - 1) / 2) * h)
            xs.append(ov * 100)
            err[0].append(max(0, (ov - lo) * 100) if lo == lo else 0)
            err[1].append(max(0, (hi - ov) * 100) if hi == hi else 0)
        name = c + (f" f={f}" if len(fs) > 1 else "")
        color = CONFIG_COLOR[c]
        ax.barh(ys, xs, height=h * 0.9, color=color, label=name,
                alpha=1.0 if f == fs[0] else 0.55,
                edgecolor="white", linewidth=1)
        ax.errorbar(xs, ys, xerr=err, fmt="none", ecolor=TEXT2,
                    elinewidth=0.8, capsize=2)
    ax.axvline(0, color=TEXT2, linewidth=0.8)
    ax.set_yticks(range(len(pts)), [labels[p] for p in pts])
    ax.invert_yaxis()
    ax.set_xlabel("kernel time vs NEAR (%), median with 95% CI")
    ax.set_title("Cost of far placement", loc="left")
    ax.legend(loc="lower right", fontsize=8)
    save(fig, outdir, "overhead.png", made)
    plt.close(fig)


def fig_gc(plt, gc, labels, outdir, made):
    """Small multiples: per point, stacked GC time for NEAR / FAR-LOCAL /
    FAR-REMOTE on its own linear axis (stacking on a log axis would distort
    the segments)."""
    fs = sorted({k[2] for k in gc if k[2] is not None})
    f0 = 1 if 1 in fs else (fs[0] if fs else None)
    cfgs = ["NEAR", "FAR-LOCAL", "FAR-REMOTE"]
    pts = sorted({k[0] for k in gc if k[1] in cfgs}, key=lambda k: labels[k])
    if not pts:
        return
    ncol = 3
    nrow = (len(pts) + ncol - 1) // ncol
    fig, axes = plt.subplots(nrow, ncol, figsize=(9.6, 1.25 * nrow + 0.9),
                             squeeze=False)
    for ax in axes.flat[len(pts):]:
        ax.axis("off")
    for ax, pk in zip(axes.flat, pts):
        rows = [(c, gc[(pk, c, None if c == "NEAR" else f0)]) for c in cfgs
                if (pk, c, None if c == "NEAR" else f0) in gc]
        left = [0.0] * len(rows)
        for i, (bucket, _) in enumerate(GC_BUCKETS):
            vals = [d[bucket] * 1e3 for _, d in rows]
            ax.barh(range(len(rows)), vals, left=left, height=0.7,
                    color=SERIES[i], label=bucket, edgecolor="white",
                    linewidth=1)
            left = [a + b for a, b in zip(left, vals)]
        ax.set_yticks(range(len(rows)),
                      [{"NEAR": "near", "FAR-LOCAL": "far-L",
                        "FAR-REMOTE": "far-R"}[c] for c, _ in rows],
                      fontsize=7)
        ax.invert_yaxis()
        ax.tick_params(axis="x", labelsize=7)
        ax.set_title(labels[pk], loc="left", fontsize=8)
    handles, names = axes.flat[0].get_legend_handles_labels()
    fig.legend(handles, names, ncol=6, fontsize=7, loc="upper left",
               bbox_to_anchor=(0.01, 1.0 - 0.35 / (1.25 * nrow + 0.9)))
    fig.suptitle("Where the GC time goes (ms per run, median of trace runs"
                 + (f", f={f0}" if f0 is not None else "") + ")",
                 x=0.01, ha="left", fontsize=10)
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.75 / (1.25 * nrow + 0.9)))
    save(fig, outdir, "gc_breakdown.png", made)
    plt.close(fig)


def fig_pause(plt, runs, outdir, made):
    pts = [r for r in runs if r["mode"] == "trace"
           and r["bench"] == "old_into_far"
           and r["config"].startswith("FAR") and "trace.compaction.max_s" in r]
    if not pts:
        return
    fig, axes = plt.subplots(1, 2, figsize=(7.2, 2.8), sharey=True)
    for ax, (stat, title) in zip(axes, (("p50_s", "median pause"),
                                        ("max_s", "max pause"))):
        for cfg in ("FAR-LOCAL", "FAR-REMOTE"):
            xs = [r.get("gc_top_heap_words", 0) * 8 / 2**20
                  for r in pts if r["config"] == cfg]
            ys = [r[f"trace.compaction.{stat}"] * 1e3
                  for r in pts if r["config"] == cfg]
            if xs:
                ax.scatter(xs, ys, s=22, color=CONFIG_COLOR[cfg], label=cfg,
                           edgecolors="white", linewidths=1, zorder=3)
        ax.set_xscale("log")
        ax.xaxis.set_major_formatter(
            plt.matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}"))
        ax.xaxis.set_minor_formatter(plt.matplotlib.ticker.NullFormatter())
        ax.set_xlabel("top heap size (MB, log)")
        ax.set_title(title, loc="left", fontsize=9)
    axes[0].set_ylabel("compaction pause (ms)")
    axes[1].legend(fontsize=8, loc="upper left")
    fig.suptitle("Compaction pauses vs heap size (old_into_far)",
                 x=0.01, ha="left", fontsize=10)
    fig.tight_layout()
    save(fig, outdir, "pause_vs_heap.png", made)
    plt.close(fig)


def fig_edges(plt, runs, outdir, made):
    pts = [r for r in runs if r["mode"] == "trace"
           and r["bench"] == "boxed_store" and r["config"].startswith("FAR")]
    if not pts:
        return
    panels = [("trace.far_edges.sum", "far-to-near edges (sum over cycles)"),
              ("trace.far_promoted_words.sum", "words promoted into far"),
              ("trace.compaction.count", "compactions")]
    fig, axes = plt.subplots(1, len(panels), figsize=(8.4, 2.6))
    for ax, (key, title) in zip(axes, panels):
        for cfg in ("FAR-LOCAL", "FAR-REMOTE"):
            sel = sorted((r for r in pts if r["config"] == cfg and r["f"] == 1
                          or (r["config"] == cfg and len({q["f"] for q in pts})
                              == 1)), key=lambda r: r["params"]["rate"])
            if not sel:
                continue
            xs = [r["params"]["rate"] for r in sel]
            ys = [r.get(key, 0) for r in sel]
            ax.plot(xs, ys, marker="o", markersize=5, color=CONFIG_COLOR[cfg],
                    label=cfg, markeredgecolor="white")
            over = [(x, y) for x, y, r in zip(xs, ys, sel)
                    if r.get("trace.far_edges_overflow.max", 0)]
            if over and key == "trace.far_edges.sum":
                ax.scatter(*zip(*over), marker="x", s=40, color=TEXT,
                           label="record overflowed", zorder=4)
        ax.set_xscale("log")
        ax.set_xlabel("store rate")
        ax.set_title(title, loc="left", fontsize=9)
    axes[0].legend(fontsize=7)
    fig.suptitle("Edge and promotion traffic vs store rate (boxed_store, f=1)",
                 x=0.01, ha="left", fontsize=10)
    fig.tight_layout()
    save(fig, outdir, "edges_vs_rate.png", made)
    plt.close(fig)


def fig_access(plt, runs, labels, fs, outdir, made):
    metrics = [("stream", "gb_per_s", "stream: GB/s (higher is better)"),
               ("gather", "ns_per_access", "gather: ns/access"),
               ("chase_int", "ns_per_access", "chase_int: ns/access"),
               ("chase_boxed", "ns_per_access", "chase_boxed: ns/access")]
    perf = [("perf.LLC-load-misses", "LLC misses"),
            ("perf.mem_load_l3_miss_retired.remote_dram", "remote DRAM loads")]
    have_perf = [p for p in perf if any(p[0] in r for r in runs)]
    rows = 1 + len(have_perf)
    fig, axes = plt.subplots(rows, len(metrics),
                             figsize=(8.4, 2.2 * rows), squeeze=False)
    cfgs = ["NEAR", "FAR-LOCAL", "FAR-REMOTE"]
    for col, (bench, key, title) in enumerate(metrics):
        for row, (k, ttl) in enumerate([(key, title)] + have_perf):
            ax = axes[row][col]
            vals = []
            for cfg in cfgs:
                f = fs[0] if cfg.startswith("FAR") else None
                xs = [r[k] for r in runs if r["mode"] == "timing"
                      and r["bench"] == bench and r["config"] == cfg
                      and (f is None or r["f"] == f) and k in r
                      and r[k] is not None]
                vals.append(median(xs) if xs else float("nan"))
            ax.bar(range(len(cfgs)), vals,
                   color=[CONFIG_COLOR[c] for c in cfgs],
                   edgecolor="white", linewidth=1, width=0.7)
            ax.set_xticks(range(len(cfgs)), ["near", "far-L", "far-R"],
                          fontsize=7)
            ax.set_title(ttl if row == 0 else f"{bench}: {ttl}", loc="left",
                         fontsize=8)
    fig.suptitle("Access cost by placement (median of timing runs)",
                 x=0.01, ha="left", fontsize=10)
    fig.tight_layout()
    save(fig, outdir, "access.png", made)
    plt.close(fig)


def fig_marking(plt, overhead, labels, outdir, made):
    pts = sorted({k[0] for k in overhead if k[1] == "STOCK"},
                 key=lambda k: labels[k])
    if not pts:
        return
    fig, ax = plt.subplots(figsize=(6.0, 0.3 * len(pts) + 1))
    # overhead[(pk, STOCK)] is STOCK vs NEAR; flip it to NEAR vs STOCK.
    xs, err = [], [[], []]
    for pk in pts:
        ov, lo, hi = overhead[(pk, "STOCK", None)]
        v = (1 / (1 + ov) - 1) * 100
        xs.append(v)
        err[0].append(abs(v - (1 / (1 + hi) - 1) * 100) if hi == hi else 0)
        err[1].append(abs((1 / (1 + lo) - 1) * 100 - v) if lo == lo else 0)
    ax.barh(range(len(pts)), xs, color=CONFIG_COLOR["NEAR"], height=0.7,
            edgecolor="white", linewidth=1)
    ax.errorbar(xs, range(len(pts)), xerr=err, fmt="none", ecolor=TEXT2,
                elinewidth=0.8, capsize=2)
    ax.axvline(0, color=TEXT2, linewidth=0.8)
    ax.set_yticks(range(len(pts)), [labels[p] for p in pts])
    ax.invert_yaxis()
    ax.set_xlabel("fork (no far memory) vs stock OCaml 5.5 (%), 95% CI")
    ax.set_title("Cost of the far-edge check when far memory is unused",
                 loc="left")
    save(fig, outdir, "marking.png", made)
    plt.close(fig)


def fig_occupancy(plt, runs, resdir, outdir, made):
    """Near vs far live words over time, from one FAR trace run per bench."""
    for bench in sorted({r["bench"] for r in runs}):
        r = next((r for r in runs if r["mode"] == "trace"
                  and r["bench"] == bench and r["config"] == "FAR-LOCAL"
                  and r.get("series")), None)
        if r is None:
            continue
        path = os.path.join(resdir, r["series"])
        if not os.path.exists(path):
            continue
        last = {}
        pts = collections.defaultdict(list)
        with open(path) as f:
            for row in csv.DictReader(f):
                last[row["counter"]] = int(row["value"])
                t = float(row["time_s"])
                need = ("major_heap_pool_live_words", "major_heap_large_words",
                        "far_heap_live_words", "far_heap_words")
                if row["counter"] == "far_heap_frag_words" and \
                        all(n in last for n in need):
                    far_live = last["far_heap_live_words"]
                    near_live = (last["major_heap_pool_live_words"]
                                 + last["major_heap_large_words"] - far_live)
                    pts["near live"].append((t, near_live * 8 / 2**20))
                    pts["far live"].append((t, far_live * 8 / 2**20))
                    pts["far heap size"].append(
                        (t, last["far_heap_words"] * 8 / 2**20))
        if not pts:
            continue
        fig, ax = plt.subplots(figsize=(5.6, 2.6))
        for i, (name, xy) in enumerate(pts.items()):
            xs, ys = zip(*xy)
            ax.plot(xs, ys, color=SERIES[i], label=name,
                    linestyle="--" if name == "far heap size" else "-",
                    drawstyle="steps-post")
        ax.set_xlabel("time (s)")
        ax.set_ylabel("MB")
        ax.set_title(f"Heap occupancy, {bench} (FAR-LOCAL, f={r['f']})",
                     loc="left")
        ax.legend(fontsize=8)
        save(fig, outdir, f"occupancy_{bench}.png", made)
        plt.close(fig)



# ------------------------------------------------------- migration suite

def mig_runs(runs):
    """{(base point, config): {"migrate"|"direct": {mode: [runs]}}} for the
    old_into_far runs of --suite migration (params carry "direct")."""
    g = collections.defaultdict(
        lambda: {"migrate": collections.defaultdict(list),
                 "direct": collections.defaultdict(list)})
    for r in runs:
        p = r["params"]
        if r["bench"] != "old_into_far" or "direct" not in p \
                or not r["config"].startswith("FAR"):
            continue
        base = json.dumps({k: v for k, v in p.items() if k != "direct"},
                          sort_keys=True)
        g[(base, r["config"])]["direct" if p["direct"] else "migrate"][
            r["mode"]].append(r)
    return {k: v for k, v in g.items() if v["migrate"] and v["direct"]}


def mig_label(base):
    p = json.loads(base)
    s = p["size"]
    lab = f"2^{s.bit_length() - 1}" if s & (s - 1) == 0 else str(s)
    return lab + " cells" + (f", {p['ballast']}MB ballast"
                             if p.get("ballast") else "")


def mig_order(base):
    p = json.loads(base)
    return (p.get("ballast", 0), p["size"])


def vals(rs, key, default=None):
    return [r.get(key, default) for r in rs if r.get(key, default) is not None]


def migration_table(runs, nboot, rng, outdir):
    g = mig_runs(runs)
    if not g:
        return {}
    rows, out = [], {}
    for (base, cfg) in sorted(g, key=lambda k: (mig_order(k[0]),
                                                CONFIG_ORDER.index(k[1]))):
        m, d = g[(base, cfg)]["migrate"], g[(base, cfg)]["direct"]
        res = {}
        for key in ("kernel_s", "gc_s", "build_s", "access_s"):
            a, b = vals(m["timing"], key), vals(d["timing"], key)
            med_a, med_b = median(a), median(b)
            ov = med_a / med_b - 1 if med_b else float("nan")
            lo, hi = boot_ratio_ci(a, b, nboot, rng)
            res[key] = (med_a, med_b, ov, lo, hi)
        tm, td = m["trace"], d["trace"]
        reach = median(vals(tm, "far_reachable_words"))
        res["compactions"] = median(vals(tm, "trace.compaction.count", 0))
        res["direct_compactions"] = median(vals(td, "trace.compaction.count",
                                                0))
        res["empty"] = median(vals(tm, "trace.far_migrated_words.zeros", 0))
        res["ratio"] = median(vals(tm, "trace.far_migrated_words.sum", 0)) \
            / reach if reach else float("nan")
        res["far_migrate_s"] = median(vals(tm, "trace.far_migrate.total_s",
                                           0.0))
        res["compaction_s"] = median(vals(tm, "trace.compaction.total_s", 0.0))
        res["max_pause_s"] = median(vals(tm, "trace.compaction.max_s", 0.0))
        res["all_far"] = all(r.get("cell_far") and r.get("first_list_far")
                             for r in m["timing"] + d["timing"])
        out[(base, cfg)] = res
        k, gcs, acc = res["kernel_s"], res["gc_s"], res["access_s"]
        rows.append([mig_label(base), cfg, len(m["timing"]), len(d["timing"]),
                     fmt(k[1]), fmt(k[0]), fmt(k[0] - k[1]),
                     fmt(k[2] * 100), fmt(k[3] * 100), fmt(k[4] * 100),
                     fmt(gcs[2] * 100), fmt(acc[2] * 100), fmt(acc[3] * 100),
                     fmt(acc[4] * 100), fmt(res["far_migrate_s"]),
                     fmt(res["compaction_s"]), fmt(res["max_pause_s"]),
                     fmt(res["compactions"]), fmt(res["direct_compactions"]),
                     fmt(res["empty"]), fmt(res["ratio"]), res["all_far"]])
    header = ["point", "config", "n_mig", "n_direct", "direct_kernel_s",
              "migrate_kernel_s", "added_s", "added_pct", "ci_lo_pct",
              "ci_hi_pct", "gc_added_pct", "access_diff_pct", "access_ci_lo",
              "access_ci_hi", "far_migrate_s", "compaction_s",
              "max_compaction_pause_s", "compactions", "direct_compactions",
              "empty_compactions", "migrated_per_reachable", "all_far"]
    write_csv(os.path.join(outdir, "migration.csv"), header, rows)
    tex_cols = [0, 1, 4, 5, 7, 11, 17, 19, 20]
    write_tex(os.path.join(outdir, "migration.tex"),
              ["point", "config", "direct s", "migrating s", "added %",
               "access diff %", "compactions", "empty", "moved/reachable"],
              [[r[i] for i in tex_cols] for r in rows],
              "old_into_far, migrating vs built straight into far memory "
              "(the no-migration oracle): time migration adds, steady-state "
              "access difference, compactions that moved nothing, and words "
              "moved per far-reachable word (1 = each value moved once).")
    return out


def fig_mig_overhead(plt, mig, outdir, made):
    """Per point and far config: total time added over the oracle (dot, with
    CI) and what the traces attribute it to (stacked bars)."""
    cfgs = [c for c in ("FAR-LOCAL", "FAR-REMOTE")
            if any(k[1] == c for k in mig)]
    bases = sorted({k[0] for k in mig}, key=mig_order)
    fig, axes = plt.subplots(1, len(cfgs), sharey=True, squeeze=False,
                             figsize=(3.4 * len(cfgs), 0.45 * len(bases) + 1.2))
    parts = [("far_migrate", SERIES[1]), ("rest of compaction", SERIES[0]),
             ("unattributed", GRID)]
    for ax, cfg in zip(axes[0], cfgs):
        for j, base in enumerate(bases):
            res = mig.get((base, cfg))
            if not res:
                continue
            k = res["kernel_s"]
            added = k[0] - k[1]
            fm = res["far_migrate_s"]
            rest = max(0.0, res["compaction_s"] - fm)
            other = added - fm - rest
            left = 0.0
            for (name, color), w in zip(parts, (fm, rest, max(0.0, other))):
                ax.barh(j, w, left=left, height=0.6, color=color,
                        edgecolor="white", linewidth=1,
                        label=name if j == 0 else None)
                left += w
            lo, hi = k[1] * (1 + k[3]), k[1] * (1 + k[4])
            ax.errorbar([added], [j],
                        xerr=[[max(0, added - (lo - k[1]))],
                              [max(0, (hi - k[1]) - added)]],
                        fmt="o", color=TEXT, markersize=4, elinewidth=0.8,
                        capsize=2, label="measured total" if j == 0 else None)
            ax.annotate(f"{k[2] * 100:+.0f}%",
                        (max(left, k[1] * (1 + k[4]) - k[1]
                             if k[4] == k[4] else added), j),
                        xytext=(6, 0), textcoords="offset points",
                        va="center", fontsize=7, color=TEXT2)
        ax.axvline(0, color=TEXT2, linewidth=0.8)
        ax.set_title(cfg, loc="left")
        ax.set_xlabel("time added vs direct-to-far (s)")
    axes[0][0].set_yticks(range(len(bases)), [mig_label(b) for b in bases])
    axes[0][0].invert_yaxis()
    for ax in axes[0]:
        ax.margins(x=0.15)
    fig.legend(*axes[0][0].get_legend_handles_labels(), fontsize=7,
               loc="upper center", ncol=4, bbox_to_anchor=(0.5, 0.0))
    fig.suptitle("What migrating costs over the no-migration oracle "
                 "(old_into_far, 20 rounds)", x=0.02, y=1.04, ha="left",
                 fontsize=10)
    save(fig, outdir, "migration_overhead.png", made)
    plt.close(fig)


def fig_mig_per_compaction(plt, runs, resdir, outdir, made):
    """Words moved by each compaction / words in one round's list: 1.0 means
    each compaction moves exactly the new list, nothing twice, nothing
    wasted (0 would be an empty compaction)."""
    seen = {}
    for r in runs:
        p = r["params"]
        if r["bench"] == "old_into_far" and p.get("direct") is False \
                and r["config"] == "FAR-LOCAL" and r["mode"] == "trace" \
                and r.get("series"):
            base = json.dumps({k: v for k, v in p.items() if k != "direct"},
                              sort_keys=True)
            seen.setdefault(base, r)
    if not seen:
        return
    fig, ax = plt.subplots(figsize=(5.6, 2.6))
    for i, base in enumerate(sorted(seen, key=mig_order)[:len(SERIES)]):
        r = seen[base]
        path = os.path.join(resdir, r["series"])
        if not os.path.exists(path):
            continue
        per_round = r["params"]["size"] * 5
        ys = []
        with open(path) as f:
            for row in csv.DictReader(f):
                if row["counter"] == "far_migrated_words":
                    ys.append(int(row["value"]) / per_round)
        ax.plot(range(1, len(ys) + 1), ys, color=SERIES[i], marker="o",
                markersize=3, label=mig_label(base))
    ax.axhline(1, color=TEXT2, linewidth=0.8, linestyle="--")
    ax.set_ylim(bottom=0)
    ax.set_xlabel("compaction (lines overlap when every point moves "
                  "exactly one list)")
    ax.xaxis.set_major_locator(
        plt.matplotlib.ticker.MaxNLocator(integer=True))
    ax.set_ylabel("words moved / one list")
    ax.set_title("Each compaction moves only the new list (FAR-LOCAL)",
                 loc="left")
    ax.legend(fontsize=7)
    save(fig, outdir, "migration_per_compaction.png", made)
    plt.close(fig)


def fig_mig_access(plt, mig, outdir, made, band=0.5, lim=2.0):
    """Steady-state read time of migrated vs directly placed data: dots with
    95% CIs on a fixed +-lim% axis, so that noise-sized differences look
    like what they are, against a shaded +-band% negligible zone."""
    cfgs = [c for c in ("FAR-LOCAL", "FAR-REMOTE")
            if any(k[1] == c for k in mig)]
    bases = sorted({k[0] for k in mig}, key=mig_order)
    fig, ax = plt.subplots(figsize=(5.6, 0.42 * len(bases) + 1.3))
    ax.axvspan(-band, band, color=GRID, alpha=0.6, linewidth=0,
               label=f"within \u00b1{band:g}%")
    ax.axvline(0, color=TEXT2, linewidth=0.8)
    worst = 0.0
    h = 0.36 / max(1, len(cfgs) - 1)
    for i, cfg in enumerate(cfgs):
        ys, xs, err = [], [], [[], []]
        for j, base in enumerate(bases):
            a = mig.get((base, cfg), {}).get("access_s")
            if not a:
                continue
            ov, lo, hi = (v * 100 for v in a[2:5])
            worst = max(worst, abs(ov))
            ys.append(j + (i - (len(cfgs) - 1) / 2) * h)
            xs.append(ov)
            err[0].append(max(0, ov - lo) if lo == lo else 0)
            err[1].append(max(0, hi - ov) if hi == hi else 0)
        ax.errorbar(xs, ys, xerr=err, fmt="o", color=CONFIG_COLOR[cfg],
                    markersize=5, elinewidth=1, capsize=2, label=cfg)
    ax.set_xlim(-max(lim, worst * 1.2), max(lim, worst * 1.2))
    ax.set_yticks(range(len(bases)), [mig_label(b) for b in bases])
    ax.set_ylim(len(bases) - 0.5, -0.5)
    ax.set_xlabel("steady-state read time, migrated vs placed far directly "
                  "(%)\n< 0: migrated reads faster; median, 95% CI")
    ax.set_title(f"After migration, reads are as fast as direct placement "
                 f"(all within \u00b1{max(worst, 0.01):.2g}%)", loc="left",
                 fontsize=9)
    ax.legend(fontsize=7, loc="lower right")
    save(fig, outdir, "migration_access.png", made)
    plt.close(fig)

# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("resdir")
    ap.add_argument("--out")
    ap.add_argument("--boot", type=int, default=2000,
                    help="bootstrap resamples (default 2000)")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    runs, dropped, meta = load(args.resdir)
    if not runs:
        sys.exit("no usable runs")
    outdir = args.out or os.path.join(args.resdir, "analysis")
    os.makedirs(outdir, exist_ok=True)
    rng = random.Random(args.seed)
    labels = label_points({point_key(r) for r in runs})
    fs = thresholds(runs)

    overhead = summary(runs, labels, args.boot, rng, outdir)
    decomp = decomposition(runs, labels, outdir)
    gc = gc_table(runs, labels, outdir)
    mig = migration_table(runs, args.boot, rng, outdir)

    made = []
    plt = mpl()
    if plt is None:
        print("matplotlib not found: tables only "
              "(conda install -c conda-forge matplotlib)", file=sys.stderr)
    else:
        fig_overhead(plt, overhead, labels, fs, outdir, made)
        fig_gc(plt, gc, labels, outdir, made)
        fig_pause(plt, runs, outdir, made)
        fig_edges(plt, runs, outdir, made)
        fig_access(plt, runs, labels, fs, outdir, made)
        fig_marking(plt, overhead, labels, outdir, made)
        fig_occupancy(plt, runs, args.resdir, outdir, made)
        if mig:
            fig_mig_overhead(plt, mig, outdir, made)
            fig_mig_per_compaction(plt, runs, args.resdir, outdir, made)
            fig_mig_access(plt, mig, outdir, made)

    # Report
    configs = collections.Counter(r["config"] for r in runs)
    print(f"{len(runs)} runs ({', '.join(f'{c}: {n}' for c, n in sorted(configs.items()))})"
          + (f"; dropped {dict(dropped)}" if dropped else ""))
    print(f"host {meta.get('host')}, NUMA nodes {meta.get('numa_nodes')}, "
          f"pinned {meta.get('pinned', '?')}, perf events "
          f"{len(meta.get('perf_events') or [])}")
    if not any(k.startswith("trace.far_") for r in runs for k in r):
        print("warning: no far counters in the traces: was the switch built "
              "from STRATA-5.5.0-instrument-gc?", file=sys.stderr)
    if any(r.get("trace.lost_events", 0) for r in runs):
        print("warning: some trace runs lost events (ring overflow)",
              file=sys.stderr)
    print("\nmechanism (FAR-LOCAL - NEAR) and interconnect (FAR-REMOTE - "
          "FAR-LOCAL), % of NEAR:")
    for row in decomp:
        print(f"  {row[0]:<40} f={row[1]!s:<2} mech {fmt(row[5], 3):>7}%  "
              f"inter {fmt(row[6], 3):>7}%")
    if mig:
        print("\nmigration vs direct-to-far (old_into_far): added time, "
              "steady-state access, compactions (empty), moved/reachable:")
        for (base, cfg), res in sorted(mig.items(),
                                       key=lambda kv: (mig_order(kv[0][0]),
                                                       kv[0][1])):
            k, a = res["kernel_s"], res["access_s"]
            print(f"  {mig_label(base):<28} {cfg:<10} +{fmt(k[2] * 100)}% "
                  f"[{fmt(k[3] * 100)}, {fmt(k[4] * 100)}]  access "
                  f"{fmt(a[2] * 100)}%  compactions {fmt(res['compactions'])}"
                  f" ({fmt(res['empty'])} empty; direct "
                  f"{fmt(res['direct_compactions'])})  moved/reachable "
                  f"{fmt(res['ratio'])}"
                  + ("" if res["all_far"] else "  NOT ALL FAR"))
    print(f"\nwrote {outdir}: summary.csv/.tex, decomposition.csv/.tex, "
          f"gc.csv" + (", migration.csv/.tex" if mig else "")
          + (", " + ", ".join(made) if made else ""))


if __name__ == "__main__":
    main()
