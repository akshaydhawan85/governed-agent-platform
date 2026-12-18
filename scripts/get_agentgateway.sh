#!/usr/bin/env bash
# Download the agentgateway release binary into ./bin and verify its checksum.
#   scripts/get_agentgateway.sh            # default version
#   AGENTGATEWAY_VERSION=v1.8.1 scripts/get_agentgateway.sh
set -euo pipefail

version="${AGENTGATEWAY_VERSION:-v1.8.1}"
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)          asset=agentgateway-linux-amd64 ;;
  Linux-aarch64|Linux-arm64) asset=agentgateway-linux-arm64 ;;
  Darwin-arm64)          asset=agentgateway-darwin-arm64 ;;
  *) echo "no prebuilt agentgateway for $(uname -s)-$(uname -m); build it from source" >&2; exit 1 ;;
esac

base="https://github.com/agentgateway/agentgateway/releases/download/${version}"
dir="$(cd "$(dirname "$0")/.." && pwd)/bin"
mkdir -p "$dir"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT

curl -fsSL -o "$tmp/$asset" "$base/$asset"
curl -fsSL -o "$tmp/$asset.sha256" "$base/$asset.sha256"

expected="$(awk '{print $1}' "$tmp/$asset.sha256")"
if command -v sha256sum >/dev/null; then actual="$(sha256sum "$tmp/$asset" | awk '{print $1}')"
else actual="$(shasum -a 256 "$tmp/$asset" | awk '{print $1}')"; fi
if [ "$expected" != "$actual" ]; then
  echo "checksum mismatch for $asset ($version)" >&2; exit 1
fi

install -m 0755 "$tmp/$asset" "$dir/agentgateway"
echo "installed $("$dir/agentgateway" --version 2>/dev/null | head -c 200 || echo "$asset $version") to $dir/agentgateway"
