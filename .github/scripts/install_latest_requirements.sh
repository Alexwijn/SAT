#!/usr/bin/env bash
set -euo pipefail

python -m pip install --upgrade pip
python -m pip install --no-deps pytest-homeassistant-custom-component

version=$(python -c "from importlib.metadata import requires; print(next(item.removeprefix('homeassistant==') for item in requires('pytest-homeassistant-custom-component') if item.startswith('homeassistant==')))")
source="https://raw.githubusercontent.com/home-assistant/core/${version}/homeassistant"

aioesphomeapi=$(curl -fsSL "${source}/components/esphome/manifest.json" | python -c "import json, sys; print(next(item for item in json.load(sys.stdin)['requirements'] if item.startswith('aioesphomeapi')))")

python -m pip install -c "${source}/package_constraints.txt" -r requirements_test_latest.txt pytest-homeassistant-custom-component "${aioesphomeapi}"

echo "Testing against Home Assistant ${version} with ${aioesphomeapi}"
