"""Command line entry point.

  testharness tools                    list every tool the configured MCP servers expose
  testharness call SERVER__TOOL JSON   call one tool by hand (good for checking a new server)
  testharness run "TASK"               run the testing agent on a task
  testharness test-app PACKAGE         virtual manual tester: test sessions over the app's map
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from .config import ConfigError, load_config
from .mcp_hub import McpHub, ServerConnectError

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def _preview(text: str, limit: int = 600) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… ({len(text) - limit} more characters)"


class ConsolePrinter:
    def __call__(self, event: str, **data) -> None:
        if event == "step":
            print(_c("1", f"\n── step {data['step']} ──"), flush=True)
        elif event == "text":
            print(_c("2", data["text"]), end="", flush=True)
        elif event == "model_done":
            g = data["gen"]
            print(_c("2", f"\n[{g.generated_tokens} tokens in {g.seconds:.1f}s; "
                          f"prompt {g.total_prompt_tokens} tokens, {g.prompt_tokens} new]"), flush=True)
        elif event == "tool_call":
            print(_c("36", f"→ {data['name']}({json.dumps(data['arguments'])[:300]})"), flush=True)
        elif event == "tool_result":
            color = "31" if data["is_error"] else "32"
            print(_c(color, _preview(data["text"])), flush=True)


def _new_run_dir(runs_dir: Path) -> Path:
    path = runs_dir / datetime.now().strftime("%Y%m%d-%H%M%S")
    path.mkdir(parents=True, exist_ok=True)
    return path


async def cmd_tools(cfg, errlog) -> int:
    async with McpHub(cfg.servers, errlog) as hub:
        for server in cfg.servers:
            tools = [t for t in hub.tools.values() if t.server == server.name]
            print(_c("1", f"\n[{server.name}] {len(tools)} tools"))
            if server.name in hub.instructions:
                print(_c("2", f"instructions: {_preview(hub.instructions[server.name], 300)}"))
            for t in tools:
                print(_c("36", f"  {t.qualified_name}"))
                if t.description:
                    print(f"      {t.description.strip().splitlines()[0][:150]}")
                props = (t.input_schema or {}).get("properties", {})
                required = set((t.input_schema or {}).get("required", []))
                if props:
                    args = ", ".join(f"{k}{'' if k in required else '?'}: {v.get('type', 'any')}" for k, v in props.items())
                    print(_c("2", f"      args: {args}"))
    return 0


async def cmd_call(cfg, errlog, name: str, arguments: str) -> int:
    try:
        args = json.loads(arguments)
    except json.JSONDecodeError as e:
        print(f"arguments must be a JSON object: {e}", file=sys.stderr)
        return 2
    async with McpHub(cfg.servers, errlog) as hub:
        result = await hub.call(name, args)
    print(_c("31" if result.is_error else "32", result.text))
    return 1 if result.is_error else 0


def check_preflight(cfg) -> list[str]:
    """Problems with required endpoints, so a run fails in a second instead of mid-task. With the
    Claude backend, an endpoint only one server needs (Artemis' vision model) drops that server
    instead: Claude drives the device with the direct tools and needs no local model."""
    import urllib.request
    problems = []
    for p in cfg.preflight:
        try:
            urllib.request.urlopen(p.url, timeout=5).close()
        except Exception as e:  # noqa: BLE001 - any failure means "not ready"
            message = f"{p.url} is not reachable ({e.__class__.__name__}). {p.hint}".strip()
            if cfg.model.backend == "claude" and p.server:
                cfg.servers = [s for s in cfg.servers if s.name != p.server]
                print(_c("2", f"without {p.server}: {message}"), file=sys.stderr)
            else:
                problems.append(message)
    return problems


async def _cmd_run_claude(cfg, task: str, run_dir: Path) -> int:
    """The agent loop on the Claude Code CLI: same servers, prompt and result.json as the local model."""
    from .agent import Transcript
    from .backends.claude_cli import run_task
    transcript = Transcript(run_dir / "transcript.jsonl")
    try:
        result = await run_task(cfg, task, run_dir, transcript)
    finally:
        transcript.close()
    (run_dir / "result.json").write_text(json.dumps({
        "finished": result.finished, "steps": result.steps, "final_text": result.final_text,
        "transcript": str(run_dir / "transcript.jsonl"), "backend": "claude",
        "claude_model": cfg.model.claude_model, "cost_usd": round(result.cost_usd, 4), "usage": vars(result.usage),
    }, indent=1))
    print(_c("1", "\n══ result ══"))
    print(result.final_text)
    print(_c("2", f"\n{result.steps} tool calls · ${result.cost_usd:.3f} · transcript: {run_dir / 'transcript.jsonl'}"))
    return 0 if result.finished else 1


async def cmd_run(cfg, errlog, task: str, run_dir: Path) -> int:
    from .agent import Agent, Transcript
    from .backends import load_backend

    if cfg.model.backend == "claude":
        return await _cmd_run_claude(cfg, task, run_dir)
    async with McpHub(cfg.servers, errlog) as hub:
        print(_c("2", f"connected: {', '.join(s.name for s in cfg.servers)} ({len(hub.tools)} tools)"))
        print(_c("2", f"loading model {cfg.model.id} ({cfg.model.backend}) …"), flush=True)
        started = time.time()
        backend = load_backend(cfg.model)
        print(_c("2", f"model ready in {time.time() - started:.1f}s"))
        transcript = Transcript(run_dir / "transcript.jsonl")
        from .monitor import Recorder
        try:
            with Recorder(run_dir / "usage.jsonl"):  # CPU/GPU samples for the cost dashboard
                result = await Agent(backend, hub, cfg.agent, transcript, ConsolePrinter()).run(task)
        finally:
            transcript.close()
    (run_dir / "result.json").write_text(json.dumps({
        "finished": result.finished, "steps": result.steps, "final_text": result.final_text,
        "transcript": str(run_dir / "transcript.jsonl"),
    }, indent=1))
    print(_c("1", "\n══ result ══"))
    print(result.final_text)
    print(_c("2", f"\n{result.steps} steps · transcript: {run_dir / 'transcript.jsonl'}"))
    try:  # keep the cost dashboard current; never fail a run over it
        from .costs import write_dashboard
        print(_c("2", f"costs: {write_dashboard()}"))
    except Exception as e:  # noqa: BLE001
        print(_c("2", f"(cost dashboard not updated: {e})"))
    return 0 if result.finished else 1


def manual_test_report(summary: dict) -> str:
    """What Claude reads when a manual test finishes: counts, one line per bug, file paths. Never file
    contents: the details stay on disk for the person (see CLAUDE.md, "Keep Claude's cost low")."""
    tester = summary.get("tester", {})
    res = tester.get("results", {})
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    bugs = sorted(summary.get("confirmed_bugs", []), key=lambda b: order.get(b["severity"], 4))
    shown = [f"- [{b['severity']}] {b['title'][:100]}" for b in bugs[:8]] + \
        ([f"- {len(bugs) - 8} more in report.html"] if len(bugs) > 8 else [])
    coverage = (summary.get("coverage") or {}).get("activity_coverage_pct")
    lines = [f"RESULT: {'FAIL' if bugs else 'PASS'}",
             f"SESSIONS: {tester.get('sessions', 0)} ({res.get('pass', 0)} passed, {res.get('fail', 0)} confirmed "
             f"failures, {res.get('suspect', 0)} suspect, {res.get('blocked', 0)} blocked)",
             f"CONFIRMED BUGS: {len(bugs)}", *shown,
             f"SUSPECT (a person should look): {len(tester.get('suspects', []))}",
             f"COVERAGE: {coverage}% of activities" if coverage is not None else "COVERAGE: unknown"]
    if summary.get("plan"):
        lines.append(f"PROPOSED CASES: {len(summary.get('proposed_cases', []))} (awaiting the user's approval)")
    files = {"report": summary.get("report"), "tester_report": tester.get("report"),
             "manual_checklist": summary.get("manual_checklist"), "plan": summary.get("plan")}
    lines.append("FILES: " + "; ".join(f"{k} {v}" for k, v in files.items() if v))
    return "\n".join(lines)


def _test_app(args) -> int:
    from .explore.spec import load_spec
    from .monitor import Recorder
    from .tester import loop
    cfg_dir = Path(args.config).resolve().parent
    workspace = Path(args.workspace or os.environ.get("WORKSPACE") or cfg_dir / "tests_out").resolve()
    out = Path(args.run_dir).resolve() if args.run_dir else \
        cfg_dir.parent / "runs" / f"test-app-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    scenarios = () if args.scenarios == "none" else tuple(p.strip() for p in args.scenarios.split(",") if p.strip())
    opts = loop.TesterOptions(
        package=args.package, out_dir=out, steps=args.steps, policy=args.policy, scenarios=scenarios,
        plan=args.plan, workspace=workspace, apk=args.apk, serial=args.serial, sandbox=args.sandbox,
        credentials=json.loads(Path(args.creds).read_text()) if args.creds else None,
        spec=load_spec(args.spec), performance=not args.no_perf, minutes=args.minutes,
        max_charters=args.max_charters, feature_charters=not args.no_feature_charters,
        artemis=not args.no_artemis, artemis_profile=args.artemis_profile, llm=args.llm)
    out.mkdir(parents=True, exist_ok=True)
    try:
        with Recorder(out / "usage.jsonl"):
            summary = loop.test_app(opts)
    except Exception as e:  # noqa: BLE001 - the bridge polls for result.json; say why there is no report
        if args.run_dir:
            (out / "result.json").write_text(json.dumps({"finished": False, "steps": 0,
                                                         "final_text": f"RESULT: BLOCKED\nNOTES: {e}"}))
        raise
    text = manual_test_report(summary)
    if args.run_dir:
        (out / "result.json").write_text(json.dumps({"finished": True, "steps": summary.get("steps", 0),
                                                     "final_text": text}))
    print("\n" + text)
    if summary.get("plan"):
        print(f"\nreview: testharness -w {workspace} cases {args.plan}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="testharness", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.environ.get("TESTHARNESS_CONFIG", "harness.toml"),
                    help="config file (default: ./harness.toml or $TESTHARNESS_CONFIG)")
    ap.add_argument("-w", "--workspace", help="sets $WORKSPACE, which the default config uses as the project root")
    ap.add_argument("--run-dir", help="where to write transcript.jsonl, servers.log and result.json "
                                      "(default: a new timestamped folder under runs/)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tools", help="list tools from all configured MCP servers")
    p_call = sub.add_parser("call", help="call one tool by hand")
    p_call.add_argument("name", help="qualified tool name, e.g. workspace__list_files")
    p_call.add_argument("arguments", nargs="?", default="{}", help="JSON object of arguments")
    p_run = sub.add_parser("run", help="run the testing agent")
    p_run.add_argument("task", nargs="?", help="what to test (or use --task-file)")
    p_run.add_argument("--task-file", help="read the task from a file")
    p_run.add_argument("--max-steps", type=int, help="override [agent].max_steps")
    p_run.add_argument("--model", help="override [model].id (with --backend claude: the Claude model, e.g. haiku)")
    p_run.add_argument("--backend", choices=["mlx", "airllm", "claude"], default=os.environ.get("TESTHARNESS_BACKEND"),
                       help="override [model].backend; claude = the Claude Code CLI runs the agent "
                            "(default: $TESTHARNESS_BACKEND)")
    p_plan = sub.add_parser("plan", help="agent explores the app and proposes test cases for approval")
    p_plan.add_argument("name", help="plan name (saved as <workspace>/plans/<name>.yaml)")
    p_plan.add_argument("goal", help="what to cover, e.g. 'network loss, process death and services'")
    p_plan.add_argument("--app", default="", help="package under test")
    p_plan.add_argument("--max-steps", type=int, help="override [agent].max_steps")
    p_plan.add_argument("--backend", choices=["mlx", "airllm", "claude"], default=os.environ.get("TESTHARNESS_BACKEND"),
                        help="override [model].backend (default: $TESTHARNESS_BACKEND)")
    p_cases = sub.add_parser("cases", help="show a plan's test cases for review")
    p_cases.add_argument("plan")
    p_cases.add_argument("--brief", action="store_true", help="hide the steps")
    p_appr = sub.add_parser("approve", help="approve (or reject) test cases in a plan")
    p_appr.add_argument("plan")
    p_appr.add_argument("--case", action="append", dest="cases", help="case id; repeat for several")
    p_appr.add_argument("--all", action="store_true", help="every case in the plan")
    p_appr.add_argument("--reject", action="store_true", help="reject instead of approve")
    p_build = sub.add_parser("build", help="compile approved cases to pytest and run them (no model)")
    p_build.add_argument("plan")
    p_build.add_argument("--no-run", action="store_true", help="only write the test file")
    p_exp = sub.add_parser("explore", help="explore an app autonomously, find bugs, propose regression cases")
    p_exp.add_argument("package", help="package under test, e.g. com.example.app")
    p_exp.add_argument("--apk", default="", help="install this APK first")
    p_exp.add_argument("--steps", type=int, default=150, help="actions to spend exploring")
    p_exp.add_argument("--policy", choices=["heuristic", "local", "hybrid"], default="heuristic",
                       help="who picks the next untried action: the free heuristic, the local model every "
                            "time, or hybrid (the model only on screens with text fields)")
    p_exp.add_argument("--scenarios", default="process_death,rotation,offline",
                       help="comma list of scenario passes, or 'none'")
    p_exp.add_argument("--plan", default="", help="export screens and bugs into this test plan for approval")
    p_exp.add_argument("--visual", action="store_true", help="local vision model reviews each new screen")
    p_exp.add_argument("--sandbox", action="store_true", help="disposable account: allow buy/delete/send taps")
    p_exp.add_argument("--creds", help="JSON file with a test account (email, username, password ...)")
    p_exp.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"))
    p_exp.add_argument("--llm", choices=["local", "claude"], default=os.environ.get("TESTHARNESS_LLM", "local"),
                        help="who answers the model calls: the local models, or Claude through the claude CLI")
    p_exp.add_argument("--spec", help="app spec YAML: forbidden text, must-reach screens, credentials, flows")
    p_exp.add_argument("--no-perf", action="store_true", help="skip the cold-start / jank / memory pass")
    p_exp.add_argument("--scenario-screens", type=int, default=8, help="screens the scenario passes cover")
    p_test = sub.add_parser("test-app", help="virtual manual tester: learn the app, run test sessions, report")
    p_test.add_argument("package", help="package under test, e.g. com.example.app")
    p_test.add_argument("--apk", default="", help="install this APK first")
    p_test.add_argument("--minutes", type=float, default=20, help="time for test sessions (learning is extra)")
    p_test.add_argument("--max-charters", type=int, default=40, help="most test sessions to run")
    p_test.add_argument("--no-feature-charters", action="store_true",
                        help="only the deterministic techniques: no local model needed")
    p_test.add_argument("--no-artemis", action="store_true",
                        help="feature tests driven by the local model step by step instead of Artemis")
    p_test.add_argument("--artemis-profile", choices=["flash", "pro"], default="flash",
                        help="Artemis Flash (fast) or Pro (plans and verifies; slower) for feature tests")
    p_test.add_argument("--steps", type=int, default=150, help="actions to spend learning the app")
    p_test.add_argument("--policy", choices=["heuristic", "local", "hybrid"], default="heuristic",
                        help="who picks the next untried action while learning")
    p_test.add_argument("--scenarios", default="process_death,rotation,offline",
                        help="comma list of scenario passes, or 'none'")
    p_test.add_argument("--plan", default="", help="add regression and repro cases to this plan for approval")
    p_test.add_argument("--sandbox", action="store_true", help="disposable account: allow buy/delete/send taps")
    p_test.add_argument("--creds", help="JSON file with a test account (email, username, password ...)")
    p_test.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"))
    p_test.add_argument("--llm", choices=["local", "claude"], default=os.environ.get("TESTHARNESS_LLM", "local"),
                        help="who answers the model calls: the local models, or Claude through the claude CLI")
    p_test.add_argument("--spec", help="app spec YAML: forbidden text, must-reach screens, credentials, flows")
    p_test.add_argument("--no-perf", action="store_true", help="skip the cold-start / jank / memory pass")
    p_ci = sub.add_parser("ci", help="install a build and run a plan's approved tests (JUnit report, flaky re-runs)")
    p_ci.add_argument("plan")
    p_ci.add_argument("--apk", help="install this build first")
    p_ci.add_argument("--junit", help="write a JUnit XML report here")
    p_ci.add_argument("--reruns", type=int, default=1, help="re-run failed tests this many times (flaky detection)")
    p_mon = sub.add_parser("monitor", help="live CPU / GPU / memory view of the test setup")
    p_mon.add_argument("--interval", type=float, default=1.0, help="seconds between refreshes")
    p_dash = sub.add_parser("dashboard", help="write the cost dashboard (runs/dashboard.html) and open it")
    p_dash.add_argument("--watts", type=float, default=35.0, help="assumed power while the GPU is busy")
    p_dash.add_argument("--kwh-price", type=float, default=0.15, help="electricity price per kWh")
    p_dash.add_argument("--compare", default="claude-sonnet-5-5", help="Claude model for the headline API equivalent")
    p_dash.add_argument("--no-open", action="store_true", help="only write the file")
    args = ap.parse_args(argv)

    if args.cmd == "explore":
        from .explore.run import ExploreOptions, explore
        from .monitor import Recorder
        cfg_dir = Path(args.config).resolve().parent
        workspace = Path(args.workspace or os.environ.get("WORKSPACE") or cfg_dir / "tests_out").resolve()
        out = Path(args.run_dir).resolve() if args.run_dir else \
            cfg_dir.parent / "runs" / f"explore-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        scenarios = () if args.scenarios == "none" else tuple(p.strip() for p in args.scenarios.split(",") if p.strip())
        creds = json.loads(Path(args.creds).read_text()) if args.creds else None
        from .explore.spec import load_spec
        opts = ExploreOptions(package=args.package, out_dir=out, steps=args.steps, policy=args.policy,
                              scenarios=scenarios, plan=args.plan, workspace=workspace, apk=args.apk,
                              serial=args.serial, sandbox=args.sandbox, credentials=creds, visual=args.visual,
                              spec=load_spec(args.spec), performance=not args.no_perf,
                              max_scenario_screens=args.scenario_screens, llm=args.llm)
        out.mkdir(parents=True, exist_ok=True)
        with Recorder(out / "usage.jsonl"):
            summary = explore(opts)
        if summary.get("plan"):
            print(f"\nreview: testharness -w {workspace} cases {args.plan}")
        return 0

    if args.cmd == "test-app":
        return _test_app(args)

    if args.cmd == "monitor":
        from .monitor import live
        live(args.interval)
        return 0

    if args.cmd == "dashboard":
        from .costs import PRICES, write_dashboard
        if args.compare not in PRICES:
            ap.error(f"--compare must be one of {', '.join(PRICES)}")
        out = write_dashboard(watts=args.watts, kwh_price=args.kwh_price, compare=args.compare)
        print(out)
        if not args.no_open:
            import subprocess
            subprocess.run(["open", str(out)], check=False)
        return 0

    if args.workspace:
        os.environ["WORKSPACE"] = str(Path(args.workspace).resolve())
    if args.cmd in ("plan", "cases", "approve", "build", "ci"):
        from .plans import Plan, PlanError, build as build_plan, plan_path
        cfg_dir = Path(args.config).resolve().parent
        workspace = Path(os.environ.get("WORKSPACE") or cfg_dir / "tests_out").resolve()
        path = plan_path(workspace, args.plan if args.cmd != "plan" else args.name)
        try:
            if args.cmd == "cases":
                print(Plan.load(path).render(with_steps=not args.brief))
                return 0
            if args.cmd == "approve":
                if not args.all and not args.cases:
                    ap.error("give --all or one or more --case IDs")
                plan = Plan.load(path)
                changed = plan.set_status("rejected" if args.reject else "approved", None if args.all else args.cases)
                plan.save()
                print(f"{'rejected' if args.reject else 'approved'}: {', '.join(changed)}\n")
                print(plan.render(with_steps=False))
                return 0
            if args.cmd == "ci":
                if args.apk:
                    import subprocess
                    serial = os.environ.get("ANDROID_SERIAL")
                    adb = ["adb"] + (["-s", serial] if serial else [])
                    r = subprocess.run(adb + ["install", "-r", "-g", args.apk], capture_output=True, text=True)
                    print(f"install {args.apk}: {(r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout + r.stderr).strip() else r.returncode}")
                    if r.returncode != 0:
                        return 2
                test_file, code, output = build_plan(Plan.load(path), workspace, run=True,
                                                     junit=Path(args.junit).resolve() if args.junit else None,
                                                     reruns=args.reruns)
                tail = [l for l in output.splitlines() if " passed" in l or " failed" in l or l.startswith(("FLAKY", "FAILED CONSISTENTLY", "(ran in"))]
                print(f"{test_file}\n" + "\n".join(tail[-6:]))
                return code
            if args.cmd == "build":
                plan = Plan.load(path)
                test_file, code, output = build_plan(plan, workspace, run=not args.no_run)
                print(f"wrote {test_file}")
                if output:
                    print(output)
                return code
        except PlanError as e:
            print(f"plan error: {e}", file=sys.stderr)
            return 2
        # plan: the android helper server writes proposals to this file (passed via the env)
        os.environ["TESTHARNESS_PLAN"] = str(path)
        Plan.open_or_create(path, name=args.name, app=args.app, goal=args.goal).save()
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    if getattr(args, "backend", None):
        cfg.model.backend = args.backend
    if args.run_dir:
        run_dir = Path(args.run_dir).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = _new_run_dir(cfg.runs_dir)
    with (run_dir / "servers.log").open("a") as errlog:
        try:
            if args.cmd == "tools":
                return asyncio.run(cmd_tools(cfg, errlog))
            if args.cmd == "call":
                return asyncio.run(cmd_call(cfg, errlog, args.name, args.arguments))
            if args.cmd == "plan":
                from .plans import Plan
                planner = cfg.path.parent / "android_planner.md"
                if planner.exists():
                    cfg.agent.system_prompt_file = str(planner)
                if args.max_steps:
                    cfg.agent.max_steps = args.max_steps
                task = (f"Propose test cases for: {args.goal}" + (f"\nApp package: {args.app}" if args.app else "")
                        + f"\nTest plan file: {os.environ['TESTHARNESS_PLAN']}")
                code = asyncio.run(cmd_run(cfg, errlog, task, run_dir))
                print("\n" + Plan.load(Path(os.environ["TESTHARNESS_PLAN"])).render(with_steps=False))
                print(f"\nReview: testharness cases {args.name}   Approve: testharness approve {args.name} --all|--case ID"
                      f"   Build: testharness build {args.name}")
                return code
            task = Path(args.task_file).read_text() if args.task_file else args.task
            if not task:
                ap.error("run needs a TASK argument or --task-file")
            if args.max_steps:
                cfg.agent.max_steps = args.max_steps
            if args.model and cfg.model.backend == "claude":
                cfg.model.claude_model = args.model
            elif args.model:
                cfg.model.id = args.model
            problems = check_preflight(cfg)
            if problems:
                print("not ready:\n  " + "\n  ".join(problems), file=sys.stderr)
                (run_dir / "result.json").write_text(json.dumps({
                    "finished": False, "steps": 0, "transcript": None,
                    "final_text": "RESULT: BLOCKED\nFINDINGS: none\nNOTES: " + " ".join(problems)}))
                return 1
            return asyncio.run(cmd_run(cfg, errlog, task, run_dir))
        except ServerConnectError as e:
            print(f"error: {e}\n(server stderr is in {run_dir / 'servers.log'})", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\ninterrupted", file=sys.stderr)
            return 130


if __name__ == "__main__":
    sys.exit(main())
