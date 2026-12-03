#!/bin/bash
# Build and validate the native release archive used by CI.
set -euo pipefail
cd "$(dirname "$0")/.."
smoke=true
if [[ ${1:-} == --plugin-only ]]; then
  smoke=false
  shift
fi
if [[ $# != 1 ]]; then
  echo "Usage: scripts/test.sh [--plugin-only] NEW_OUTPUT_DIRECTORY" >&2
  exit 2
fi
output=$1
if "$smoke"; then
  fixture=${COMPUTER_MCP_TEST_HOST:?Set COMPUTER_MCP_TEST_HOST to the provisioned Host fixture directory.}
  if [[ ! -f "$fixture/verify-package.py" || ! -x "$fixture/computer-mcp-plugin-smoke" ]]; then
    echo "Missing provisioned Host smoke runner in $fixture" >&2
    exit 1
  fi
  host_revision=$(cat .github/computer-mcp-host.sha)
  if [[ ! "$host_revision" =~ ^[0-9a-f]{40}$ || "$host_revision" == 0000000000000000000000000000000000000000 ]]; then
    echo "The Host pin must contain a full Git commit SHA." >&2
    exit 1
  fi
fi
scripts/test-portable.sh
/usr/bin/swift package resolve
git diff --exit-code -- Package.resolved
scripts/verify-swift-codex-release-gate.sh
node scripts/import-schema.mjs --check
/usr/bin/swift format lint --strict --recursive Package.swift Sources Tests
# These assertions measure wall-clock behavior on the current machine.
timing_tests='incompleteHostStartupHasABoundedAndJoinedExit|testLargePersistedThreadReadIsBoundedAndPaginatesWithoutOverlap'
# Keep SwiftPM's test plan separate from the release packaging build.
unit_build="$PWD/.build/plugin-tests"
echo "Swift test build and wall-clock assertions"
time -p /usr/bin/swift test --scratch-path "$unit_build" --disable-automatic-resolution --no-parallel --filter "$timing_tests"
(
  echo "Release ZIP build and packaging"
  time -p python3 scripts/package.py --output "$output" --configuration release
  echo "Relocated adapter contract tests"
  time -p python3 Tests/PackagedAdapter.py "$output"
  if "$smoke"; then
    echo "Installed package smoke through the pinned Host"
    archive=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["archive"])' "$output/receipt.json")
    time -p python3 "$fixture/verify-package.py" --host-revision "$host_revision" \
      --archive "$output/$archive" --case Tests/Fixtures/HostSmoke.json
  fi
) &
packaging=$!
echo "Remaining Swift tests"
test_status=0
time -p /usr/bin/swift test --scratch-path "$unit_build" --skip-build --disable-automatic-resolution --skip "$timing_tests" || test_status=$?
wait "$packaging"
exit "$test_status"
