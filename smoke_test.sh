#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

echo "[1/5] Python syntax check"
python3 -m py_compile soundpad_app.py

echo "[2/5] Headless application check"
python3 soundpad_app.py --headless-check

echo "[3/5] Shell script syntax check"
bash -n run.sh install.sh arch-soundpad

echo "[4/5] Regenerate .SRCINFO"
makepkg --printsrcinfo > .SRCINFO

echo "[5/5] Validate PKGBUILD source extraction"
makepkg -f --nodeps --nobuild

echo "Smoke test completed successfully"
