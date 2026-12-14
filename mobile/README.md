# Containerized Android APK Builder

Builds a sideloadable Android APK for `omi-selfhost` inside Docker with no local Flutter or Android SDK required.

## What the patch changes on upstream Omi (`app/`)

- **Native self-hosted auth (`OMI_SELFHOST_AUTH=true`)**: Replaces Firebase Auth sign-in/refresh/sign-out with email/password login, registration, and refresh token rotation against `/v1/auth/*` (`mode`, `login`, `register`, `refresh`, `logout`), persisting tokens in `FlutterSecureStorage`.
- **Custom backend URL (`--api-url`)**: Allows any `http://` or `https://` backend URL at startup and embeds `com.friend.ios.omi_api_base_url` in `AndroidManifest.xml` for verification.
- **External SDK isolation (`OMI_SELFHOSTED=true`)**: Disables Firebase Analytics, Crashlytics, FCM push registration, PostHog, Intercom, Play Store review prompts, and store upgrade checks.

## Build locally

```bash
./scripts/build-android.sh --api-url https://omi.example.com
```

Outputs `dist/omi-selfhost-dev-release.apk` and `dist/omi-selfhost-dev-release.apk.sha256`, and verifies the APK with `aapt2 dump badging` and manifest inspection.

## Custom release signing

To sign with your own keystore, place `key.properties` and your `.jks`/`.keystore` file in a directory and pass `--keystore-dir /path/to/keystore` (with `storeFile` pointing to `/keystore/<filename>.jks` inside the container).
