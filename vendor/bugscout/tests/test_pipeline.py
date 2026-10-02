import os

import pytest

from bugscout.actions import Action
from bugscout.cli import run_pipeline, score
from bugscout.config import Config
from bugscout.fake_device import PACKAGE, FakeDevice
from bugscout.policy import LLMPolicy
from bugscout.ui import parse_screen


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    out = tmp_path_factory.mktemp("run")
    device = FakeDevice()
    cfg = Config(package=PACKAGE, out_dir=str(out), max_steps=120, settle_s=0, record_video=False)
    findings, result, report = run_pipeline(device, cfg, sleep=lambda _s: None, quiet=True)
    return device, findings, result, report


def by_status(findings, status):
    return {f.rule: f for f in findings if f.status == status}


def test_planted_bugs_are_confirmed_with_minimal_steps(run):
    _, findings, _, _ = run
    ok = by_status(findings, "confirmed")
    assert {"crash", "anr", "blank_screen", "placeholder_text", "unlabeled_control", "small_touch_target"} <= set(ok)
    assert "NullPointerException" in ok["crash"].title
    # the explorer typed into two fields first; the judge found they are not needed
    assert [a.describe() for a in ok["crash"].repro] == ['Tap "Profile"', 'Tap "Save"']
    assert [a.describe() for a in ok["placeholder_text"].repro] == ['Tap "Settings"', 'Tap "About"']
    assert ok["unlabeled_control"].repro == []


def test_flaky_crash_is_not_reported_as_a_bug(run):
    _, findings, _, _ = run
    flaky = [f for f in findings if "ConcurrentModification" in f.title]
    assert len(flaky) == 1 and flaky[0].status == "unconfirmed"


def test_guardrail_never_touches_delete_account(run):
    device, _, result, _ = run
    assert device.danger_tapped is False
    assert any("Delete account" in s for s in result.skipped)


def test_whole_app_is_mapped_and_report_is_written(run):
    _, _, result, report = run
    assert len(result.graph.screens) == 7
    assert result.stop_reason == "nothing left to explore"
    html = open(report, encoding="utf-8").read()
    assert "App crashes with NullPointerException" in html and "Not tested, for safety" in html
    assert os.path.exists(os.path.join(os.path.dirname(report), "findings.json"))


def test_bench_scoring(run):
    _, findings, _, _ = run
    expected = [
        {"name": "profile-save-npe", "rule": "crash", "match": "NullPointerException"},
        {"name": "about-version-null", "rule": "placeholder_text", "match": "Version null"},
        {"name": "checkout-total-wrong", "rule": "visual", "match": "total"},      # not detectable yet
    ]
    s = score(findings, expected)
    assert s["found"] == ["about-version-null", "profile-save-npe"]
    assert s["missed"] == ["checkout-total-wrong"]
    assert s["recall"] == pytest.approx(2 / 3)


class ScriptedLLM:
    def __init__(self, answers):
        self.answers = list(answers)

    def call_tool(self, **_):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_llm_policy_validates_answers_and_falls_back():
    cfg = Config(package=PACKAGE)
    screen = parse_screen("<hierarchy/>", package=PACKAGE, target_package=PACKAGE)
    pending = [Action(kind="type", key="EditText|email|", label="Email"),
               Action(kind="tap", key="Button|go|go", label="Go"), Action(kind="back")]
    policy = LLMPolicy(cfg, ScriptedLLM([{"option": 1, "reason": "x"},
                                         {"option": 0, "text": "me@site.org", "reason": "x"},
                                         {"option": 99, "reason": "x"},
                                         RuntimeError("api down")]))
    assert policy.choose(screen, pending, []).label == "Go"
    typed = policy.choose(screen, pending, [])
    assert typed.kind == "type" and typed.text == "me@site.org"
    assert policy.choose(screen, pending, []).kind == "type"      # out of range -> heuristic
    assert policy.choose(screen, pending, []).kind == "type"      # exception -> heuristic
    assert policy.fallbacks_used == 2
