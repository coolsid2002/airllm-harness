"""Loads harness.toml: which model to run and which MCP servers to connect to."""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(Exception):
    pass


def expand_env(value: Any, where: str, extra: dict[str, str] | None = None) -> Any:
    """Expand ${VAR} and ${VAR:-default} in strings, recursively. Missing vars are an error,
    so a forgotten token fails at startup instead of as a confusing 401 mid-run. `extra` holds
    harness-provided variables such as CONFIG_DIR (the config file's directory)."""
    extra = extra or {}
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            name, default = m.group(1), m.group(2)
            if name in extra:
                return extra[name]
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ConfigError(f"{where}: environment variable ${{{name}}} is not set")
        return _VAR.sub(sub, value)
    if isinstance(value, list):
        return [expand_env(v, where, extra) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v, where, extra) for k, v in value.items()}
    return value


@dataclass
class ModelConfig:
    backend: str = "mlx"  # "mlx", "airllm", or "claude" (the Claude Code CLI runs the agent loop)
    id: str = "mlx-community/Qwen2.5-Coder-7B-Instruct-4bit"
    claude_model: str = "sonnet"   # backend "claude": the model `claude --model` gets
    max_budget_usd: float = 2.0    # backend "claude": spend cap per task (`claude --max-budget-usd`)
    max_new_tokens: int = 2048
    temperature: float = 0.0
    hf_token: str | None = None


@dataclass
class AgentConfig:
    max_steps: int = 30
    max_tool_result_chars: int = 6000
    max_context_tokens: int = 24000
    system_prompt_file: str | None = None


@dataclass
class ServerConfig:
    name: str
    # stdio servers
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    # remote servers
    url: str | None = None
    transport: str = "http"  # "http" (streamable HTTP) or "sse"
    headers: dict[str, str] = field(default_factory=dict)
    # optional allowlist of tool-name globs; empty means every tool the server offers
    tools: list[str] = field(default_factory=list)
    # keep only the first paragraph and the Args section of long tool descriptions
    short_descriptions: bool = False
    # text appended to a string argument on every call, keyed "tool.argument", e.g. standing
    # instructions the model should not have to remember
    append_args: dict[str, str] = field(default_factory=dict)
    # hard per-run call limits by tool name; rules a small model ignores in a prompt
    max_calls: dict[str, int] = field(default_factory=dict)
    enabled: bool = True


@dataclass
class Preflight:
    """An HTTP endpoint that must answer before a run starts (e.g. a local model server)."""
    url: str
    hint: str = ""
    # only this server needs it: with the Claude backend the run goes ahead without that server
    server: str = ""


@dataclass
class Config:
    path: Path
    model: ModelConfig
    agent: AgentConfig
    servers: list[ServerConfig]
    runs_dir: Path
    preflight: list[Preflight] = field(default_factory=list)


def _build(cls, data: dict, where: str):
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}; allowed: {sorted(known)}")
    return cls(**data)


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    raw = tomllib.loads(path.read_text())
    base = path.parent
    extra = {"CONFIG_DIR": str(base)}

    model = _build(ModelConfig, expand_env(raw.get("model", {}), "[model]"), "[model]")
    agent = _build(AgentConfig, raw.get("agent", {}), "[agent]")
    if agent.system_prompt_file:
        agent.system_prompt_file = str((base / agent.system_prompt_file).resolve())

    servers = []
    for name, data in raw.get("servers", {}).items():
        where = f"[servers.{name}]"
        server = _build(ServerConfig, {"name": name, **expand_env(data, where, extra)}, where)
        if not server.enabled:
            continue
        if bool(server.command) == bool(server.url):
            raise ConfigError(f"{where}: set exactly one of `command` (local process) or `url` (remote server)")
        if server.transport not in ("http", "sse"):
            raise ConfigError(f"{where}: transport must be 'http' or 'sse', got {server.transport!r}")
        server.command = server.command and os.path.expanduser(server.command)
        server.env = {k: os.path.expanduser(v) for k, v in server.env.items()}
        if server.command == "python":
            # Run Python servers with the harness's own interpreter so they see the same venv.
            server.command = sys.executable
        # Relative working directories (and the default) are relative to the config file.
        server.cwd = str((base / os.path.expanduser(server.cwd or ".")).resolve())
        servers.append(server)

    if not servers:
        raise ConfigError(f"{path}: no enabled [servers.*] entries; the agent would have no tools")

    preflight = [_build(Preflight, expand_env(p, "[[preflight]]", extra), "[[preflight]]")
                 for p in raw.get("preflight", [])]
    runs_dir = (base / raw.get("runs_dir", "runs")).resolve()
    return Config(path=path, model=model, agent=agent, servers=servers, runs_dir=runs_dir, preflight=preflight)
