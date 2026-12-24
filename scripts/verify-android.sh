#!/usr/bin/env bash
# Usage: bash scripts/verify-android.sh /path/to/apksigner file.apk 1.0.0
set -euo pipefail
signer="${1:?provide the SDK apksigner executable}"
apk="${2:?provide a signed release APK}"
version="${3:?provide the version without v}"
report=$("$signer" verify --verbose --print-certs "$apk")
fingerprint=$(printf '%s\n' "$report" | sed -n 's/^Signer #1 certificate SHA-256 digest: //p')
test "$fingerprint" = "$(cat android/release-certificate.sha256)"
grep -Fxq "Number of signers: 1" <<<"$report"
badging=$("$(dirname "$signer")/aapt" dump badging "$apk")
grep -Fq "package: name='com.agentmail.android'" <<<"$badging"
grep -Fq "versionName='$version'" <<<"$badging"
if grep -q '^application-debuggable' <<<"$badging"; then
    echo 'Refusing a debuggable build' >&2
    exit 1
fi
echo "Android $version verified. Certificate SHA-256 $fingerprint"
