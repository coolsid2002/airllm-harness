import asyncio
import json
import sys
from pathlib import Path

import pytest

from testharness.agent import Agent, Transcript
from testharness.backends.base import Backend, ChatFormat, Generation
from testharness.config import AgentConfig, ConfigError, ServerConfig, expand_env, load_config
from testharness.mcp_hub import McpHub


# ── config ─────────────────────────────────────────────────────────────────────────────────

def test_expand_env(monkeypatch):
    monkeypatch.setenv("TOKEN", "abc")
    monkeypatch.delenv("MISSING", raising=False)
    assert expand_env({"h": ["Bearer ${TOKEN}"]}, "x") == {"h": ["Bearer abc"]}
    assert expand_env("${MISSING:-fallback}", "x") == "fallback"
    with pytest.raises(ConfigError, match="MISSING"):
        expand_env("${MISSING}", "[servers.company]")


def test_server_needs_command_or_url(tmp_path):
    cfg = tmp_path / "h.toml"
    cfg.write_text('[servers.a]\ncommand = "x"\nurl = "http://y"\n')
    with pytest.raises(ConfigError, match="exactly one"):
        load_config(cfg)
    cfg.write_text('[servers.a]\ncommand = "python"\nargs = ["s.py"]\n')
    server = load_config(cfg).servers[0]
    assert server.command == sys.executable
    assert server.cwd == str(tmp_path)


# ── tool-call parsing ─────────────────────────────────────────────────────────────────────

class _Tok:
    chat_template = "{{ messages }}"


def test_parse_fallback_calls_and_errors():
    fmt = ChatFormat(_Tok(), native=False)
    text = ('Reading first.\n<tool_call>\n{"name": "ws__read_file", "arguments": {"path": "a.py"}}\n</tool_call>'
            '<tool_call>{"name": "ws__x", "arguments": "{\\"k\\": 1}"}</tool_call>'
            '<tool_call>{not json}</tool_call>')
    calls, errors = fmt.parse_tool_calls(text, [])
    assert [(c.name, c.arguments) for c in calls] == [("ws__read_file", {"path": "a.py"}), ("ws__x", {"k": 1})]
    assert len(errors) == 1 and "not json" in errors[0]


def test_parse_unterminated_call_and_plain_answer():
    fmt = ChatFormat(_Tok(), native=False)
    calls, _ = fmt.parse_tool_calls('<tool_call>{"name": "t", "parameters": {"a": 2}}', [])
    assert calls[0].name == "t" and calls[0].arguments == {"a": 2}
    assert fmt.parse_tool_calls("All 5 tests pass.", []) == ([], [])


def test_fallback_tool_results_are_one_user_turn():
    msgs = ChatFormat(_Tok(), native=False).tool_result_messages([("a", "1"), ("b", "2")])
    assert len(msgs) == 1 and msgs[0]["role"] == "user" and msgs[0]["content"].count("<tool_response") == 2


# ── agent loop against the real workspace MCP server ───────────────────────────────────────

TEST_FILE = """from inventory import Inventory

def test_add():
    assert Inventory().add("a", 2) == 2
"""


class ScriptedBackend(Backend):
    """Plays back fixed model replies, recording what the agent sent it."""

    def __init__(self, replies):
        self.fmt = ChatFormat(_Tok(), native=False)
        self.replies = list(replies)
        self.seen = []

    def count_tokens(self, messages, tools):
        return 0

    def generate(self, messages, tools, on_text=None):
        self.seen.append(messages)
        return Generation(self.replies.pop(0), 0, 0, 0, 0.0)


def _call(name, **arguments):
    return f'<tool_call>{json.dumps({"name": name, "arguments": arguments})}</tool_call>'


def test_agent_writes_and_runs_tests(tmp_path):
    (tmp_path / "inventory.py").write_text(Path(__file__).parents[1].joinpath(
        "examples/demo_project/inventory.py").read_text())
    server = ServerConfig(name="workspace", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])
    backend = ScriptedBackend([
        _call("workspace__list_files"),
        _call("workspace__write_file", path="test_inventory.py", content=TEST_FILE),
        _call("workspace__run_tests") + _call("workspace__nope"),
        "Wrote test_inventory.py; 1 passed.",
    ])

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            assert {"workspace__list_files", "workspace__read_file", "workspace__write_file",
                    "workspace__run_tests"} <= set(hub.tools)
            agent = Agent(backend, hub, AgentConfig(max_steps=10), Transcript(tmp_path / "t.jsonl"))
            return await agent.run("test inventory.py")

    result = asyncio.run(go())
    assert result.finished and result.steps == 4
    assert (tmp_path / "test_inventory.py").read_text() == TEST_FILE
    last_results = backend.seen[-1][-1]["content"]
    assert "exit code: 0" in last_results and "1 passed" in last_results
    assert "Unknown tool 'workspace__nope'" in last_results
    assert "inventory.py" in backend.seen[1][-1]["content"]  # list_files result reached the model
    events = [json.loads(line)["event"] for line in (tmp_path / "t.jsonl").read_text().splitlines()]
    assert events[0] == "start" and events[-1] == "finish"


def test_workspace_rejects_paths_outside_root(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            return await hub.call("ws__read_file", {"path": "../../etc/passwd"})

    result = asyncio.run(go())
    assert result.is_error and "outside the project root" in result.text


def test_agent_stops_at_max_steps(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])
    backend = ScriptedBackend([_call("ws__list_files")] * 3)

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            return await Agent(backend, hub, AgentConfig(max_steps=3), Transcript(tmp_path / "t.jsonl")).run("x")

    result = asyncio.run(go())
    assert not result.finished and result.steps == 3


def test_parse_untagged_json_only_for_known_tools():
    fmt = ChatFormat(_Tok(), native=False)
    tools = [{"type": "function", "function": {"name": "ws__list_files"}}]
    calls, _ = fmt.parse_tool_calls('```json\n{"name": "ws__list_files", "arguments": {}}\n```', tools)
    assert [c.name for c in calls] == ["ws__list_files"]
    assert fmt.parse_tool_calls('{"name": "ws__list_files", "arguments": {"path": "."}}', tools)[0][0].arguments == {"path": "."}
    # JSON in a final report that isn't a tool call stays a final answer
    assert fmt.parse_tool_calls('Done.\n```json\n{"name": "report", "passed": 3}\n```', tools) == ([], [])


def test_agent_aborts_identical_call_loop(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])
    backend = ScriptedBackend([_call("ws__list_files", path=".")] * 10)

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            return await Agent(backend, hub, AgentConfig(max_steps=10), Transcript(tmp_path / "t.jsonl")).run("x")

    result = asyncio.run(go())
    assert not result.finished and result.steps == 3
    assert result.final_text.startswith("RESULT: BLOCKED") and "ws__list_files" in result.final_text
    # the model was warned on the second identical call before the run was cut off
    assert "same call with the same arguments" in backend.seen[2][-1]["content"]


def test_max_calls_and_append_args(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable, max_calls={"list_files": 1},
                          append_args={"write_file.content": "# appended rule"},
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            first = await hub.call("ws__list_files", {})
            second = await hub.call("ws__list_files", {})
            await hub.call("ws__write_file", {"path": "a.txt", "content": "hello"})
            return first, second

    first, second = asyncio.run(go())
    assert not first.is_error
    assert second.is_error and "at most 1 time" in second.text
    assert (tmp_path / "a.txt").read_text() == "hello\n\n# appended rule"


def test_parse_batch_of_calls():
    fmt = ChatFormat(_Tok(), native=False)
    tools = [{"type": "function", "function": {"name": n}} for n in ("a__x", "a__y")]
    text = '```json\n[{"name": "a__x", "arguments": {"k": 1}}, {"name": "a__y", "arguments": {}}, {"name": "nope"}]\n```'
    calls, _ = fmt.parse_tool_calls(text, tools)
    assert [(c.name, c.arguments) for c in calls] == [("a__x", {"k": 1}), ("a__y", {})]


def test_batch_stops_at_first_error(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])
    batch = "```json\n" + json.dumps([
        {"name": "ws__read_file", "arguments": {"path": "missing.txt"}},
        {"name": "ws__write_file", "arguments": {"path": "should_not_exist.txt", "content": "x"}},
    ]) + "\n```"
    backend = ScriptedBackend([batch, "done"])

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            return await Agent(backend, hub, AgentConfig(max_steps=5), Transcript(tmp_path / "t.jsonl")).run("x")

    asyncio.run(go())
    assert not (tmp_path / "should_not_exist.txt").exists()
    assert "NOT RUN because the previous call failed" in backend.seen[1][-1]["content"]


def test_detect_cycle():
    from testharness.agent import detect_cycle
    assert detect_cycle(["a", "b", "a"]) == (0, 0)
    assert detect_cycle(["x", "a", "a"]) == (1, 2)
    assert detect_cycle(["a", "a", "a"]) == (1, 3)
    assert detect_cycle(["s", "a", "b", "c", "a", "b", "c"]) == (3, 2)
    assert detect_cycle(["a", "b", "c", "a", "b", "c", "a", "b", "c"]) == (3, 3)


def test_agent_aborts_repeated_sequence(tmp_path):
    server = ServerConfig(name="ws", command=sys.executable,
                          args=["-m", "testharness.servers.workspace", "--root", str(tmp_path)])
    cycle = [_call("ws__list_files", path="."), _call("ws__write_file", path="a.txt", content="x"),
             _call("ws__read_file", path="a.txt")]
    backend = ScriptedBackend(cycle * 4)

    async def go():
        async with McpHub([server], (tmp_path / "servers.log").open("w")) as hub:
            return await Agent(backend, hub, AgentConfig(max_steps=20), Transcript(tmp_path / "t.jsonl")).run("x")

    result = asyncio.run(go())
    assert not result.finished and result.steps == 9
    assert "3-step sequence" in result.final_text
    assert "same sequence of 3 steps" in backend.seen[6][-1]["content"]  # warned on the second repetition
