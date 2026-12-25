#!/usr/bin/env bash
# $skill_id - static structure and guardrail checks.
set -u
cd "$(dirname "$0")/.." || exit 2
fail=0

check() {
  local label=$1
  shift
  if "$@"; then
    echo "  PASS  $label"
  else
    echo "  FAIL  $label"
    fail=1
  fi
}

echo "## $skill_id static checks"
check "frontmatter and skill validation" ../../../../bin/devflow-cli skill validate $skill_id
check "manual invocation" grep -qx 'disable-model-invocation: true' SKILL.md
check "codex implicit invocation off" grep -q 'allow_implicit_invocation: false' agents/openai.yaml
check "checklist reference exists" test -s references/checklist.md
check "scenarios" test -s tests/scenarios.md

if [ "$fail" -eq 0 ]; then echo "ALL STATIC CHECKS PASSED"; else echo "STATIC CHECKS FAILED"; fi
exit "$fail"
