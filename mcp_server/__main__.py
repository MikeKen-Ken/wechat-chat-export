# -*- coding: utf-8 -*-
"""CLI entrypoint for `python -m mcp_server`."""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from mcp_server.server import run_stdio_server


if __name__ == "__main__":
    raise SystemExit(run_stdio_server())
