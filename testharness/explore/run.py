"""The exploration pipeline, as reusable stages.

    prepare   device, bugscout session and config, action picker, local models
    learn     bugscout's Explorer maps the app and runs its oracles; its Judge reproduces each
              finding from a clean install (nothing is a bug until seen twice)
    environment  scenario passes over the map: process death, rotation, offline, dark mode,
              large font, permissions denied (see scenarios.py)
    performance  cold start, scrolling jank and memory, each measured twice (see perf.py)
    wrap_up   bugscout's report.html, graph.json, coverage.json, manual_checklist.md, summary.json,
              and proposed cases in a test plan

`explore()` runs them in that order. The virtual tester (testharness/tester) runs learn, then its
own test sessions, then the same environment, performance and wrap-up stages. Throughout, bugscout's
screen oracle is extended with layout checks and the app spec's forbidden text (see oracles.py).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from bugscout.config import Config
from bugscout.explorer import Explorer, Finding
from bugscout.judge import Judge
from bugscout.policy import HeuristicPolicy, LLMPolicy
from bugscout.report import write_report
from bugscout.session import Session

from ..plans import Plan, PlanError, plan_path
from . import coverage as cov
from . import perf
from .device import DroidDevice
from .oracles import installed
from .plan_export import export
from .scenarios import PASSES, ScenarioRunner
from .spec import AppSpec


@dataclass
class ExploreOptions:
    package: str
    out_dir: Path
    steps: int = 150
    policy: str = "heuristic"          # "heuristic", "local" (model picks every action) or "hybrid"
    scenarios: tuple[str, ...] = PASSES
    plan: str = ""                     # plan name to export into ("" = no export)
    workspace: Path | None = None
    apk: str = ""
    serial: str | None = None
    settle_s: float = 0.8              # fast screen reads let this be shorter than bugscout's 1.2 s
    sandbox: bool = False
    credentials: dict | None = None
    visual: bool = False
    record_video: bool = False         # screen recording costs CPU and heat; off by default
    max_scenario_screens: int = 8
    spec: AppSpec | None = None
    performance: bool = True
    use_model: bool = False            # load the local model even if the action picker does not need it
    llm: str = os.environ.get("TESTHARNESS_LLM", "local")   # "local" (mlx + vision server) or "claude" (the CLI)


@dataclass
class RunContext:
    opts: ExploreOptions
    cfg: Config
    device: DroidDevice
    session: Session
    density: int
    policy: object
    llm: object | None
    spec: AppSpec
    say: object
    started: float
    check: object = None                               # combined screen oracle, set while installed
    result: object = None                              # bugscout ExplorationResult
    findings: list[Finding] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    passed: list = field(default_factory=list)          # (pass name, screen, path) that passed
    perf_metrics: dict | None = None
    extra_cases: list[tuple[str, list[str], str, list[str]]] = field(default_factory=list)  # (title, steps, expected, tags)
    extra_summary: dict = field(default_factory=dict)


def prepare(opts: ExploreOptions, say=print) -> RunContext:
    opts.out_dir.mkdir(parents=True, exist_ok=True)
    spec = opts.spec or AppSpec()
    opts.credentials = {**spec.credentials, **(opts.credentials or {})}
    cfg = Config(package=opts.package, out_dir=str(opts.out_dir), max_steps=opts.steps,
                 settle_s=opts.settle_s, policy="llm" if opts.policy == "local" else "heuristic",
                 sandbox=opts.sandbox, credentials=opts.credentials or {}, visual_oracle=opts.visual,
                 record_video=opts.record_video, cheap_model="local-coder", strong_model="local-vision")
    device = DroidDevice(opts.serial)
    if opts.apk:
        say(f"installing {opts.apk}")
        device.install(opts.apk)
    llm = None
    if opts.policy in ("local", "hybrid") or opts.visual or opts.use_model:
        if opts.llm == "claude":
            from ..backends.claude_cli import ClaudeLLM
            llm = ClaudeLLM(os.environ.get("TESTHARNESS_CLAUDE_MODEL", "haiku"))
        else:
            from .llm import LocalLLM
            llm = LocalLLM()
    if opts.policy == "local":
        policy = LLMPolicy(cfg, llm)
    elif opts.policy == "hybrid":
        from .policy import HybridPolicy
        policy = HybridPolicy(cfg, llm)
    else:
        policy = HeuristicPolicy(cfg)
    return RunContext(opts=opts, cfg=cfg, device=device, session=Session(device, cfg, str(opts.out_dir)),
                      density=device.density(), policy=policy, llm=llm, spec=spec, say=say, started=time.time())


def learn(ctx: RunContext) -> None:
    say = ctx.say
    say(f"exploring {ctx.opts.package}: up to {ctx.opts.steps} actions, policy {ctx.opts.policy}")
    ctx.result = Explorer(ctx.session, ctx.policy, ctx.cfg, llm=ctx.llm, density=ctx.density).run()
    say(f"  {len(ctx.result.graph.screens)} screens, {ctx.result.steps} actions, {len(ctx.result.findings)} "
        f"candidate finding(s); stopped: {ctx.result.stop_reason}")
    say("reproducing findings from a clean install")
    judge = Judge(ctx.session, ctx.result.graph, ctx.cfg, llm=ctx.llm, density=ctx.density)
    ctx.findings = judge.verify_all(ctx.result.findings)
    ctx.log += judge.log


def environment(ctx: RunContext) -> None:
    if not ctx.opts.scenarios:
        return
    ctx.say(f"environment passes: {', '.join(ctx.opts.scenarios)}")
    known = {f.signature for f in ctx.result.findings}      # problems already there in normal conditions
    runner = ScenarioRunner(ctx.session, ctx.result.graph, ctx.device, ctx.cfg, ctx.density,
                            max_screens=ctx.opts.max_scenario_screens, check=ctx.check, known_signatures=known)
    try:
        ctx.findings += runner.run(tuple(ctx.opts.scenarios))
    finally:
        ctx.device.droid.reset_conditions()
    ctx.log += runner.log
    ctx.passed += runner.passed


def performance(ctx: RunContext) -> None:
    if not ctx.opts.performance:
        return
    ctx.say("performance: cold start, scrolling, memory (measured twice)")
    found, ctx.perf_metrics = perf.run(ctx.device, ctx.opts.package, ctx.device.info().get("model", "this device"))
    ctx.findings += found
    m = ctx.perf_metrics["first"]
    ctx.log.append(f"performance: cold start median {m['cold_start_median_ms']:.0f} ms, jank "
                   f"{m['frames']['janky_pct']}% of {m['frames']['frames']} frames, memory {m['memory_mb']} MB: "
                   f"{len(found)} finding(s)")


def wrap_up(ctx: RunContext) -> dict:
    opts, say, result = ctx.opts, ctx.say, ctx.result
    for line in ctx.log:
        say("  " + line)
    report = write_report(result, ctx.findings, ctx.cfg, str(opts.out_dir), ctx.device.info(),
                          usage=getattr(ctx.llm, "usage", None), judge_log=ctx.log)
    (opts.out_dir / "graph.json").write_text(json.dumps(result.graph.to_json(), indent=1))
    coverage = cov.report(opts.package, result.graph, cov.declared_activities(opts.serial, opts.package),
                          result.skipped, ctx.findings, ctx.spec, ctx.perf_metrics)
    (opts.out_dir / "coverage.json").write_text(json.dumps(coverage, indent=1, default=str))
    checklist = opts.out_dir / "manual_checklist.md"
    checklist.write_text(cov.checklist_markdown(opts.package, coverage))

    exported: list[str] = []
    plan_file = None
    if opts.plan and opts.workspace:
        plan_file = plan_path(opts.workspace, opts.plan)
        plan = Plan.open_or_create(plan_file, name=opts.plan, app=opts.package,
                                   goal=f"Regression suite and bug repros from testing {opts.package}")
        exported = export(plan, opts.package, result.graph, ctx.findings, passed=ctx.passed)
        existing = {c.title for c in plan.cases}
        extra = [(f.title, list(f.steps), f.expected, ["spec"]) for f in ctx.spec.flows] + ctx.extra_cases
        for title, steps, expected, tags in extra:      # spec flows, and test-session results
            if title in existing:
                continue
            try:
                exported.append(plan.add_case(title, steps, expected, tags).id)
                existing.add(title)
            except PlanError as e:
                say(f"  case '{title}' skipped: {e}")
        plan.save()

    confirmed = [f for f in ctx.findings if f.status == "confirmed"]
    choices = {"model": getattr(ctx.policy, "model_choices", None),
               "heuristic": getattr(ctx.policy, "heuristic_choices", None),
               "model_fallbacks": getattr(ctx.policy, "fallbacks_used", None)}
    summary = {
        "package": opts.package, "policy": opts.policy, "steps": result.steps,
        "screens": len(result.graph.screens), "stop_reason": result.stop_reason,
        "confirmed_bugs": [{"id": f.id, "severity": f.severity, "title": f.title} for f in confirmed],
        "unconfirmed": len(ctx.findings) - len(confirmed), "skipped_for_safety": len(result.skipped),
        "report": str(report), "plan": str(plan_file) if plan_file else None, "proposed_cases": exported,
        "screen_reads": {"helper": ctx.device.helper_reads, "uiautomator": ctx.device.fallback_reads},
        "llm": vars(ctx.llm.usage) if ctx.llm else None, "choices": choices,
        "llm_cost_usd": round(getattr(ctx.llm, "cost_usd", 0.0), 4) or None,   # Claude calls; local ones are free
        "coverage": {k: coverage[k] for k in ("declared_activities", "reached_activities", "activity_coverage_pct")},
        "manual_checklist": str(checklist), "performance": ctx.perf_metrics,
        "seconds": round(time.time() - ctx.started), **ctx.extra_summary,
    }
    (opts.out_dir / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    say(f"done in {summary['seconds']} s: {len(confirmed)} confirmed bug(s), {len(exported)} proposed case(s). "
        f"report: {report}; still needs a person: {checklist}")
    return summary


def explore(opts: ExploreOptions, say=print) -> dict:
    ctx = prepare(opts, say)
    with installed(ctx.spec) as check:
        ctx.check = check
        learn(ctx)
        environment(ctx)
        performance(ctx)
        return wrap_up(ctx)
