#!/usr/bin/env bash
set -euo pipefail

app_root="$(cd "$(dirname "$0")/.." && pwd)"

cd "$app_root/backend"
uv run --with coverage python -m coverage run scripts/run_unit_tests.py
uv run --with coverage python -m coverage report
uv run --with coverage python -m coverage json
uv run --with coverage python -m coverage html

cd "$app_root/../linknow/tapnow-studio"
npm run test:coverage

cd "$app_root/frontend"
npm run coverage:baseline
