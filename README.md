# STRATA far-memory evaluation

Measures what far placement costs **beyond the socket interconnect** —
migration, promotion into far memory, the marking check, far defragmentation —
compared with running the same program entirely in near memory.

## 1. Install the STRATA compiler as an opam switch

Needs Linux, opam >= 2.1 (initialised), a C compiler and the libnuma
development package (`libnuma-dev` / `numactl-devel` / `numactl`; the script
prints the right command for your distro if it is missing).

To get opam on a general HPC host, it is probably best to use conda to install
the opam package, and then set `$OPAMROOT` to this repos directory. Of course,
this approach can be adapted to many different package managers, or even the
install script provided by OCaml.

```sh
# From the repository root
conda create -p ./.conda -c conda-forge opam
conda activate ./.conda

# Keep opam's switches, packages, and config in this repo
export OPAMROOT="$PWD/.opam"
opam init --disable-sandboxing -y
```

To get libnuma-dev you can install it to the same conda environment.

```sh
conda install -c conda-forge libnuma numactl

# verify the headers are there
ls "$CONDA_PREFIX/include/numa.h"
```

The scripts (`install-switch.sh` and `run.py`) pick this setup up on their
own, as long as the conda env is active (so `opam` and `numactl` are on
`PATH`):

- **opam root:** `$OPAMROOT` if set, otherwise this repository's `.opam` if it
  exists, otherwise opam's default `~/.opam`.
- **libnuma:** `$NUMA_PREFIX` if set (any prefix with `include/numa.h` and
  `lib/libnuma.so`), otherwise `$CONDA_PREFIX` if it has `include/numa.h`,
  otherwise the system's. With a prefix, the compiler is built with
  `-L`/`-rpath` to it, so the benchmarks (and anything else the switch builds)
  find `libnuma.so` without `LD_LIBRARY_PATH`.

Now you can install our fork of OCaml as an Opam switch.

```sh
./install-switch.sh --branch STRATA-5.5.0-instrument-gc   # what the eval needs
./install-switch.sh                         # HExSA-Lab/ocaml, branch STRATA-5.5.0
./install-switch.sh --local ../STRATA-5.5.0-gc-semantics  # a local checkout's
                                                          # committed HEAD
eval $(opam env --switch strata-5.5.0 --set-switch)
```

The far-memory spans and counters in the traces need
`STRATA-5.5.0-instrument-gc` (or a later branch built on it).

It creates switch `strata-5.5.0` (`--name` to change), pins `ocaml-variants`
to the fork, builds it linked against libnuma (`LIBS=-lnuma`,
`LDFLAGS=-Wl,--no-as-needed -lnuma`, as in the fork's README and CI), installs
`dune` and `ocamlfind` (`--packages` to change), and checks that a far array
really is far. Any opam package then installs on top as usual, so larger
programs build like with any other compiler.

After the fork changes, rebuild the existing switch with
`./install-switch.sh --rebuild --branch ...` (or `--rebuild --local DIR`;
commit first, only the committed HEAD is built). Don't use plain
`opam reinstall ocaml-variants`: it builds without the libnuma flags and fails
to link. `--force` recreates the switch from scratch.

The script also creates `stock-5.5.0`, a stock OCaml 5.5.0 switch with the
same packages, as the baseline for the `STOCK` config
(`./run.py --stock-switch stock-5.5.0`). `--stock-name` renames it;
`--no-stock` skips it. Re-running the script keeps switches that already
exist and only adds what is missing, so on a machine that has only the STRATA
switch, `./install-switch.sh` just adds the stock one.

## 2. Method

| Config       | Far annotations | Far region      | Difference measures              |
|--------------|-----------------|-----------------|----------------------------------|
| `NEAR`       | off             | —               | baseline                         |
| `FAR-LOCAL`  | on              | node 0 (`N=0`)  | `FAR-LOCAL − NEAR`: runtime mechanism |
| `FAR-REMOTE` | on              | node 1 (`N=1`)  | `FAR-REMOTE − FAR-LOCAL`: interconnect |
| `STOCK`      | (stock OCaml)   | —               | `NEAR − STOCK`: marking check    |

All runs are pinned to node 0's CPUs (`numactl --cpunodebind=0`). `FAR-LOCAL`
works on a single-node machine, so everything but `FAR-REMOTE` can be developed
on a laptop. `--f 1,0` adds the automatic-migration threshold as a sweep.

Timing runs (under `perf stat` if available) and trace runs (under
`far_trace`) are separate, so tracing never perturbs timings.

## 3. Benchmarks (`bench/bench.ml`)

| Bench          | Measures                                                        |
|----------------|-----------------------------------------------------------------|
| `stream`       | sequential read bandwidth                                       |
| `gather`       | independent random reads                                        |
| `chase_int`    | dependent random reads (latency)                                |
| `chase_boxed`  | pointer chase through boxed nodes; `build_s` includes promotion |
| `boxed_store`  | storing fresh values at `--rate`: promotion, remembered set, edges |
| `old_into_far` | linking old near data from far: marking-triggered migration; `--ballast` grows the heap, `--compact` uses `Gc.compact` |
| `frag`         | mixed-size alloc/free then compaction: far defragmentation      |

`bench.exe NAME [--far] [--size N] [--iters N] ...` prints `key=value` lines;
`kernel_s` is the measured part. The same sources build with stock OCaml
(`FAR_COMPAT=stock dune build`), with `--far` refused.

`far_trace.exe [--series FILE] -- PROG ARGS` runs PROG with runtime_events
and reports per-phase span totals/max/p50/p99 (e.g. `far_migrate`,
`compaction_evacuate_far`, `compaction_forward`, `minor`), counter
sums/max/last (e.g. `far_edges`, `far_migrated_words`, `far_promoted_words`,
`far_heap_live_words`), and peak resident pages per NUMA node. The far
spans/counters need the instrumented runtime (fork branch with the
runtime_events commit).

## 4. Running

```sh
./run.py --quick                          # smoke test (~5 min)
./run.py                                  # full matrix, 10 timing + 3 trace reps
./run.py --bench old_into_far --f 1,0 --stock-switch stock-5.5.0
./run.py --suite migration                # migration overhead (~15-20 min)
```

`--suite migration` checks that the far heap's migration does no
unnecessary work. Each `old_into_far` point runs twice. The migrating run
links old near lists from far memory and lets marking-triggered compaction
move them. The direct run (`--direct`, the no-migration oracle) builds the
same lists straight into far memory, so they end up placed the same way
without any migration. `analyze.py` then writes `migration.csv/.tex`,
`migration_overhead.png` (time added over the oracle: `far_migrate`, the
rest of compaction, unattributed), `migration_per_compaction.png` (words
moved per compaction relative to one list; 1.0 means nothing moves twice)
and `migration_access.png` (steady-state reads, migrated vs direct). Empty
compactions (`trace.far_migrated_words.zeros`) should be 0.

Results go to `results/<timestamp>/`: `meta.json` (machine, NUMA layout,
perf events, compiler pin), `runs.jsonl` (one object per run: config, params,
`wall_s`, the benchmark's and far_trace's keys, `perf.*`), and `series/*.csv`
(heap sizes over time from trace runs).

Notes:
- The runtime_events ring is capped at `e=20` (8 MiB/domain); larger values
  make the runtime or the consumer fail.
- `far_trace` waits for the runtime to finish writing its ring's metadata
  before attaching: attaching earlier cached a zeroed header and made every
  read fail ("corrupt stream"), which is what `trace.read_errors=1` used to
  flag. `trace.read_errors` should now stay 0; if it is 1, that run's trace is
  incomplete (its timings are fine) and analyze.py drops it.
  `trace.reattaches` counts the fallback re-attach before any event was read.
