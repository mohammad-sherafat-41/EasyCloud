FROM eclipse-temurin:17-jdk-jammy
ARG ANDROID_CMDLINE_TOOLS_URL
ARG ANDROID_CMDLINE_TOOLS_SHA256
ENV PATH="/opt/venv/bin:/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/platform-tools:${PATH}" ANDROID_SDK_ROOT="/opt/android-sdk" ANDROID_HOME="/opt/android-sdk" GRADLE_USER_HOME="/home/builder/.gradle"
RUN apt-get update && apt-get install -y --no-install-recommends curl unzip ca-certificates git bash coreutils python3 python3-venv && \
    rm -rf /var/lib/apt/lists/* && useradd --create-home --uid 10001 builder && \
    mkdir -p /opt/android-sdk/cmdline-tools /workspace /home/builder/.gradle && \
    chown -R builder:builder /opt/android-sdk /workspace /home/builder
RUN test -n "$ANDROID_CMDLINE_TOOLS_URL" && test -n "$ANDROID_CMDLINE_TOOLS_SHA256" && \
    curl --fail --location --retry 3 "$ANDROID_CMDLINE_TOOLS_URL" -o /tmp/tools.zip && \
    echo "$ANDROID_CMDLINE_TOOLS_SHA256  /tmp/tools.zip" | sha256sum --check - && \
    mkdir -p /tmp/tools && unzip -q /tmp/tools.zip -d /tmp/tools && \
    mv /tmp/tools/cmdline-tools /opt/android-sdk/cmdline-tools/latest && \
    rm -rf /tmp/tools /tmp/tools.zip && yes | sdkmanager --licenses >/dev/null && \
    sdkmanager "platform-tools" "platforms;android-35" "build-tools;35.0.0" && \
    chown -R 10001:10001 /opt/android-sdk
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir boto3
COPY --chown=10001:10001 --chmod=755 build-apk.sh /usr/local/bin/build-apk
COPY --chown=10001:10001 publish-artifact.py /usr/local/bin/publish-artifact.py
USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/build-apk"]
