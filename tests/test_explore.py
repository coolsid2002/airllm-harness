"""The exploration exporter, against bugscout's simulated phone (no emulator needed)."""

import pytest

pytest.importorskip("bugscout")

from bugscout.cli import run_pipeline  # noqa: E402
from bugscout.config import Config  # noqa: E402
from bugscout.fake_device import PACKAGE, FakeDevice  # noqa: E402

from testharness.explore.plan_export import action_steps, export  # noqa: E402
from testharness.explore.llm import _parse  # noqa: E402
from testharness.plans import Plan  # noqa: E402


@pytest.fixture(scope="module")
def explored(tmp_path_factory):
    out = tmp_path_factory.mktemp("run")
    cfg = Config(package=PACKAGE, out_dir=str(out), max_steps=120, settle_s=0, record_video=False)
    findings, result, _ = run_pipeline(FakeDevice(), cfg, sleep=lambda _s: None, quiet=True)
    return findings, result


def test_export_proposes_screens_and_bugs_as_valid_tests(explored, tmp_path):
    findings, result = explored
    plan = Plan.open_or_create(tmp_path / "plans" / "fake.yaml", name="fake", app=PACKAGE)
    ids = export(plan, PACKAGE, result.graph, findings)
    titles = [c.title for c in plan.cases]
    assert any(t.startswith("Reach ") for t in titles)
    assert any(t.startswith("Bug ") and "NullPointerException" in t for t in titles)
    assert len(ids) == len(plan.cases) and all(c.status == "proposed" and c.verified() for c in plan.cases)
    crash = next(c for c in plan.cases if "NullPointerException" in c.title)
    assert crash.steps[:4] == [f"device.force_stop('{PACKAGE}')", f"device.clear_data('{PACKAGE}')",
                               f"device.grant_runtime_permissions('{PACKAGE}')", f"device.launch(package='{PACKAGE}')"]
    assert any("Profile" in s or "profile" in s for s in crash.steps)
    plan.set_status("approved")
    compile(plan.compile(), "generated.py", "exec")   # every exported step is valid Python


def test_action_steps_prefer_ids_and_keep_coordinate_fallback():
    from bugscout.actions import Action
    tap = Action(kind="tap", key="Button|btn_save|save", label="Save", x=10, y=20)
    assert action_steps(tap) == ["device.tap(id='btn_save', fallback=(10, 20))"]
    typed = Action(kind="type", key="EditText||email", label="Email", text="a@b.c", x=1, y=2)
    assert action_steps(typed) == ["device.tap(text='Email', fallback=(1, 2))", "device.type_text('a@b.c')",
                                   "device.hide_keyboard()"]
    assert action_steps(Action(kind="back")) == ["device.press('back')"]


def test_local_llm_answer_parsing():
    assert _parse('Sure: {"option": 2, "reason": "opens settings"} done') == {"option": 2, "reason": "opens settings"}
    assert _parse("no json here") == {}


def test_same_screen_tolerates_dynamic_content():
    from types import SimpleNamespace as NS
    from testharness.explore.scenarios import same_screen
    el = lambda k: NS(key=k)
    base = NS(activity="A", title="Clock", actionable=[el("b1"), el("b2"), el("b3")])
    ticked = NS(activity="A", title="Clock", actionable=[el("b1"), el("b2"), el("b3"), el("badge")])
    untitled = NS(activity="A", title="", actionable=[el("b1"), el("b2"), el("b3"), el("x")])
    other = NS(activity="B", title="Clock", actionable=[el("b1")])
    assert same_screen(base, ticked) and same_screen(base, untitled) and not same_screen(base, other)


def test_titles_with_digits_are_not_asserted():
    from testharness.explore.plan_export import _stable
    assert _stable("Bedtime") and not _stable("4:37 PM") and not _stable("")


def test_hybrid_uses_model_only_on_forms():
    from types import SimpleNamespace as NS
    from bugscout.actions import Action
    from bugscout.config import Config
    from testharness.explore.policy import HybridPolicy

    class FakeLLM:
        calls = 0

        def call_tool(self, **kw):
            FakeLLM.calls += 1
            return {"option": 1, "text": "Alex", "reason": "fill the name"}

    policy = HybridPolicy(Config(package="x"), FakeLLM())
    plain = NS(actionable=[NS(editable=False)], title="Home", activity="A", package="x", elements=[])
    form = NS(actionable=[NS(editable=True), NS(editable=False)], title="New contact", activity="B", package="x", elements=[])
    taps = [Action(kind="tap", key="Button|a|One", label="One"), Action(kind="tap", key="Button|b|Two", label="Two")]
    fields = [Action(kind="type", key="EditText|name|Name", label="Name"), Action(kind="tap", key="Button|save|Save", label="Save")]
    policy.choose(plain, taps, [])
    assert FakeLLM.calls == 0 and policy.heuristic_choices == 1
    import bugscout.policy as bp
    bp.describe = lambda screen: "screen"           # the fake screen has no real elements to describe
    chosen = policy.choose(form, fields, [])
    assert FakeLLM.calls == 1 and policy.model_choices == 1 and chosen.label == "Save"


def test_layout_and_spec_oracles_on_fake_screens(explored):
    from bugscout.ui import parse_screen
    from testharness.explore.oracles import layout_findings, spec_findings
    from testharness.explore.spec import AppSpec
    xml = ('<hierarchy><node class="android.widget.FrameLayout" package="p" bounds="[0,0][1080,2400]">'
           '<node class="android.widget.Button" text="Save" clickable="true" package="p" bounds="[0,0][300,150]"/>'
           '<node class="android.widget.Button" text="Cancel" clickable="true" package="p" bounds="[100,0][400,150]"/>'
           '<node class="android.widget.TextView" text="Total: null" package="p" bounds="[0,300][800,400]"/>'
           '</node></hierarchy>')
    screen = parse_screen(xml, package="p", activity="A", target_package="p", screen_size=(1080, 2400))
    rules = {r.rule for r in layout_findings(screen, "p")}
    assert "overlapping_controls" in rules
    hits = spec_findings(screen, "p", AppSpec(forbidden_text=[r"\bnull\b"]))
    assert hits and hits[0].rule == "forbidden_text" and "Total: null" in hits[0].detail


def test_spec_loading(tmp_path):
    from testharness.explore.spec import load_spec
    f = tmp_path / "spec.yaml"
    f.write_text("forbidden_text: ['NaN']\nmust_reach: [Settings]\nflows:\n  - title: T\n    steps: [\"device.wait_for(text='x')\"]\n")
    spec = load_spec(f)
    assert spec.must_reach == ["Settings"] and spec.flows[0].title == "T" and spec.forbidden_hits(["NaN %"])


def test_checklist_lists_what_automation_could_not_do():
    from testharness.explore.coverage import checklist_markdown
    md = checklist_markdown("p", {"activity_coverage_pct": 50, "reached_activities": 1, "declared_activities": 2,
                                  "screens": 3, "unreached_activities": ["p.Secret"], "must_reach_missing": ["Pay"],
                                  "skipped_for_safety": ['Tap "Buy" on "Shop"'], "screens_without_controls": [],
                                  "unconfirmed_findings": []})
    assert "- [ ] Secret" in md and "- [ ] Pay" in md and "Buy" in md and "Always a person's call" in md
