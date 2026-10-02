"""The agent loop: model proposes tool calls, MCP servers execute them, results go back to the model."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backends import Backend
from .config import AgentConfig
from .mcp_hub import McpHub

DEFAULT_SYSTEM_PROMPT = """\
You are a test-automation agent. You write and run automated test scripts using the tools \
provided by the connected MCP servers. You cannot see any file, system or data except through \
those tools, so never guess at code or APIs you have not read.

Work in this loop:
1. Gather context: read the code, specs, or test cases you need using the tools.
2. Write the test script(s) with a file-writing tool.
3. Run them with a test-running tool.
4. If tests fail, read the output. Fix mistakes in your tests and run them again. If a failure \
reveals a genuine bug in the code under test, keep the test, and report the bug instead of \
changing the code under test.

Rules:
- Call tools one step at a time and wait for each result before deciding the next step.
- Always read the code under test before writing tests. Never write placeholder or trivial tests \
(e.g. `assert True`); every test must exercise real behaviour of the code under test.
- Prefer small, focused tests with clear names that each check one behaviour.
- Do not modify the code under test unless the task explicitly asks you to.
- When you are finished, reply WITHOUT any tool call. Summarise: which test files you wrote, \
the command to run them, the final pass/fail result, and any bugs you found."""


@dataclass
class RunResult:
    final_text: str
    steps: int
    finished: bool  # False if it ran out of steps


class Transcript:
    """JSONL log of everything that happened in a run, for debugging prompts and tools."""

    def __init__(self, path: Path):
        self.path = path
        self._f = path.open("a")

    def log(self, event: str, **data: Any) -> None:
        self._f.write(json.dumps({"t": round(time.time(), 3), "event": event, **data}, default=str) + "\n")
        self._f.flush()

    def close(self) -> None:
        self._f.close()


MAX_REPEATS = 3        # a step sequence repeated this many times in a row ends the run
MAX_CYCLE_LENGTH = 6   # longest repeated sequence (in steps) that is detected


def _signature(name: str, arguments: dict) -> str:
    return name + json.dumps(arguments, sort_keys=True, default=str)


def detect_cycle(history: list[str]) -> tuple[int, int]:
    """(cycle length, repetitions) for the shortest step sequence that the history ends with
    at least twice in a row, or (0, 0). Catches A,A,A as well as A,B,C,A,B,C."""
    for k in range(1, MAX_CYCLE_LENGTH + 1):
        block, reps, end = history[-k:], 0, len(history)
        while end - k >= 0 and history[end - k:end] == block:
            reps += 1
            end -= k
        if len(block) == k and reps >= 2:
            return k, reps
    return 0, 0


def repeat_warning(k: int) -> str:
    what = "the same call with the same arguments as your previous step" if k == 1 else \
        f"the same sequence of {k} steps again"
    return (f"\n\nNOTE: you are repeating {what}; it has not made progress. Do something different (e.g. "
            "verify the result that is on the screen now with wait_for), or if you cannot make progress, "
            "finish now (no tool call) and report RESULT: BLOCKED with the reason.")


class Agent:
    def __init__(self, backend: Backend, hub: McpHub, cfg: AgentConfig, transcript: Transcript,
                 on_event: Callable[..., None] | None = None):
        self.backend = backend
        self.hub = hub
        self.cfg = cfg
        self.transcript = transcript
        self.on_event = on_event or (lambda *a, **k: None)
        self._last_result: str | None = None

    def system_prompt(self) -> str:
        if self.cfg.system_prompt_file:
            prompt = Path(self.cfg.system_prompt_file).read_text()
        else:
            prompt = DEFAULT_SYSTEM_PROMPT
        for server, text in self.hub.instructions.items():
            prompt += f"\n\n# Instructions from the '{server}' MCP server\n{text}"
        return prompt

    def _fit_context(self, messages: list[dict], tools: list[dict]) -> None:
        """Elide the oldest tool results until the prompt fits. The system prompt, task and the
        model's own messages are kept, so it still knows what it did; only bulky outputs go."""
        while self.backend.count_tokens(messages, tools) > self.cfg.max_context_tokens:
            for m in messages[2:-1]:
                if m.get("_tool_result") and not m.get("_elided"):
                    m["content"] = "[older tool result removed to save context]"
                    m["_elided"] = True
                    break
            else:
                return  # nothing left to elide; let the model try anyway

    def _truncate(self, text: str) -> str:
        limit = self.cfg.max_tool_result_chars
        if len(text) <= limit:
            return text
        head, tail = text[: limit * 2 // 3], text[-limit // 3:]
        return f"{head}\n... [{len(text) - limit} characters omitted] ...\n{tail}"

    async def run(self, task: str) -> RunResult:
        tools = self.hub.function_specs()
        messages: list[dict] = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": task},
        ]
        self.transcript.log("start", task=task, tools=[t["function"]["name"] for t in tools])

        history: list[str] = []
        for step in range(1, self.cfg.max_steps + 1):
            self._fit_context(messages, tools)
            self.on_event("step", step=step)
            clean = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
            gen = self.backend.generate(clean, tools, on_text=lambda s: self.on_event("text", text=s))
            self.transcript.log("model", step=step, text=gen.text, prompt_tokens=gen.prompt_tokens,
                                total_prompt_tokens=gen.total_prompt_tokens,
                                generated_tokens=gen.generated_tokens, seconds=round(gen.seconds, 2))
            self.on_event("model_done", gen=gen)
            messages.append({"role": "assistant", "content": gen.text})

            calls, errors = self.backend.parse_tool_calls(gen.text, tools)
            if not calls and not errors:
                self.transcript.log("finish", step=step, text=gen.text)
                return RunResult(gen.text, step, True)

            results: list[tuple[str, str]] = []
            for err in errors:
                self.transcript.log("parse_error", step=step, error=err)
                self.on_event("tool_result", name="(invalid tool call)", text=err, is_error=True)
                results.append(("invalid_tool_call", f"ERROR: {err}\nFix the JSON and call the tool again."))
            sig = "|".join(_signature(c.name, c.arguments) for c in calls) if calls else "invalid_tool_call"
            history.append(sig)
            cycle, repeats = detect_cycle(history)
            if repeats >= MAX_REPEATS:
                # Unattended runs must end with a report, not burn every remaining step.
                names = " -> ".join(h.split("{")[0] for h in history[-cycle:])
                text = (f"RESULT: BLOCKED\nFINDINGS: none\nNOTES: the agent repeated the same "
                        f"{'call' if cycle == 1 else f'{cycle}-step sequence'} ({names}) {repeats} times without "
                        f"progress. Last result: {self._last_result[:600] if self._last_result else '(none)'}")
                self.transcript.log("loop_abort", step=step, cycle=history[-cycle:], repeats=repeats)
                return RunResult(text, step, False)

            for n, call in enumerate(calls):
                if results and results[-1][1].startswith("ERROR"):
                    # A batch stops at its first failure: later steps assumed it worked.
                    skipped = [c.name for c in calls[n:]]
                    results.append(("skipped", f"NOT RUN because the previous call failed: {', '.join(skipped)}. "
                                               "Read the error and the screen, then plan again from here."))
                    self.transcript.log("batch_stopped", step=step, skipped=skipped)
                    break
                self.on_event("tool_call", name=call.name, arguments=call.arguments)
                started = time.time()
                result = await self.hub.call(call.name, call.arguments)
                self.transcript.log("tool", step=step, name=call.name, arguments=call.arguments,
                                    is_error=result.is_error, result=result.text,
                                    seconds=round(time.time() - started, 2))
                self.on_event("tool_result", name=call.name, text=result.text, is_error=result.is_error)
                self._last_result = result.text
                text = self._truncate(result.text)
                if repeats == MAX_REPEATS - 1 and n == len(calls) - 1:
                    text += repeat_warning(cycle)
                results.append((call.name, f"ERROR: {text}" if result.is_error else text))

            for m in self.backend.tool_result_messages(results):
                messages.append({**m, "_tool_result": True})

        self.transcript.log("max_steps", steps=self.cfg.max_steps)
        return RunResult(f"Stopped after reaching max_steps={self.cfg.max_steps} without a final answer.",
                         self.cfg.max_steps, False)
