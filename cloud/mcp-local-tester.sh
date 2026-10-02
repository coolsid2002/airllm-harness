#!/bin/bash
# Starts the local-tester MCP server (testharness/servers/claude_bridge.py) for Claude Code.
# Uses the repo's .venv (cloud: made by cloud/bootstrap.sh), else ../.venv (the user's Mac layout).
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"; [ -x "$PY" ] || PY="$ROOT/../.venv/bin/python"
cd "$ROOT" && exec "$PY" -m testharness.servers.claude_bridge "$@"
