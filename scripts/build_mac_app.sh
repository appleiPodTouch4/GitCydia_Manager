#!/bin/bash
# 编译生成原生 macOS 桌面应用：GitCydia Manager.app
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="GitCydia Manager"
APP_DIR="${ROOT_DIR}/${APP_NAME}.app"
CONTENTS_DIR="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RES_DIR="${CONTENTS_DIR}/Resources"
SRC_SWIFT="${ROOT_DIR}/scripts/macos_app.swift"
BIN_OUT="${MACOS_DIR}/GitCydiaManager"

if ! command -v swiftc >/dev/null 2>&1; then
  echo "错误：未找到 swiftc，请先安装 Xcode Command Line Tools（xcode-select --install）" >&2
  exit 1
fi

rm -rf "${APP_DIR}"
mkdir -p "${MACOS_DIR}" "${RES_DIR}"

echo "正在编译原生 macOS 客户端…"
swiftc -O \
  -framework Cocoa \
  -framework WebKit \
  -framework Security \
  -o "${BIN_OUT}" \
  "${SRC_SWIFT}"

# 用 icons/repo.png 生成应用图标 AppIcon.icns
ICON_PNG="${ROOT_DIR}/icons/repo.png"
if [ -f "${ICON_PNG}" ] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  TMP_ICONSET="$(mktemp -d)/AppIcon.iconset"
  mkdir -p "${TMP_ICONSET}"
  for sz in 16 32 128 256 512; do
    sips -z "${sz}" "${sz}" "${ICON_PNG}" --out "${TMP_ICONSET}/icon_${sz}x${sz}.png" >/dev/null 2>&1 || true
    sz2=$((sz * 2))
    if [ "${sz2}" -le 1024 ]; then
      sips -z "${sz2}" "${sz2}" "${ICON_PNG}" --out "${TMP_ICONSET}/icon_${sz}x${sz}@2x.png" >/dev/null 2>&1 || true
    fi
  done
  iconutil -c icns "${TMP_ICONSET}" -o "${RES_DIR}/AppIcon.icns" >/dev/null 2>&1 || true
  rm -rf "$(dirname "${TMP_ICONSET}")"
fi

cat > "${CONTENTS_DIR}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleIdentifier</key>
  <string>com.gitcydia.manager</string>
  <key>CFBundleExecutable</key>
  <string>GitCydiaManager</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>11.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>GitCydiaRepoPath</key>
  <string>${ROOT_DIR}</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>CFBundleDocumentTypes</key>
  <array>
    <dict>
      <key>CFBundleTypeName</key>
      <string>Debian Package</string>
      <key>CFBundleTypeRole</key>
      <string>Viewer</string>
      <key>CFBundleTypeExtensions</key>
      <array>
        <string>deb</string>
      </array>
    </dict>
  </array>
</dict>
</plist>
EOF

if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "${APP_DIR}" >/dev/null 2>&1 || true
fi

touch "${APP_DIR}"
echo "构建完成：${APP_DIR}"
