#!/usr/bin/env bash
# Run from a Git checkout with GitHub CLI authenticated. No deployment or upload.
set -euo pipefail
repo=asilvamaia/meukaraoke-online
sha=$(git rev-parse --verify HEAD)
run=$(gh run list --repo "$repo" --workflow ci.yml --branch main --event push \
  --commit "$sha" --limit 1 --json headSha,conclusion,status \
  --jq '.[0] | select(.status=="completed" and .conclusion=="success") | .headSha')
if [[ "$run" != "$sha" ]]; then
    echo "Sem CI aprovada na main para $sha. Pacote bloqueado." >&2
    exit 1
fi
# Only tracked files at the exact tested revision, never the local working tree.
git archive --format=zip --output="meukaraoke-online-$sha.zip" "$sha"
echo "Pacote criado para RELEASE_SHA=$sha"
