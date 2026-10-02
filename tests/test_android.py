import importlib.util
import json
from pathlib import Path

from testharness.android.droid import Device, is_interesting, parse_hierarchy

HARNESS = Path(__file__).parents[1]

XML = """UI hierchary dumped to: /dev/tty<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0"><node index="0" text="" resource-id="" class="android.widget.FrameLayout"
 package="com.example" content-desc="" clickable="false" enabled="true" focused="false" checked="false"
 bounds="[0,0][1080,2400]"><node index="1" text="Sign in" resource-id="com.example:id/login"
 class="android.widget.Button" package="com.example" content-desc="" clickable="true" enabled="true"
 focused="false" checked="false" bounds="[100,1400][980,1580]" /><node index="2" text="" resource-id=""
 class="android.widget.ImageView" package="com.example" content-desc="Profile" clickable="false"
 enabled="false" focused="false" checked="false" bounds="[0,0][120,120]" /></node></hierarchy>"""


def test_parse_hierarchy_and_compact():
    elements = parse_hierarchy(XML)
    assert len(elements) == 3
    login = elements[1]
    assert login.center == (540, 1490)
    assert login.compact() == 'text="Sign in" id=com.example:id/login Button @(540,1490) [click]'
    assert elements[2].compact() == 'desc="Profile" ImageView @(60,60) [disabled]'
    assert [e.label() for e in elements if is_interesting(e)] == ["Sign in", "Profile"]


def test_matching_by_short_id_text_and_contains():
    login = parse_hierarchy(XML)[1]
    assert Device._matches(login, None, "login", None, False)
    assert Device._matches(login, "Sign in", "com.example:id/login", None, False)
    assert Device._matches(login, "sign", None, None, True)
    assert not Device._matches(login, "Sign", None, None, False)


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen", HARNESS / "android" / "make_artemis_config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_artemis_config_has_no_cloud_models():
    gen = _load_generator()
    factory = gen.load_jsonc("""{
      // comment with "quotes" and a url http://x
      "default": {"provider": "google", "model": "gemini-3.8-flash"},
      "nodes": {"object_detector": {"model": "gemini-robotics-er"}},
      "agent": {"flash": {"step_summarizer": {"enabled": true, "model": "gemini-lite"}},
                "memory": {"transcript": {"enabled": true}, "chunking": {"model": "gemini-3.8-flash",}},
                "url": "http://keep//this"},
    }""")
    cfg = gen.build(factory, "local/vlm")
    text = json.dumps(cfg)
    assert "gemini" not in text and "google" not in text
    assert cfg["validator_pixel_safety_net"]["provider"] == "custom"
    assert cfg["utils"]["object_detector"]["fallback"]["model"] == "local/vlm"
    assert cfg["agent"]["flash"]["step_summarizer"]["enabled"] is False
    assert cfg["agent"]["memory"]["transcript"]["enabled"] is False
    assert cfg["agent"]["url"] == "http://keep//this"


def test_plan_propose_approve_compile(tmp_path):
    from testharness.plans import Plan, PlanError

    path = tmp_path / "plans" / "demo.yaml"
    plan = Plan.open_or_create(path, name="demo", app="com.x", goal="lifecycle")
    try:
        plan.add_case("no check", ["device.launch(package='com.x')"], "", [])
        raise AssertionError("a case without verification must be refused")
    except PlanError:
        pass
    plan.add_case("Counter survives process death",
                  ["device.launch(package='com.x')", "device.tap(text='Increment')",
                   "device.send_to_background(); device.kill_in_background('com.x'); "
                   "device.wait_process('com.x', running=False)",
                   "device.bring_to_foreground(package='com.x')", "device.wait_for(text='Count: 1')"],
                  "Count is restored", ["lifecycle"])
    plan.add_case("Offline error", ["device.set_airplane_mode(True)", "device.wait_for(text='Error', contains=True)"],
                  "error shown", ["network"])
    plan.save()

    loaded = Plan.load(path)
    assert [c.status for c in loaded.cases] == ["proposed", "proposed"]
    try:
        loaded.compile()
        raise AssertionError("nothing approved yet")
    except PlanError:
        pass
    loaded.set_status("approved", ["TC1"])
    loaded.save()
    code = Plan.load(path).compile()
    assert "def test_tc1_counter_survives_process_death(device):" in code
    assert "    device.kill_in_background('com.x')" in code and "TC2" not in code
    assert "device.reset_conditions(packages=(APP,) if APP else ())" in code
    compile(code, "generated.py", "exec")  # valid Python
    assert "[x] TC1" in Plan.load(path).render() and "[ ] TC2" in Plan.load(path).render()


def test_case_must_end_with_explicit_check(tmp_path):
    from testharness.plans import Plan, PlanError
    plan = Plan.open_or_create(tmp_path / "p.yaml", name="p")
    steps = ["device.launch(package='a')", "device.tap(text='Load data')",
             "device.send_to_background(); device.kill_in_background('a'); device.wait_process('a', running=False)"]
    try:
        plan.add_case("weak", steps, "x", [])  # only an internal wait inside an action
        raise AssertionError("must be refused")
    except PlanError as e:
        assert "must end with a check" in str(e)
    plan.add_case("ok", steps + ["device.wait_for(text='Count: 1')"], "x", [])
