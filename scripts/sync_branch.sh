#!/usr/bin/env bash
# Met la branche courante à jour avec main (à lancer quand contracts.py ou les fixtures changent).
#
#   ./scripts/sync_branch.sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

current="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$current" == "main" ]]; then
  echo "Tu es sur main : rien à synchroniser. Passe sur ta branche feat/…" >&2
  exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
  echo "Commite (ou stash) tes changements avant de synchroniser." >&2
  exit 1
fi

base=main
if git remote get-url origin >/dev/null 2>&1; then
  git fetch origin
  base=origin/main
fi

# merge plutôt que rebase : pas de réécriture d'historique, donc pas de push --force
git merge --no-edit "$base"
echo "$current est à jour avec $base"
