"""The virtual manual tester: learn the app, decide what to test, run test sessions, report.

    prepare, learn     same as explore: bugscout maps the app and confirms what it found
    charters           the deterministic catalogue plus the local model's feature ideas
    prioritise         with the notebook: new screens, past bugs, past failures first
    sessions           within a time and charter budget (see session.py); failures replayed
    environment, performance, wrap-up   same as explore
    notebook           remembers screens, bugs and charter results for the next run

Writes tester_report.md next to explore's report: a session sheet (charter, technique, result,
notes) and which bugs are new, still open, or no longer reproduced.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from ..explore.oracles import installed
from ..explore.run import ExploreOptions, environment, learn, performance, prepare, wrap_up
from . import charters as ch
from .artemis import Artemis
from .notebook import Notebook
from .session import SessionResult, SessionRunner


@dataclass
class TesterOptions(ExploreOptions):
    minutes: float = 20.0              # time for test sessions (learning and wrap-up are extra)
    max_charters: int = 40
    feature_charters: bool = True      # ask the local model for feature tests (needs the model)
    artemis: bool = True               # let Artemis carry out feature tests when it can run here
    artemis_profile: str = "flash"     # "flash" (fast, ~5 s a step) or "pro" (plans and verifies; slower)


def run_sessions(runner: SessionRunner, charters: list[ch.Charter], deadline: float, max_charters: int,
                 say=print) -> list[SessionResult]:
    """Run sessions in priority order until time or the charter budget runs out, then replay
    every failure (nothing is a bug until it happens twice)."""
    results = []
    for c in charters[:max_charters]:
        if time.time() > deadline:
            say(f"  time is up after {len(results)} session(s)")
            break
        r = runner.run(c)
        say(f"  [{r.status}] {c.title}" + (f": {r.notes}" if r.status != "pass" else ""))
        results.append(r)
    failed = [r for r in results if r.status == "fail"]
    if failed:
        say(f"replaying {len(failed)} failed session(s) from a clean reset")
    for r in failed:
        runner.confirm(r)
    return results


def tester_report(package: str, results: list[SessionResult], changes: dict) -> str:
    counts = {s: sum(1 for r in results if r.status == s) for s in ("pass", "fail", "suspect", "blocked")}
    lines = [f"# Test sessions: {package}", "",
             f"{len(results)} session(s): {counts['pass']} passed, {counts['fail']} failed (confirmed), "
             f"{counts['suspect']} suspect (a person should look), {counts['blocked']} blocked.", "",
             "| Charter | Technique | Result | Notes |", "|---|---|---|---|"]
    for r in results:
        note = (f"{r.finding.id}: " if r.finding else "") + " ".join(r.notes.split())[:160]
        lines.append(f"| {r.charter.title} | {r.charter.technique} | {r.status} | {note.replace('|', '/')} |")
    for heading, key in (("New bugs", "new_bugs"), ("Still open", "still_open"),
                         ("Not reproduced any more", "not_reproduced"), ("New screens", "new_screens")):
        lines += ["", f"## {heading}", ""] + ([f"- {t}" for t in changes.get(key, [])] or ["- none"])
    return "\n".join(lines) + "\n"


def artemis_for(opts: TesterOptions, say=print) -> Artemis | None:
    """Artemis for feature tests, or None (then the local model drives them step by step)."""
    if not opts.artemis:
        return None
    artemis = Artemis(serial=opts.serial, traces_dir=opts.out_dir / "artemis", profile=opts.artemis_profile)
    why = artemis.unavailable()
    say(f"feature tests: Artemis ({opts.artemis_profile})" if not why else f"feature tests without Artemis: {why}")
    return None if why else artemis


def test_app(opts: TesterOptions, say=print) -> dict:
    opts.use_model = opts.use_model or opts.feature_charters
    ctx = prepare(opts, say)
    notebook = Notebook.load(Path(opts.workspace or opts.out_dir), opts.package)
    with installed(ctx.spec) as check:
        ctx.check = check
        learn(ctx)
        graph = ctx.result.graph
        charters = ch.deterministic(graph, ctx.cfg, opts.credentials or {})
        if opts.feature_charters and ctx.llm is not None:
            features = ch.from_model(graph, ctx.llm)
            say(f"local model proposed {len(features)} feature test(s)" if features else
                "no feature tests from the local model (not available here?): deterministic techniques only")
            charters += features
        if any(c.technique == "feature" for c in charters):
            ctx.artemis = artemis_for(opts, say)
        charters = ch.prioritise(charters, graph, notebook)
        say(f"test sessions: {len(charters)} charter(s), up to {opts.max_charters} in {opts.minutes:g} min")
        runner = SessionRunner(ctx, {f.signature for f in ctx.findings})
        results = run_sessions(runner, charters, time.time() + opts.minutes * 60, opts.max_charters, say)
        ctx.findings += runner.findings
        ctx.log += runner.log
        environment(ctx)
        performance(ctx)

        titles = [ch._name(graph, sig) for sig in graph.screens]
        bugs = [(f.signature, f.title, f.severity, ch._name(graph, f.screen_sig))
                for f in ctx.findings if f.status == "confirmed"]
        changes = notebook.record(titles, results, bugs, {"sessions": len(results),
                                                          "confirmed": len(runner.findings)})
        ctx.extra_cases += [case for r in results if (case := runner.case(r)) is not None]
        report = opts.out_dir / "tester_report.md"
        report.write_text(tester_report(opts.package, results, changes))
        ctx.extra_summary["tester"] = {
            "sessions": len(results),
            "results": {s: sum(1 for r in results if r.status == s) for s in ("pass", "fail", "suspect", "blocked")},
            "confirmed_bugs": [f.id for f in runner.findings],
            "suspects": [r.charter.title for r in results if r.status == "suspect"],
            "report": str(report), "notebook": str(notebook.path), **changes,
        }
        return wrap_up(ctx)
