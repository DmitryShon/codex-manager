#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${ROOT_DIR}/dist"
APP_NAME="CodexManager"
APP_VERSION="$("${ROOT_DIR}/.venv/bin/python" -c 'import sys; sys.path.insert(0, "src"); import codex_mgr; print(codex_mgr.__version__)')"
APP_BUILD_NUM="$(echo "${APP_VERSION}" | awk -F. '{printf "%d%02d%02d", $1, $2, $3}')"
APP_BUNDLE="${DIST_DIR}/${APP_NAME}.app"
DMG_PATH="${DIST_DIR}/${APP_NAME}.dmg"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/codexmgr-build.XXXXXX")"

cleanup() {
  rm -rf "${WORK_DIR}"
}
trap cleanup EXIT

echo "[1/6] Generating macOS .icns icon..."
ICONSET_DIR="${WORK_DIR}/${APP_NAME}.iconset"
ICNS_PATH="${WORK_DIR}/AppIcon.icns"
"${ROOT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/generate_icon.py" "${ICONSET_DIR}"
iconutil -c icns "${ICONSET_DIR}" -o "${ICNS_PATH}"

echo "[2/6] Compiling native Swift host (AppKit + WebKit)..."
BIN_PATH="${WORK_DIR}/${APP_NAME}"
swiftc \
  -O \
  -swift-version 5 \
  -framework AppKit \
  -framework WebKit \
  -framework Foundation \
  "${SCRIPT_DIR}/CodexManager.swift" \
  -o "${BIN_PATH}"

echo "[3/6] Assembling ${APP_BUNDLE}..."
rm -rf "${APP_BUNDLE}"
mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources/app"
cp "${BIN_PATH}" "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"
chmod +x "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"
cp "${ICNS_PATH}" "${APP_BUNDLE}/Contents/Resources/AppIcon.icns"

echo "[4/6] Bundling portable app payload (src, UI static, lockfile, SKILL.md)..."
APP_PAYLOAD="${APP_BUNDLE}/Contents/Resources/app"
cp "${ROOT_DIR}/pyproject.toml" "${APP_PAYLOAD}/pyproject.toml"
cp "${ROOT_DIR}/uv.lock" "${APP_PAYLOAD}/uv.lock"
if [[ -f "${ROOT_DIR}/.env.example" ]]; then
  cp "${ROOT_DIR}/.env.example" "${APP_PAYLOAD}/.env.example"
fi
mkdir -p "${APP_PAYLOAD}/skill"
cp "${ROOT_DIR}/skill/SKILL.md" "${APP_PAYLOAD}/skill/SKILL.md"
rsync -a \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='.DS_Store' \
  "${ROOT_DIR}/src/" "${APP_PAYLOAD}/src/"

# Compute deterministic bundle revision hash so standalone Mac upgrades sync cleanly
(
  cd "${APP_PAYLOAD}"
  find pyproject.toml uv.lock skill src -type f | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | awk '{print $1}'
) > "${APP_PAYLOAD}/BUNDLE_REV"

cat > "${APP_BUNDLE}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>ru</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleExecutable</key>
  <string>${APP_NAME}</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.codexmgr.desktop</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${APP_BUILD_NUM}</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

echo "[5/6] Applying ad-hoc codesign..."
codesign --force --deep --sign - "${APP_BUNDLE}"

echo "[6/6] Packaging ${DMG_PATH}..."
DMG_STAGE="${WORK_DIR}/dmg_stage"
mkdir -p "${DMG_STAGE}"
cp -R "${APP_BUNDLE}" "${DMG_STAGE}/${APP_NAME}.app"
ln -s /Applications "${DMG_STAGE}/Applications"
rm -f "${DMG_PATH}"
hdiutil create \
  -volname "${APP_NAME}" \
  -srcfolder "${DMG_STAGE}" \
  -ov \
  -format UDZO \
  "${DMG_PATH}" >/dev/null

echo "Build complete:"
ls -lh "${APP_BUNDLE}" "${DMG_PATH}"
