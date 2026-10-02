"""Test plans: cases the agent proposes, a human approves, and the harness compiles to pytest.

Flow
  1. plan     the agent explores the app and proposes cases. Each case's steps were already run
              and verified once on the device (they come from the action recording).
  2. review   a human reads the plan (`testharness cases PLAN`) and approves, rejects or edits
              cases (`testharness approve PLAN --case TC2`, or set `status:` in the YAML).
  3. build    approved cases are compiled to tests/test_<plan>.py, deterministically, without
              any model, and run (`testharness build PLAN`).

Plan file (YAML, human-editable):
  plan: demo_lifecycle
  app: com.testharness.demo
  goal: ...
  cases:
    - id: TC1
      title: Counter survives process death
      tags: [lifecycle]
      expected: After the system kills the app in the background, Count is restored.
      status: proposed          # proposed | approved | rejected
      steps:                    # droid calls, verified on the device when proposed
        - device.launch(package='com.testharness.demo')
        - device.tap(text='Increment')
        ...
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

STATUSES = ("proposed", "approved", "rejected")
VERIFY_CALLS = (".wait_for(", ".wait_gone(", ".wait_service(", ".wait_process(", ".wait_online(",
                ".wait_offline(", "assert ")
# Explicit checks: a recorded line that IS a check (not an action that waits internally, like the
# process-death or network steps).
CHECK_PREFIXES = ("device.wait_for(", "device.wait_gone(", "device.wait_service(", "device.wait_process(",
                  "device.wait_activity(",
                  "assert ")


def is_check(step: str) -> bool:
    return step.strip().startswith(CHECK_PREFIXES)


class PlanError(Exception):
    pass


@dataclass
class Case:
    id: str
    title: str
    steps: list[str]
    expected: str = ""
    tags: list[str] = field(default_factory=list)
    status: str = "proposed"

    def verified(self) -> bool:
        """The case checks something, and its last step is the check of the expected result."""
        return bool(self.steps) and is_check(self.steps[-1])


@dataclass
class Plan:
    path: Path
    name: str
    app: str = ""
    goal: str = ""
    cases: list[Case] = field(default_factory=list)

    # ── io ────────────────────────────────────────────────────────────────────────────
    @classmethod
    def load(cls, path: Path) -> "Plan":
        if not path.exists():
            raise PlanError(f"no plan at {path}")
        data = yaml.safe_load(path.read_text()) or {}
        cases = []
        for c in data.get("cases", []):
            status = c.get("status", "proposed")
            if status not in STATUSES:
                raise PlanError(f"{path}: case {c.get('id')} has status {status!r}; use one of {STATUSES}")
            cases.append(Case(id=str(c["id"]), title=c.get("title", ""), steps=list(c.get("steps", [])),
                              expected=c.get("expected", ""), tags=list(c.get("tags", [])), status=status))
        return cls(path=path, name=data.get("plan", path.stem), app=data.get("app", ""),
                   goal=data.get("goal", ""), cases=cases)

    @classmethod
    def open_or_create(cls, path: Path, name: str = "", app: str = "", goal: str = "") -> "Plan":
        if path.exists():
            return cls.load(path)
        return cls(path=path, name=name or path.stem, app=app, goal=goal)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"plan": self.name, "app": self.app, "goal": self.goal, "cases": [
            {"id": c.id, "title": c.title, "tags": c.tags, "expected": c.expected, "status": c.status,
             "steps": c.steps} for c in self.cases]}
        header = ("# Test plan. Review each case, then approve it: set `status: approved` (or `rejected`),\n"
                  "# or run `testharness approve <plan> --case <id>` / `--all`. Steps were verified on the\n"
                  "# device when the case was proposed; edit them if needed. Build: `testharness build <plan>`.\n")
        self.path.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110))

    # ── editing ───────────────────────────────────────────────────────────────────────
    def add_case(self, title: str, steps: list[str], expected: str, tags: list[str], case_id: str = "") -> Case:
        if not steps:
            raise PlanError("a case needs at least one recorded step")
        case = Case(id=case_id or f"TC{len(self.cases) + 1}", title=title, steps=steps, expected=expected, tags=tags)
        if not case.verified():
            last = steps[-1].split(";")[0] if steps else "(nothing)"
            raise PlanError(f"the case must end with a check of the expected result, but its last step is {last}. "
                            "Check the result that is on the screen now with android__wait_for (or "
                            "wait_for_service / wait_for_process), then propose_case again. Steps so far are kept.")
        if any(c.id == case.id for c in self.cases):
            case.id = f"TC{len(self.cases) + 1}"
        self.cases.append(case)
        return case

    def set_status(self, status: str, ids: list[str] | None = None) -> list[str]:
        if status not in STATUSES:
            raise PlanError(f"unknown status {status!r}")
        changed = []
        for c in self.cases:
            if ids is None or c.id in ids:
                c.status = status
                changed.append(c.id)
        missing = set(ids or []) - set(changed)
        if missing:
            raise PlanError(f"no such case(s): {', '.join(sorted(missing))}")
        return changed

    # ── output ────────────────────────────────────────────────────────────────────────
    def render(self, with_steps: bool = True, ids: list[str] | None = None) -> str:
        lines = [f"Plan {self.name}" + (f"  ·  app {self.app}" if self.app else ""),
                 f"Goal: {self.goal}" if self.goal else "", f"File: {self.path}", ""]
        mark = {"proposed": "[ ]", "approved": "[x]", "rejected": "[-]"}
        for c in self.cases:
            if ids is not None and c.id not in ids:
                continue
            tags = f"  ({', '.join(c.tags)})" if c.tags else ""
            lines.append(f"{mark[c.status]} {c.id}  {c.title}{tags}   status: {c.status}")
            if c.expected:
                lines.append(f"      expected: {c.expected}")
            if with_steps:
                lines += [f"      {i}. {s}" for i, s in enumerate(c.steps, 1)]
            lines.append("")
        lines.append(self.counts_line())
        return "\n".join(line for line in lines if line is not None)

    def counts_line(self) -> str:
        counts = {s: sum(c.status == s for c in self.cases) for s in STATUSES}
        return (f"{len(self.cases)} cases: {counts['approved']} approved, {counts['proposed']} awaiting review, "
                f"{counts['rejected']} rejected")

    def digest(self, max_titles: int = 12) -> dict:
        """A few hundred tokens instead of the whole plan: what a caller (Claude) needs to tell the
        user what is waiting for review. Bug repros are listed first; steps stay in the plan file."""
        proposed = [c for c in self.cases if c.status == "proposed"]
        by_tag: dict[str, int] = {}
        for c in proposed:
            tag = c.tags[0] if c.tags else "other"
            by_tag[tag] = by_tag.get(tag, 0) + 1
        ordered = sorted(proposed, key=lambda c: (not c.tags or c.tags[0] != "bug"))
        titles = [f"{c.id} {c.title}" for c in ordered[:max_titles]]
        if len(ordered) > max_titles:
            titles.append(f"... {len(ordered) - max_titles} more")
        return {"file": str(self.path), "counts": self.counts_line(), "proposed_by_tag": by_tag,
                "proposed": titles}

    def compile(self) -> str:
        approved = [c for c in self.cases if c.status == "approved"]
        if not approved:
            raise PlanError("no approved cases; approve some first")
        out = [f'"""Generated from test plan {self.name!r} ({self.path.name}). Do not edit by hand:',
               "edit the plan and rebuild with `testharness build`.", "",
               f"Goal: {self.goal}" if self.goal else "", '"""', "",
               "import pytest", "", f"APP = {self.app!r}", "", "",
               "@pytest.fixture(autouse=True)",
               "def restore_device(device):",
               '    """Every case leaves the device usable: network on, no Doze, no background limits."""',
               "    yield",
               "    device.reset_conditions(packages=(APP,) if APP else ())", ""]
        for c in approved:
            fn = re.sub(r"\W+", "_", f"{c.id}_{c.title}".lower()).strip("_")[:80]
            out += ["", f"def test_{fn}(device):", f"    {f'{c.title}. Expected: {c.expected}'!r}"]  # docstring, safely quoted
            for step in c.steps:
                for stmt in step.split("; "):
                    out.append(f"    {stmt.strip()}")
        return "\n".join(out) + "\n"


def plan_path(workspace: Path, name: str) -> Path:
    if name.endswith((".yaml", ".yml")) or "/" in name:
        return Path(name).resolve()
    return workspace / "plans" / f"{re.sub(r'[^a-zA-Z0-9_-]+', '_', name)}.yaml"


_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+::\S+)", re.M)


def build(plan: Plan, workspace: Path, run: bool = True, python: str = sys.executable,
          junit: Path | None = None, reruns: int = 0) -> tuple[Path, int, str]:
    """Compile approved cases to tests/test_<plan>.py and run them. Returns (file, exit code, output).
    With `reruns`, failed tests are run again; a test that then passes is reported as flaky and
    does not fail the build. `junit` writes a JUnit XML report of the first run for CI."""
    from .servers.android import install_test_support
    install_test_support(workspace)   # the generated steps need the current droid.py, not a stale copy
    stem = re.sub(r"\W+", "_", plan.name)            # outside the f-string: Python 3.11 has no backslashes there
    test_file = workspace / "tests" / f"test_{stem}.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(plan.compile())
    if not run:
        return test_file, 0, ""
    started = time.time()
    cmd = [python, "-m", "pytest", "-v", "-p", "no:cacheprovider", "--color=no", "-rfE"]
    proc = subprocess.run(cmd + ([f"--junitxml={junit}"] if junit else []) + [str(test_file.relative_to(workspace))],
                          cwd=workspace, capture_output=True, text=True)
    output, code = proc.stdout + proc.stderr, proc.returncode
    failed = sorted(set(_FAILED.findall(output)))
    flaky: list[str] = []
    for attempt in range(reruns):
        if not failed:
            break
        again = subprocess.run(cmd + failed, cwd=workspace, capture_output=True, text=True)
        still = set(_FAILED.findall(again.stdout + again.stderr))
        flaky += [t for t in failed if t not in still]
        failed = sorted(still)
        output += f"\n--- re-run {attempt + 1} of {len(failed) + len(flaky)} failed test(s) ---\n" + again.stdout[-3000:]
    if reruns and code != 0 and not failed:
        code = 0                               # every failure passed on re-run: flaky, not broken
    if flaky:
        output += "\nFLAKY (failed, then passed on re-run): " + ", ".join(t.split("::")[-1] for t in flaky)
    if failed:
        output += "\nFAILED CONSISTENTLY: " + ", ".join(t.split("::")[-1] for t in failed)
    return test_file, code, output + f"\n(ran in {time.time() - started:.1f}s)"
