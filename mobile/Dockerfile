# syntax=docker/dockerfile:1.7
FROM --platform=linux/amd64 ubuntu:24.04 AS builder

ARG FLUTTER_VERSION=3.44.5
ARG ANDROID_CMDLINE_TOOLS_ZIP=commandlinetools-linux-11076708_latest.zip
ARG ANDROID_COMPILE_SDK=36
ARG ANDROID_BUILD_TOOLS_PRIMARY=35.0.0
ARG ANDROID_BUILD_TOOLS_LATEST=36.0.0
ARG ANDROID_NDK_VERSION=28.2.13676358
ARG ANDROID_CMAKE_VERSION=3.22.1
ARG OMI_UPSTREAM_REPO=https://github.com/BasedHardware/omi.git
ARG OMI_UPSTREAM_SHA=ffa1426a0f64551837f35cf261c4758c14b10b31

ENV DEBIAN_FRONTEND=noninteractive \
    JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64 \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    ANDROID_HOME=/opt/android-sdk \
    NDK_VERSION=${ANDROID_NDK_VERSION} \
    PUB_CACHE=/opt/pub-cache \
    PATH="/opt/flutter/bin:/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/platform-tools:/opt/android-sdk/build-tools/${ANDROID_BUILD_TOOLS_LATEST}:/usr/local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    clang \
    cmake \
    curl \
    git \
    libglu1-mesa \
    libstdc++6 \
    ninja-build \
    openjdk-21-jdk-headless \
    pkg-config \
    python3 \
    unzip \
    xz-utils \
    zip \
    zlib1g \
    && rm -rf /var/lib/apt/lists/*

# Install Flutter SDK (pinned version matching upstream app/setup.sh)
RUN curl -fsSL "https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_${FLUTTER_VERSION}-stable.tar.xz" -o /tmp/flutter.tar.xz && \
    tar -xJf /tmp/flutter.tar.xz -C /opt && \
    rm -f /tmp/flutter.tar.xz && \
    git config --global --add safe.directory /opt/flutter && \
    flutter config --no-analytics && \
    dart --disable-analytics && \
    flutter precache --android --no-ios --no-web --no-linux --no-windows --no-macos

# Install Android SDK cmdline-tools, platform, build-tools, NDK, and CMake
RUN mkdir -p "${ANDROID_SDK_ROOT}/cmdline-tools" && \
    curl -fsSL "https://dl.google.com/android/repository/${ANDROID_CMDLINE_TOOLS_ZIP}" -o /tmp/cmdline-tools.zip && \
    unzip -q /tmp/cmdline-tools.zip -d /tmp/cmdline-tools-unpack && \
    mv /tmp/cmdline-tools-unpack/cmdline-tools "${ANDROID_SDK_ROOT}/cmdline-tools/latest" && \
    rm -rf /tmp/cmdline-tools.zip /tmp/cmdline-tools-unpack && \
    yes | sdkmanager --licenses >/dev/null && \
    sdkmanager \
      "platform-tools" \
      "platforms;android-33" \
      "platforms;android-34" \
      "platforms;android-35" \
      "platforms;android-${ANDROID_COMPILE_SDK}" \
      "build-tools;${ANDROID_BUILD_TOOLS_PRIMARY}" \
      "build-tools;${ANDROID_BUILD_TOOLS_LATEST}" \
      "ndk;${ANDROID_NDK_VERSION}" \
      "cmake;${ANDROID_CMAKE_VERSION}"

# Fetch pinned upstream Omi repo and apply self-hosted mobile patches
WORKDIR /src/omi
RUN git init . && \
    git remote add origin "${OMI_UPSTREAM_REPO}" && \
    git sparse-checkout init --cone && \
    git sparse-checkout set app && \
    git fetch --depth 1 --filter=blob:none origin "${OMI_UPSTREAM_SHA}" && \
    git checkout --detach FETCH_HEAD

COPY mobile/patches/ /tmp/mobile-patches/
RUN for patch in /tmp/mobile-patches/*.patch; do \
      [ -e "$patch" ] || continue; \
      git apply --check "$patch"; \
      git apply "$patch"; \
    done && \
    python3 /tmp/mobile-patches/apply_home_auth.py && \
    rm -rf /tmp/mobile-patches

WORKDIR /src/omi/app
RUN flutter pub get

# Android SDK's bundled ninja 1.10.2 sporadically segfaults under QEMU x86_64 emulation;
# use Ubuntu's distro ninja binary instead.
RUN ln -sf /usr/bin/ninja "${ANDROID_SDK_ROOT}/cmake/${ANDROID_CMAKE_VERSION}/bin/ninja"

COPY mobile/entrypoint.sh /usr/local/bin/omi-build-android
RUN chmod +x /usr/local/bin/omi-build-android

ENTRYPOINT ["/usr/local/bin/omi-build-android"]
