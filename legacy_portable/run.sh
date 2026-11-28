#!/usr/bin/env bash
# Store Sentinel Agent - one-click launcher for macOS / Linux
# Usage: ./run.sh   (or: bash run.sh)

set -e
cd "$(dirname "$0")"

echo "=========================================================="
echo "   Store Sentinel Agent / Launcher"
echo "=========================================================="
echo "Folder: $(pwd)"
echo "Guide : HOW_TO_RUN.md"
echo

if ! command -v python3 >/dev/null 2>&1; then
    echo "[ERROR] Python 3.10+ not found."
    echo "        Install from https://www.python.org/downloads/"
    exit 1
fi

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || {
    echo "[ERROR] Python 3.10 or newer is required."
    python3 --version
    exit 1
}

echo "[1/2] Python interpreter found."
echo "[2/2] Checking dependencies and data."
echo "      First run installs 5 packages from PyPI (needs internet, 40-80 MB)."
echo
python3 bootstrap.py --yes
