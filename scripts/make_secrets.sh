#!/bin/sh
# Writes random passwords to secrets/, which is git-ignored. Existing files are kept.
set -eu
cd "$(dirname "$0")/.."
mkdir -p secrets
for name in postgres ingest events api backup; do
    f="secrets/${name}_password"
    [ -s "$f" ] || (umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=\n' > "$f")
done
chmod 644 secrets/*_password
echo "secrets present: $(ls secrets | tr '\n' ' ')"
