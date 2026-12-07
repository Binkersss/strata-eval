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
#
# To rebuild after the fork changes:   opam reinstall --switch NAME ocaml-variants
# (for --local, commit first; opam re-reads the checkout's HEAD).
#
# POSIX sh only, so it runs under dash, bash and busybox alike.

set -eu

name=strata-5.5.0
branch=STRATA-5.5.0
url=git+ssh://git@github.com/HExSA-Lab/ocaml.git
local_dir=
packages="dune ocamlfind"
force=0

die() { echo "install-switch: $*" >&2; exit 1; }
say() { echo "==> $*"; }

while [ $# -gt 0 ]; do
  case $1 in
    --name) name=$2; shift 2 ;;
    --branch) branch=$2; shift 2 ;;
    --url) url=$2; shift 2 ;;
    --local) local_dir=$2; shift 2 ;;
    --packages) packages=$2; shift 2 ;;
    --force) force=1; shift ;;
    -h|--help) sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done

# --- Prerequisites ---------------------------------------------------------

[ "$(uname -s)" = Linux ] || die "far memory needs Linux (libnuma, mbind)"

command -v opam >/dev/null 2>&1 \
  || die "opam not found: install opam >= 2.1 (https://opam.ocaml.org/doc/Install.html)"
opam_major=$(opam --version | cut -d. -f1)
opam_minor=$(opam --version | cut -d. -f2)
[ "$opam_major" -gt 2 ] || { [ "$opam_major" -eq 2 ] && [ "$opam_minor" -ge 1 ]; } \
  || die "opam >= 2.1 required (found $(opam --version))"
[ -d "${OPAMROOT:-$HOME/.opam}" ] \
  || die "opam is not initialised: run 'opam init' first"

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

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
printf '#include <numa.h>\nint main(void){return numa_available();}\n' \
  > "$tmp/t.c"
"$cc" "$tmp/t.c" -o "$tmp/t" -lnuma >/dev/null 2>&1 \
  || die "libnuma headers/library not found: $(numa_hint)"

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

if opam switch list --short | grep -qx "$name"; then
  if [ $force -eq 1 ]; then
    say "removing existing switch $name"
    opam switch remove -y "$name"
  else
    die "switch $name already exists (use --force to recreate, or" \
        "'opam reinstall --switch $name ocaml-variants' to rebuild)"
  fi
fi

say "creating empty switch $name"
opam switch create "$name" --empty --no-switch

# The fork links libnuma; its opam file does not say so, so pass the same
# flags as README.adoc and CI. opam passes these through to ./configure.
LIBS=-lnuma
LDFLAGS="-Wl,--no-as-needed -lnuma"
export LIBS LDFLAGS

say "pinning ocaml-variants to $src"
opam pin add --switch "$name" -y --no-action --kind=git ocaml-variants "$src"

say "building the compiler (this takes a few minutes)"
opam install --switch "$name" -y ocaml-variants

unset LIBS LDFLAGS
if [ -n "$packages" ]; then
  say "installing $packages"
  # shellcheck disable=SC2086
  opam install --switch "$name" -y $packages
fi

# --- Check -----------------------------------------------------------------

say "checking the installed compiler"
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
say "done: switch $name ($(opam exec --switch "$name" -- ocamlopt -version))"
echo "    NUMA nodes on this machine: $nodes"
[ "$nodes" -ge 2 ] || echo "    (single node: far memory falls back to unbound; use N=0 for FAR-LOCAL runs)"
echo "    use it with:  eval \$(opam env --switch $name --set-switch)"
