#!/bin/sh
# Build the wheel, install it alone in a clean environment and use it from outside the repository.
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

python -m build --wheel --outdir "$work/dist" >/dev/null
python -m venv "$work/venv"
"$work/venv/bin/pip" install -q "$work"/dist/*.whl
version=$(sed -n "s/^__version__ = \"\(.*\)\"/\1/p" rein/__init__.py)

cd "$work"
test "$(venv/bin/rein-orchestrator --version)" = "rein $version"
test "$(venv/bin/rein --version)" = "rein $version"
venv/bin/python - <<'PY'
import asyncio
from importlib.metadata import files

tops = {f.parts[0] for f in files("rein-orchestrator") if not f.parts[0].startswith(("..", "rein_orchestrator-"))}
assert tops == {"rein"}, f"the wheel installs other top-level names: {tops}"

from rein.mcp_server import mcp
from rein.validation import ValidationEngine

ValidationEngine()  # reads the JSON schemas that ship in the wheel
tools = asyncio.run(mcp.list_tools())
assert len(tools) == 8, [t.name for t in tools]
PY
echo "wheel $version ok"
