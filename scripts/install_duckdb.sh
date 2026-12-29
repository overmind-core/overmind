#!/usr/bin/env bash
# Installs the DuckDB that the duckdb crate in Cargo.lock is made for: the library in /opt/duckdb,
# and its signed extensions where DuckDB looks for them, so that a collector downloads nothing
# when it starts. usage: install_duckdb.sh <amd64|arm64>
set -euo pipefail

version=v2.0.1
arch=$1
extensions=$HOME/.duckdb/extensions/$version/linux_$arch

mkdir -p /opt/duckdb "$extensions"
curl -fsSL "https://install.duckdb.org/$version/duckdb-shared-libs-linux-$arch.tar.gz" |
  tar -xzf - -C /opt/duckdb
for name in ducklake postgres_scanner; do
  curl -fsSL "https://extensions.duckdb.org/$version/linux_$arch/$name.duckdb_extension.gz" |
    gunzip > "$extensions/$name.duckdb_extension"
done
