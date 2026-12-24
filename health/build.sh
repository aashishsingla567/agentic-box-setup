#!/usr/bin/env bash
# Builds devbox-health: health/build.sh [OUTPUT]
#
# Rattle has no official binary, and building its compiler needs 32 GB of memory. This takes a
# community build instead. Four people published one, and all four have the hash below. It runs
# with no network, and sees no file but its own.
set -euo pipefail

commit=3237c1496bb7566637d2bacf51c67d8c984d4e56
compiler=https://github.com/DilipRenkila/rattle/releases/download/bootstrap-3237c149/rattle-x86_64-linux
sha256=f33002fbf311d44a0c1d4df229dbcbed5bdb06e401a992fb12f615fdc35747e0

here=$(dirname "$(realpath "${BASH_SOURCE[0]}")")
output=${1:-$here/../build/devbox-health}
cache=${XDG_CACHE_HOME:-$HOME/.cache}/devbox-health/$commit
objects=$cache/objects
mkdir -p "$objects" "$(dirname "$output")"

if [ ! -e "$cache/rattle" ]; then
  curl -fsSL "$compiler" -o "$cache/rattle.new"
  echo "$sha256  $cache/rattle.new" | sha256sum --check --quiet
  chmod +x "$cache/rattle.new"
  mv "$cache/rattle.new" "$cache/rattle"
fi
if [ ! -e "$cache/library" ]; then
  rm -rf "$cache/library.new"
  mkdir "$cache/library.new"
  curl -fsSL "https://codeload.github.com/anthropics/rattle/tar.gz/$commit" |
    tar -xz -C "$cache/library.new" --strip-components=3 "rattle-$commit/rattle/library"
  mv "$cache/library.new" "$cache/library"
fi

rattle() {
  bwrap --unshare-all --die-with-parent --clearenv --proc /proc --dev /dev \
    --ro-bind "$cache/rattle" /rattle --ro-bind "$cache/library" /library --ro-bind "$here/src" /src \
    --bind "$objects" /objects --chdir /objects /rattle "$@"
}

# crate NAME ROOT DEPENDENCY...
standard=core,os,access,heap,global,alloc,std
crate() {
  local name=$1 source=$2 interfaces=() exports=()
  shift 2
  for dependency; do
    interfaces+=(--interface "$dependency.rti" --codegen-interface "$dependency.rtc")
    exports+=("$dependency.rtg")
  done
  rattle interface --crate-name "$name" --library-crates "$standard" \
    --output "$name.rti" --codegen-output "$name.rtc" "${interfaces[@]}" "$source"
  rattle bodies --crate-name "$name" --library-crates "$standard" \
    --output "$name.rtb" --export-output "$name.rtg" "${interfaces[@]}" "$source"
  rattle object --crate-name "$name" --library-crates "$standard" --threads 2 \
    --output "$name.rts" "$name.rtb" "${exports[@]}"
}

if [ ! -e "$objects/std.rts" ]; then
  crate core /library/core/src/lib.rt
  crate os /library/os/src/lib.rt core
  crate access /library/access/src/lib.rt core os
  crate heap /library/heap/src/lib.rt core os access
  crate global /library/global/src/lib.rt core
  crate alloc /library/alloc/src/lib.rt core global
  crate std /library/std/src/lib.rt core os access heap global alloc
fi

crate health /src/main.rt core os access heap global alloc std
linked=(core.rts os.rts access.rts heap.rts global.rts alloc.rts std.rts health.rts)
rattle imports --crate-name health --output imports.o "${linked[@]}"
gcc -static "$objects/imports.o" -o "$objects/image"
rattle link --unproved --crate-name health --output devbox-health --image image "${linked[@]}"
install -m 755 "$objects/devbox-health" "$output"
echo "built $(realpath "$output")"
