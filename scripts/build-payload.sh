#!/usr/bin/env bash
#
# Assemble the payload root: the tree the smoke gate runs and the release packs.
#
# Contract (see LAUNCHING.md):
#
#   bash scripts/build-payload.sh <version> <output-root> [<input-dir>]
#
# For this pure-python project the build step produces a wheel in dist/. The
# payload is:
#
#   <root>/bin/desk-camera-mcp   shim that picks an interpreter and runs the app
#   <root>/app/                  the package + dependencies installed for the
#                                release target (aarch64-apple-darwin)
#
# Why a directory and not a zipapp: the MCP SDK depends on pydantic-core, a
# compiled extension. Python cannot import a .so out of a zip archive, so the
# app is installed unpacked next to the shim. The shim probes the host's python3
# for one whose ABI matches the bundled wheels.
#
# Target platforms are overridable with PAYLOAD_PLATFORMS for local testing:
#   PAYLOAD_PLATFORMS="linux_x86_64:3.12:cp312" (space-separated
#   <platform>:<python-version>:<abi> triples).
set -euo pipefail

VERSION="${1:?usage: build-payload.sh <version> <output-root> [<input-dir>]}"
ROOT="${2:?usage: build-payload.sh <version> <output-root> [<input-dir>]}"
INPUT_DIR="${3:-dist}"

case "$ROOT" in
  "" | "." | "/" | "$INPUT_DIR")
    echo "build-payload: refusing to assemble into '$ROOT'" >&2
    exit 2
    ;;
esac

if [ ! -d "$INPUT_DIR" ]; then
  echo "build-payload: no input directory '$INPUT_DIR' - nothing to assemble" >&2
  exit 1
fi

# The release target is aarch64-apple-darwin. Ship wheels for the two CPython
# versions the Mac Studio may run (Homebrew python 3.13/3.14).
PLATFORMS="${PAYLOAD_PLATFORMS:-macosx_11_0_arm64:3.13:cp313 macosx_11_0_arm64:3.14:cp314}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

WHEEL="$(find "$INPUT_DIR" -maxdepth 1 -name 'desk_camera_mcp-*.whl' | sort | head -1)"
if [ -z "$WHEEL" ]; then
  echo "build-payload: no desk_camera_mcp wheel in '$INPUT_DIR'" >&2
  exit 1
fi

echo "build-payload: assembling $WHEEL -> '$ROOT' (version ${VERSION})"

rm -rf "$ROOT"
mkdir -p "$ROOT/app" "$ROOT/bin"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

for spec in $PLATFORMS; do
  IFS=: read -r plat pyver abi <<<"$spec"
  echo "build-payload: installing for $plat python $pyver ($abi)"
  # Install each ABI into its own staging dir, then merge: installing twice
  # into the same target lets pip's uninstall step remove the other ABI's
  # compiled extension (.so names differ per ABI, so merging keeps both).
  stage="$WORK/$abi"
  mkdir -p "$stage"
  "$PYTHON_BIN" -m pip install --quiet --no-cache-dir \
    --target "$stage" \
    --platform "$plat" \
    --python-version "$pyver" \
    --implementation cp \
    --abi "$abi" \
    --only-binary=:all: \
    "$WHEEL"
  cp -R "$stage"/. "$ROOT/app"/
done

# A `__main__.py` so `python3 app/` works too, and a marker with the version.
cat > "$ROOT/app/__main__.py" <<'PY'
from desk_camera_mcp.__main__ import main

raise SystemExit(main())
PY
printf '%s\n' "$VERSION" > "$ROOT/app/VERSION"

cat > "$ROOT/bin/desk-camera-mcp" <<'SH'
#!/bin/sh
# desk-camera-mcp launcher shim: find a python3 that can load the bundled app.
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
APP="$DIR/app"
for py in python3.14 python3.13 python3.12 python3 \
  /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3; do
  command -v "$py" >/dev/null 2>&1 || continue
  if PYTHONPATH="$APP" "$py" -c "import pydantic_core, mcp" >/dev/null 2>&1; then
    PYTHONPATH="$APP" exec "$py" -m desk_camera_mcp "$@"
  fi
done
echo "desk-camera-mcp: no python3 interpreter can load the bundled app at $APP" >&2
exit 1
SH
chmod +x "$ROOT/bin/desk-camera-mcp"

echo "build-payload: payload root at '$ROOT'"
