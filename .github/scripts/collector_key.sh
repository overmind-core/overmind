#!/usr/bin/env bash
# The collector image holds no repo code outside these paths, so their content names it.
set -euo pipefail

content=$(git ls-tree -r HEAD Cargo.toml Cargo.lock buf.yaml buf.lock api packages \
  collector/Dockerfile collector/Caddyfile scripts/connect_rust.rs overbae/innermind/checks | sha256sum)
echo "COLLECTOR_KEY=collector-${content%% *}" >> "$GITHUB_ENV"
