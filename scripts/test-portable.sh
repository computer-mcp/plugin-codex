#!/bin/bash
# Run source and script checks on macOS and Linux.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 scripts/version.py check
node --test Tests/schema-import.test.mjs
python3 scripts/check-host.py --help >/dev/null
python3 -m unittest discover -s Tests -p 'test_*.py'
python3 scripts/check-workflow.py --check-release-workflow
