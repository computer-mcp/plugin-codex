#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
host=${1:?Host checkout}
revision=${2:?Host commit}
evidence=${3:?Evidence directory}
if [[ $# == 4 ]]; then
  package=$4
else
  package="$evidence-package"
  /usr/bin/swift package resolve
  git diff --exit-code -- Package.resolved
  python3 scripts/package.py --output "$package" --configuration release
fi
exec python3 scripts/check-host.py --mode container --host-source "$host" --host-revision "$revision" \
  --plugin-revision "$(git rev-parse HEAD)" --archive "$package/codex-plugin-macos-arm64.zip" \
  --receipt "$package/receipt.json" --output-directory "$evidence"
