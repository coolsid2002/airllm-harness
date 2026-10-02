"""The virtual tester's sessions, against a tiny fake app (no device, no model).

The fake app has a Home screen listing saved items, a "New item" form (Name field, Save button)
and a Settings screen with a switch. Bugs are switched on per test: lose_on_restart, double,
no_feedback, crash_special, unescaped, toggle_reset, toggle_ignored, back_exits. A "flaky_" prefix
makes a bug happen only the first time, which replay must not confirm.
"""

import json
import sys
from collections import Counter
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("bugscout")

from bugscout.actions import Action  # noqa: E402
from bugscout.config import Config  # noqa: E402
from bugscout.oracles import RawFinding  # noqa: E402
from bugscout.ui import Bounds, Element, Screen  # noqa: E402

from testharness.plans import Plan  # noqa: E402
from testharness.tester import charters as ch  # noqa: E402
from testharness.tester import loop  # noqa: E402
from testharness.tester.notebook import Notebook  # noqa: E402
from testharness.tester.session import SessionResult, SessionRunner, parse_step  # noqa: E402

PKG = "com.fake.notes"
ADD = Action(kind="tap", key="Button|add|add", label="Add")
SETTINGS = Action(kind="tap", key="Button|settings|settings", label="Settings")
NAME = Action(kind="type", key="EditText|name|name", label="Name")
SAVE = Action(kind="tap", key="Button|save|save", label="Save")
DARK = Action(kind="tap", key="Switch|dark|dark mode", label="Dark mode")
X = {ADD.key: 100, SETTINGS.key: 200, NAME.key: 300, SAVE.key: 400, DARK.key: 500}   # unique tap points


def _el(idx, cls, key="", text="", label="", editable=False, checked=False, checkable=False, x=0, y=0):
    rid = key.split("|")[1] if key else ""
    x = X.get(key, x)
    return Element(idx=idx, cls=f"android.widget.{cls}", text=text, desc="", res_id=f"{PKG}:id/{rid}" if rid else "",
                   pkg=PKG, bounds=Bounds(x - 40, y + 1000, x + 40, y + 1080), clickable=bool(key) and not editable,
                   checkable=checkable, checked=checked, key=key, label=label or text)


class FakeApp:
    def __init__(self, bugs=()):
        self.bugs, self.counts, self.events = set(bugs), Counter(), []
        self.fresh()

    def fresh(self):
        self.items, self.dark, self.current, self.in_app, self.typed = [], False, "home", True, ""

    def bug(self, name):
        if name in self.bugs:
            return True
        if f"flaky_{name}" in self.bugs and not self.counts[name]:
            self.counts[name] += 1
            return True
        return False

    def screen(self):
        if not self.in_app:
            return Screen(package="com.android.launcher", activity="Launcher", width=1080, height=2400)
        if self.current == "home":
            shown = [t if self.bug("unescaped") else t.replace("<", "&lt;") for t in self.items]
            els = [_el(0, "Button", ADD.key, "Add"), _el(1, "Button", SETTINGS.key, "Settings")] + \
                  [_el(2 + n, "TextView", text=t, x=700, y=100 * n) for n, t in enumerate(shown)]
            title, act = "Home", "Main"
        elif self.current == "form":
            els = [_el(0, "EditText", NAME.key, self.typed, label="Name", editable=True), _el(1, "Button", SAVE.key, "Save")]
            title, act = "New item", "Form"
        else:
            els = [_el(0, "Switch", DARK.key, "", label="Dark mode", checkable=True, checked=self.dark)]
            title, act = "Settings", "Settings"
        els.append(_el(len(els), "TextView", text=title, x=900))      # the toolbar title
        return Screen(package=PKG, activity=f"{PKG}.{act}", width=1080, height=2400, elements=els,
                      actionable=[e for e in els if e.key], title=title, signature=f"S_{self.current}")

    def tap(self, key):
        if key == ADD.key:
            self.current, self.typed = "form", ""
        elif key == SETTINGS.key:
            self.current = "settings"
        elif key == SAVE.key:
            self.submit()
        elif key == DARK.key and not self.bug("toggle_ignored"):
            self.dark = not self.dark

    def submit(self):
        if self.current != "form" or self.bug("no_feedback"):
            return
        if "<" in self.typed and self.bug("crash_special"):
            self.events.append(RawFinding("crash", "high", "App crashed", "NullPointerException in save()",
                                          "crash|save", "event", uid=f"e{len(self.events)}"))
            self.in_app = False
            return
        if not self.typed.strip():
            return                                          # validation: stay on the form
        self.items += [self.typed] * (2 if self.bug("double") else 1)
        self.current = "home"

    def back(self):
        if self.current == "home" or (self.current == "form" and self.bug("back_exits")):
            self.in_app = False
        else:
            self.current = "home"

    def restart(self):
        if self.bug("lose_on_restart"):
            self.items = []
        if self.bug("toggle_reset"):
            self.dark = False
        self.current, self.in_app = "home", True


class FakeDevice:
    def __init__(self, app):
        self.app = app

    def stop(self, pkg):
        self.app.in_app = False

    def launch(self, pkg):
        if self.app.in_app:                 # already running: just to the front
            return
        self.app.restart()

    def tap(self, x, y):
        for e in self.app.screen().actionable:
            if e.bounds.contains(x, y):
                self.app.tap(e.key)

    def press(self, key):
        if key == "enter":
            self.app.submit()
        elif key == "back":
            self.app.back()


class FakeSession:
    def __init__(self, app):
        self.app, self.device, self.sleep, self.resets = app, FakeDevice(app), lambda s: None, 0

    def reset(self):
        self.resets += 1
        self.app.fresh()

    def observe(self, tag=""):
        return NS(screen=self.app.screen(), png=b"")

    def perform(self, action, screen):
        if action.kind == "back":
            self.app.back()
            return True
        if screen.find(action.key, action.ordinal, action.group, action.row) is None:
            return False
        if action.kind == "type":
            self.app.typed = action.text
        elif action.kind == "tap":
            self.app.tap(action.key)
        return True

    def poll_events(self):
        out, self.app.events = self.app.events, []
        return out

    def ensure_in_app(self):
        if not self.app.in_app:
            self.app.restart()
        return True


def forbidden(screen, cfg, density, seen):
    return [RawFinding("forbidden_text", "high", "Raw markup on screen", t, f"forbidden|{screen.activity}", "screen",
                       elements=[t[:80]])
            for t in (e.text for e in screen.elements) if t.startswith("<b>")]


class FakeGraph:
    def __init__(self):
        info = lambda sig, title, act, n: NS(signature=sig, title=title, activity=f"{PKG}.{act}", first_step=n)
        self.screens = {"S_home": info("S_home", "Home", "Main", 0), "S_form": info("S_form", "New item", "Form", 1),
                        "S_settings": info("S_settings", "Settings", "Settings", 2)}
        self.candidates = {"S_home": {a.id: a for a in (ADD, SETTINGS)}, "S_form": {a.id: a for a in (NAME, SAVE)},
                           "S_settings": {DARK.id: DARK}}
        self.paths = {"S_home": [], "S_form": [ADD], "S_settings": [SETTINGS]}

    def shortest_path(self, sig):
        return list(self.paths[sig]) if sig in self.paths else None


def make(bugs=(), llm=None):
    app = FakeApp(bugs)
    graph = FakeGraph()
    cfg = Config(package=PKG, settle_s=0, record_video=False)
    ctx = NS(session=FakeSession(app), cfg=cfg, opts=NS(package=PKG), result=NS(graph=graph), check=forbidden,
             density=420, llm=llm)
    return SessionRunner(ctx, set()), graph, cfg


def charter(technique, partition=None):
    _, graph, cfg = make()
    for c in ch.deterministic(graph, cfg, {}):
        if c.technique == technique and (partition is None or c.params.get("partition") == partition):
            return c
    raise AssertionError(f"no {technique} charter")


def run(technique, bugs=(), partition=None):
    runner, _, _ = make(bugs)
    return runner, runner.run(charter(technique, partition))


# ── charters ────────────────────────────────────────────────────────────────────────────
def test_charters_from_the_map():
    _, graph, cfg = make()
    cs = ch.deterministic(graph, cfg, {})
    kinds = Counter(c.technique for c in cs)
    assert kinds == {"input_partitions": 5, "persistence": 1, "double_submit": 1, "toggle_state": 1,
                     "back_navigation": 2}
    p = next(c for c in cs if c.technique == "persistence")
    assert p.screen == "S_form" and p.path == [ADD] and p.params["values"] == [p.params["token"]]
    nb = Notebook(path=None)
    ordered = ch.prioritise(cs, graph, nb)
    assert ordered[0].technique == "persistence" and ordered[-1].technique == "back_navigation"


# ── each technique: pass and fail ───────────────────────────────────────────────────────
def test_valid_input_passes_and_no_feedback_fails():
    _, r = run("input_partitions", partition="valid")
    assert r.status == "pass", r.notes
    _, r = run("input_partitions", ["no_feedback"], "valid")
    assert r.status == "fail" and r.outcome.rule == "no_feedback" and r.outcome.severity == "low"


def test_bad_input_crash_and_new_screen_problem():
    _, r = run("input_partitions", partition="special")
    assert r.status == "pass", r.notes
    _, r = run("input_partitions", ["crash_special"], "special")
    assert r.status == "fail" and r.outcome.rule == "crash"
    _, r = run("input_partitions", ["unescaped"], "special")
    assert r.status == "fail" and r.outcome.rule == "forbidden_text"
    _, r = run("input_partitions", partition="empty")       # validation keeps us on the form: fine
    assert r.status == "pass", r.notes


def test_persistence():
    _, r = run("persistence")
    assert r.status == "pass", r.notes
    _, r = run("persistence", ["lose_on_restart"])
    assert r.status == "fail" and r.outcome.rule == "data_lost" and r.outcome.severity == "high"
    _, r = run("persistence", ["no_feedback"])                # never saved: nothing to test
    assert r.status == "blocked"


def test_double_submit():
    _, r = run("double_submit")
    assert r.status == "pass", r.notes
    _, r = run("double_submit", ["double"])
    assert r.status == "fail" and r.outcome.rule == "duplicate_submission" and "2 times" in r.outcome.detail


def test_toggle_state():
    _, r = run("toggle_state")
    assert r.status == "pass", r.notes
    _, r = run("toggle_state", ["toggle_reset"])
    assert r.status == "fail" and r.outcome.rule == "state_lost_on_restart"
    _, r = run("toggle_state", ["toggle_ignored"])
    assert r.status == "fail" and r.outcome.rule == "toggle_ignored"


def test_back_navigation():
    _, r = run("back_navigation")
    assert r.status == "pass", r.notes
    _, r = run("back_navigation", ["back_exits"])
    assert r.status == "fail" and r.outcome.rule == "left_app" and r.outcome.severity == "low"


# ── replay ──────────────────────────────────────────────────────────────────────────────
def test_replay_confirms_a_real_bug_and_its_repro_case():
    runner, r = run("persistence", ["lose_on_restart"])
    runner.confirm(r)
    assert r.confirmed and r.finding.rule == "tester:data_lost" and r.finding.kind == "tester"
    assert r.finding.status == "confirmed" and runner.findings == [r.finding]
    title, steps, expected, tags = runner.case(r)
    assert title.startswith("Bug T01") and tags == ["bug", "persistence"]
    assert f"device.force_stop({PKG!r})" in steps and steps[-1].startswith("device.wait_for(text='Qa")
    plan = Plan(path=None, name="t", app=PKG)
    plan.add_case(title, steps, expected, tags)               # ends with a check: accepted
    assert plan.cases[0].status == "proposed"                  # never approved by the tester


def test_flaky_failure_is_not_confirmed():
    runner, r = run("persistence", ["flaky_lose_on_restart"])
    assert r.status == "fail"
    runner.confirm(r)
    assert not r.confirmed and r.status == "suspect" and "not reproduced" in r.notes and not runner.findings
    assert runner.case(r) is None


def test_passing_sessions_become_regression_cases(tmp_path):
    runner, r = run("toggle_state")
    title, steps, expected, tags = runner.case(r)
    assert tags == ["tester", "toggle_state"] and steps[-1] == "assert device.find(id='dark').checked is True"
    assert f"device.force_stop({PKG!r})" in steps
    runner, r = run("double_submit")
    steps = runner.case(r)[1]
    assert steps[-1].startswith("assert sum(1 for e in device.dump()") and steps.count("device.tap(id='save')") == 2
    plan = Plan.open_or_create(tmp_path / "plans" / "t.yaml", name="t", app=PKG)
    for t in ("toggle_state", "double_submit", "back_navigation", "persistence"):
        runner, r = run(t)
        plan.add_case(*runner.case(r))
    plan.set_status("approved")
    compile(plan.compile(), "generated.py", "exec")


# ── feature sessions with the model ─────────────────────────────────────────────────────
class ScriptedLLM:
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def call_tool(self, model, system, text, tool, max_tokens=1024):
        self.prompts.append(text)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def feature(answers, bugs=()):
    llm = ScriptedLLM(answers)
    runner, graph, _ = make(bugs, llm)
    c = ch.Charter(key="feature|Home|add milk", technique="feature", title="Add an item called Milk",
                   screen="S_home", path=[], goal="Add an item called Milk", expect="Milk is in the list")
    return runner, runner.run(c), llm


GOOD = [{"action": 1, "expect_visible": ["New item"]}, {"action": 1, "text": "Milk"},
        {"action": 2, "expect_visible": ["Milk"]}, {"done": True, "verdict": "pass", "reason": "Milk listed"}]


def test_feature_session_checks_the_models_expectations():
    runner, r, llm = feature(GOOD)
    assert r.status == "pass", r.notes
    assert "1. Tap \"Add\"" in llm.prompts[0] and "Goal: Add an item called Milk" in llm.prompts[0]
    steps = runner.case(r)[1]
    assert "device.type_text('Milk')" in steps and "device.wait_for(text='Milk', contains=True, timeout=10)" in steps
    # The model expected Milk, the app did not save it: suspect, not a bug.
    runner, r, _ = feature(GOOD, bugs=["no_feedback"])
    assert r.status == "suspect" and r.outcome.rule == "expectation_not_met"
    assert runner.confirm(r) is r and not runner.findings     # suspects are not replayed into bugs
    # A deterministic oracle firing during a feature session is a real failure.
    _, r, _ = feature([{"action": 1}, {"action": 1, "text": "<b>x</b>"}, {"action": 2}], bugs=["crash_special"])
    assert r.status == "fail" and r.outcome.rule == "crash"


def test_model_answer_parsing_and_fallback():
    assert parse_step({"action": "2", "text": "a", "expect_visible": "Milk"}, 3) == \
        {"done": False, "action": 2, "text": "a", "expect_visible": ["Milk"], "expect_gone": []}
    assert parse_step({"done": True, "verdict": "FAIL", "reason": "r"}, 3)["verdict"] == "fail"
    for bad in ({"action": 9}, {"action": "x"}, {}, {"done": True}, "text", None):
        assert parse_step(bad, 3) is None
    _, r, _ = feature([{"action": 42}])
    assert r.status == "blocked" and "unusable" in r.notes
    _, r, _ = feature([RuntimeError("model not loaded")])
    assert r.status == "blocked"
    _, r, _ = feature([{"done": True, "verdict": "fail", "reason": "no list"}])
    assert r.status == "suspect" and r.outcome.suspect
    runner, _, _ = make()
    c = ch.Charter(key="f", technique="feature", title="t", screen="S_home", path=[], goal="g")
    assert runner.run(c).status == "blocked"                 # no model at all


def test_feature_charters_from_model():
    _, graph, _ = make()
    llm = ScriptedLLM([{"charters": [{"screen": 2, "goal": "Add Milk", "expect": "Milk listed"},
                                     {"screen": 99, "goal": "x"}, "junk", {"screen": 1, "goal": ""}]}])
    cs = ch.from_model(graph, llm)
    assert [(c.screen, c.goal, c.path) for c in cs] == [("S_form", "Add Milk", [ADD])]
    assert ch.from_model(graph, ScriptedLLM([RuntimeError("down")])) == []


# ── notebook and report ─────────────────────────────────────────────────────────────────
def test_notebook_new_still_open_not_reproduced(tmp_path):
    c = charter("persistence")
    first = Notebook.load(tmp_path, PKG)
    changes = first.record(["Home", "New item"], [SessionResult(c, "fail")],
                           [("b1", "Data lost", "high", "New item"), ("b2", "Overlap", "low", "Home")], {})
    assert changes["new_bugs"] == ["Data lost", "Overlap"] and changes["new_screens"] == []
    again = Notebook.load(tmp_path, PKG)
    assert again.last_result(c.key) == "fail" and again.bugs_on("New item") == 1
    changes = again.record(["Home", "New item", "Settings"], [SessionResult(c, "pass")],
                           [("b1", "Data lost", "high", "New item")], {})
    assert changes == {"new_screens": ["Settings"], "new_bugs": [], "still_open": ["Data lost"],
                       "not_reproduced": ["Overlap"]}
    md = loop.tester_report(PKG, [SessionResult(c, "pass", "3 check(s) passed")], changes)
    assert "| What is saved on New item survives a restart | persistence | pass |" in md
    assert "## Still open\n\n- Data lost" in md and "## Not reproduced any more\n\n- Overlap" in md


def test_run_sessions_respects_budget():
    runner, graph, cfg = make(["double"])
    cs = ch.deterministic(graph, cfg, {})
    results = loop.run_sessions(runner, cs, deadline=float("inf"), max_charters=3, say=lambda *_: None)
    assert len(results) == 3
    assert loop.run_sessions(runner, cs, deadline=0, max_charters=10, say=lambda *_: None) == []
    results = loop.run_sessions(runner, [c for c in cs if c.technique == "double_submit"], float("inf"), 5,
                                say=lambda *_: None)
    assert results[0].confirmed and runner.findings[0].rule == "tester:duplicate_submission"


def test_test_app_chains_the_stages(tmp_path, monkeypatch):
    from testharness.explore.spec import AppSpec
    runner, graph, cfg = make(["lose_on_restart"])
    calls = []

    def prepare(opts, say):
        calls.append(("prepare", opts.use_model))
        return NS(opts=opts, cfg=cfg, session=runner.s, density=420, llm=None, spec=AppSpec(), say=say,
                  check=None, result=None, findings=[], log=[], extra_cases=[], extra_summary={})

    def learn(ctx):
        calls.append("learn")
        ctx.result = NS(graph=graph)

    def wrap_up(ctx):
        calls.append("wrap_up")
        return {"confirmed_bugs": [f.id for f in ctx.findings], "cases": ctx.extra_cases, **ctx.extra_summary}

    monkeypatch.setattr(loop, "prepare", prepare)
    monkeypatch.setattr(loop, "learn", learn)
    monkeypatch.setattr(loop, "environment", lambda ctx: calls.append("environment"))
    monkeypatch.setattr(loop, "performance", lambda ctx: calls.append("performance"))
    monkeypatch.setattr(loop, "wrap_up", wrap_up)
    opts = loop.TesterOptions(package=PKG, out_dir=tmp_path / "run", workspace=tmp_path / "ws", minutes=5)
    opts.out_dir.mkdir()
    summary = loop.test_app(opts, say=lambda *_: None)
    assert calls == [("prepare", True), "learn", "environment", "performance", "wrap_up"]
    t = summary["tester"]
    assert t["sessions"] == 10 and t["confirmed_bugs"] == ["T01"] and summary["confirmed_bugs"] == ["T01"]
    assert any(tags == ["bug", "persistence"] for *_, tags in summary["cases"])
    assert any(tags[0] == "tester" for *_, tags in summary["cases"])
    assert (tmp_path / "run" / "tester_report.md").exists()
    assert (tmp_path / "ws" / "notebook" / f"{PKG}.json").exists()


# ── CLI and bridge ──────────────────────────────────────────────────────────────────────
def test_cli_test_app_args_and_result_json(tmp_path, monkeypatch):
    from contextlib import nullcontext

    from testharness.cli import main
    seen = {}

    def fake_test_app(opts, say=print):
        seen["opts"] = opts
        return {"confirmed_bugs": [{"severity": "high", "title": "Data lost"}], "steps": 7, "plan": "p.yaml",
                "proposed_cases": ["TC1"], "tester": {"sessions": 4, "results": {"pass": 3, "fail": 1},
                                                      "suspects": [], "report": "r.md"}}

    monkeypatch.setattr(loop, "test_app", fake_test_app)
    monkeypatch.setitem(sys.modules, "testharness.monitor", NS(Recorder=lambda path: nullcontext()))  # no psutil
    run_dir = tmp_path / "job"
    code = main(["-c", str(tmp_path / "harness.toml"), "-w", str(tmp_path / "ws"), "--run-dir", str(run_dir),
                 "test-app", PKG, "--minutes", "5", "--max-charters", "3", "--no-feature-charters", "--plan", "smoke",
                 "--scenarios", "none", "--no-perf", "--sandbox", "--steps", "40", "--policy", "hybrid"])
    o = seen["opts"]
    assert code == 0 and o.package == PKG and o.minutes == 5 and o.max_charters == 3 and not o.feature_charters
    assert o.plan == "smoke" and o.scenarios == () and not o.performance and o.sandbox and o.steps == 40
    assert o.policy == "hybrid" and o.workspace == (tmp_path / "ws").resolve() and o.out_dir == run_dir.resolve()
    result = json.loads((run_dir / "result.json").read_text())
    assert result["finished"] and result["steps"] == 7 and "RESULT: FAIL" in result["final_text"]
    assert "Data lost" in result["final_text"] and "not approved" in result["final_text"]


def test_bridge_offers_manual_test(tmp_path):
    import asyncio
    pytest.importorskip("mcp")
    from testharness.servers.claude_bridge import build_server
    server = build_server(tmp_path / "harness.toml", tmp_path, tmp_path / "jobs")
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert "android_manual_test" in tools
    assert set(tools["android_manual_test"].input_schema["properties"]) == {"app_package", "minutes", "plan",
                                                                          "wait_seconds"}


# ── what Claude reads: keep it small ────────────────────────────────────────────────────
def _bridge_with_big_plan(tmp_path, cases=74):
    import asyncio
    import os
    pytest.importorskip("mcp")
    from testharness.plans import plan_path
    from testharness.servers.claude_bridge import build_server
    plan = Plan.open_or_create(plan_path(tmp_path, "big"), name="big", app=PKG)
    steps = [f"device.tap(id='btn_{j}', fallback=(540, 1200))" for j in range(10)] + \
        ["device.wait_for(text='Some screen title', timeout=15)"]
    for i in range(cases):
        plan.add_case(f"Case {i} on Some screen keeps its state", steps, "The same screen is shown",
                      ["bug" if i % 10 == 0 else "tester", "persistence"])
    plan.save()
    job = tmp_path / "jobs" / "j1"
    job.mkdir(parents=True)
    (job / "job.json").write_text(json.dumps({"job_id": "j1", "pid": os.getpid(), "task": "t", "plan": "big",
                                              "workspace": str(tmp_path), "started": 0}))
    (job / "result.json").write_text(json.dumps({"finished": True, "steps": 3, "final_text": "RESULT: PASS"}))
    server = build_server(tmp_path / "harness.toml", tmp_path, tmp_path / "jobs")
    call = lambda name, args: "".join(c.text for c in asyncio.run(server.call_tool(name, args)).content)
    return call


def test_finished_job_returns_a_digest_not_every_step(tmp_path):
    call = _bridge_with_big_plan(tmp_path)
    out = call("android_test_status", {"job_id": "j1", "wait_seconds": 0})
    assert len(out) < 2500, len(out)                         # was ~59k characters (~15k tokens) with steps
    digest = json.loads(out)["plan"]
    assert digest["proposed_by_tag"] == {"bug": 8, "tester": 66} and digest["proposed"][0].startswith("TC1 ")
    assert digest["proposed"][-1] == "... 62 more" and "device.tap" not in out
    one = call("review_plan", {"name": "big", "case_ids": ["TC2"]})
    assert "TC2 " in one and "TC3 " not in one and "device.tap(id='btn_0'" in one
    assert "device.tap" not in call("review_plan", {"name": "big"})
    approved = call("approve_cases", {"name": "big", "case_ids": ["TC1"]})
    assert approved.startswith("approved: TC1") and len(approved) < 200


def test_pytest_summary_keeps_failures_and_totals_only():
    from testharness.servers.claude_bridge import _pytest_summary
    out = "\n".join([f"tests/test_x.py::test_{i} PASSED" for i in range(100)] +
                    [f"FAILED tests/test_x.py::test_{i} - AssertionError" for i in range(30)] + ["30 failed, 70 passed in 9s"])
    s = _pytest_summary(out)
    assert "PASSED" not in s and s.splitlines()[-1] == "30 failed, 70 passed in 9s" and len(s.splitlines()) == 20


def test_cli_final_text_is_capped(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from testharness.cli import main
    bugs = [{"severity": "low", "title": "Small"}] * 20 + [{"severity": "high", "title": "Crash"}]
    monkeypatch.setattr(loop, "test_app", lambda opts, say=print: {
        "confirmed_bugs": bugs, "steps": 1, "tester": {"suspects": [f"s{i}" for i in range(9)]}})
    monkeypatch.setitem(sys.modules, "testharness.monitor", NS(Recorder=lambda path: nullcontext()))
    main(["-c", str(tmp_path / "h.toml"), "--run-dir", str(tmp_path / "r"), "test-app", PKG])
    text = json.loads((tmp_path / "r" / "result.json").read_text())["final_text"]
    assert "FINDINGS: [high] Crash;" in text and "13 more in the report" in text and "4 more" in text
