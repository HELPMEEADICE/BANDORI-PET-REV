#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "This script must be run on Linux." >&2
    exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

PYTHON="${BANDORIPET_PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Python was not found: $PYTHON" >&2
    exit 1
fi

normalize_arch() {
    case "${1,,}" in
        amd64|x86_64|x64) printf '%s' "AMD64" ;;
        arm64|aarch64) printf '%s' "ARM64" ;;
        x86|i386|i686) printf '%s' "X86" ;;
        *) return 1 ;;
    esac
}

HOST_ARCH="$(normalize_arch "$(uname -m)")" || {
    echo "Unsupported Linux architecture: $(uname -m)" >&2
    exit 1
}
REQUESTED_ARCH="$(normalize_arch "${1:-$HOST_ARCH}")" || {
    echo "Unsupported requested architecture: ${1:-}" >&2
    exit 1
}
if [[ "$REQUESTED_ARCH" != "$HOST_ARCH" ]]; then
    echo "Cross-architecture packaging is not supported: host=$HOST_ARCH requested=$REQUESTED_ARCH" >&2
    exit 1
fi

VERSION="$("$PYTHON" installer/package_release.py version)"
BUILD_ROOT="$ROOT/BUILD"
BUILD_DIR="$BUILD_ROOT/BANDORI-PET-REV-RELEASE-LINUX-$REQUESTED_ARCH"
PACKAGE_NAME="BandoriPet-$VERSION-LINUX-$REQUESTED_ARCH"
ZIP_PATH="$BUILD_ROOT/$PACKAGE_NAME.zip"
CHECKSUM_PATH="$ZIP_PATH.sha256"

mkdir -p "$BUILD_ROOT"

echo "Building BandoriPet $VERSION for Linux $REQUESTED_ARCH"
"$PYTHON" setup.py build

[[ -d "$BUILD_DIR" ]] || {
    echo "Build directory was not created: $BUILD_DIR" >&2
    exit 1
}

# Apply the same inventory, ABI and user-data checks as the other Linux packages.
case "$REQUESTED_ARCH" in
    AMD64) target=x86_64 ;;
    ARM64) target=aarch64 ;;
    *) echo "Unsupported release architecture: $REQUESTED_ARCH" >&2; exit 1 ;;
esac
"$PYTHON" installer/package_release.py validate-build --target linux --arch "$target" --directory "$BUILD_DIR"

"$PYTHON" - "$BUILD_DIR" "$ZIP_PATH" "$PACKAGE_NAME" <<'PY'
import hashlib
import sys
from pathlib import Path

from installer.package_release import portable_zip

source = Path(sys.argv[1])
output = Path(sys.argv[2])
portable_zip(source, output, wrapper=sys.argv[3])
hasher = hashlib.sha256()
with output.open("rb") as archive:
    while chunk := archive.read(1024 * 1024):
        hasher.update(chunk)
digest = hasher.hexdigest()
checksum = output.with_name(output.name + ".sha256")
checksum.write_text(f"{digest}  {output.name}\n", encoding="ascii")
print(f"Created: {output}")
print(f"SHA-256: {digest}")
print(f"Checksum: {checksum}")
PY

[[ -s "$ZIP_PATH" && -s "$CHECKSUM_PATH" ]] || {
    echo "Portable package or checksum was not created." >&2
    exit 1
}
