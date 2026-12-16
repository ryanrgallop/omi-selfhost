# Containerized Android APK Builder

Builds a sideloadable Android APK for `omi-selfhost` inside Docker with no local Flutter or Android SDK required.

## What the patch changes on upstream Omi (`app/`)

- **Native self-hosted auth (`OMI_SELFHOST_AUTH=true`)**: Replaces Firebase Auth sign-in/refresh/sign-out with email/password login, registration, and refresh token rotation against `/v1/auth/*` (`mode`, `login`, `register`, `refresh`, `logout`), persisting tokens in `FlutterSecureStorage` with clear self-hosted server account and privacy copy.
- **Self-hosted branding (`--app-name`)**: Labels the default `dev` flavor `Self-Host Omi` (customizable via `--app-name` / `OMI_APP_NAME`).
- **Custom backend URL (`--api-url`)**: Allows any `http://` or `https://` backend URL at startup and embeds `com.friend.ios.omi_api_base_url` in `AndroidManifest.xml` for verification.
- **External SDK isolation (`OMI_SELFHOSTED=true`)**: Disables Firebase Analytics, Crashlytics, FCM push registration, PostHog, Intercom, Play Store review prompts, and store upgrade checks.

## Build locally

```bash
./scripts/build-android.sh --api-url https://omi.example.com
```

Outputs `dist/omi-selfhost-dev-release.apk` and `dist/omi-selfhost-dev-release.apk.sha256`, and verifies the APK with `aapt2 dump badging` and manifest inspection.

## Custom release signing

To sign with your own keystore, place `key.properties` and your `.jks`/`.keystore` file in a directory and pass `--keystore-dir /path/to/keystore` (with `storeFile` pointing to `/keystore/<filename>.jks` inside the container).

## Apple Silicon / Low-Memory Build Notes

The containerized Android SDK image targets `linux/amd64`. On Apple Silicon Macs, running R8 minification under x86_64 emulation inside a `6 GiB` Docker VM is slow (~40+ min) and can hit the Linux OOM killer. Recommended options on macOS:

1. **GitHub Actions (easiest):** Fork the repo and run `.github/workflows/build-android.yml` manually (`workflow_dispatch`) on `ubuntu-latest` (native `x86_64`, no local RAM pressure).
2. **Docker VM with `>=8 GiB` RAM:** Allocate at least `8 GiB` RAM (and Rosetta enabled) to Docker Desktop, OrbStack, or a dedicated Colima profile.
3. **Native Flutter build (~8 min):** If you already have Flutter `3.44.5`, Java 21, and Android SDK `36` / NDK `28.2.13676358` installed locally, apply `mobile/patches/*.patch` and `mobile/patches/apply_home_auth.py` to pinned upstream commit `ffa1426a` and run `flutter build apk --release --flavor dev --target-platform android-arm64` directly on arm64.
