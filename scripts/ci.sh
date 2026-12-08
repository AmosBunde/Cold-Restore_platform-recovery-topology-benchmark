#!/usr/bin/env bash
# The whole pipeline, one step per line, each timed. CI runs this file and nothing else,
# so what runs on a laptop and what runs on a runner cannot drift apart.
#
#   scripts/ci.sh            warm: uses whatever caches exist
#   scripts/ci.sh --cold     no build cache, base images pulled again
#
# Gates, in order of cost: lint, types, tests, pinned base images, image build, software
# bill of materials, vulnerability scan (fails on a fixable critical finding), signature.
set -euo pipefail
cd "$(dirname "$0")/.."

COLD=0; [ "${1:-}" = "--cold" ] && COLD=1
REGISTRY=${REGISTRY:-localhost:15000}
VERSION=${VERSION:-$(git rev-parse --short HEAD)}
IMAGE="$REGISTRY/coldrestore:$VERSION"
OUT=${OUT:-data/ci}; mkdir -p "$OUT"
TIMES="$OUT/times.tsv"; : > "$TIMES"
SYFT=anchore/syft@sha256:e97e20b6e6d1699c60296b66ab337941724f9bd06ac279d893eda89601fc4b2a
TRIVY=aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
COSIGN=ghcr.io/sigstore/cosign/cosign@sha256:c0a27beac000421ab241a3e6e5a26e2abf4a1b33b984303f32712903a120b9d5

step() {
    local name=$1; shift
    local start end
    start=$(date +%s.%N)
    echo "== $name"
    "$@"
    end=$(date +%s.%N)
    printf '%s\t%.1f\n' "$name" "$(echo "$end - $start" | bc)" | tee -a "$TIMES"
}

pinned_bases() {
    # Every FROM must name a digest, or an earlier stage of this file.
    local bad
    bad=$(grep -E '^FROM ' Dockerfile | grep -v '@sha256:' | grep -vE '^FROM (uv|build)( |$)' || true)
    [ -z "$bad" ] || { echo "unpinned base image: $bad"; return 1; }
}

build() {
    local flags=()
    [ "$COLD" = 1 ] && flags=(--no-cache --pull)
    docker build "${flags[@]}" --build-arg "VERSION=$VERSION" -t "$IMAGE" .
    docker push --quiet "$IMAGE"
    docker save "$IMAGE" -o "$OUT/image.tar"
    docker inspect --format '{{index .RepoDigests 0}}' "$IMAGE" > "$OUT/image.ref"
}

sbom() {
    docker run --rm -v "$PWD/$OUT:/work" "$SYFT" \
        docker-archive:/work/image.tar -o spdx-json=/work/sbom.spdx.json -q
}

scan() {
    docker run --rm -v "$PWD/$OUT:/work" -v cr-trivy-cache:/root/.cache "$TRIVY" \
        image --input /work/image.tar --severity CRITICAL --ignore-unfixed \
        --exit-code 1 --scanners vuln --quiet --format json --output /work/scan.json
}

sign() {
    # A local key pair stands in for keyless signing, which needs an identity provider.
    [ -s secrets/cosign.key ] || docker run --rm -e COSIGN_PASSWORD="" -v "$PWD/secrets:/keys" \
        -w /keys --user "$(id -u):$(id -g)" "$COSIGN" generate-key-pair
    local ref; ref=$(cat "$OUT/image.ref")
    # The private key is readable by its owner only, so the signer runs as the owner.
    local me; me="$(id -u):$(id -g)"
    docker run --rm --network host --user "$me" -e COSIGN_PASSWORD="" -e HOME=/tmp \
        -v "$PWD/secrets:/keys:ro" "$COSIGN" \
        sign --yes --key /keys/cosign.key --tlog-upload=false --allow-insecure-registry "$ref"
    docker run --rm --network host --user "$me" -e HOME=/tmp -v "$PWD/secrets:/keys:ro" "$COSIGN" \
        verify --key /keys/cosign.pub --insecure-ignore-tlog --allow-insecure-registry "$ref" >/dev/null
}

T0=$(date +%s.%N)
step lint   uv run --frozen ruff check .
step format uv run --frozen ruff format --check .
step types  uv run --frozen mypy
step tests  uv run --frozen pytest -q
step pinned pinned_bases
step build  build
step sbom   sbom
step scan   scan
step sign   sign
printf 'total\t%.1f\n' "$(echo "$(date +%s.%N) - $T0" | bc)" | tee -a "$TIMES"
rm -f "$OUT/image.tar"
