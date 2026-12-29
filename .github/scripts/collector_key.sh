#!/usr/bin/env bash
# The collector image holds no repo code outside these paths, so their content names it.
set -euo pipefail

content=$(git ls-tree -r HEAD Cargo.toml Cargo.lock buf.yaml api packages \
  collector/Dockerfile collector/Caddyfile scripts/install_duckdb.sh \
  overbae/innermind/checks | sha256sum)
echo "COLLECTOR_KEY=collector-${content%% *}" >> "$GITHUB_ENV"
