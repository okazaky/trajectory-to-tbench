#!/usr/bin/env bash
set -euo pipefail

TEST_DIR="${TEST_DIR:-$(cd "$(dirname "$0")/tests" && pwd)}"
pytest "${TEST_DIR}/test_outputs.py" -rA
