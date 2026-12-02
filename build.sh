#!/bin/zsh
set -euo pipefail
umask 077
source_dir="${0:A:h}"
destination="${1:-$source_dir/build}"
app="$destination/USCIS Tracker.app"
contents="$app/Contents"
resources="$contents/Resources"
mkdir -p "$resources" "$contents/MacOS" "$destination/build-cache"
build_arch="${TRACKER_BUILD_ARCH:-$(uname -m)}"
if [[ "$build_arch" != arm64 && "$build_arch" != x86_64 ]]; then
    printf 'Unsupported macOS architecture: %s\n' "$build_arch" >&2
    exit 1
fi
/usr/bin/xcrun swiftc -swift-version 5 -O -parse-as-library -target "$build_arch-apple-macosx15.0" \
    -module-cache-path "$destination/build-cache" -o "$contents/MacOS/USCISTracker" "$source_dir/App.swift" "$source_dir/ChatGPTSecurity.swift"
cp "$source_dir"/{tracker.py,intelligence.py,local_model.py,chatgpt_oauth.py,chatgpt_review.py,schemas.py,setup_tracker.py,benchmark_model.py,provision_model.py,knowledge_store.py,knowledge_sources.json,knowledge.json,Info.plist} "$resources"
mv "$resources/Info.plist" "$contents/Info.plist"
iconset="$destination/build-cache/Tracker.iconset"
mkdir -p "$iconset"
/usr/bin/xcrun swift -module-cache-path "$destination/build-cache" "$source_dir/icon.swift" "$destination/build-cache/icon-source.png"
for edge in 16 32 128 256 512; do
    /usr/bin/sips -z "$edge" "$edge" "$destination/build-cache/icon-source.png" --out "$iconset/icon_${edge}x${edge}.png" >/dev/null
    edge2=$((edge * 2))
    /usr/bin/sips -z "$edge2" "$edge2" "$destination/build-cache/icon-source.png" --out "$iconset/icon_${edge}x${edge}@2x.png" >/dev/null
done
/usr/bin/python3 - "$iconset" "$resources/Tracker.icns" <<'PYICON'
from pathlib import Path
import struct
import sys
iconset, destination = map(Path, sys.argv[1:3])
units = {
    b"icp4": "16x16", b"icp5": "32x32", b"icp6": "32x32@2x",
    b"ic07": "128x128", b"ic08": "256x256", b"ic09": "512x512",
    b"ic10": "512x512@2x", b"ic11": "16x16@2x", b"ic12": "32x32@2x",
    b"ic13": "128x128@2x", b"ic14": "256x256@2x",
}
def section(kind, data):
    return struct.pack(">4sI", kind, 8 + len(data)) + data
destination.write_bytes(section(b"icns", b"".join(
    section(kind, (iconset / f"icon_{size}.png").read_bytes()) for kind, size in units.items())))
PYICON
/usr/bin/codesign --force --sign - "$app"
/usr/bin/codesign --verify --strict "$app"
if [[ "$build_arch" == "$(uname -m)" ]]; then
    "$contents/MacOS/USCISTracker" --self-test
    "$contents/MacOS/USCISTracker" --chatgpt-native-security self-test
fi
