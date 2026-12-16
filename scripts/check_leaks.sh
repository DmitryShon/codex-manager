#!/usr/bin/env bash
set -euo pipefail

# Audit tracked or staged files in git for accidental leaks before commit/push.
# Usage:
#   ./scripts/check_leaks.sh          # check all tracked files
#   ./scripts/check_leaks.sh --staged # check staged files (for git pre-commit hook)

MODE="tracked"
if [[ "${1:-}" == "--staged" ]]; then
  MODE="staged"
fi

FILES=()
if [[ "$MODE" == "staged" ]]; then
  while IFS= read -r line; do
    [[ -n "$line" ]] && FILES+=("$line")
  done < <(git diff --cached --name-only --diff-filter=ACM)
else
  while IFS= read -r line; do
    [[ -n "$line" ]] && FILES+=("$line")
  done < <(git ls-files)
fi

if [[ ${#FILES[@]} -eq 0 ]]; then
  echo "[check_leaks] No files to scan."
  exit 0
fi

FAIL=0

report() {
  echo "[LEAK DETECTED] $1" >&2
  FAIL=1
}

# 1. Forbidden file paths / extensions
for f in "${FILES[@]}"; do
  case "$f" in
    .env|.env.*|*/.env|*/.env.*)
      if [[ "$f" != ".env.example" && "$f" != */.env.example ]]; then
        report "Sensitive env file: $f"
      fi
      ;;
    data/*|*/data/*|*.db|*.sqlite|*.sqlite3|*.sqlite-wal|*.sqlite-shm)
      report "Local database/data file: $f"
      ;;
    *auth.json|*session.json|*accounts.json|passkey.json|*passkey.json)
      report "Credential/session JSON file: $f"
      ;;
    *backup*.json|*export*.json|*.cmbackup|*.enc|*.dmg|*.app/*)
      report "Backup or binary artifact file: $f"
      ;;
    proxies.txt|proxy.txt|*/proxies.txt|*/proxy.txt)
      report "Proxy list file: $f"
      ;;
    *.png|*.jpg|*.jpeg)
      report "Image/screenshot file (may contain 2FA QR or PII): $f"
      ;;
  esac
done

# 2. Content checks on text files (skip lockfiles and compiled JS/CSS bundles)
TEXT_FILES=()
for f in "${FILES[@]}"; do
  [[ -f "$f" ]] || continue
  case "$f" in
    uv.lock|ui/package-lock.json|src/codex_mgr/web/static/*|scripts/check_leaks.sh)
      continue
      ;;
  esac
  TEXT_FILES+=("$f")
done

if [[ ${#TEXT_FILES[@]} -gt 0 ]]; then
  # 2a. Hardcoded macOS personal home paths (/Users/<realname>/...)
  if grep -nE '/Users/[A-Za-z0-9._-]+/' "${TEXT_FILES[@]}" | grep -vE '/Users/(<[^>]+>|username|user|alice|bob)/' ; then
    report "Hardcoded personal /Users/<name>/ path found above"
  fi

  # 2b. Non-empty HERO_SMS_API_KEY in non-test files
  NON_TEST_FILES=()
  for f in "${TEXT_FILES[@]}"; do
    [[ "$f" == tests/* ]] && continue
    NON_TEST_FILES+=("$f")
  done
  if [[ ${#NON_TEST_FILES[@]} -gt 0 ]]; then
    if grep -nE 'HERO_SMS_API_KEY\s*=\s*[A-Za-z0-9_-]{8,}' "${NON_TEST_FILES[@]}" ; then
      report "Possible real HERO_SMS_API_KEY found above"
    fi
    # 2c. Real JWT tokens outside tests/plans
    if grep -nE 'eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}' "${NON_TEST_FILES[@]}" ; then
      report "Possible real JWT token found above"
    fi
    # 2d. Real OpenAI API keys
    if grep -nE 'sk-(proj-)?[A-Za-z0-9_-]{24,}' "${NON_TEST_FILES[@]}" ; then
      report "Possible OpenAI API key found above"
    fi
    # 2e. Exported backup payload accidentally committed under another name
    for f in "${NON_TEST_FILES[@]}"; do
      if [[ "$f" == *.json ]] && grep -q '"schema_version"' "$f" && grep -q '"totp_secret"' "$f"; then
        report "Backup JSON payload with secrets detected in $f"
      fi
    done
  fi
fi

if [[ "$FAIL" -ne 0 ]]; then
  echo "[check_leaks] FAILED. Fix the issues above before committing/pushing." >&2
  exit 1
fi

echo "[check_leaks] OK (${#FILES[@]} files scanned, 0 leaks)."
