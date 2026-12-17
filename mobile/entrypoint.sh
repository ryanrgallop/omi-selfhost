#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: omi-build-android --api-url <url> [options]

Options:
  --api-url <url>        Required backend base URL (e.g. https://omi.example.com)
  --app-name <name>      Launcher app name (default: Self-Host Omi for dev flavor)
  --mode <mode>          release | profile | debug (default: release)
  --flavor <flavor>      dev | prod (default: dev)
  --arch <arch>          arm64 | arm32 | x86_64 | all (default: arm64)
  --out <path>           Output APK path (default: /out/omi-selfhost.apk)
  --gradle-xmx <size>    JVM heap limit for Gradle (auto: 2304m if <8GiB RAM, else 4096m)
  --skip-verify          Skip aapt2 verification
EOF
}

API_URL=""
APP_NAME="${OMI_APP_NAME:-}"
MODE="release"
FLAVOR="dev"
ARCH="arm64"
OUT_PATH="/out/omi-selfhost.apk"
GRADLE_XMX="${GRADLE_XMX:-}"
VERIFY="true"

while (($#)); do
  case "$1" in
    --api-url)
      API_URL="${2:-}"
      shift 2
      ;;
    --app-name)
      APP_NAME="${2:-}"
      shift 2
      ;;
    --mode)
      MODE="${2:-}"
      shift 2
      ;;
    --flavor)
      FLAVOR="${2:-}"
      shift 2
      ;;
    --arch)
      ARCH="${2:-}"
      shift 2
      ;;
    --out)
      OUT_PATH="${2:-}"
      shift 2
      ;;
    --gradle-xmx)
      GRADLE_XMX="${2:-}"
      shift 2
      ;;
    --skip-verify)
      VERIFY="false"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "$API_URL" ]]; then
  echo "ERROR: --api-url is required." >&2
  usage >&2
  exit 2
fi

if [[ ! "$API_URL" =~ ^https?://[^[:space:]]+$ ]]; then
  echo "ERROR: --api-url must start with http:// or https:// (got '$API_URL')." >&2
  exit 2
fi

if [[ "$API_URL" != */ ]]; then
  API_URL="${API_URL}/"
fi

case "$MODE" in
  release|profile|debug) ;;
  *) echo "ERROR: --mode must be release, profile, or debug (got '$MODE')." >&2; exit 2 ;;
esac

case "$FLAVOR" in
  dev|prod) ;;
  *) echo "ERROR: --flavor must be dev or prod (got '$FLAVOR')." >&2; exit 2 ;;
esac

case "$ARCH" in
  arm64) TARGET_PLATFORMS="android-arm64"; ANDROID_ABIS="arm64-v8a" ;;
  arm32) TARGET_PLATFORMS="android-arm"; ANDROID_ABIS="armeabi-v7a" ;;
  x86_64) TARGET_PLATFORMS="android-x64"; ANDROID_ABIS="x86_64" ;;
  all) TARGET_PLATFORMS="android-arm,android-arm64,android-x64"; ANDROID_ABIS="armeabi-v7a,arm64-v8a,x86_64" ;;
  *) echo "ERROR: --arch must be arm64, arm32, x86_64, or all (got '$ARCH')." >&2; exit 2 ;;
esac

APP_DIR="/src/omi/app"
cd "$APP_DIR"

# Configure Firebase local placeholder files (telemetry/Crashlytics/FCM are disabled at build & runtime)
mkdir -p android/app/src/dev android/app/src/prod
cp lib/firebase_options_local.dart lib/firebase_options_dev.dart
cp lib/firebase_options_local.dart lib/firebase_options_prod.dart
cp setup/prebuilt/google-services-local.json android/app/src/dev/google-services.json
cp setup/prebuilt/google-services-local.json android/app/src/prod/google-services.json

# Signing keystore: use mounted /keystore/key.properties when provided, else prebuilt debug keystore
if [[ -f /keystore/key.properties ]]; then
  install -m 600 /keystore/key.properties android/key.properties
else
  install -m 600 setup/prebuilt/key.properties android/key.properties
fi

# Generate .dev.env and .env so envied codegen picks up API_BASE_URL for both flavors
for env_file in .dev.env .env; do
  cat > "$env_file" <<EOF
API_BASE_URL=${API_URL}
USE_WEB_AUTH=false
USE_AUTH_CUSTOM_TOKEN=false
EOF
done

# Configure Gradle memory & local.properties
cat > android/local.properties <<EOF
sdk.dir=${ANDROID_SDK_ROOT}
flutter.sdk=/opt/flutter
EOF

MEM_KB=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)
LOW_MEM="false"
if [[ "$MEM_KB" -gt 0 && "$MEM_KB" -lt 8388608 ]]; then
  LOW_MEM="true"
fi
USER_GRADLE_XMX="$GRADLE_XMX"
if [[ -z "$GRADLE_XMX" ]]; then
  if [[ "$LOW_MEM" == "true" ]]; then
    GRADLE_XMX="2112m"
  else
    GRADLE_XMX="4096m"
  fi
fi

COMPILE_GRADLE_XMX="$GRADLE_XMX"
if [[ "$LOW_MEM" == "true" && -z "$USER_GRADLE_XMX" ]]; then
  COMPILE_GRADLE_XMX="1344m"
fi

METASPACE="512m"
COMPILE_METASPACE="512m"
GRADLE_EXTRA_JVM_ARGS=""
PASS2_EXTRA_JVM_ARGS=""
if [[ "$LOW_MEM" == "true" ]]; then
  METASPACE="288m"
  COMPILE_METASPACE="384m"
  GRADLE_EXTRA_JVM_ARGS=" -XX:+UseSerialGC"
  PASS2_EXTRA_JVM_ARGS=" -XX:NewRatio=5"
fi

if grep -q '^org\.gradle\.jvmargs=' android/gradle.properties; then
  sed -i "s/^org\.gradle\.jvmargs=.*/org.gradle.jvmargs=-Xmx${GRADLE_XMX} -XX:MaxMetaspaceSize=${METASPACE}${GRADLE_EXTRA_JVM_ARGS}${PASS2_EXTRA_JVM_ARGS}/" android/gradle.properties
else
  echo "org.gradle.jvmargs=-Xmx${GRADLE_XMX} -XX:MaxMetaspaceSize=${METASPACE}${GRADLE_EXTRA_JVM_ARGS}${PASS2_EXTRA_JVM_ARGS}" >> android/gradle.properties
fi

if [[ "$LOW_MEM" == "true" ]]; then
  sed -i '/^org\.gradle\.caching=/d' android/gradle.properties
  echo "org.gradle.caching=false" >> android/gradle.properties
  echo "org.gradle.parallel=false" >> android/gradle.properties
  echo "org.gradle.vfs.watch=false" >> android/gradle.properties
  echo "org.gradle.workers.max=1" >> android/gradle.properties
  echo "android.r8.maxWorkers=1" >> android/gradle.properties
  echo "systemProp.java.util.concurrent.ForkJoinPool.common.parallelism=1" >> android/gradle.properties
  echo "kotlin.compiler.execution.strategy=in-process" >> android/gradle.properties
  echo "systemProp.kotlin.daemon.jvm.options=-Xmx512m,-XX:MaxMetaspaceSize=256m" >> android/gradle.properties
  echo "==> Low-memory mode (<8GiB RAM): compile -Xmx${COMPILE_GRADLE_XMX}, R8 -Xmx${GRADLE_XMX}, Kotlin daemon -Xmx512m, workers=1"
fi

# Restrict native CMake/NDK compilation across app and library subprojects to requested ABIs.
# Library plugins (e.g. whisper_flutter_new, opus_flutter_android) otherwise compile all 4 ABIs
# including unsupported x86 even when --arch arm64 is requested.
export OMI_ANDROID_ABIS="$ANDROID_ABIS"
export OMI_LOW_MEM="$LOW_MEM"
if ! grep -q 'OMI_ANDROID_ABIS' android/build.gradle; then
  cat >> android/build.gradle <<'EOF'

def omiAbisEnv = System.getenv('OMI_ANDROID_ABIS')
def omiLowMem = System.getenv('OMI_LOW_MEM') == 'true'
if (omiAbisEnv != null && !omiAbisEnv.trim().isEmpty()) {
    def omiTargetAbis = omiAbisEnv.split(',').collect { it.trim() }.findAll { !it.isEmpty() }
    def configureOmiNative = { extension ->
        extension.defaultConfig.ndk.abiFilters.clear()
        extension.defaultConfig.ndk.abiFilters.addAll(omiTargetAbis)
        if (omiLowMem && extension.externalNativeBuild.cmake.path != null) {
            extension.defaultConfig.externalNativeBuild.cmake.arguments(
                '-DCMAKE_JOB_POOLS=compile=2',
                '-DCMAKE_JOB_POOL_COMPILE=compile',
                '-DCMAKE_JOB_POOL_LINK=compile'
            )
        }
    }
    allprojects { proj ->
        proj.plugins.withId('com.android.library') {
            proj.androidComponents {
                finalizeDsl { extension ->
                    configureOmiNative(extension)
                }
            }
        }
        proj.plugins.withId('com.android.application') {
            proj.androidComponents {
                finalizeDsl { extension ->
                    if (!extension.splits.abi.isEnable) {
                        configureOmiNative(extension)
                    }
                }
            }
        }
    }
}
EOF
fi

PROFILE="local_dev"
if [[ "$FLAVOR" == "prod" ]]; then
  PROFILE="production"
fi

echo "==> Resolving Flutter packages and writing envied bindings"
flutter pub get --offline || flutter pub get
API_URL="$API_URL" python3 - <<'PY'
import json
import os
from pathlib import Path

api_url_literal = json.dumps(os.environ["API_URL"])
for filename, part_of, cls in (
    ("lib/env/dev_env.g.dart", "dev_env.dart", "_DevEnv"),
    ("lib/env/prod_env.g.dart", "prod_env.dart", "_ProdEnv"),
):
    Path(filename).write_text(
        f"""// GENERATED BY omi-build-android
part of '{part_of}';

final class {cls} {{
  static const String? posthogApiKey = null;
  static const String? apiBaseUrl = {api_url_literal};
  static const String? intercomAppId = null;
  static const String? intercomIOSApiKey = null;
  static const String? intercomAndroidApiKey = null;
  static const String? googleClientId = null;
  static const String? googleClientSecret = null;
  static const bool? useWebAuth = false;
  static const bool? useAuthCustomToken = false;
}}
""",
        encoding="utf-8",
    )
PY

echo "==> Building Android APK (flavor=$FLAVOR mode=$MODE arch=$ARCH api=$API_URL)"
export OMI_API_BASE_URL="$API_URL"
if [[ -n "$APP_NAME" ]]; then
  export OMI_APP_NAME="$APP_NAME"
fi
GIT_SHA="$(git -C /src/omi rev-parse --short HEAD 2>/dev/null || echo unknown)"
DART_DEFINES=(
  "--dart-define=OMI_SELFHOSTED=true"
  "--dart-define=OMI_SELFHOST_AUTH=true"
  "--dart-define=OMI_APP_PROFILE=${PROFILE}"
  "--dart-define=OMI_API_BASE_URL=${API_URL}"
  "--dart-define=OMI_GIT_SHA=${GIT_SHA}"
)

if [[ "$LOW_MEM" == "true" && "$MODE" != "debug" ]]; then
  echo "==> Pre-assembling Flutter AOT bundle outside Gradle JVM"
  MODE_CAP="$(tr '[:lower:]' '[:upper:]' <<< "${MODE:0:1}")${MODE:1}"
  FLAVOR_CAP="$(tr '[:lower:]' '[:upper:]' <<< "${FLAVOR:0:1}")${FLAVOR:1}"
  INTERMEDIATE_DIR="/src/omi/app/build/app/intermediates/flutter/${FLAVOR}${MODE_CAP}"
  mkdir -p "$INTERMEDIATE_DIR"
  ENCODED_DEFINES="$(
    API_URL="$API_URL" PROFILE="$PROFILE" GIT_SHA="$GIT_SHA" FLAVOR="$FLAVOR" python3 - <<'PY'
import base64
import json
import os
import subprocess

ver = json.loads(subprocess.check_output(["flutter", "--version", "--machine"], text=True))
defines = [
    "OMI_SELFHOSTED=true",
    "OMI_SELFHOST_AUTH=true",
    f"OMI_APP_PROFILE={os.environ['PROFILE']}",
    f"OMI_API_BASE_URL={os.environ['API_URL']}",
    f"OMI_GIT_SHA={os.environ['GIT_SHA']}",
    f"FLUTTER_APP_FLAVOR={os.environ['FLAVOR']}",
    f"FLUTTER_VERSION={ver['frameworkVersion']}",
    f"FLUTTER_CHANNEL={ver['channel']}",
    f"FLUTTER_GIT_URL={ver['repositoryUrl']}",
    f"FLUTTER_FRAMEWORK_REVISION={ver['frameworkRevision'][:10]}",
    f"FLUTTER_ENGINE_REVISION={ver['engineRevision'][:10]}",
    f"FLUTTER_DART_VERSION={ver['dartSdkVersion']}",
]
print(",".join(base64.b64encode(d.encode("utf-8")).decode("ascii") for d in defines))
PY
  )"
  ARCH_LIST="${TARGET_PLATFORMS//,/ }"
  RULES=()
  for tp in $ARCH_LIST; do
    RULES+=("android_aot_bundle_${MODE}_${tp}")
  done
  flutter assemble \
    --no-version-check \
    --depfile "${INTERMEDIATE_DIR}/flutter_build.d" \
    --output "${INTERMEDIATE_DIR}" \
    -dTargetFile=lib/main.dart \
    -dTargetPlatform=android \
    "-dBuildMode=${MODE}" \
    -dTrackWidgetCreation=true \
    -dTreeShakeIcons=true \
    "--DartDefines=${ENCODED_DEFINES}" \
    "-dFlavor=${FLAVOR}" \
    "-dAndroidArchs=${ARCH_LIST}" \
    -dMinSdkVersion=29 \
    "${RULES[@]}"

  echo "==> Generating Gradle wrapper config (--config-only)"
  flutter build apk \
    --config-only \
    "--${MODE}" \
    --flavor "$FLAVOR" \
    --target-platform "$TARGET_PLATFORMS" \
    "${DART_DEFINES[@]}"

  GRADLE_ARGS=(
    --no-daemon
    "-Ptarget-platform=${TARGET_PLATFORMS}"
    "-Ptarget=lib/main.dart"
    "-Pbase-application-name=android.app.Application"
    "-Pdart-defines=${ENCODED_DEFINES}"
    "-Pdart-obfuscation=false"
    "-Ptrack-widget-creation=true"
    "-Ptree-shake-icons=true"
  )

  # Split native CMake/NDK compilation, Kotlin/Java compilation, and R8 into separate
  # --no-daemon Gradle invocations so clang++/LTO, KotlinCompileDaemon/in-process kotlinc,
  # and R8 never share host RAM on <8 GiB hosts.
  echo "==> Pass 0 (low-mem): compiling native CMake/NDK libs"
  (cd android && GRADLE_OPTS="-Xmx128m -XX:MaxMetaspaceSize=96m" ./gradlew "${GRADLE_ARGS[@]}" "-Dorg.gradle.jvmargs=-Xmx${COMPILE_GRADLE_XMX} -XX:MaxMetaspaceSize=${COMPILE_METASPACE}${GRADLE_EXTRA_JVM_ARGS}" ":app:merge${FLAVOR_CAP}${MODE_CAP}NativeLibs")
  for kpid in $(ps -eo pid=,args= | awk '/org\.jetbrains\.kotlin\.daemon\.KotlinCompileDaemon/ && !/awk/ {print $1}'); do
    kill "$kpid" 2>/dev/null || true
  done

  echo "==> Pass 1 (low-mem): compiling Kotlin/Java"
  (cd android && GRADLE_OPTS="-Xmx128m -XX:MaxMetaspaceSize=96m" ./gradlew "${GRADLE_ARGS[@]}" "-Dorg.gradle.jvmargs=-Xmx${COMPILE_GRADLE_XMX} -XX:MaxMetaspaceSize=${COMPILE_METASPACE}${GRADLE_EXTRA_JVM_ARGS}" ":app:compile${FLAVOR_CAP}${MODE_CAP}JavaWithJavac")
  for kpid in $(ps -eo pid=,args= | awk '/org\.jetbrains\.kotlin\.daemon\.KotlinCompileDaemon/ && !/awk/ {print $1}'); do
    kill "$kpid" 2>/dev/null || true
  done

  echo "==> Pass 2 (low-mem): running R8 and packaging APK"
  (cd android && GRADLE_OPTS="-Xmx128m -XX:MaxMetaspaceSize=96m" ./gradlew "${GRADLE_ARGS[@]}" "assemble${FLAVOR_CAP}${MODE_CAP}")
else
  flutter build apk \
    "--${MODE}" \
    --flavor "$FLAVOR" \
    --target-platform "$TARGET_PLATFORMS" \
    "${DART_DEFINES[@]}"
fi

BUILT_APK="build/app/outputs/flutter-apk/app-${FLAVOR}-${MODE}.apk"
if [[ ! -f "$BUILT_APK" ]]; then
  echo "ERROR: Expected APK not found at $BUILT_APK" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUT_PATH")"
cp -f "$BUILT_APK" "$OUT_PATH"
sha256sum "$OUT_PATH" > "${OUT_PATH}.sha256"

echo "==> Built APK: $OUT_PATH"
ls -lh "$OUT_PATH"
cat "${OUT_PATH}.sha256"

if [[ "$VERIFY" == "true" ]]; then
  echo "==> Verifying APK with aapt2 dump badging"
  BADGING="$(aapt2 dump badging "$OUT_PATH")"
  head -n 5 <<<"$BADGING"
  grep -m 1 "^application-label:" <<<"$BADGING" || true
  grep -q "^package: name=" <<<"$BADGING"
  grep -q "^launchable-activity:" <<<"$BADGING"

  echo "==> Verifying configured API URL in AndroidManifest.xml"
  MANIFEST_TREE="$(aapt2 dump xmltree "$OUT_PATH" --file AndroidManifest.xml)"
  if ! grep -q "com.friend.ios.omi_api_base_url" <<<"$MANIFEST_TREE"; then
    echo "ERROR: omi_api_base_url metadata missing from AndroidManifest.xml" >&2
    exit 1
  fi
  if ! grep -Fq "$API_URL" <<<"$MANIFEST_TREE"; then
    echo "ERROR: Configured API URL '$API_URL' not found in AndroidManifest.xml" >&2
    exit 1
  fi
  if [[ -n "$APP_NAME" ]] && ! grep -Fq "application-label:'${APP_NAME}'" <<<"$BADGING"; then
    echo "ERROR: Expected application-label:'${APP_NAME}' not found in APK badging" >&2
    exit 1
  fi
  echo "Verified API URL in manifest: $API_URL"
fi
