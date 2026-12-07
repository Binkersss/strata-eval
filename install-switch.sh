#!/bin/sh
# Install the STRATA OCaml 5.5.0 fork (far memory) as an opam switch.
#
# Usage: install-switch.sh [options]
#   --name NAME       switch name                  (default: strata-5.5.0)
#   --branch BRANCH   branch of the fork to build  (default: STRATA-5.5.0)
#   --url URL         git URL of the fork
#                     (default: git+ssh://git@github.com/HExSA-Lab/ocaml.git)
#   --local DIR       build from a local checkout instead of --url: its
#                     *committed* HEAD is used (uncommitted changes are not)
#   --packages "P.."  extra opam packages to install (default: "dune ocamlfind")
#   --force           delete and recreate the switch if it exists
#   --rebuild         keep the existing switch: re-pin it to --branch/--url
#                     or --local and rebuild the compiler (and what depends
#                     on it). Use this, not plain 'opam reinstall', which
#                     would build without the libnuma flags and fail.
#
# Environment:
#   OPAMROOT     opam root to use. If unset and this repository has a .opam
#                directory (see README.md), that one is used; otherwise opam's
#                default (~/.opam).
#   NUMA_PREFIX  prefix holding include/numa.h and lib/libnuma.so. If unset,
#                $CONDA_PREFIX is used when it has include/numa.h (the conda
#                setup in README.md); otherwise the system's libnuma.
#   CC           C compiler (default: cc)
# With a NUMA prefix, the compiler is built with -L/-rpath to it, so every
# program it builds finds libnuma.so without LD_LIBRARY_PATH.
#
# To rebuild after the fork changes:   install-switch.sh --rebuild [--branch ..]
# (for --local, commit first: the checkout's committed HEAD is built).
#
# POSIX sh only, so it runs under dash, bash and busybox alike.

set -eu

name=strata-5.5.0
branch=STRATA-5.5.0
url=git+ssh://git@github.com/HExSA-Lab/ocaml.git
local_dir=
packages="dune ocamlfind"
force=0
rebuild=0

here=$(cd "$(dirname "$0")" && pwd)

die() { echo "install-switch: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case $1 in
    --name) name=$2; shift 2 ;;
    --branch) branch=$2; shift 2 ;;
    --url) url=$2; shift 2 ;;
    --local) local_dir=$2; shift 2 ;;
    --packages) packages=$2; shift 2 ;;
    --force) force=1; shift ;;
    --rebuild) rebuild=1; shift ;;
    -h|--help) sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

# --- Prerequisites ---------------------------------------------------------

[ "$(uname -s)" = Linux ] || die "far memory needs Linux (libnuma, mbind)"

if [ -z "${OPAMROOT:-}" ] && [ -d "$here/.opam" ]; then
  OPAMROOT=$here/.opam
  export OPAMROOT
fi

command -v opam >/dev/null 2>&1 \
  || die "opam not found: activate the conda env that has it (README.md)," \
         "or install opam >= 2.1 (https://opam.ocaml.org/doc/Install.html)"
opam_major=$(opam --version | cut -d. -f1)
opam_minor=$(opam --version | cut -d. -f2)
[ "$opam_major" -gt 2 ] || { [ "$opam_major" -eq 2 ] && [ "$opam_minor" -ge 1 ]; } \
  || die "opam >= 2.1 required (found $(opam --version))"
[ -d "${OPAMROOT:-$HOME/.opam}" ] \
  || die "no opam root at ${OPAMROOT:-$HOME/.opam}: run 'opam init" \
         "--disable-sandboxing' (with OPAMROOT set, see README.md)"
cowsay "opam root: ${OPAMROOT:-$HOME/.opam}"

cc=${CC:-cc}
command -v "$cc" >/dev/null 2>&1 || die "no C compiler ($cc) found"

numa_hint() {
  if command -v apt-get >/dev/null 2>&1; then echo "sudo apt-get install libnuma-dev"
  elif command -v dnf >/dev/null 2>&1; then echo "sudo dnf install numactl-devel"
  elif command -v yum >/dev/null 2>&1; then echo "sudo yum install numactl-devel"
  elif command -v zypper >/dev/null 2>&1; then echo "sudo zypper install libnuma-devel"
  elif command -v pacman >/dev/null 2>&1; then echo "sudo pacman -S numactl"
  elif command -v xbps-install >/dev/null 2>&1; then echo "sudo xbps-install numactl-devel"
  elif command -v apk >/dev/null 2>&1; then echo "sudo apk add numactl-dev"
  else echo "install the libnuma development package (numa.h, libnuma.so)"
  fi
}

numa_prefix=${NUMA_PREFIX:-}
if [ -z "$numa_prefix" ] && [ -n "${CONDA_PREFIX:-}" ] \
   && [ -f "$CONDA_PREFIX/include/numa.h" ]; then
  numa_prefix=$CONDA_PREFIX
fi
numa_ldflags=
if [ -n "$numa_prefix" ]; then
  [ -f "$numa_prefix/include/numa.h" ] \
    || die "NUMA_PREFIX=$numa_prefix has no include/numa.h"
  ls "$numa_prefix"/lib/libnuma.so* >/dev/null 2>&1 \
    || die "$numa_prefix has no lib/libnuma.so"
  cowsay "libnuma from: $numa_prefix"
  # gcc and clang read CPATH/LIBRARY_PATH; opam passes them to ./configure.
  CPATH=$numa_prefix/include${CPATH:+:$CPATH}
  LIBRARY_PATH=$numa_prefix/lib${LIBRARY_PATH:+:$LIBRARY_PATH}
  export CPATH LIBRARY_PATH
  numa_ldflags="-L$numa_prefix/lib -Wl,-rpath,$numa_prefix/lib "
else
  cowsay "libnuma from: the system"
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
printf '#include <numa.h>\nint main(void){numa_available();return 0;}\n' \
  > "$tmp/t.c"
# shellcheck disable=SC2086
"$cc" "$tmp/t.c" -o "$tmp/t" $numa_ldflags -lnuma >/dev/null 2>&1 \
  || die "libnuma headers/library not found: $(numa_hint)," \
         "or set NUMA_PREFIX (or activate the conda env with libnuma)"
"$tmp/t" || die "a program linked with libnuma does not run (libnuma.so not" \
                "found at run time?)"

if [ -n "$local_dir" ]; then
  [ -d "$local_dir" ] || die "--local: $local_dir is not a directory"
  local_dir=$(cd "$local_dir" && pwd)
  git -C "$local_dir" rev-parse --git-dir >/dev/null 2>&1 \
    || die "--local: $local_dir is not a git checkout"
  [ -f "$local_dir/ocaml-variants.opam" ] \
    || die "--local: no ocaml-variants.opam in $local_dir"
  if ! git -C "$local_dir" diff --quiet HEAD -- 2>/dev/null; then
    echo "warning: $local_dir has uncommitted changes; they will NOT be built" >&2
  fi
  src="git+file://$local_dir#$(git -C "$local_dir" rev-parse HEAD)"
else
  src="$url#$branch"
fi

# --- Switch ----------------------------------------------------------------

[ $force -eq 1 ] && [ $rebuild -eq 1 ] && die "--force or --rebuild, not both"
if opam switch list --short | grep -qx "$name"; then
  if [ $force -eq 1 ]; then
    cowsay "removing existing switch $name"
    opam switch remove -y "$name"
  elif [ $rebuild -eq 0 ]; then
    die "switch $name already exists (use --rebuild to rebuild it from" \
        "--branch/--local, or --force to recreate it)"
  fi
elif [ $rebuild -eq 1 ]; then
  die "--rebuild: no switch $name to rebuild"
fi

if [ $rebuild -eq 0 ]; then
  cowsay "creating empty switch $name"
  opam switch create "$name" --empty --no-switch
fi

# The fork links libnuma; its opam file does not cowsay so, so pass the same
# flags as README.adoc and CI. opam passes these through to ./configure.
# LDFLAGS is also baked into the compiler's link command for user programs,
# so the -rpath reaches every executable it builds.
LIBS=-lnuma
LDFLAGS="-Wl,--no-as-needed ${numa_ldflags}-lnuma"
export LIBS LDFLAGS

cowsay "pinning ocaml-variants to $src"
opam pin add --switch "$name" -y --no-action --kind=git ocaml-variants "$src"

cowsay "building the compiler (this takes a few minutes)"
if [ $rebuild -eq 1 ]; then
  opam reinstall --switch "$name" -y ocaml-variants
else
  opam install --switch "$name" -y ocaml-variants
fi

unset LIBS LDFLAGS
if [ -n "$packages" ]; then
  cowsay "installing $packages"
  # shellcheck disable=SC2086
  opam install --switch "$name" -y $packages
fi

# --- Check -----------------------------------------------------------------

cowsay "checking the installed compiler"
cat > "$tmp/far.ml" <<'EOF'
let () =
  let a = Array.make ~far:true 1024 0 in
  assert (Array.is_far a);
  assert (not (Array.is_far (Array.make 1024 0)));
  print_endline "far arrays: ok"
EOF
(cd "$tmp" && opam exec --switch "$name" -- ocamlfind ocamlopt -package unix \
   far.ml -o far_native >/dev/null 2>&1 \
 || opam exec --switch "$name" -- ocamlopt far.ml -o far_native) \
  || die "could not compile a far-array program with the new switch"
OCAMLRUNPARAM=N=0 "$tmp/far_native" || die "far-array check failed"

nodes=$(ls -d /sys/devices/system/node/node[0-9]* 2>/dev/null | wc -l)
cowsay "done: switch $name ($(opam exec --switch "$name" -- ocamlopt -version))"
echo "    NUMA nodes on this machine: $nodes"
[ "$nodes" -ge 2 ] || echo "    (single node: far memory falls back to unbound; use N=0 for FAR-LOCAL runs)"
[ -z "${OPAMROOT:-}" ] || echo "    opam root:    export OPAMROOT=$OPAMROOT"
echo "    use it with:  eval \$(opam env --switch $name --set-switch)"
