#!/usr/bin/env bash
# Lance SilentDAG (API FastAPI + frontend React) sur http://localhost:8000
#
#   ./start.sh            # utilise frontend/dist s'il existe, sinon le compile (npm requis)
#   ./start.sh --build    # recompile le frontend avant de lancer
set -euo pipefail
cd "$(dirname "$0")"

python=python3
[[ -x .venv/bin/python ]] && python=.venv/bin/python

if [[ "${1:-}" == "--build" || ! -f frontend/dist/index.html ]]; then
  if ! command -v npm >/dev/null; then
    echo "npm introuvable : installe Node.js 20+ pour compiler le frontend (frontend/dist est absent)." >&2
    exit 1
  fi
  (cd frontend && npm install --no-audit --no-fund && npm run build)
fi

echo "SilentDAG : http://localhost:${PORT:-8000}"
exec "$python" -m uvicorn server:app --port "${PORT:-8000}"
