#!/usr/bin/env bash
set -euo pipefail
cd "${SOURCE_DIR:-/workspace}"
if [[ ! -x ./gradlew ]]; then
  echo "Gradle wrapper ./gradlew is required" >&2
  exit 20
fi
chmod +x ./gradlew
./gradlew --no-daemon --stacktrace assembleRelease
APK_PATH="$(find . -type f -path '*/build/outputs/apk/release/*.apk' -print -quit)"
if [[ -z "$APK_PATH" ]]; then
  echo "No release APK was produced" >&2
  exit 21
fi
mkdir -p "${ARTIFACTS_DIR:-/workspace/artifacts}"
cp "$APK_PATH" "${ARTIFACTS_DIR:-/workspace/artifacts}/app-release.apk"
sha256sum "${ARTIFACTS_DIR:-/workspace/artifacts}/app-release.apk"

if [[ -n "${MINICLOUD_OBJECT_STORE_BUCKET:-}" ]]; then
  python3 /usr/local/bin/publish-artifact.py
fi
