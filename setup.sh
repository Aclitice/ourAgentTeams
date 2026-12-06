#!/usr/bin/env bash
# Minimal local installation; optional cloud/RAG/privacy extras are documented separately.
set -euo pipefail
cd "$(dirname "$0")"
python3 -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ is required"'
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
echo 'Activate: source .venv/bin/activate'
echo 'Then: ouragentteams init && ouragentteams doctor --infer'
