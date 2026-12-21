#!/bin/sh
# The compatibility suite (crates/compat) as CI runs it, nothing skipped: the last release's tag and program fetched,
# this CLI built, every check required. Run from anywhere; extra arguments go to `cargo test` (a test's name, say).
#   ./scripts/compat.sh
#   ./scripts/compat.sh each_cli_reads_each_control_plane_as_its_own
# --stand-in: reading a control plane uses no embedded programs. Keep placeholders under the build target,
# separate from the files used to package or deploy a real CLI.
set -eu
cd "$(dirname "$0")/.."
target=${CARGO_TARGET_DIR:-target}
if [ "${1:-}" = "--stand-in" ]; then
  shift
  mkdir -p "$target/compat-stand-ins"
  SUPERCI_BUILT=$(cd "$target/compat-stand-ins" && pwd)
  export SUPERCI_BUILT
  for crate in crates/programs-*; do
    mkdir -p "$SUPERCI_BUILT/$crate"
    grep -ohE '\("[A-Z0-9_]+", "[^"]+", "[^"]+"\)' "$crate/build.rs" | cut -d '"' -f 4 |
      while read -r built; do
        file="$SUPERCI_BUILT/$crate/$built"
        mkdir -p "$(dirname "$file")"
        [ -e "$file" ] || : > "$file"
      done
  done
fi
./scripts/released-cli.sh --tag
SUPERCI_RELEASED_CLI=$(./scripts/released-cli.sh)
cargo build --locked -q -p superci
# The suite runs each CLI from a new home. Keep its path absolute for an isolated target directory too.
SUPERCI_THIS_CLI="$(cd "$target" && pwd)/debug/superci"
# (The suite's control planes run deep on the test threads' stacks.)
export SUPERCI_RELEASED_CLI SUPERCI_THIS_CLI SUPERCI_COMPAT_REQUIRED=1 SUPERCI_COMPAT_CLIS=1 RUST_MIN_STACK="${RUST_MIN_STACK:-16777216}"
exec cargo test --locked -p superci-compat -- "$@"
