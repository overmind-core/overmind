#!/bin/sh
set -eu
id -u workshop >/dev/null 2>&1 || useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin workshop
python -m venv /opt/overmind-runtime/venv
/opt/overmind-runtime/venv/bin/python -m pip install --no-cache-dir --require-hashes -r /opt/overmind-runtime/requirements.lock
site=$(/opt/overmind-runtime/venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
printf '%s\n' /opt/overmind-runtime/lib > "$site/overmind-runtime.pth"
mkdir -p /opt/overmind-runtime/matplotlib
export MPLCONFIGDIR=/opt/overmind-runtime/matplotlib
TIKTOKEN_CACHE_DIR=/opt/overmind-runtime/tokenizers /opt/overmind-runtime/venv/bin/python -c "import tiktoken; [tiktoken.get_encoding(n) for n in ('cl100k_base', 'o200k_base')]"
if [ "$#" -gt 0 ]; then
    /opt/overmind-runtime/venv/bin/python "$1/workshop_runtime/environment.py" build "$1"
else
    /opt/overmind-runtime/venv/bin/python -m workshop_runtime.environment build
fi
chmod -R a+rX,go-w /opt/overmind-runtime
