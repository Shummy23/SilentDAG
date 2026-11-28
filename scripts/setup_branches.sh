#!/usr/bin/env bash
# Crée les 4 branches de travail à partir de main.
#
#   ./scripts/setup_branches.sh               # branches locales uniquement
#   ./scripts/setup_branches.sh --push        # + publication sur origin
#   ./scripts/setup_branches.sh --worktrees   # + un dossier par branche (../SilentDAG-<nom>)
#                                             #   pour bosser sur les 4 en parallèle sur une même machine
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

BRANCHES=(feat/ingestor feat/graph-engine feat/copilot feat/app)
PUSH=false
WORKTREES=false
for arg in "$@"; do
  case "$arg" in
    --push) PUSH=true ;;
    --worktrees) WORKTREES=true ;;
    *) echo "Option inconnue : $arg" >&2; exit 1 ;;
  esac
done

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Le dépôt a des changements non commités. Commite d'abord le socle sur main." >&2
  exit 1
fi
for required in contracts.py fixtures/sample_transactions.json fixtures/sample_analysis.json; do
  if ! git cat-file -e "main:$required" 2>/dev/null; then
    echo "main ne contient pas $required : les branches partiraient sans le socle commun." >&2
    exit 1
  fi
done

for branch in "${BRANCHES[@]}"; do
  if git show-ref --verify --quiet "refs/heads/$branch"; then
    echo "= $branch existe déjà"
  else
    git branch "$branch" main
    echo "+ $branch créée depuis main"
  fi
  if $PUSH; then
    git push -u origin "$branch"
  fi
  if $WORKTREES; then
    dir="../SilentDAG-${branch#feat/}"
    if [[ -d "$dir" ]]; then
      echo "= worktree $dir existe déjà"
    else
      git worktree add "$dir" "$branch"
    fi
  fi
done

echo
echo "Chaque membre : git fetch && git checkout <sa-branche>, puis lire docs/tasks/<sa-branche>.md"
