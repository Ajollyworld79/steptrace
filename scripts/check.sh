#!/usr/bin/env bash
# Every check CI runs, locally and free. Run before pushing:
#   scripts/check.sh
# Optional: run it automatically on every push with
#   ln -s ../../scripts/check.sh .git/hooks/pre-push
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

echo "== python"
uv sync --locked --quiet
uv run ruff check
uv run ruff format --check
uv run mypy src tests scripts
uv run pytest

echo "== web"
(
  cd web
  [ -d node_modules ] || npm ci --silent
  npm run --silent lint
  npm run --silent typecheck
  npm test --silent
  npm run --silent build
)

echo "== package"
rm -rf dist
uv build --wheel --quiet
uv run --no-project python - <<'EOF'
import glob, zipfile
names = zipfile.ZipFile(glob.glob("dist/*.whl")[0]).namelist()
for required in (
    "steptrace/web/static/index.html",
    "steptrace/adapters/specs/codex.toml",
    "steptrace/SKILL.md",
):
    assert required in names, f"wheel is missing {required}"
EOF

echo "All checks passed."
