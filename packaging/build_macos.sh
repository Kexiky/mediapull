#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PYTHON="$ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="python3"
fi

ARCH="$(uname -m)"
if [[ "$ARCH" == "arm64" ]]; then
  ARCH_LABEL="arm64"
else
  ARCH_LABEL="x64"
fi

echo "=== MediaPull macOS Desktop Build ($ARCH_LABEL) ==="

echo "[1/5] Generating app icons..."
"$PYTHON" packaging/generate_icons.py

echo "[2/5] Staging yt-dlp, ffmpeg, ffprobe binaries..."
"$PYTHON" packaging/fetch_binaries.py "$@"

echo "[3/5] Running PyInstaller..."
rm -rf build/mediapull dist/MediaPull dist/MediaPull.app
"$PYTHON" -m PyInstaller --noconfirm --clean packaging/mediapull.spec

APP_PATH="$ROOT/dist/MediaPull.app"
if [[ ! -d "$APP_PATH" ]]; then
  echo "Expected app bundle not found: $APP_PATH" >&2
  exit 1
fi

echo "[4/5] Copying staged binaries & ad-hoc signing MediaPull.app..."
mkdir -p "$APP_PATH/Contents/Frameworks/bin"
cp -p "$ROOT/packaging/bin/darwin/yt-dlp" "$APP_PATH/Contents/Frameworks/bin/yt-dlp"
cp -p "$ROOT/packaging/bin/darwin/ffmpeg" "$APP_PATH/Contents/Frameworks/bin/ffmpeg"
cp -p "$ROOT/packaging/bin/darwin/ffprobe" "$APP_PATH/Contents/Frameworks/bin/ffprobe"
chmod 755 "$APP_PATH/Contents/Frameworks/bin/yt-dlp" "$APP_PATH/Contents/Frameworks/bin/ffmpeg" "$APP_PATH/Contents/Frameworks/bin/ffprobe"
codesign --force --deep --sign - "$APP_PATH"

echo "[5/5] Running smoke test..."
"$APP_PATH/Contents/MacOS/MediaPull" --smoke-test

DMG_PATH="$ROOT/dist/MediaPull-macOS-${ARCH_LABEL}.dmg"
STAGE_DIR="$ROOT/build/dmg_stage"
rm -rf "$STAGE_DIR" "$DMG_PATH"
mkdir -p "$STAGE_DIR"
cp -R "$APP_PATH" "$STAGE_DIR/MediaPull.app"
ln -s /Applications "$STAGE_DIR/Applications"

echo "Creating DMG: $DMG_PATH"
hdiutil create -volname "MediaPull" -srcfolder "$STAGE_DIR" -ov -format UDZO "$DMG_PATH"
rm -rf "$STAGE_DIR"

echo "Done: $DMG_PATH"
