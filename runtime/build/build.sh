#!/bin/bash
# Rebuild runtime/ases-runtime-linux-x86_64 (Python and its standard library in one static executable).
# Needs Docker. Only required for a new Python version: ASES code changes do not need a new runtime.
# Afterwards, update RUNTIME_SHA256 in src/ases/agent_package.py with the printed checksum.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
docker run --rm --platform linux/amd64 -v "$HERE":/in:ro -v "$HERE/..":/out -e OWNER="$(id -u):$(id -g)" python:3.12 bash -euc '
mkdir /build && cd /build && cp /in/launcher.py ases_runtime.py
python -m pip install -q --no-cache-dir pyinstaller==6.16.0 staticx==0.14.2 patchelf==0.19.3.0 "setuptools>=68" wheel
python /in/stdlib_modules.py | sed "s/^/--hidden-import=/" > imports.txt
PYTHONHASHSEED=0 xargs -a imports.txt python -m PyInstaller --log-level ERROR --onefile --strip \
    --exclude-module ases --name ases-runtime ases_runtime.py
staticx --strip dist/ases-runtime /out/ases-runtime-linux-x86_64
chmod 755 /out/ases-runtime-linux-x86_64 && chown "$OWNER" /out/ases-runtime-linux-x86_64'
sha256sum "$HERE/../ases-runtime-linux-x86_64"
