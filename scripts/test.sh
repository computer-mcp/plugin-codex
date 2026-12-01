#!/bin/bash
# Run the plugin-owned checks and produce the release archive used by CI.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# != 1 ]]; then
  echo "Usage: scripts/test.sh NEW_OUTPUT_DIRECTORY" >&2
  exit 2
fi
output=$1
python3 scripts/version.py check
/usr/bin/swift package resolve
git diff --exit-code -- Package.resolved
scripts/verify-swift-codex-release-gate.sh
node --test Tests/schema-import.test.mjs
node scripts/import-schema.mjs --check
/usr/bin/swift format lint --strict --recursive Package.swift Sources Tests
# These assertions measure wall-clock behavior on the current machine.
timing_tests='incompleteHostStartupHasABoundedAndJoinedExit|testLargePersistedThreadReadIsBoundedAndPaginatesWithoutOverlap'
# Keep SwiftPM's test plan separate from the release packaging build.
unit_build="$PWD/.build/plugin-tests"
echo "Swift test build and wall-clock assertions"
time -p /usr/bin/swift test --scratch-path "$unit_build" --disable-automatic-resolution --no-parallel --filter "$timing_tests"
python3 scripts/check-host.py --help >/dev/null
python3 -m unittest discover -s Tests -p 'test_*.py'
python3 scripts/check-workflow.py --check-release-workflow

(
  echo "Release ZIP build and packaging"
  time -p python3 scripts/package.py --output "$output" --configuration release
  echo "Relocated adapter contract tests"
  time -p python3 Tests/PackagedAdapter.py "$output"
) &
packaging=$!
echo "Remaining Swift tests"
test_status=0
time -p /usr/bin/swift test --scratch-path "$unit_build" --skip-build --disable-automatic-resolution --skip "$timing_tests" || test_status=$?
wait "$packaging"
exit "$test_status"
