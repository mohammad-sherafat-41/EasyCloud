# Android builder

A reproducible starting point for Gradle Android projects.

Build with a verified Android command-line-tools archive URL and its published
SHA-256. Pin the Eclipse Temurin base image by digest before production use.

    docker build -f build-images/android/Dockerfile --build-arg ANDROID_CMDLINE_TOOLS_URL="$ANDROID_CMDLINE_TOOLS_URL" --build-arg ANDROID_CMDLINE_TOOLS_SHA256="$ANDROID_CMDLINE_TOOLS_SHA256" -t registry.example/mini-cloud/android-builder:17 build-images/android

Mount a commit-pinned source snapshot at /workspace and an artifact output
volume at /workspace/artifacts. The image runs as UID 10001 and expects an
executable Gradle wrapper.

    ./build-apk.sh

Signing is intentionally external: use a Kubernetes Secret and expose only
required signing variables/files to a dedicated signing step. Never bake
keystores or passwords into the image or repository. APK output is unsigned
unless the project's Gradle configuration explicitly signs it.

Use a separate Flutter builder image with a pinned Flutter SDK release and
Android SDK. Do not combine toolchains in one mutable image. A Flutter pipeline
should run flutter pub get, tests, flutter build apk --release and
flutter build appbundle --release as separate recorded steps.
