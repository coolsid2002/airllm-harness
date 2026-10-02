"""Turn what exploration learned into test-plan cases for a person to approve.

- Every screen reachable from a fresh launch becomes a "Reach <screen>" case: the shortest path,
  then a check that the screen is there. Approved, these are a regression suite that runs without
  any model.
- Every confirmed bug becomes a case that replays its repro and checks the app survives. It fails
  until the bug is fixed, then guards against it coming back.

Steps are droid calls. Controls are found by resource id or label first, with the coordinates
recorded during exploration as a fallback.
"""

from __future__ import annotations

from bugscout.actions import Action
from bugscout.explorer import Finding
from bugscout.graph import ScreenGraph

from ..plans import Plan


def _locator(a: Action) -> str:
    parts = a.key.split("|", 2)
    rid = parts[1] if len(parts) > 1 else ""
    if rid:
        return f"id={rid!r}"
    if a.label:
        return f"text={a.label!r}"
    return ""


def action_steps(a: Action) -> list[str]:
    loc = _locator(a)
    fallback = f", fallback=({a.x}, {a.y})" if (a.x or a.y) else ""
    if a.kind == "back":
        return ["device.press('back')"]
    if a.kind == "scroll":
        return ["device.scroll_up()" if a.direction == "up" else "device.scroll_down()"]
    if not loc:
        return [f"device.tap_xy({a.x}, {a.y})"] if fallback else []
    tap = f"device.tap({loc}{fallback})"
    if a.kind == "tap":
        return [tap]
    if a.kind == "type":
        text = a.text or ""
        return [tap, f"device.type_text({text!r})", "device.hide_keyboard()"]
    return []


def fresh_start(package: str, grant: bool = True) -> list[str]:
    """Same starting point as bugscout's reset: a factory-fresh app with its permissions granted
    (clearing data revokes them, and an unexpected permission dialog would block the test)."""
    return [f"device.force_stop({package!r})", f"device.clear_data({package!r})"] + \
        ([f"device.grant_runtime_permissions({package!r})"] if grant else []) + \
        [f"device.launch(package={package!r})"]


def _stable(text: str) -> bool:
    """Titles with digits ("4:37 PM", "3 items") change between runs: never assert on them."""
    return bool(text) and not any(ch.isdigit() for ch in text)


def screen_check(graph: ScreenGraph, sig: str) -> str:
    info = graph.screens[sig]
    if _stable(info.title):
        return f"device.wait_for(text={info.title!r}, timeout=15)"
    activity = info.activity.rsplit(".", 1)[-1] or info.activity
    return f"device.wait_activity({activity!r}, timeout=15)"


def _screen_name(graph: ScreenGraph, sig: str) -> str:
    info = graph.screens.get(sig)
    if not info:
        return sig
    return info.title if _stable(info.title) else info.activity.rsplit(".", 1)[-1]


def _passed_case(package: str, graph: ScreenGraph, name: str, sig: str, path: list[Action]) -> tuple[str, list[str], str]:
    screen = _screen_name(graph, sig)
    steps = fresh_start(package)
    if name == "offline":
        *before, action = path
        steps += [s for a in before for s in action_steps(a)]
        steps += ["device.set_airplane_mode(True)", "device.wait_offline()"] + action_steps(action)
        steps += [f"device.wait_process({package!r}, running=True, timeout=10)",
                  f"assert device.current_package() == {package!r}"]
        return (f"{action.describe()} offline does not crash ({screen})", steps,
                "With the internet off the app stays open and responsive")
    if name in ("dark_mode", "large_font"):
        setup = "device.set_dark_mode(True)" if name == "dark_mode" else "device.set_font_scale(1.3)"
        label = "dark mode" if name == "dark_mode" else "large font"
        steps = [setup] + steps + [s for a in path for s in action_steps(a)]
        steps += [f"device.wait_process({package!r}, running=True, timeout=10)", screen_check(graph, sig)]
        return (f"{screen} works with {label}", steps, f"Reachable with {label}, no crash")
    if name == "permissions_denied":
        steps = fresh_start(package, grant=False) + [f"device.answer_permission_prompt(False)"]
        for a in path:
            steps += action_steps(a) + ["device.answer_permission_prompt(False, timeout=1)"]
        steps += [f"device.wait_process({package!r}, running=True, timeout=10)", screen_check(graph, sig)]
        return (f"{screen} works with permissions denied", steps,
                "With every runtime permission refused the app still reaches this screen without crashing")
    steps += [s for a in path for s in action_steps(a)]
    if name == "process_death":
        steps += ["device.send_to_background()", f"device.kill_in_background({package!r})",
                  f"device.wait_process({package!r}, running=False)", f"device.bring_to_foreground(package={package!r})"]
        title, expected = f"{screen} survives process death", "After the system kills the app in the background, the same screen comes back"
    else:
        steps += ["device.rotate(True)", "device.rotate(False)"]
        title, expected = f"{screen} survives rotation", "After rotating to landscape and back, the same screen is shown"
    return title, steps + [screen_check(graph, sig)], expected


def export(plan: Plan, package: str, graph: ScreenGraph, findings: list[Finding], max_screens: int = 25,
           passed: list[tuple[str, str, list[Action]]] | None = None) -> list[str]:
    """Add proposed cases to `plan` (saved by the caller). Returns the new case ids."""
    added: list[str] = []
    plan.app = plan.app or package
    existing = {c.title for c in plan.cases}

    screens = sorted(graph.screens.values(), key=lambda s: s.first_step)
    for info in screens[:max_screens]:
        path = graph.shortest_path(info.signature)
        if not path:                        # the launch screen, or unreachable from it
            continue
        name = _screen_name(graph, info.signature)
        title = f"Reach {name}"
        if title in existing:
            continue
        steps = fresh_start(package) + [s for a in path for s in action_steps(a)] + [screen_check(graph, info.signature)]
        route = " > ".join(a.describe() for a in path)
        case = plan.add_case(title, steps, f"{name} opens via: {route}", ["navigation", "explored"])
        added.append(case.id)
        existing.add(title)

    for name, sig, path in passed or []:
        title, steps, expected = _passed_case(package, graph, name, sig, path)
        if title in existing:
            continue
        case = plan.add_case(title, steps, expected, ["scenario", name])
        added.append(case.id)
        existing.add(title)

    for f in findings:
        if f.status != "confirmed" or f.kind == "tester":   # the test session writes those cases itself
            continue
        title = f"Bug {f.id}: {f.title}"[:120]
        if title in existing:
            continue
        repro = list(f.repro or f.trace)
        scenario = f.rule.split(":")[0] if f.kind == "scenario" else ""
        last = repro.pop() if scenario == "offline" and repro else None
        steps = fresh_start(package) + [s for a in repro for s in action_steps(a)]
        if scenario == "process_death":
            steps += ["device.send_to_background()", f"device.kill_in_background({package!r})",
                      f"device.wait_process({package!r}, running=False)",
                      f"device.bring_to_foreground(package={package!r})"]
        elif scenario == "rotation":
            steps += ["device.rotate(True)", "device.rotate(False)"]
        elif scenario == "offline" and last is not None:
            steps += ["device.set_airplane_mode(True)", "device.wait_offline()"] + action_steps(last)
        steps += [f"device.wait_process({package!r}, running=True, timeout=10)",
                  f"assert device.current_package() == {package!r}"]
        # Screen rules: check the problem itself is gone, not just that the app is alive.
        if f.rule == "unlabeled_control":
            steps.append(f"assert not device.unlabeled_controls(package={package!r}), "
                         f"'tappable controls without a label'")
        elif f.rule == "small_touch_target":
            steps.append(f"assert not device.small_targets(32, package={package!r}), 'tap targets under 32dp'")
        elif f.rule == "placeholder_text" and f.elements:
            steps.append(f"assert not device.exists(text={f.elements[0][:40]!r}, contains=True)")
        if scenario in ("process_death", "rotation") and f.screen_sig in graph.screens:
            steps.append(screen_check(graph, f.screen_sig))
        case = plan.add_case(title, steps, f"Fixed when this passes. Found: [{f.severity}] {f.detail}"[:300],
                             ["bug", f.rule.split(":")[0]])
        added.append(case.id)
        existing.add(title)
    return added
