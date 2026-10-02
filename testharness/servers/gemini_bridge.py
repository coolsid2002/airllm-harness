"""MCP server that hands work to Gemini CLI, so Claude spends tokens only on the request and a short answer.

Gemini reads the files itself (in `cwd`), does the heavy lifting, and only its final answer comes
back. Long answers are saved to a file and Claude gets a trimmed version plus the path.

Register with Claude Code:
    claude mcp add --scope user gemini -- ~/airllm/.venv/bin/python -m testharness.servers.gemini_bridge
Sign in once first: `npx @google/gemini-cli` (choose "Sign in with Google"), or set GEMINI_API_KEY.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

HARNESS_DIR = Path(__file__).resolve().parents[2]
RUNS = HARNESS_DIR / "runs" / "gemini"
MODES = {
    "read": "default",      # headless + default approval: tools that need approval (edits, shell) are refused
    "edit": "auto_edit",    # may create and edit files; shell commands still refused
    "full": "yolo",         # anything, including shell commands
}
AUTH_HINTS = ("auth", "login", "sign in", "credentials", "GEMINI_API_KEY", "OAuth")


def gemini_command() -> list[str]:
    """Prefer an installed `gemini`; otherwise run it through npx (cached after the first run)."""
    if path := shutil.which("gemini"):
        return [path]
    return ["npx", "-y", "@google/gemini-cli"]


def run_gemini(task: str, cwd: Path, mode: str, model: str, include_dirs: list[str],
               timeout_seconds: int) -> dict:
    cmd = [*gemini_command(), "-p", task, "-o", "json", "--skip-trust", "--approval-mode", MODES[mode]]
    if model:
        cmd += ["-m", model]
    for d in include_dirs:
        cmd += ["--include-directories", str(Path(d).expanduser())]
    started = time.time()
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout_seconds,
                              stdin=subprocess.DEVNULL, env={**os.environ, "NO_COLOR": "1"})
    except subprocess.TimeoutExpired:
        raise ToolError(f"Gemini did not finish within {timeout_seconds}s; split the task or raise timeout_seconds")
    elapsed = time.time() - started
    out, err = proc.stdout.strip(), proc.stderr.strip()
    try:
        data = json.loads(out[out.index("{"):]) if "{" in out else {}
    except ValueError:
        data = {}
    response = data.get("response") or (out if not data else "")
    error = data.get("error") or (err if proc.returncode else "")
    if proc.returncode != 0 and not response:
        msg = (error.get("message") if isinstance(error, dict) else str(error)) or out[-800:]
        if "IneligibleTier" in msg or "no longer supported" in msg:
            raise ToolError("Google no longer serves Gemini CLI on the free Google sign-in tier (Code Assist for "
                            "individuals). Use a Gemini API key instead: create one at "
                            "https://aistudio.google.com/apikey, put `GEMINI_API_KEY=<key>` in ~/.gemini/.env, and "
                            "set the auth type to API key (`/auth` in `npx @google/gemini-cli`, or "
                            "security.auth.selectedType = gemini-api-key in ~/.gemini/settings.json).")
        if any(h.lower() in msg.lower() for h in AUTH_HINTS):
            raise ToolError("Gemini CLI is not signed in. In Claude Code run `! npx @google/gemini-cli`, choose "
                            "'Sign in with Google', then /quit (or set GEMINI_API_KEY). Details: " + msg[:300])
        raise ToolError(f"Gemini CLI failed (exit {proc.returncode}): {msg[:800]}")
    return {"response": response, "stats": data.get("stats", {}), "seconds": round(elapsed, 1)}


def token_summary(stats: dict) -> dict:
    """Total prompt/output tokens across the models Gemini used (for the cost log)."""
    total = {"prompt": 0, "candidates": 0, "cached": 0}
    for model in (stats.get("models") or {}).values():
        tokens = model.get("tokens", {})
        total["prompt"] += tokens.get("prompt", 0) or 0
        total["candidates"] += tokens.get("candidates", 0) or 0
        total["cached"] += tokens.get("cached", 0) or 0
    return total


def build_server() -> MCPServer:
    server = MCPServer("gemini", instructions=(
        "Delegate token-heavy work to Gemini: reading or searching many files, summarising logs or docs, "
        "drafting code or tests, reviewing a diff. Write a complete, self-contained task (Gemini does not "
        "see this conversation) and say exactly what to return. Default mode is read-only."))

    @server.tool()
    def gemini(task: str, cwd: str = "", mode: str = "read", model: str = "", include_dirs: list[str] | None = None,
               max_chars: int = 6000, timeout_seconds: int = 900) -> str:
        """Run a task with Gemini CLI and return its final answer.

        task: complete instructions (Gemini cannot see this conversation). Say what to return and
              how short, e.g. "Answer in at most 15 lines" or "Return only the changed function".
        cwd: project directory Gemini works in (it reads files there itself; default: home).
        mode: "read" (default: may read, never edits or runs commands), "edit" (may edit files in
              cwd), "full" (may also run shell commands; only when the user asked for it).
        model: optional Gemini model name. include_dirs: extra directories Gemini may read.
        max_chars: longest answer returned inline; a longer answer is saved to a file and trimmed."""
        if mode not in MODES:
            raise ToolError(f"mode must be one of {', '.join(MODES)}")
        workdir = Path(cwd).expanduser().resolve() if cwd else Path.home()
        if not workdir.is_dir():
            raise ToolError(f"cwd {workdir} is not a directory")
        result = run_gemini(task, workdir, mode, model, include_dirs or [], timeout_seconds)
        tokens = token_summary(result["stats"])

        RUNS.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        with (RUNS / "usage.jsonl").open("a") as f:
            f.write(json.dumps({"t": time.time(), "cwd": str(workdir), "mode": mode, "model": model or "default",
                                "seconds": result["seconds"], "chars": len(result["response"]), **tokens}) + "\n")
        answer = result["response"].strip()
        footer = (f"\n\n[gemini: {result['seconds']}s, {tokens['prompt']} prompt + {tokens['candidates']} output "
                  f"tokens, mode={mode}]")
        if len(answer) > max_chars:
            full = RUNS / f"answer-{stamp}.md"
            full.write_text(answer)
            answer = answer[:max_chars] + f"\n\n... [{len(answer) - max_chars} more characters in {full}]"
        return answer + footer

    return server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
