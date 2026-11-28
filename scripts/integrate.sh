#!/usr/bin/env bash
# Assemble les 4 branches dans une branche `integration` jetable et lance les tests.
# main et les branches feat/* ne sont jamais modifiées.
#
#   ./scripts/integrate.sh            # branches locales
#   ./scripts/integrate.sh --remote   # branches origin/feat/* (après un git fetch)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

BRANCHES=(feat/ingestor feat/graph-engine feat/copilot feat/app)
prefix=""
base=main
if [[ "${1:-}" == "--remote" ]]; then
  git fetch origin
  prefix="origin/"
  base=origin/main
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commite (ou stash) tes changements avant d'intégrer." >&2
  exit 1
fi

# `integration` est recréée à chaque fois : c'est une branche de test, pas de travail.
git checkout -B integration "$base"

for branch in "${BRANCHES[@]}"; do
  if ! git rev-parse --verify --quiet "$prefix$branch" >/dev/null; then
    echo "! $prefix$branch introuvable, ignorée"
    continue
  fi
  if ! git merge --no-ff --no-edit "$prefix$branch"; then
    echo >&2
    echo "CONFLIT en fusionnant $branch." >&2
    echo "Chaque branche ne doit toucher que ses propres fichiers (voir README)." >&2
    echo "Résous puis 'git commit', ou annule avec 'git merge --abort'." >&2
    exit 1
  fi
  echo "+ $branch fusionnée"
done

python=python3
[[ -x .venv/bin/python ]] && python=.venv/bin/python

echo
echo "== Tests =="
if "$python" -c "import pytest" 2>/dev/null; then
  "$python" -m pytest -q tests
else
  echo "pytest absent : exécution directe des fichiers de test"
  for test in tests/test_*.py; do
    "$python" "$test"
  done
fi

echo
echo "Intégration OK sur la branche 'integration'. Démo : streamlit run app.py"
