#!/usr/bin/env bash
# Supply-chain checks for a litellm release, before cabal pins it (RELEASING.md,
# "Moving the LiteLLM pin"). Usage: scripts/check-litellm-release.sh <version>
#
# 1. Every file PyPI lists for <version> (each wheel and the sdist) has a PyPI
#    attestation from BerriAI/project-releaser's release.yml, and each
#    attestation's subject is that file's name and sha256.
# 2. The image digest is resolved from ghcr.io/berriai/litellm:v<version>. If
#    docker-compose.yml already pins v<version>, its digest must match, and
#    k8s/litellm.yaml must pin the same one.
# 3. cosign verifies the keyless signature on that digest, not on the tag.
#
# Every fetch uses curl -fsS, so an HTTP error (a 404 for a missing attestation)
# fails the check instead of passing an empty body on. Needs curl, jq and cosign.
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 <version>" >&2
  exit 2
fi
v="$1"
here="$(cd "$(dirname "$0")/.." && pwd)"

repo="BerriAI/project-releaser"
identity="https://github.com/$repo/.github/workflows/release.yml@refs/heads/main"
issuer="https://token.actions.githubusercontent.com"
image="ghcr.io/berriai/litellm"

for tool in curl jq cosign; do
  command -v "$tool" >/dev/null || { echo "FAIL: $tool not on PATH" >&2; exit 1; }
done

fail=0

# 1. PyPI attestations, one per file.
files="$(curl -fsS "https://pypi.org/pypi/litellm/$v/json" \
  | jq -r '.urls[] | "\(.filename) \(.digests.sha256)"')"
if [ -z "$files" ]; then
  echo "FAIL: PyPI lists no files for litellm $v" >&2
  exit 1
fi
echo "PyPI files for litellm $v: $(printf '%s\n' "$files" | wc -l | tr -d ' ')"
while read -r name sha; do
  if ! prov="$(curl -fsS "https://pypi.org/integrity/litellm/$v/$name/provenance")"; then
    echo "FAIL $name: no provenance"
    fail=1
    continue
  fi
  # Every bundle must come from the release workflow, and every attestation's
  # subject must be exactly this file.
  if verdict="$(jq -er --arg repo "$repo" --arg name "$name" --arg sha "$sha" '
      .attestation_bundles as $b
      | if ($b | length) == 0 then "no attestation bundles"
        elif any($b[]; .publisher.kind != "GitHub"
                       or .publisher.repository != $repo
                       or .publisher.workflow != "release.yml")
          then "publisher is not \($repo) release.yml: \([$b[].publisher] | tostring)"
        elif any($b[].attestations[];
                 (.envelope.statement | @base64d | fromjson | .subject)
                 != [{name: $name, digest: {sha256: $sha}}])
          then "attestation subject is not \($name) sha256:\($sha)"
        else "ok" end' <<<"$prov")" && [ "$verdict" = ok ]; then
    echo "ok   $name sha256:$sha ($repo release.yml, env $(jq -r '[.attestation_bundles[].publisher.environment] | unique | join(",")' <<<"$prov"))"
  else
    echo "FAIL $name: ${verdict:-unreadable provenance}"
    fail=1
  fi
done <<<"$files"

# 2. The digest behind the tag, read from the registry, and the repo's pin.
token="$(curl -fsS "https://ghcr.io/token?scope=repository:berriai/litellm:pull" | jq -er .token)"
digest="$(curl -fsS -I \
  -H "Authorization: Bearer $token" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  -H "Accept: application/vnd.docker.distribution.manifest.list.v2+json" \
  -H "Accept: application/vnd.oci.image.manifest.v1+json" \
  -H "Accept: application/vnd.docker.distribution.manifest.v2+json" \
  "https://ghcr.io/v2/berriai/litellm/manifests/v$v" \
  | tr -d '\r' | awk 'tolower($1) == "docker-content-digest:" { print $2 }')"
case "$digest" in
  sha256:????????????????????????????????????????????????????????????????) ;;
  *) echo "FAIL: no digest for $image:v$v (got '$digest')" >&2; exit 1 ;;
esac
echo "tag $image:v$v resolves to $digest"

pin_of() { sed -n "s|.*image: $image:v$v@\(sha256:[0-9a-f]*\).*|\1|p" "$1"; }
compose_pin="$(pin_of "$here/docker-compose.yml")"
k8s_pin="$(pin_of "$here/k8s/litellm.yaml")"
if [ -n "$compose_pin" ] || [ -n "$k8s_pin" ]; then
  for pin in "docker-compose.yml:$compose_pin" "k8s/litellm.yaml:$k8s_pin"; do
    if [ "${pin#*:}" = "$digest" ]; then
      echo "ok   ${pin%%:*} pins $digest"
    else
      echo "FAIL ${pin%%:*} pins '${pin#*:}', the tag resolves to $digest"
      fail=1
    fi
  done
else
  echo "the repo does not pin v$v yet; pin $image:v$v@$digest"
fi

# 3. The signature on the digest itself.
if cosign verify --certificate-identity "$identity" --certificate-oidc-issuer "$issuer" \
    "$image@$digest" >/dev/null; then
  echo "ok   cosign verify $image@$digest ($identity)"
else
  echo "FAIL cosign verify $image@$digest"
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  echo "litellm $v: FAILED" >&2
  exit 1
fi
echo "litellm $v: all checks passed"
