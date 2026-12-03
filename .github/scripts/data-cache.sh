#!/usr/bin/env bash
# Pack or unpack the data directory for the Actions cache, encrypted (ADR-041) and authenticated
# (ADR-091). The repository is public and workflows of pull requests from forks can restore
# caches of the base branch, while data/ holds salted actor keys (silver, repo_actor_day): the
# cache only ever holds ciphertext.
#
# Key: KEYSTONE_ACTOR_DATA_KEY, the secret that already encrypts the per-actor release assets
# (actor-data.sh), stretched with PBKDF2. Not KEYSTONE_ACTOR_SALT: the salt keys the actor
# HMAC only, so it can be rotated without touching the cache and a leak of one is not a leak of
# both. Integrity: encrypt-then-MAC, an HMAC-SHA256 of the ciphertext under a key derived from
# the same secret (`data.tar.gz.enc.hmac`); unpack refuses a blob whose tag does not match.
# Migration: a cache packed before ADR-091 has no tag and was encrypted with the salt; unpack
# reads it once with KEYSTONE_ACTOR_SALT, and the next pack writes the new format.
# Usage: data-cache.sh pack|unpack   (files: data-cache/data.tar.gz.enc and .hmac)
set -euo pipefail

: "${KEYSTONE_ACTOR_DATA_KEY:?secret KEYSTONE_ACTOR_DATA_KEY is not set}"
blob=data-cache/data.tar.gz.enc
tag="$blob.hmac"
cipher=(openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt)

# HMAC-SHA256 of a file; the key stays in the environment, never on a command line.
mac() {
  python3 - "$1" <<'PY'
import hashlib, hmac, os, sys
key = hashlib.sha256(b"keystone-data-cache-mac\0" + os.environb[b"KEYSTONE_ACTOR_DATA_KEY"]).digest()
h = hmac.new(key, digestmod="sha256")
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
}

case "${1:-}" in
  pack)
    mkdir -p data-cache
    # Left out (ADR-089), all rebuilt or re-fetched when needed:
    # - warehouse: publish rebuilds it from silver and the rollup (no incremental models)
    #   before any step reads it;
    # - raw/osv/zips: parsed into silver/osv; the next fetch is conditional on the parsed
    #   zip's SHA-256 and downloads only a changed zip;
    # - raw/osv/modified: increment copies nothing reads (the cursor is modified_state.json);
    # - raw/gharchive: ingest deletes each hour after parsing; leftovers are fetched again.
    tar -C data --exclude=./warehouse --exclude=./raw/osv/zips --exclude=./raw/osv/modified \
      --exclude=./raw/gharchive -czf - . \
      | "${cipher[@]}" -pass env:KEYSTONE_ACTOR_DATA_KEY -e -out "$blob"
    mac "$blob" > "$tag"
    echo "packed $(stat -c %s "$blob") bytes"
    ;;
  unpack)
    mkdir -p data
    if [ -f "$tag" ]; then
      expected=$(cat "$tag")
      actual=$(mac "$blob")
      if [ "$expected" != "$actual" ]; then
        echo "::error::data cache failed its integrity check (HMAC mismatch); not unpacked" >&2
        exit 1
      fi
      "${cipher[@]}" -pass env:KEYSTONE_ACTOR_DATA_KEY -d -in "$blob" | tar -C data -xzf -
    else
      : "${KEYSTONE_ACTOR_SALT:?a cache from before ADR-091 needs KEYSTONE_ACTOR_SALT once}"
      echo "::notice::data cache from before ADR-091 (no tag): read once with the old key"
      "${cipher[@]}" -pass env:KEYSTONE_ACTOR_SALT -d -in "$blob" | tar -C data -xzf -
    fi
    rm -f "$blob" "$tag"
    echo "unpacked"
    ;;
  *)
    echo "usage: $0 pack|unpack" >&2
    exit 2
    ;;
esac
