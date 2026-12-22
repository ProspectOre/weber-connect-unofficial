#!/usr/bin/env bash
# The local gate from CONTRIBUTING.md in one command: lint, types, security,
# the native suite at 100% branch coverage, the release and support checks,
# the dependency audit, and the agent-text and delivery-contract checks.
# `--fast` runs only the text, contract, ruff and support checks, which work on
# any recent Python; the Stop hook runs that. Prints one line on success and
# only the failing steps' output on failure.
#
# Run the full check in a Python 3.14 environment with a CI lane's packages installed
# (see CONTRIBUTING.md) and jq on PATH. CI runs this script on every supported Home
# Assistant version; .github/scripts/test_check_gates.py fails if a gate is dropped.
set -uo pipefail
cd "$(dirname "$0")/.."
fast=0
case "${1:-}" in
  --fast) fast=1 ;;
  "") ;;
  *) echo "usage: scripts/check.sh [--fast]" >&2; exit 2 ;;
esac

tools=(python3 git ruff)
[ "$fast" = 1 ] || tools+=(mypy bandit pytest pip-audit jq)
for tool in "${tools[@]}"; do
  command -v "$tool" >/dev/null || { echo "check.sh: $tool is required (see CONTRIBUTING.md)" >&2; exit 1; }
done

log=$(mktemp) || exit 1
trap 'rm -f "$log"' EXIT
failed=()
step() {
  local name=$1; shift
  if ! "$@" >"$log" 2>&1; then
    echo "--- FAIL $name"
    tail -n 80 "$log"
    failed+=("$name")
  fi
}

step "agent-facing text" python3 .github/scripts/agent-text-check.py .
step "delivery contract" python3 .github/scripts/delivery-contract.py .
step "ruff check" ruff check custom_components tests_native scripts
step "ruff format" ruff format --check custom_components tests_native scripts
step "support registry" python3 scripts/support.py validate
step "support matrix render" python3 scripts/support.py render --check
if [ "$fast" = 0 ]; then
  step "release contract" python3 scripts/validate_release.py
  step "mypy" mypy --python-version 3.14 --strict --ignore-missing-imports custom_components/weber_connect
  step "bandit" bandit -q -r custom_components/weber_connect scripts
  step "native suite, 100% coverage" env PYTHONASYNCIODEBUG=1 PYTHONWARNINGS=error::RuntimeWarning \
    pytest -q --asyncio-mode=auto tests_native --cov=custom_components/weber_connect --cov-branch \
    --cov-report=term-missing --cov-fail-under=100
  step "dependency audit" pip-audit --requirement requirements-runtime.txt --no-deps --disable-pip
  step "contract and gate tests" python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'
fi

if [ ${#failed[@]} -gt 0 ]; then
  echo "check.sh: ${#failed[@]} failed: ${failed[*]}"
  exit 1
fi
echo "check.sh: passed$([ "$fast" = 1 ] && echo ' (fast; types, security, the suite, release checks and the audit run in the full check)')"
