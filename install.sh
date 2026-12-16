#!/usr/bin/env bash
set -euo pipefail

# One-command installer for CodexManager from a cloned repository on macOS.
# Usage:
#   ./install.sh            # install Python venv, global CLI, agent skills, CodexManager.app -> /Applications, git leak hook
#   ./install.sh --no-app   # skip building/copying CodexManager.app

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_APP=1

for arg in "$@"; do
  case "$arg" in
    --no-app) BUILD_APP=0 ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

echo "==> [1/5] Checking uv..."
if ! command -v uv >/dev/null 2>&1; then
  echo "uv not found. Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

echo "==> [2/5] Syncing Python 3.13 environment via uv..."
cd "${ROOT_DIR}"
uv sync --frozen

echo "==> [3/5] Initializing local .env (if missing)..."
if [[ ! -f "${ROOT_DIR}/.env" && -f "${ROOT_DIR}/.env.example" ]]; then
  cp "${ROOT_DIR}/.env.example" "${ROOT_DIR}/.env"
  chmod 600 "${ROOT_DIR}/.env"
fi

echo "==> [4/5] Installing global CLI (~/.local/bin/codex-mgr) and AI agent skills (Antigravity + Codex)..."
uv run codex-mgr skill install

if [[ "$BUILD_APP" -eq 1 && "$(uname -s)" == "Darwin" ]]; then
  echo "==> [5/5] Building and installing /Applications/CodexManager.app..."
  "${ROOT_DIR}/macos/build_app.sh"
  rm -rf "/Applications/CodexManager.app"
  cp -R "${ROOT_DIR}/dist/CodexManager.app" "/Applications/CodexManager.app"
else
  echo "==> [5/5] Skipping CodexManager.app build."
fi

# Install pre-commit leak guard hook if inside a git repo
if [[ -d "${ROOT_DIR}/.git/hooks" && -x "${ROOT_DIR}/scripts/check_leaks.sh" ]]; then
  cat > "${ROOT_DIR}/.git/hooks/pre-commit" <<'HOOK'
#!/usr/bin/env bash
set -euo pipefail
"$(git rev-parse --show-toplevel)/scripts/check_leaks.sh" --staged
HOOK
  chmod +x "${ROOT_DIR}/.git/hooks/pre-commit"
  echo "Git pre-commit leak guard installed."
fi

echo ""
echo "Установка завершена!"
echo "  • Откройте /Applications/CodexManager.app (или выполните: codex-mgr up)"
echo "  • В Настройках нажмите «Импорт JSON» для переноса аккаунтов, проксей и токенов"
echo "  • CLI из любого проекта: codex-mgr acc list --json"
