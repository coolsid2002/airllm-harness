"""Claude Code (the `claude` CLI) in place of the local models.

Two places use a model, and both can run on Claude instead:

  run_task   the agent loop (`testharness run` / `plan`, the bridge's android_test / android_plan).
             The whole task goes to `claude -p`, connected to the same MCP servers the local agent
             uses (android, workspace, artemis) and to nothing else: no built-in tools, no user MCP
             servers, only these servers' tools allowed, a budget cap. Claude is a far stronger
             agent than a 7B model, so the per-server tool filters and argument hints written for
             the small model are not needed; the system prompt file is kept.
  ClaudeLLM  the tester's and explorer's small structured calls (feature ideas, the next action,
             the visual oracle), with the same call_tool() as explore/llm.py's LocalLLM. Answers
             come back as JSON matching the tool's schema (`--json-schema`); images go in as
             base64 blocks over `--input-format stream-json`.

It uses the CLI's own login (your Claude subscription or API key), so there is no key to manage
here. Every call reports its cost, which lands in result.json, summary.json and the transcript.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from bugscout.llm import Usage

CLI = os.environ.get("CLAUDE_CLI", "claude")
# Server names Claude Code reserves for itself: a config entry with one of them is silently not
# loaded (its debug log says so), so those servers get another name for Claude.
RESERVED = {"workspace": "harness_workspace"}


def claude_name(server: str) -> str:
    return RESERVED.get(server, server)


def cli_path() -> str | None:
    return shutil.which(CLI)


def mcp_config(servers) -> dict:
    """The harness's [servers.*] as a `claude --mcp-config` document."""
    out = {}
    for s in servers:
        if s.url:
            out[claude_name(s.name)] = {"type": s.transport, "url": s.url, "headers": dict(s.headers or {})}
        else:
            out[claude_name(s.name)] = {"type": "stdio", "command": s.command, "args": list(s.args), "cwd": s.cwd,
                           "env": dict(s.env)}
    return {"mcpServers": out}


def allowed_tools(servers) -> list[str]:
    """MCP tool names Claude may call: a server's `tools` list if it has one, else all its tools
    (also when the list uses glob patterns, which --allowedTools does not understand)."""
    out = []
    for s in servers:
        exact = s.tools and not any(ch in t for t in s.tools for ch in "*?[")
        name = claude_name(s.name)
        out += [f"mcp__{name}__{t}" for t in s.tools] if exact else [f"mcp__{name}"]
    return out


def standing_rules(servers) -> str:
    """The rules the harness's own MCP hub enforces for the local model (appended arguments, call
    limits), written out for Claude, which talks to the servers directly."""
    lines = ["- Tool names written `server__tool` in these instructions are your MCP tools "
             "`mcp__server__tool`."]
    lines += [f"- The `{old}` server is called `{new}` here: `{old}__x` is `mcp__{new}__x`."
              for old, new in RESERVED.items() if any(s.name == old for s in servers)]
    for s in servers:
        name = claude_name(s.name)
        for key, text in s.append_args.items():
            tool, _, arg = key.partition(".")
            lines.append(f"- When you call mcp__{name}__{tool}, end its `{arg}` with: {text}")
        for tool, n in s.max_calls.items():
            lines.append(f"- Call mcp__{name}__{tool} at most {n} time(s) in this task.")
    return "\n\n# Tools\n" + "\n".join(lines)


def _usage(event: dict, usage: Usage) -> float:
    """Adds a result event's tokens to `usage`; returns its cost in USD."""
    for model, u in (event.get("modelUsage") or {}).items():
        usage.add(model, int(u.get("inputTokens", 0)) + int(u.get("cacheReadInputTokens", 0))
                  + int(u.get("cacheCreationInputTokens", 0)), int(u.get("outputTokens", 0)))
    return float(event.get("total_cost_usd") or 0.0)


@dataclass
class TaskResult:
    final_text: str
    steps: int
    finished: bool
    cost_usd: float = 0.0
    usage: Usage = field(default_factory=Usage)


async def run_task(cfg, task: str, run_dir: Path, transcript, say=print) -> TaskResult:
    """One agent task on Claude: `claude -p` with the config's MCP servers and system prompt.
    Streams its events into the transcript in the shape the bridge's progress reader expects."""
    if not cli_path():
        raise RuntimeError(f"`{CLI}` not found on PATH: install Claude Code, or set CLAUDE_CLI")
    config = run_dir / "claude_mcp.json"
    config.write_text(json.dumps(mcp_config(cfg.servers), indent=1))
    prompt = (Path(cfg.agent.system_prompt_file).read_text() if cfg.agent.system_prompt_file else "") + \
        standing_rules(cfg.servers)
    cmd = [cli_path(), "-p", task, "--output-format", "stream-json", "--verbose", "--model", cfg.model.claude_model,
           "--mcp-config", str(config), "--strict-mcp-config", "--tools", "",
           "--allowedTools", *allowed_tools(cfg.servers), "--max-budget-usd", str(cfg.model.max_budget_usd),
           "--no-session-persistence"]
    if prompt:
        cmd += ["--system-prompt", prompt]
    say(f"agent: Claude ({cfg.model.claude_model}) via `{CLI} -p`, budget ${cfg.model.max_budget_usd:g}")
    transcript.log("start", task=task, backend="claude", model=cfg.model.claude_model)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                cwd=str(run_dir), limit=16 * 1024 * 1024)
    step, result, pending = 0, None, {}
    async for line in proc.stdout:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = ev.get("type")
        if kind == "system" and ev.get("subtype") == "init":
            status = {m.get("name"): m.get("status") for m in ev.get("mcp_servers") or []}
            missing = [claude_name(s.name) for s in cfg.servers if status.get(claude_name(s.name)) != "connected"]
            transcript.log("claude_init", mcp_servers=status, model=ev.get("model"))
            if missing:      # without its tools Claude would only pretend to test: stop now
                proc.kill()
                await proc.wait()
                return TaskResult(f"RESULT: BLOCKED\nNOTES: MCP server(s) not connected in Claude: "
                                  f"{', '.join(missing)} ({status}). See {config}.", 0, False)
        if kind == "assistant":
            for block in (ev.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text", "").strip():
                    transcript.log("text", step=step, text=block["text"])
                elif block.get("type") == "tool_use":
                    step += 1
                    pending[block.get("id")] = block.get("name", "")
                    transcript.log("step", step=step)
                    transcript.log("tool_call", step=step, name=block.get("name"), arguments=block.get("input"))
                    say(f"  {step}. {block.get('name', '').removeprefix('mcp__')}")
        elif kind == "user":
            for block in (ev.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    content = block.get("content")
                    text = content if isinstance(content, str) else " ".join(
                        c.get("text", "") for c in content or [] if isinstance(c, dict))
                    transcript.log("tool", step=step, name=pending.pop(block.get("tool_use_id"), ""),
                                   is_error=bool(block.get("is_error")), result=text[:2000])
        elif kind == "result":
            result = ev
    err = (await proc.stderr.read()).decode(errors="replace")
    await proc.wait()
    if result is None:
        return TaskResult(f"RESULT: BLOCKED\nNOTES: claude exited {proc.returncode} without a result. "
                          f"{err.strip()[-400:]}", step, False)
    out = TaskResult(str(result.get("result") or ""), step, not result.get("is_error") and
                     result.get("subtype") == "success")
    out.cost_usd = _usage(result, out.usage)
    transcript.log("claude_result", subtype=result.get("subtype"), turns=result.get("num_turns"),
                   cost_usd=out.cost_usd, usage=vars(out.usage))
    if not out.finished and not out.final_text:
        out.final_text = f"RESULT: BLOCKED\nNOTES: Claude stopped: {result.get('subtype')}"
    return out


class ClaudeLLM:
    """LocalLLM's interface (explore/llm.py) on Claude: small structured answers for the tester,
    the hybrid action picker and the visual oracle."""

    def __init__(self, model: str = "haiku", timeout_s: int = 180, budget_usd: float = 0.5):
        self.model, self.timeout_s, self.budget_usd = model, timeout_s, budget_usd
        self.usage = Usage()
        self.cost_usd = 0.0

    def call_tool(self, model: str, system: str, text: str, tool: dict, image: bytes | None = None,
                  image_type: str = "image/jpeg", max_tokens: int = 1024) -> dict:
        """`model` names the local role ("local-coder", "local-vision") and is ignored: one Claude
        model does both. Returns {} when Claude gives no usable answer, like LocalLLM."""
        if not cli_path():
            raise RuntimeError(f"`{CLI}` not found on PATH")
        content = [{"type": "text", "text": text + f"\n\nAnswer in at most {max_tokens} tokens."}]
        if image:
            content.insert(0, {"type": "image", "source": {"type": "base64", "media_type": image_type,
                                                          "data": base64.b64encode(image).decode("ascii")}})
        message = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
        schema = tool.get("input_schema") or {"type": "object"}
        cmd = [cli_path(), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--model", self.model, "--tools", "", "--strict-mcp-config", "--no-session-persistence",
               "--json-schema", json.dumps(schema), "--max-budget-usd", str(self.budget_usd),
               "--system-prompt", system]
        done = subprocess.run(cmd, input=message + "\n", capture_output=True, text=True, timeout=self.timeout_s)
        for line in reversed(done.stdout.splitlines()):
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "result":
                self.cost_usd += _usage(ev, self.usage)
                answer = ev.get("structured_output")
                return answer if isinstance(answer, dict) else {}
        raise RuntimeError(f"claude gave no result (exit {done.returncode}): {done.stderr.strip()[-300:]}")
