#!/usr/bin/env bash
# Install BandoriPet's source-runtime dependencies into the active macOS venv.
#
# Usage:
#   source venv/bin/activate
#   bash installer/macos/install_source_dependencies.sh
#
# BANDORIPET_PYTHON may be set to an explicit virtual-environment interpreter.
set -euo pipefail

if [ "$(uname -s)" != "Darwin" ]; then
  echo "This installer is only for macOS." >&2
  exit 1
fi

if [ "$(id -u)" -eq 0 ]; then
  echo "Do not run this installer with sudo; activate a user-owned venv first." >&2
  exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

if [ -n "${BANDORIPET_PYTHON:-}" ]; then
  PYTHON="$BANDORIPET_PYTHON"
elif [ -n "${VIRTUAL_ENV:-}" ]; then
  PYTHON="$VIRTUAL_ENV/bin/python"
else
  echo "No active Python virtual environment was found." >&2
  echo "Run: python3 -m venv venv && source venv/bin/activate" >&2
  exit 1
fi

[ -x "$PYTHON" ] || {
  echo "Python interpreter is not executable: $PYTHON" >&2
  exit 1
}

"$PYTHON" - <<'PY'
import platform
import sys

if sys.prefix == sys.base_prefix:
    raise SystemExit("The selected Python is not inside a virtual environment.")
if sys.version_info < (3, 10):
    raise SystemExit("BandoriPet requires Python 3.10 or newer.")
if platform.system() != "Darwin":
    raise SystemExit("The selected Python is not running on macOS.")
print(f"▶ Python={sys.executable}")
print(f"▶ Version={platform.python_version()}  Architecture={platform.machine()}")
PY

ARCH="$("$PYTHON" -c 'import platform; print(platform.machine())')"
case "$ARCH" in
  arm64|x86_64) ;;
  *) echo "Unsupported Python architecture: $ARCH" >&2; exit 1 ;;
esac

if ! xcrun --find clang >/dev/null 2>&1; then
  echo "Apple Command Line Tools are required." >&2
  echo "Install them with: xcode-select --install" >&2
  exit 1
fi


echo "▶ Installing Python dependencies into the active venv"
"$PYTHON" -m pip install --upgrade pip wheel setuptools
"$PYTHON" -m pip install -r requirements.txt

git submodule update --init --recursive
cargo build --release --manifest-path native/pet_backend/Cargo.toml --locked \
    -p bandori-host -p bandori-pet-native -p pet-assets -p bandori-wasm-worker -p bandori-lua-worker
cargo build --release --manifest-path native/chat/Cargo.toml --locked \
    -p bandori-chat -p bandori-radial -p pet-agent-cli
"$PYTHON" tools/build_extensions.py --side-by-side

echo "Source dependencies are ready. Start BandoriPet with:"
printf '  %q\n' "${CARGO_TARGET_DIR:-$ROOT/native/pet_backend/target}/release/BandoriPet"
