#!/bin/sh
# Только отдельная рабочая копия MedFitnes; не использовать редакторский checkout.
set -eu
cd "$(dirname "$0")/../.."
test "$(git branch --show-current)" = main
test -z "$(git status --porcelain)" || { echo 'Рабочая копия изменена — требуется сверка.' >&2; exit 1; }
git fetch origin main
git merge --ff-only origin/main
test "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" || { echo 'Локальный коммит не подтверждён origin/main — требуется сверка.' >&2; exit 1; }
exec python3 telegram/publisher/publish.py
