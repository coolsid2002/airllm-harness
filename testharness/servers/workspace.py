"""A small local MCP server that confines the agent to one directory: list, read, write, run pytest.

Run standalone with:  python -m testharness.servers.workspace --root path/to/project
"""

from __future__ import annotations

import argparse
import functools
import subprocess
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache"}
MAX_LIST = 500
MAX_TEST_OUTPUT = 12000


def _anticipated(fn):
    """Pass expected failures (bad path, missing file) to the model; MCP hides other exceptions."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (OSError, ValueError) as e:
            raise ToolError(str(e)) from e
    return wrapper


def build_server(root: Path, python: str, allow_write: bool) -> MCPServer:
    root = root.resolve()
    server = MCPServer(
        "workspace",
        instructions=(
            "Files live under the project root. All paths are relative to it. "
            "Run tests with run_tests after writing them."
        ),
    )

    def resolve(path: str) -> Path:
        p = (root / path).resolve()
        if p != root and root not in p.parents:
            raise ValueError(f"path '{path}' is outside the project root")
        return p

    @server.tool()
    @_anticipated
    def list_files(path: str = ".") -> str:
        """List files under a directory of the project (recursive), relative to the project root."""
        base = resolve(path)
        if not base.is_dir():
            raise ValueError(f"'{path}' is not a directory")
        out = []
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(root)
            if any(part in SKIP_DIRS for part in rel.parts) or not p.is_file():
                continue
            out.append(str(rel))
            if len(out) >= MAX_LIST:
                out.append(f"... (stopped at {MAX_LIST} files)")
                break
        return "\n".join(out) or "(no files)"

    @server.tool()
    @_anticipated
    def read_file(path: str, start_line: int = 1, max_lines: int = 400) -> str:
        """Read a text file, returned with line numbers. Use start_line/max_lines for large files."""
        lines = resolve(path).read_text(errors="replace").splitlines()
        end = min(len(lines), start_line - 1 + max_lines)
        body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start_line, end + 1))
        more = f"\n... ({len(lines) - end} more lines; call again with start_line={end + 1})" if end < len(lines) else ""
        return body + more

    if allow_write:
        @server.tool()
        @_anticipated
        def write_file(path: str, content: str) -> str:
            """Create or overwrite a text file (parent directories are created). Use for test scripts."""
            p = resolve(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            return f"wrote {len(content)} characters to {p.relative_to(root)}"

    @server.tool()
    @_anticipated
    def run_tests(target: str = "", keyword: str = "", timeout_seconds: int = 300) -> str:
        """Run pytest in the project root. `target` is an optional file/dir/node id (e.g.
        tests/test_x.py::test_y); `keyword` is an optional -k expression. Returns exit code and output."""
        cmd = [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--color=no"]
        if target:
            resolve(target.split("::")[0])
            cmd.append(target)
        if keyword:
            cmd += ["-k", keyword]
        try:
            proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            return f"pytest timed out after {timeout_seconds}s"
        output = proc.stdout + proc.stderr
        if len(output) > MAX_TEST_OUTPUT:
            output = "... (earlier output omitted)\n" + output[-MAX_TEST_OUTPUT:]
        return f"exit code: {proc.returncode} ({'passed' if proc.returncode == 0 else 'FAILED'})\n{output}"

    return server


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", required=True, help="project directory the agent may access")
    ap.add_argument("--python", default=sys.executable, help="interpreter used to run pytest")
    ap.add_argument("--read-only", action="store_true", help="don't expose write_file")
    args = ap.parse_args()
    root = Path(args.root)
    if not root.is_dir():
        sys.exit(f"--root {root} is not a directory")
    build_server(root, args.python, allow_write=not args.read_only).run("stdio")


if __name__ == "__main__":
    main()
