"""The Claude Code CLI as the agent and as the tester's model, against a fake `claude` executable
that prints the same stream-json events the real CLI does (no Claude calls, no device)."""

import json
import sys
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("bugscout")

from testharness.backends import claude_cli  # noqa: E402
from testharness.config import ServerConfig  # noqa: E402

# Prints a canned run and records how it was called. The events mirror `claude -p --output-format
# stream-json --verbose`: init, an assistant tool_use, the tool_result, the final result.
FAKE = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
stdin = sys.stdin.read() if "--input-format" in args else ""
open(os.environ["FAKE_CLAUDE_LOG"], "a").write(json.dumps({{"args": args, "stdin": stdin}}) + "\n")
emit = lambda e: print(json.dumps(e), flush=True)
servers = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"] if "--mcp-config" in args else {{}}
down = os.environ.get("FAKE_DOWN", "")
emit({{"type": "system", "subtype": "init", "tools": [], "mcp_servers": [
    {{"name": n, "status": "failed" if n == down else "connected"}} for n in servers]}})
if "--json-schema" in args:
    emit({{"type": "result", "subtype": "success", "is_error": False, "result": "{{}}",
          "structured_output": {{"option": 2, "reason": "opens settings"}}, "total_cost_usd": 0.0004,
          "modelUsage": {{"claude-haiku-5-5": {{"inputTokens": 3, "outputTokens": 20, "cacheReadInputTokens": 100,
                                               "cacheCreationInputTokens": 0}}}}}})
    sys.exit(0)
emit({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Opening the app."}},
      {{"type": "tool_use", "id": "t1", "name": "mcp__android__open_app", "input": {{"package": "com.x"}}}}]}}}})
emit({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "t1",
      "content": [{{"type": "text", "text": "package: com.x"}}]}}]}}}})
emit({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": 0.0123,
      "result": "RESULT: PASS\nFINDINGS: none", "modelUsage": {{"claude-sonnet-5-5": {{"inputTokens": 50,
      "outputTokens": 40, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 900}}}}}})
'''


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    exe = tmp_path / "claude"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setattr(claude_cli, "CLI", str(exe))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    return lambda: [json.loads(line) for line in log.read_text().splitlines()]


def servers():
    return [ServerConfig(name="android", command="/py", args=["-m", "android"], cwd="/h", env={"A": "1"}),
            ServerConfig(name="workspace", command="/py", args=["-m", "workspace"]),
            ServerConfig(name="artemis", command="/ap", tools=["mobile_run_task", "mobile_diagnose"],
                         append_args={"mobile_run_task.task_desc": "Tap the CENTER."},
                         max_calls={"mobile_run_task": 3}),
            ServerConfig(name="company", url="https://mcp.example/x", headers={"Authorization": "Bearer t"},
                         tools=["search_*"])]


def test_mcp_config_and_allowed_tools():
    cfg = claude_cli.mcp_config(servers())["mcpServers"]
    assert cfg["android"] == {"type": "stdio", "command": "/py", "args": ["-m", "android"], "cwd": "/h", "env": {"A": "1"}}
    assert cfg["company"] == {"type": "http", "url": "https://mcp.example/x", "headers": {"Authorization": "Bearer t"}}
    assert "workspace" not in cfg and cfg["harness_workspace"]["args"] == ["-m", "workspace"]   # reserved by Claude
    assert claude_cli.allowed_tools(servers()) == ["mcp__android", "mcp__harness_workspace",
                                                   "mcp__artemis__mobile_run_task", "mcp__artemis__mobile_diagnose",
                                                   "mcp__company"]                          # glob: whole server
    rules = claude_cli.standing_rules(servers())
    assert "mcp__artemis__mobile_run_task, end its `task_desc` with: Tap the CENTER." in rules
    assert "at most 3 time(s)" in rules and "`workspace__x` is `mcp__harness_workspace__x`" in rules
    assert "harness_workspace" not in claude_cli.standing_rules(servers()[:1])


def test_agent_task_runs_on_claude(tmp_path, fake_claude):
    import asyncio

    from testharness.agent import Transcript
    prompt = tmp_path / "prompt.md"
    prompt.write_text("You are an Android test agent.")
    cfg = NS(servers=servers(), agent=NS(system_prompt_file=str(prompt)),
             model=NS(claude_model="sonnet", max_budget_usd=1.5))
    transcript = Transcript(tmp_path / "transcript.jsonl")
    result = asyncio.run(claude_cli.run_task(cfg, "Test login", tmp_path, transcript, say=lambda *a: None))
    transcript.close()
    assert result.finished and result.final_text.startswith("RESULT: PASS") and result.steps == 1
    assert result.cost_usd == 0.0123 and result.usage.by_model["claude-sonnet-5-5"]["input_tokens"] == 950
    args = fake_claude()[0]["args"]
    assert args[:3] == ["-p", "Test login", "--output-format"] and args[args.index("--model") + 1] == "sonnet"
    assert "--strict-mcp-config" in args and args[args.index("--tools") + 1] == "" and "--no-session-persistence" in args
    assert args[args.index("--max-budget-usd") + 1] == "1.5"
    assert args[args.index("--system-prompt") + 1].startswith("You are an Android test agent.\n\n# Tools")
    assert json.loads((tmp_path / "claude_mcp.json").read_text())["mcpServers"]["android"]["command"] == "/py"
    events = [json.loads(line) for line in (tmp_path / "transcript.jsonl").read_text().splitlines()]
    tool = next(e for e in events if e["event"] == "tool")
    assert tool == {**tool, "step": 1, "name": "mcp__android__open_app", "is_error": False, "result": "package: com.x"}


def test_agent_task_stops_when_a_server_does_not_connect(tmp_path, fake_claude, monkeypatch):
    """The real CLI skips some configs silently (a reserved name): Claude would then only pretend."""
    import asyncio

    from testharness.agent import Transcript
    monkeypatch.setenv("FAKE_DOWN", "android")
    cfg = NS(servers=servers()[:1], agent=NS(system_prompt_file=""), model=NS(claude_model="haiku", max_budget_usd=1))
    transcript = Transcript(tmp_path / "transcript.jsonl")
    result = asyncio.run(claude_cli.run_task(cfg, "Test login", tmp_path, transcript, say=lambda *a: None))
    transcript.close()
    assert not result.finished and "BLOCKED" in result.final_text and "android" in result.final_text


def test_claude_llm_answers_like_the_local_model(fake_claude):
    llm = claude_cli.ClaudeLLM("haiku")
    tool = {"name": "choose", "input_schema": {"type": "object", "properties": {"option": {"type": "integer"}}}}
    assert llm.call_tool(model="local-coder", system="Pick one.", text="1. Home 2. Settings", tool=tool,
                         max_tokens=300) == {"option": 2, "reason": "opens settings"}
    llm.call_tool("local-vision", "Find issues.", "UI tree", tool, image=b"\x89PNG fake", image_type="image/png")
    calls = fake_claude()
    args = calls[0]["args"]
    assert args[args.index("--json-schema") + 1] == json.dumps(tool["input_schema"]) and "--tools" in args
    assert args[args.index("--model") + 1] == "haiku" and args[args.index("--system-prompt") + 1] == "Pick one."
    content = json.loads(calls[1]["stdin"])["message"]["content"]
    assert content[0]["type"] == "image" and content[0]["source"]["media_type"] == "image/png"
    assert llm.usage.calls == 2 and round(llm.cost_usd, 4) == 0.0008


def test_cli_selects_claude_and_drops_artemis_without_its_vision_server(tmp_path, monkeypatch):
    from testharness import cli
    seen = {}

    async def fake_run(cfg, errlog, task, run_dir):
        seen.update(backend=cfg.model.backend, model=cfg.model.claude_model, servers=[s.name for s in cfg.servers])
        return 0

    monkeypatch.setattr(cli, "cmd_run", fake_run)
    config = tmp_path / "h.toml"
    config.write_text('[model]\nbackend = "mlx"\n[agent]\n[servers.android]\ncommand = "python"\n'
                      '[servers.artemis]\ncommand = "python"\n'
                      '[[preflight]]\nurl = "http://127.0.0.1:9/v1/models"\nserver = "artemis"\n')
    assert cli.main(["-c", str(config), "--run-dir", str(tmp_path / "r"), "run", "go", "--backend", "claude",
                     "--model", "haiku"]) == 0
    assert seen == {"backend": "claude", "model": "haiku", "servers": ["android"]}
    # The local model needs every preflight: the run stops with BLOCKED, as before.
    assert cli.main(["-c", str(config), "--run-dir", str(tmp_path / "r2"), "run", "go", "--backend", "mlx"]) == 1
    assert "BLOCKED" in json.loads((tmp_path / "r2" / "result.json").read_text())["final_text"]
    monkeypatch.setenv("TESTHARNESS_BACKEND", "claude")              # what the bridge's jobs inherit
    seen.clear()
    assert cli.main(["-c", str(config), "--run-dir", str(tmp_path / "r3"), "run", "go"]) == 0 and seen["backend"] == "claude"


def test_tester_uses_claude_for_model_calls(tmp_path, monkeypatch):
    import testharness.explore.run as run_mod
    from testharness.backends.claude_cli import ClaudeLLM

    class Phone:
        def __init__(self, serial=None):
            pass

        def density(self):
            return 420

    monkeypatch.setattr(run_mod, "DroidDevice", Phone)
    monkeypatch.setattr(run_mod, "Session", lambda device, cfg, out: NS())
    opts = run_mod.ExploreOptions(package="p", out_dir=tmp_path, use_model=True, llm="claude")
    assert isinstance(run_mod.prepare(opts, say=lambda *a: None).llm, ClaudeLLM)
