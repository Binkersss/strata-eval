#!/usr/bin/env python3
"""Run the far-memory microbenchmark matrix and record one JSON line per run.

    ./run.py [--quick] [--suite full|migration] [--bench B,...] [--configs C,...] [--f 1,0]
             [--reps N] [--trace-reps N] [--switch S] [--stock-switch S]

Configurations (every run is pinned to the CPUs of node 0):
  NEAR        fork, no far annotations                      baseline
  FAR-LOCAL   fork, far arrays on node 0 (OCAMLRUNPARAM N=0)  mechanism cost
  FAR-REMOTE  fork, far arrays on node 1 (N=1)               + interconnect
  STOCK       stock OCaml 5.5, near (needs --stock-switch)   marking-check cost
FAR-REMOTE is skipped on single-node machines.

Each (bench, params, config, f) point runs --reps timing runs (plain, under
`perf stat` when available) and --trace-reps runs under far_trace (GC spans
and counters, per-node RSS, heap-size series). Timing and trace runs are kept
apart so that tracing never perturbs the timings.

Output: results/<timestamp>/{meta.json,runs.jsonl,series/*.csv}
Only the Python standard library is used.

Environment (same as install-switch.sh): OPAMROOT, defaulting to this
repository's .opam when it exists; NUMA_PREFIX, defaulting to $CONDA_PREFIX
when it has include/numa.h. opam and numactl must be on PATH (e.g. the conda
env from README.md is active).
"""

import argparse
import datetime
import glob
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH_DIR = os.path.join(HERE, "bench")

# (bench, params) points. Sizes are elements; see bench/bench.ml.
MATRIX = [
    ("stream", {"size": 1 << 27, "iters": 10}),
    ("gather", {"size": 1 << 27, "iters": 1}),
    ("chase_int", {"size": 1 << 25, "iters": 1}),
    ("chase_boxed", {"size": 1 << 22, "iters": 4}),
] + [
    ("boxed_store", {"size": 1 << 20, "iters": 100, "rate": r})
    for r in (0.01, 0.1, 0.5, 1.0)
] + [
    ("old_into_far", {"size": s, "iters": 20, "ballast": 0})
    for s in (1 << 14, 1 << 16, 1 << 18)
] + [
    ("old_into_far", {"size": 1 << 16, "iters": 20, "ballast": b})
    for b in (256, 1024)
] + [
    ("old_into_far", {"size": 1 << 16, "iters": 20, "ballast": 0,
                      "compact": True}),
    ("frag", {"size": 1 << 16, "iters": 10}),
]

# --suite migration: does the far heap's migration add work beyond what
# placing the data far needs? Each old_into_far point runs migrating (old
# near lists linked from far memory, moved by marking-triggered compaction)
# and direct (the no-migration oracle: same lists built straight into far
# memory). Direct points run in the FAR configs only. Ballast grows the near
# heap that each compaction forwards.
MIGRATION_MATRIX = [
    ("old_into_far", {"size": s, "iters": 20, "ballast": b, "direct": d})
    for s, b in ((1 << 14, 0), (1 << 16, 0), (1 << 18, 0),
                 (1 << 16, 64), (1 << 16, 256))
    for d in (False, True)
]

PERF_EVENTS = ["cycles", "instructions", "LLC-loads", "LLC-load-misses"]
# Intel names for loads served by remote vs local DRAM; dropped if absent.
PERF_NUMA_EVENTS = ["mem_load_l3_miss_retired.remote_dram",
                    "mem_load_l3_miss_retired.local_dram"]


def setup_env():
    """Point opam at the right root and find libnuma, as install-switch.sh
    does. Returns the libnuma prefix, or None for the system's."""
    local_root = os.path.join(HERE, ".opam")
    if not os.environ.get("OPAMROOT") and os.path.isdir(local_root):
        os.environ["OPAMROOT"] = local_root
    if not shutil.which("opam"):
        sys.exit("opam not found on PATH: activate the conda env that has it "
                 "(see README.md)")
    prefix = os.environ.get("NUMA_PREFIX")
    conda = os.environ.get("CONDA_PREFIX")
    if not prefix and conda and \
            os.path.exists(os.path.join(conda, "include", "numa.h")):
        prefix = conda
    if prefix:
        # The switch is built with an rpath to libnuma (install-switch.sh);
        # this only matters for binaries built without it.
        lib = os.path.join(prefix, "lib")
        old = os.environ.get("LD_LIBRARY_PATH")
        os.environ["LD_LIBRARY_PATH"] = lib + (":" + old if old else "")
    return prefix


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def numa_nodes():
    return sorted(int(os.path.basename(p)[4:])
                  for p in glob.glob("/sys/devices/system/node/node[0-9]*"))


def perf_events():
    if not shutil.which("perf"):
        return []
    ok = []
    for ev in PERF_EVENTS + PERF_NUMA_EVENTS:
        if sh(["perf", "stat", "-x,", "-e", ev, "true"]).returncode == 0:
            ok.append(ev)
    return ok


def build(switch, stock):
    """Build bench.exe and far_trace.exe with [switch]; return their paths."""
    build_dir = "_build_stock" if stock else "_build"
    env = dict(os.environ, FAR_COMPAT="stock" if stock else "fork")
    r = sh(["opam", "exec", "--switch", switch, "--", "dune", "build",
            "--root", BENCH_DIR, "--build-dir", build_dir,
            "--profile", "release"], env=env)
    if r.returncode != 0:
        sys.exit(f"build with switch {switch} failed:\n{r.stdout}{r.stderr}")
    out = os.path.join(BENCH_DIR, build_dir, "default")
    return os.path.join(out, "bench.exe"), os.path.join(out, "far_trace.exe")


def parse_kv(text):
    d = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if not sep or " " in k:
            continue
        for conv in (int, float):
            try:
                v = conv(v)
                break
            except ValueError:
                pass
        if v in ("true", "false"):
            v = v == "true"
        d[k] = v
    return d


def parse_perf(path):
    d = {}
    with open(path) as f:
        for line in f:
            parts = line.strip().split(",")
            if len(parts) < 3 or line.startswith("#"):
                continue
            val, ev = parts[0], parts[2]
            try:
                d["perf." + ev] = int(float(val))
            except ValueError:
                d["perf." + ev] = None  # <not counted> / <not supported>
    return d


def bench_args(bench, params, far):
    a = [bench, "--size", str(params["size"]), "--iters", str(params["iters"])]
    if "rate" in params:
        a += ["--rate", str(params["rate"])]
    if params.get("ballast"):  # MB
        a += ["--ballast", str(params["ballast"])]
    if params.get("compact"):
        a += ["--compact"]
    if params.get("direct"):
        a += ["--direct"]
    if bench == "old_into_far":
        # About 2^26 steady-state reads whatever the size, so access_s is
        # long enough to time.
        a += ["--access",
              str(max(5, (1 << 26) // (params["size"] * params["iters"])))]
    if far:
        a += ["--far"]
    return a


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--switch", default="strata-5.5.0")
    ap.add_argument("--stock-switch", help="opam switch with stock OCaml 5.5")
    ap.add_argument("--suite", choices=["full", "migration"], default="full",
                    help="full: the whole matrix; migration: migrating vs "
                    "direct-to-far old_into_far (migration overhead)")
    ap.add_argument("--bench", help="comma-separated benchmarks to run")
    ap.add_argument("--configs", default="NEAR,FAR-LOCAL,FAR-REMOTE,STOCK")
    ap.add_argument("--f", default="1",
                    help="migration thresholds (OCAMLRUNPARAM f), e.g. 1,0")
    ap.add_argument("--reps", type=int)
    ap.add_argument("--trace-reps", type=int)
    ap.add_argument("--quick", action="store_true",
                    help="1/16 sizes, 3+1 reps: a smoke test, not data")
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    args = ap.parse_args()

    if args.reps is None:
        args.reps = 3 if args.quick else 10
    if args.trace_reps is None:
        args.trace_reps = 1 if args.quick else 3

    numa_prefix = setup_env()
    nodes = numa_nodes()
    configs = args.configs.split(",")
    if "FAR-REMOTE" in configs and len(nodes) < 2:
        print("single NUMA node: skipping FAR-REMOTE", file=sys.stderr)
        configs.remove("FAR-REMOTE")
    if "STOCK" in configs and not args.stock_switch:
        configs.remove("STOCK")
    thresholds = [int(x) for x in args.f.split(",")]

    fork_bin = build(args.switch, stock=False)
    stock_bin = build(args.stock_switch, stock=True) if "STOCK" in configs \
        else None
    pin = ["numactl", "--cpunodebind=0"] if shutil.which("numactl") else []
    if not pin:
        print("warning: numactl not on PATH: runs are NOT pinned to node 0",
              file=sys.stderr)
    events = perf_events()

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(args.out, stamp)
    os.makedirs(os.path.join(outdir, "series"))
    meta = {
        "started": stamp, "host": platform.node(), "uname": platform.uname(),
        "numa_nodes": nodes, "perf_events": events, "args": vars(args),
        "opamroot": os.environ.get("OPAMROOT"), "numa_prefix": numa_prefix,
        "pinned": bool(pin),
        "numactl": sh(["numactl", "-H"]).stdout if pin else None,
        "lscpu": sh(["lscpu"]).stdout if shutil.which("lscpu") else None,
        "switch_pins": sh(["opam", "pin", "list", "--switch",
                           args.switch]).stdout,
        "compiler": sh(["opam", "exec", "--switch", args.switch, "--",
                        "ocamlopt", "-config-var", "version"]).stdout.strip(),
    }
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2, default=str)

    matrix = MIGRATION_MATRIX if args.suite == "migration" else MATRIX
    if args.bench:
        keep = args.bench.split(",")
        matrix = [m for m in matrix if m[0] in keep]

    runs = open(os.path.join(outdir, "runs.jsonl"), "w")
    def point_runs(params):
        return sum(len(thresholds) if c.startswith("FAR")
                   else (0 if params.get("direct") else 1) for c in configs)
    total = sum(point_runs(p) for _, p in matrix) * \
        (args.reps + args.trace_reps)
    n = 0
    for bench, params in matrix:
        if args.quick:
            params = dict(params, size=max(1024, params["size"] // 16))
            if "ballast" in params:
                params["ballast"] //= 16
        for config in configs:
            far = config.startswith("FAR")
            if params.get("direct") and not far:
                continue  # building straight into far needs far memory
            bench_exe, trace_exe = stock_bin if config == "STOCK" \
                else fork_bin
            for f in thresholds:
                # f only matters with far memory; run it once otherwise.
                if not far and f != thresholds[0]:
                    continue
                rtparams = [f"f={f}"] if config != "STOCK" else []
                if config == "FAR-LOCAL":
                    rtparams.append("N=0")
                elif config == "FAR-REMOTE":
                    rtparams.append("N=1")
                cmd = [bench_exe] + bench_args(bench, params, far)
                for mode, reps in (("timing", args.reps),
                                   ("trace", args.trace_reps)):
                    for rep in range(reps):
                        n += 1
                        rec = {"bench": bench, "params": params,
                               "config": config, "f": f, "mode": mode,
                               "rep": rep}
                        rt = list(rtparams)
                        perf_out = None
                        if mode == "trace":
                            rt.append("e=20")  # 8 MiB ring (the most the runtime accepts)
                            series = os.path.join(
                                outdir, "series",
                                f"{bench}-{n}-{config}-f{f}-r{rep}.csv")
                            full = [trace_exe, "--series", series, "--"] + cmd
                            rec["series"] = os.path.relpath(series, outdir)
                        elif events:
                            perf_out = tempfile.mktemp(suffix=".perf")
                            full = ["perf", "stat", "-x,", "-o", perf_out,
                                    "-e", ",".join(events), "--"] + cmd
                        else:
                            full = cmd
                        env = dict(os.environ, OCAMLRUNPARAM=",".join(rt))
                        t0 = time.monotonic()
                        r = sh(pin + full, env=env)
                        rec["wall_s"] = time.monotonic() - t0
                        rec["returncode"] = r.returncode
                        rec["ocamlrunparam"] = env["OCAMLRUNPARAM"]
                        rec.update(parse_kv(r.stdout))
                        if perf_out and os.path.exists(perf_out):
                            rec.update(parse_perf(perf_out))
                            os.remove(perf_out)
                        if r.returncode != 0:
                            rec["stderr"] = r.stderr[-2000:]
                        runs.write(json.dumps(rec) + "\n")
                        runs.flush()
                        status = "ok" if r.returncode == 0 else "FAILED"
                        tag = " direct" if params.get("direct") else ""
                        print(f"[{n}/{total}] {bench}{tag} {config} f={f} {mode}"
                              f" #{rep}: {rec.get('kernel_s', '-')} s {status}",
                              flush=True)
    runs.close()
    print(f"results in {outdir}")


if __name__ == "__main__":
    main()
