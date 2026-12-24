#!/usr/bin/env bash
# Usage: bash scripts/verify-android.sh /path/to/apksigner file.apk 1.0.0
set -euo pipefail
signer="${1:?provide the SDK apksigner executable}"
apk="${2:?provide a signed release APK}"
version="${3:?provide the version without v}"
fail() { echo "$1" >&2; exit 1; }
echo "Verifying the release signature with $signer"
report=$("$signer" verify --print-certs-pem "$apk")
count=$(grep -c 'BEGIN CERTIFICATE' <<<"$report" || true)
[[ "$count" = 1 ]] || fail "Expected one release certificate, found $count"
fingerprint=$(openssl x509 -outform der <<<"$report" | openssl dgst -sha256 -r | awk '{print $1}')
echo "Android certificate SHA-256 $fingerprint"
[[ "$fingerprint" = "$(cat android/release-certificate.sha256)" ]] || fail 'Unexpected signing certificate'
badging=$("$(dirname "$signer")/aapt2" dump badging "$apk")
printf '%s\n' "${badging%%$'\n'*}"
grep -Fq "package: name='com.agentmail.android'" <<<"$badging" || fail 'Unexpected package name'
grep -Fq "versionName='$version'" <<<"$badging" || fail 'Unexpected app version'
if grep -q '^application-debuggable' <<<"$badging"; then
    fail 'Refusing a debuggable build'
fi
echo "Android $version verified"
