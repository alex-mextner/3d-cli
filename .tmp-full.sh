set -o pipefail
uv sync --extra dev -q 2>&1 | tail -3
uv pip install -q opencv-python-headless pytest-xdist 2>&1 | tail -2
.venv/bin/mypy bin/3d lib tests 2>&1 | tail -5; echo mypy_rc=${PIPESTATUS[0]}
.venv/bin/pytest -q -n 6 --timeout=300 -p no:cacheprovider -rf tests > .tmp-full.out 2>&1; echo pytest_rc=$?
grep -E "^(FAILED|ERROR)|passed|failed" .tmp-full.out | cut -c1-250 | tail -60
