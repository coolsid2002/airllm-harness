"""MCP server that lets Claude Code delegate testing to the local agent (local LLM + Artemis).

Claude sends one task and gets back a short report; screenshots, UI dumps and retries all stay
inside the local loop, so they cost no Claude tokens. Jobs run as detached processes, so a long
Android run survives Claude Code restarts. Register it with:

    claude mcp add --scope user local-tester -- <venv>/bin/python -m testharness.servers.claude_bridge
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from functools import partial
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

HARNESS_DIR = Path(__file__).resolve().parents[2]
MAX_WAIT = 540  # stay under typical MCP client tool-call timeouts; callers loop on status
MAX_RESULT = 4000  # characters per tool result: Claude pays for every one, on every later turn too


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A finished child of this process stays a zombie until reaped; reap so it reads as dead.
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True  # not our child (job started by an earlier bridge process) and still running


def _progress(job_dir: Path) -> dict:
    """Step count and latest tool call from the job's transcript, without reading it all."""
    transcript = job_dir / "transcript.jsonl"
    step, last = 0, ""
    if transcript.exists():
        for line in transcript.read_text().splitlines()[-40:]:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            step = max(step, ev.get("step") or 0)
            if ev["event"] == "tool":
                last = f"{ev['name']} ({'error' if ev.get('is_error') else 'ok'})"
    return {"step": step, "last_tool": last}


def _fit(out: dict, full: str | dict, limit: int = MAX_RESULT) -> str:
    """JSON for Claude, at most `limit` characters: the longest text field is cut, with a note
    naming the file that has everything (`full`: one path, or {field: path, "*": default})."""
    dump = partial(json.dumps, ensure_ascii=False)          # "·" as itself, not a 6-character escape
    text = dump(out)
    while len(text) > limit:
        key = max((k for k, v in out.items() if isinstance(v, str)), key=lambda k: len(out[k]), default=None)
        if key is None or len(out[key]) < 200:
            break
        keep = max(100, len(out[key]) - (len(text) - limit) - 120)
        where = full.get(key, full.get("*", "")) if isinstance(full, dict) else full
        out[key] = out[key][:keep] + f"\n... cut to fit; full text: {where}"
        text = dump(out)
    return text


def _cap(text: str, full: str, limit: int = MAX_RESULT) -> str:
    return text if len(text) <= limit else text[:limit - 120] + f"\n... cut to fit; full text: {full}"


def _pytest_summary(output: str, limit: int = 20) -> str:
    """Failures and the totals line only: passing tests need no Claude tokens."""
    lines = output.strip().splitlines()
    keep = [ln[:240] for ln in lines if ln.startswith(("FAILED", "ERROR", "E ", "(ran in"))
            or " passed" in ln or " failed" in ln]
    if len(keep) > limit:
        keep = keep[:limit - 2] + [f"... {len(keep) - limit + 1} more lines", keep[-1]]
    return "\n".join(keep) or "\n".join(lines[-10:])


def build_server(config: Path, workspace: Path, jobs_dir: Path) -> MCPServer:
    server = MCPServer("local-tester", instructions=(
        "Delegates mobile app testing to a local agent (local LLM + Android device); the device work "
        "costs no Claude tokens. To test a whole app use android_manual_test; for one specific task "
        "android_test. Start calls and android_test_status wait up to 9 minutes each, so poll rarely and "
        "do nothing else meanwhile. Results are short summaries by design: relay them, do not open the "
        "report files or ask for every case's steps unless the user wants them. Saved tests re-run "
        "with run_saved_tests at no model cost."))

    def job_dir(job_id: str) -> Path:
        d = jobs_dir / job_id
        if not (d / "job.json").exists():
            raise ToolError(f"unknown job_id '{job_id}'")
        return d

    def running_jobs() -> list[str]:
        out = []
        for meta in jobs_dir.glob("*/job.json"):
            job = json.loads(meta.read_text())
            if not (meta.parent / "result.json").exists() and _alive(job["pid"]):
                out.append(job["job_id"])
        return out

    def start_job(cli_args: list[str], task: str, plan: str = "", kind: str = "agent") -> str:
        job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        d = jobs_dir / job_id
        d.mkdir(parents=True)
        cmd = [sys.executable, "-m", "testharness.cli", "-c", str(config), "-w", str(workspace),
               "--run-dir", str(d), *cli_args]
        with (d / "stdout.log").open("w") as log:
            proc = subprocess.Popen(cmd, cwd=HARNESS_DIR, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, start_new_session=True,
                                    env={**os.environ, "NO_COLOR": "1"})
        (d / "job.json").write_text(json.dumps({"job_id": job_id, "pid": proc.pid, "task": task, "plan": plan,
                                                "kind": kind, "workspace": str(workspace), "started": time.time()}))
        return job_id

    def load_plan(name: str):
        from ..plans import Plan, plan_path
        return Plan.load(plan_path(workspace, name))

    def status(job_id: str, wait_seconds: int) -> dict:
        d = job_dir(job_id)
        job = json.loads((d / "job.json").read_text())
        deadline = time.time() + max(0, min(wait_seconds, MAX_WAIT))
        while not (d / "result.json").exists() and _alive(job["pid"]) and time.time() < deadline:
            time.sleep(2)
        if (d / "result.json").exists():
            result = json.loads((d / "result.json").read_text())
            out = {"job_id": job_id, "status": "done", "finished": result["finished"], "steps": result["steps"],
                   "report": result["final_text"], "tests_dir": job["workspace"],
                   "elapsed_seconds": round(time.time() - job["started"])}
            if job.get("kind") == "manual_test":
                out.pop("tests_dir")             # its report already names the plan and files; nothing more
                if job.get("plan"):
                    out["next"] = ("Relay the report. The proposed cases need the user's approval; "
                                   "review_plan(name) lists them, review_plan(name, case_id) shows one case's steps.")
            elif job.get("plan"):
                try:
                    out["plan"] = load_plan(job["plan"]).render_compact()    # no steps: ~10x shorter
                    out["next"] = ("Show the user these cases and ask which to approve. Do not approve on their "
                                   "behalf. review_plan(name, case_id) shows one case's steps.")
                except Exception as e:  # noqa: BLE001
                    out["plan_error"] = str(e)
            return out
        if not _alive(job["pid"]):
            log = (d / "stdout.log").read_text().splitlines() if (d / "stdout.log").exists() else []
            tail = "\n".join(line[:200] for line in log[-12:])            # the traceback's end says why
            return {"job_id": job_id, "status": "crashed", "log_tail": tail, "log": str(d / "stdout.log")}
        return {"job_id": job_id, "status": "running", **_progress(d),
                "elapsed_seconds": round(time.time() - job["started"])}

    def status_json(job_id: str, wait_seconds: int) -> str:
        from ..plans import plan_path
        d = job_dir(job_id)
        plan = json.loads((d / "job.json").read_text()).get("plan")
        full = {"*": str(d / "stdout.log"), **({"plan": str(plan_path(workspace, plan))} if plan else {})}
        return _fit(status(job_id, wait_seconds), full)

    @server.tool()
    def android_test(task: str, app_package: str = "", wait_seconds: int = MAX_WAIT, allow_parallel: bool = False) -> str:
        """Start the local Android testing agent. It explores the app on the connected device via
        Artemis, writes pytest scripts for what it verified, runs them and returns a short report.
        `task`: what to test, in plain language (include test accounts or data it will need).
        Waits up to 9 minutes; if still running, call android_test_status(job_id) until done."""
        busy = running_jobs()
        if busy and not allow_parallel:
            raise ToolError(f"job {busy[0]} is still running on the device; check it with android_test_status "
                            "or stop it with android_test_stop")
        full_task = task + (f"\n\nApp package under test: {app_package}" if app_package else "")
        return status_json(start_job(["run", full_task], full_task), wait_seconds)

    @server.tool()
    def android_plan(name: str, goal: str, app_package: str = "", wait_seconds: int = MAX_WAIT) -> str:
        """Step 1 of plan -> approve -> build. Start the local agent in planning mode: it explores
        the app on the device and proposes test cases (each verified once on the device) into the
        test plan `name`. It writes no scripts. Poll with android_test_status; the finished status
        contains the proposed cases, which the HUMAN must review before anything is approved.
        `goal`: what to cover, e.g. "network loss, process death, force stop, foreground and
        background services"."""
        busy = running_jobs()
        if busy:
            raise ToolError(f"job {busy[0]} is still running on the device")
        args = ["plan", name, goal] + (["--app", app_package] if app_package else [])
        return status_json(start_job(args, goal, plan=name), wait_seconds)

    @server.tool()
    def android_manual_test(app_package: str, minutes: int = 20, plan: str = "", wait_seconds: int = MAX_WAIT) -> str:
        """Start the virtual manual tester on the device: it maps the app, runs test sessions
        (bad input, data surviving a restart, double submits, switches keeping state, back
        navigation, and feature tests the local model proposes and Artemis carries out), replays
        every failure to confirm
        it, then runs the environment and performance passes. `minutes` is the session budget.
        With `plan`, passing sessions and confirmed bugs become PROPOSED cases there for the
        human to review. Poll with android_test_status."""
        busy = running_jobs()
        if busy:
            raise ToolError(f"job {busy[0]} is still running on the device")
        args = ["test-app", app_package, "--minutes", str(minutes)] + (["--plan", plan] if plan else [])
        return status_json(start_job(args, f"manual test of {app_package}", plan=plan, kind="manual_test"),
                           wait_seconds)

    @server.tool()
    def review_plan(name: str, case_id: str = "") -> str:
        """A test plan's cases, one line each (id | status | title | tags). With `case_id`, that one
        case's expected result and steps. (Every case with steps can be tens of thousands of tokens.)"""
        plan = load_plan(name)
        if case_id:
            if not any(c.id == case_id for c in plan.cases):
                raise ToolError(f"no case {case_id!r} in plan {name!r}")
            return _cap(plan.render(ids=[case_id]), str(plan.path))
        return _cap(plan.render_compact(), str(plan.path))

    @server.tool()
    def approve_cases(name: str, case_ids: list[str], reject: bool = False) -> str:
        """Step 2: record the HUMAN's decision on proposed cases. Call this ONLY with case ids the
        user explicitly approved (or rejected) in the conversation, never on your own judgement.
        case_ids=["all"] applies to every case."""
        from ..plans import PlanError
        plan = load_plan(name)
        try:
            changed = plan.set_status("rejected" if reject else "approved",
                                      None if case_ids == ["all"] else case_ids)
        except PlanError as e:
            raise ToolError(str(e)) from e
        plan.save()
        return f"{'rejected' if reject else 'approved'}: {', '.join(changed)}\n{plan.counts_line()}"

    @server.tool()
    def build_plan(name: str, run: bool = True) -> str:
        """Step 3: compile the plan's APPROVED cases into tests/test_<plan>.py (deterministic, no
        model) and run them on the device. Returns the pytest summary."""
        from ..plans import PlanError, build
        try:
            test_file, code, output = build(load_plan(name), workspace, run=run)
        except PlanError as e:
            raise ToolError(str(e)) from e
        return _fit({"test_file": str(test_file), "exit_code": code, "summary": _pytest_summary(output)},
                    f"pytest {test_file}")

    @server.tool()
    def android_test_status(job_id: str, wait_seconds: int = MAX_WAIT) -> str:
        """Status of a job. Waits up to `wait_seconds` (max 540) for it to finish, so each call covers
        several minutes; keep the default. 'done' includes the agent's short report."""
        return status_json(job_id, wait_seconds)

    @server.tool()
    def android_test_stop(job_id: str) -> str:
        """Stop a running job (the local agent; Artemis releases the device when its task ends)."""
        d = job_dir(job_id)
        job = json.loads((d / "job.json").read_text())
        if _alive(job["pid"]):
            os.killpg(job["pid"], signal.SIGTERM)
        return json.dumps({"job_id": job_id, "status": "stopped"})

    @server.tool()
    def run_saved_tests(target: str = "", keyword: str = "", timeout_seconds: int = 900) -> str:
        """Re-run tests the agent saved earlier, with plain pytest: no model, no Artemis.
        `target`: file or test id inside the tests workspace (default: all). Returns a compact summary."""
        cmd = [sys.executable, "-m", "pytest", "-q", "-rfE", "--color=no", "-p", "no:cacheprovider", "--tb=line"]
        if target:
            cmd.append(target)
        if keyword:
            cmd += ["-k", keyword]
        try:
            proc = subprocess.run(cmd, cwd=workspace, capture_output=True, text=True, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            raise ToolError(f"tests did not finish within {timeout_seconds}s")
        return _fit({"exit_code": proc.returncode, "summary": _pytest_summary(proc.stdout + proc.stderr),
                     "tests_dir": str(workspace)}, f"pytest in {workspace}")

    return server


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(HARNESS_DIR / "android" / "android.toml"))
    ap.add_argument("--workspace", default=os.environ.get("WORKSPACE", str(HARNESS_DIR / "android" / "tests_out")),
                    help="where generated tests are written and re-run")
    ap.add_argument("--jobs-dir", default=str(HARNESS_DIR / "runs" / "jobs"))
    args = ap.parse_args()
    workspace = Path(args.workspace).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    jobs_dir = Path(args.jobs_dir).resolve()
    jobs_dir.mkdir(parents=True, exist_ok=True)
    build_server(Path(args.config).resolve(), workspace, jobs_dir).run("stdio")


if __name__ == "__main__":
    main()
