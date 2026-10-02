"""Test sessions: run one charter the way a manual tester would, and only trust what repeats.

A session resets the app, walks the charter's path and applies its technique. Everything it does
is recorded as a list of ops (actions, restarts, key presses, checks), so that

  - a failure can be replayed from a clean reset with the same ops and checks. Like bugscout's
    judge, a failure is confirmed only if the replay hits the same rule again (a flaky failure is
    not reported as a bug);
  - the session becomes a pytest case for the plan: a regression case when it passed, a repro case
    (fails until fixed) when it found a confirmed bug.

Expected results are checked deterministically (text on screen, checked state, same screen, still
in the app, no crash, no new screen-oracle problem). In feature sessions the local model picks the
actions and says what it expects to see; those expectations are still checked by code, and a
failed one is only "suspect" (a person should look) unless a deterministic oracle fired too.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from bugscout.actions import Action, candidate_actions, classify
from bugscout.explorer import Finding
from bugscout.ui import short_id

from ..explore.plan_export import _stable, action_steps, fresh_start
from ..explore.scenarios import SCREEN_RULES, same_screen
from .charters import Charter, _name

MAX_FEATURE_STEPS = 12
MAX_SCROLLS = 3


@dataclass
class Outcome:
    rule: str
    severity: str
    title: str
    detail: str = ""
    signature: str = ""            # the screen oracle's signature, so one problem is one bug
    suspect: bool = False          # the model's expectation, not a deterministic oracle
    elements: list[str] = field(default_factory=list)   # what the screen oracle pointed at


@dataclass
class Op:
    kind: str                      # act | double | key | restart | launch | snapshot | arrive | check
    action: Action | None = None
    arg: dict = field(default_factory=dict)


@dataclass
class SessionResult:
    charter: Charter
    status: str                    # pass | fail | suspect | blocked
    notes: str = ""
    outcome: Outcome | None = None
    ops: list[Op] = field(default_factory=list)
    confirmed: bool = False
    finding: Finding | None = None

    def steps(self, package: str) -> list[str]:
        return fresh_start(package) + [s for op in self.ops for s in op_steps(op, package)]

    @property
    def checks(self) -> int:
        """Checks that end up as asserts in the exported test."""
        return sum(1 for op in self.ops if op.kind == "check" and op_steps(op, ""))


class _Blocked(Exception):
    """The session could not test what it set out to (control gone, never reached the screen)."""


class _Failed(Exception):
    def __init__(self, outcome: Outcome):
        super().__init__(outcome.title)
        self.outcome = outcome


def _alive(package: str) -> list[str]:
    return [f"device.wait_process({package!r}, running=True, timeout=10)",
            f"assert device.current_package() == {package!r}"]


def _locator(action: Action) -> str:
    parts = action.key.split("|", 2)
    rid = parts[1] if len(parts) > 1 else ""
    return f"id={rid!r}" if rid else f"text={action.label!r}"


def op_steps(op: Op, package: str) -> list[str]:
    """The droid calls that do the same as `op` in an exported test. Checks on dynamic text
    (digits) have no step: they would fail on the next run for the wrong reason."""
    a = op.arg
    if op.kind in ("act", "artemis") and op.action is not None:
        return action_steps(op.action)
    if op.kind == "artemis":                           # a key press or app launch Artemis made
        step = a["step"]
        if step.action == "press_key":
            return [f"device.press({step.text!r})"]
        return [f"device.launch(package={package!r})"] if step.action == "manage_app" else []
    if op.kind == "double":
        return action_steps(op.action) * 2
    if op.kind == "key":
        return [f"device.press({a['key']!r})"]
    if op.kind == "restart":
        return [f"device.force_stop({package!r})", f"device.launch(package={package!r})"]
    if op.kind == "launch":
        return [f"device.launch(package={package!r})"]
    if op.kind != "check":
        return []
    check, text = a["check"], a.get("text", "")
    contains = ", contains=True" if a.get("contains") else ""
    if check == "visible" and _stable(text):
        return [f"device.wait_for(text={text!r}{contains}, timeout=10)"]
    if check == "gone" and _stable(text):
        return [f"device.wait_gone(text={text!r}{contains}, timeout=10)"]
    if check == "count_max":
        return [f"assert sum(1 for e in device.dump() if {text!r} in e.text) <= {a['n']}, "
                f"'{text} shown more than {a['n']} time(s)'"]
    if check == "checked":
        return [f"assert device.find({_locator(op.action)}).checked is {a['expected']}"]
    if check == "in_app":
        return _alive(package)
    if check == "same_as":
        if _stable(a.get("screen_title", "")):
            return [f"device.wait_for(text={a['screen_title']!r}, timeout=15)"]
        activity = a.get("screen_activity", "").rsplit(".", 1)[-1]
        return [f"device.wait_activity({activity!r}, timeout=15)"] if activity else []
    return []


def _texts(screen, editable: bool = True) -> list[str]:
    return [t for e in screen.elements if editable or not e.editable for t in (e.text, e.desc) if t]


def _has(screen, text: str, contains: bool, editable: bool = True) -> int:
    want = text.strip().casefold()
    return sum(1 for t in _texts(screen, editable)
               if (want in t.casefold() if contains else t.strip().casefold() == want))


# ── the model's side of a feature session ───────────────────────────────────────────────
STEP_TOOL = {
    "name": "next_step",
    "description": "The next action of the test, or the verdict",
    "input_schema": {"type": "object", "properties": {
        "action": {"type": "integer", "description": "number of the action to do next"},
        "text": {"type": "string", "description": "text to type, for a Type action"},
        "expect_visible": {"type": "array", "description": "exact texts that must be on screen afterwards"},
        "expect_gone": {"type": "array", "description": "texts that must no longer be on screen afterwards"},
        "done": {"type": "boolean", "description": "true when the goal is reached or cannot be reached"},
        "verdict": {"type": "string", "description": "pass or fail, with done"},
        "reason": {"type": "string"}}},
}

STEP_SYSTEM = (
    "You are a manual QA tester running one test on an Android app. Pick one action at a time and "
    "say which texts you expect to see (or no longer see) right after it. Use only texts you are "
    "sure about. When the goal is done and the expectation holds, answer done with verdict pass; if "
    "the app does not do what it should, verdict fail."
)


def _strings(value, limit: int = 3) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(v).strip()[:60] for v in value if str(v).strip()][:limit]


def parse_step(answer, n_actions: int) -> dict | None:
    """Validate the model's answer. None means unusable (the session then ends as blocked)."""
    if not isinstance(answer, dict):
        return None
    if answer.get("done") in (True, "true"):
        verdict = str(answer.get("verdict", "")).strip().lower()
        if verdict not in ("pass", "fail"):
            return None
        return {"done": True, "verdict": verdict, "reason": str(answer.get("reason", ""))[:200]}
    try:
        n = int(answer.get("action"))
    except (TypeError, ValueError):
        return None
    if not 1 <= n <= n_actions:
        return None
    return {"done": False, "action": n, "text": str(answer.get("text") or ""),
            "expect_visible": _strings(answer.get("expect_visible")),
            "expect_gone": _strings(answer.get("expect_gone"))}


def compact_screen(screen, actions: list[Action], max_texts: int = 20) -> str:
    """What the model needs to choose, and no more (the local model is slow on long prompts)."""
    lines = [f"Screen: {screen.title or screen.activity.rsplit('.', 1)[-1]}", "Actions:"]
    lines += [f"{n}. {a.describe()}" for n, a in enumerate(actions, 1)]
    seen: list[str] = []
    for t in _texts(screen):
        t = t.strip()[:40]
        if t and t not in seen:
            seen.append(t)
    lines.append("Visible text: " + " | ".join(seen[:max_texts]))
    return "\n".join(lines)


def _nearest(elements, point, screen):
    """The element closest to an Artemis point (0-1000 normalized), preferring ones that contain it."""
    if not point or not elements:
        return None
    x, y = point[0] * screen.width / 1000, point[1] * screen.height / 1000
    inside = [e for e in elements if e.bounds.contains(int(x), int(y))]
    if inside:
        return min(inside, key=lambda e: e.bounds.area)
    return min(elements, key=lambda e: (e.bounds.center[0] - x) ** 2 + (e.bounds.center[1] - y) ** 2)


def locate(screen, step):
    """Artemis' target on this screen: resource id, then text, then position (Artemis' own
    "dynamic-first, coordinate-fallback" rule). None if nothing plausible is there."""
    els = screen.actionable
    if step.action == "input_text":
        els = [e for e in els if e.editable] or els
    if step.rid:
        same = [e for e in els if short_id(e.res_id) == step.rid]
        if same:
            return _nearest(same, step.point, screen) or same[0]
    name = (step.label if step.action == "input_text" else step.text).strip().casefold()
    if name:
        same = [e for e in els if name in ((e.text or "").strip().casefold(), (e.label or "").strip().casefold(),
                                           (e.desc or "").strip().casefold())]
        if same:
            return _nearest(same, step.point, screen) or same[0]
    if step.point and not step.rid and not name:      # only a position: no locator to disagree with it
        return _nearest(els, step.point, screen)
    return None


# ── the runner ──────────────────────────────────────────────────────────────────────────
class SessionRunner:
    def __init__(self, ctx, known_signatures: set[str] | None = None):
        self.ctx = ctx
        self.s, self.cfg, self.pkg = ctx.session, ctx.cfg, ctx.opts.package
        self.graph = ctx.result.graph
        self.known = set(known_signatures or ())     # screen problems already reported elsewhere
        self.findings: list[Finding] = []
        self.log: list[str] = []
        self.ops: list[Op] = []
        self._snaps: dict = {}
        self.artemis = getattr(ctx, "artemis", None)   # tester/artemis.py: drives feature sessions when set

    # -- executing ops (live and on replay) -------------------------------------------------
    def _do(self, op: Op):
        self.ops.append(op)
        return self._exec(op)

    def _events(self, path: bool) -> None:
        events = self.s.poll_events()
        if events:
            if path:
                raise _Blocked("crashed on the way to the screen (the explorer reports that)")
            e = events[0]
            raise _Failed(Outcome(e.rule, e.severity, e.title, e.detail, e.signature))

    def _screen(self):
        obs = self.s.observe()
        if obs.screen.package != self.pkg and self.s.ensure_in_app():
            obs = self.s.observe()
        return obs.screen

    def _exec(self, op: Op):
        a = op.arg
        if op.kind == "act":
            if not self.s.perform(op.action, self._screen()):
                raise _Blocked(f"could not {op.action.describe()}")
            self._events(a.get("path", False))
        elif op.kind == "artemis":
            self._artemis_step(op)
            self._events(False)
        elif op.kind == "double":                       # two taps with no settle time between
            screen = self._screen()
            el = screen.find(op.action.key, op.action.ordinal, op.action.group, op.action.row)
            if el is None:
                raise _Blocked(f"could not {op.action.describe()}")
            x, y = el.bounds.clipped(screen.width, screen.height).center
            self.s.device.tap(x, y)
            self.s.device.tap(x, y)
            self.s.sleep(self.cfg.settle_s * 2)
            self._events(False)
        elif op.kind == "key":
            self.s.device.press(a["key"])
            self.s.sleep(self.cfg.settle_s)
            self._events(False)
        elif op.kind in ("restart", "launch"):
            if op.kind == "restart":
                self.s.device.stop(self.pkg)
            self.s.device.launch(self.pkg)
            self.s.sleep(self.cfg.settle_s * 2.5)
            self.s.ensure_in_app()
            self._events(False)
        elif op.kind == "snapshot":
            screen = self.s.observe().screen
            self._snaps[a["name"]] = screen
            return screen
        elif op.kind == "arrive":
            if self.s.observe().screen.signature != a["sig"]:
                raise _Blocked("did not reach the charter's screen")
        elif op.kind == "check":
            out = self._check(op)
            if out is not None:
                if a.get("block"):
                    raise _Blocked(out.title)
                raise _Failed(out)
        return None

    def _check(self, op: Op) -> Outcome | None:
        a = op.arg
        check = a["check"]
        fail = Outcome(a.get("rule", check), a.get("severity", "medium"), a.get("title", check),
                       a.get("detail", ""), suspect=a.get("suspect", False))
        tries = 3 if check in ("visible", "gone", "checked") else 1   # give the UI a moment
        for attempt in range(tries):
            if attempt:
                self.s.sleep(self.cfg.settle_s)
            screen = self.s.observe().screen
            if check == "in_app":
                ok = screen.package == self.pkg
                fail.detail = fail.detail or f"foreground package: {screen.package or 'none'}"
            elif check == "visible":
                ok = _has(screen, a["text"], a.get("contains", False), a.get("editable", True)) > 0
            elif check == "gone":
                ok = _has(screen, a["text"], a.get("contains", False)) == 0
            elif check == "count_max":
                n = _has(screen, a["text"], True, editable=False)
                if n == 0:                              # nothing to count: inconclusive, not a pass
                    raise _Blocked("the saved value never appeared")
                ok = n <= a["n"]
                fail.detail = f'"{a["text"]}" shown {n} times'
            elif check == "checked":
                el = screen.find(op.action.key, op.action.ordinal, op.action.group, op.action.row)
                if el is None:
                    raise _Blocked(f'"{op.action.label}" is not on screen')
                ok = el.checked == a["expected"]
            elif check == "changed":
                before = self._snaps.get(a["snapshot"])
                ok = before is None or before.signature != screen.signature or \
                    _texts(before, editable=False) != _texts(screen, editable=False)
            elif check == "same_as":
                before = self._snaps.get(a["snapshot"])
                ok = before is None or same_screen(before, screen)
                if not ok:
                    fail.detail = (f'expected "{before.title or before.activity.rsplit(".", 1)[-1]}", got '
                                   f'"{screen.title or screen.activity.rsplit(".", 1)[-1]}"')
            elif check == "screen_ok":
                typed = {e.text[:80] for e in screen.elements if e.editable and e.text}
                new = [r for r in self.ctx.check(screen, self.cfg, self.ctx.density, set())
                       if r.rule in SCREEN_RULES and r.signature not in self.known
                       and not (r.elements and set(r.elements) <= typed)]   # what we typed is not the app's fault
                if new:
                    r = new[0]
                    return Outcome(r.rule, r.severity, r.title, r.detail, r.signature, elements=list(r.elements))
                ok = True
            else:
                raise ValueError(check)
            if ok:
                return None
        return fail

    # -- building blocks -------------------------------------------------------------------
    def _walk(self, c: Charter) -> None:
        self.s.reset()
        for n, action in enumerate(c.path):
            if n == len(c.path) - 1:
                self._do(Op("snapshot", arg={"name": "previous"}))
            self._do(Op("act", action, {"path": True}))
        self._do(Op("arrive", arg={"sig": c.screen}))

    def _fill(self, c: Charter) -> None:
        for f, value in zip(c.params["fields"], c.params["values"]):
            self._do(Op("act", replace(f, text=value)))

    def _submit(self, c: Charter) -> None:
        submit = c.params.get("submit")
        if submit is not None:
            self._do(Op("act", submit))
        else:
            self._do(Op("key", arg={"key": "enter"}))

    def _check_op(self, check: str, rule: str, severity: str, title: str, action: Action | None = None, **arg):
        return self._do(Op("check", action, {"check": check, "rule": rule, "severity": severity,
                                             "title": title, **arg}))

    def _in_app(self, severity: str = "high") -> None:
        self._check_op("in_app", "left_app", severity, "The app was not on screen afterwards")

    def _screen_ok(self) -> None:
        self._check_op("screen_ok", "screen", "medium", "New screen problem")

    # -- techniques ------------------------------------------------------------------------
    def _input_partitions(self, c: Charter) -> None:
        self._walk(c)
        self._fill(c)
        valid = c.params["partition"] == "valid"
        if valid:
            self._do(Op("snapshot", arg={"name": "before_submit"}))
        self._submit(c)
        self._in_app()
        self._screen_ok()
        if valid:
            self._check_op("changed", "no_feedback", "low", "Nothing visible happened after submitting valid input",
                           snapshot="before_submit", detail="same screen and texts before and after submit")

    def _persistence(self, c: Charter) -> None:
        token = c.params["token"]
        self._walk(c)
        self._fill(c)
        self._submit(c)
        self._in_app()
        self._check_op("visible", "not_shown", "", "the saved value never appeared", text=token,
                       editable=False, block=True)
        where = self.s.observe().screen.signature
        self._do(Op("restart"))
        path = self.graph.shortest_path(where) if where in self.graph.screens else None
        if path:
            for action in path:
                self._do(Op("act", action, {"path": True}))
        elif path is None:                              # unknown screen: look on the entry screen
            for _ in range(MAX_SCROLLS):
                screen = self.s.observe().screen
                if _has(screen, token, False, editable=False):
                    break
                lists = [e for e in screen.actionable if e.scrollable]
                if not lists:
                    break
                e = lists[0]
                self._do(Op("act", Action(kind="scroll", key=e.key, ordinal=e.ordinal, direction="down",
                                          label=e.label)))
        self._check_op("visible", "data_lost", "high", "Data lost after restart", text=token, editable=False,
                       detail=f'"{token}" was shown after saving, but not after restarting the app')

    def _double_submit(self, c: Charter) -> None:
        self._walk(c)
        self._fill(c)
        self._do(Op("double", c.params["submit"]))
        self._in_app()
        self._check_op("count_max", "duplicate_submission", "medium", "Duplicate submission",
                       text=c.params["token"], n=1)

    def _toggle_state(self, c: Charter) -> None:
        toggle = c.params["toggle"]
        self._walk(c)
        screen = self.s.observe().screen
        el = screen.find(toggle.key, toggle.ordinal, toggle.group, toggle.row)
        if el is None:
            raise _Blocked(f'"{toggle.label}" is not on screen')
        want = not el.checked
        self._do(Op("act", toggle))
        self._check_op("checked", "toggle_ignored", "medium", f'"{toggle.label}" did not change when tapped',
                       toggle, expected=want)
        self._do(Op("act", Action(kind="back", label="back")))       # leave the screen and come back
        if c.path:
            self._do(Op("act", c.path[-1], {"path": True}))
        else:
            self._do(Op("launch"))
        self._check_op("checked", "state_not_kept", "medium",
                       f'"{toggle.label}" lost its state after leaving the screen', toggle, expected=want)
        self._do(Op("restart"))
        for action in c.path:
            self._do(Op("act", action, {"path": True}))
        self._check_op("checked", "state_lost_on_restart", "medium",
                       f'"{toggle.label}" lost its state after restarting the app', toggle, expected=want)

    def _back_navigation(self, c: Charter) -> None:
        self._walk(c)
        prev = self._snaps.get("previous")
        self._do(Op("act", Action(kind="back", label="back")))
        self._in_app("low")
        self._check_op("same_as", "wrong_back_target", "low", "Back did not return to the previous screen",
                       snapshot="previous", screen_title=getattr(prev, "title", ""),
                       screen_activity=getattr(prev, "activity", ""))

    def _feature(self, c: Charter) -> None:
        if self.artemis is not None:
            return self._feature_artemis(c)
        llm = self.ctx.llm
        if llm is None:
            raise _Blocked("no local model")
        self._walk(c)
        history: list[str] = []
        for _ in range(MAX_FEATURE_STEPS):
            screen = self.s.observe().screen
            actions = [a for a in candidate_actions(screen, self.cfg) if classify(a, self.cfg) != "block"][:20]
            text = (f"Goal: {c.goal}\nExpected at the end: {c.expect or '(see goal)'}\n"
                    f"{compact_screen(screen, actions)}\nDone so far: {'; '.join(history[-4:]) or 'nothing'}")
            try:
                answer = llm.call_tool("local-coder", STEP_SYSTEM, text, STEP_TOOL, max_tokens=200)
            except Exception as e:  # noqa: BLE001 - no model answer: nothing was tested
                raise _Blocked(f"the model did not answer ({e})") from e
            step = parse_step(answer, len(actions))
            if step is None:
                raise _Blocked(f"unusable model answer: {str(answer)[:120]}")
            if step["done"]:
                if step["verdict"] == "fail":
                    raise _Failed(Outcome("feature_failed", "medium", f"Feature check failed: {c.title}",
                                          step["reason"], suspect=True))
                return
            action = actions[step["action"] - 1]
            if action.kind == "type":
                action = replace(action, text=step["text"])
            self._do(Op("act", action))
            self._in_app()
            self._screen_ok()
            for t in step["expect_visible"]:
                self._check_op("visible", "expectation_not_met", "medium", f'Expected "{t}" on screen',
                               text=t, contains=True, editable=False, suspect=True,   # typed text is not a result
                               detail=f"after: {action.describe()}")
            for t in step["expect_gone"]:
                self._check_op("gone", "expectation_not_met", "medium", f'Expected "{t}" to disappear',
                               text=t, contains=True, suspect=True, detail=f"after: {action.describe()}")
            history.append(action.describe())
        raise _Blocked(f"goal not reached in {MAX_FEATURE_STEPS} steps")

    # -- feature sessions driven by Artemis --------------------------------------------------
    def _artemis_step(self, op: Op) -> None:
        """Do what Artemis did, without Artemis: find its target again on the current screen
        (resource id, then text, then its position) and act on it like any other control."""
        step = op.arg["step"]
        if step.action == "press_key":
            self.s.device.press(step.text if step.text in ("back", "enter", "home") else "back")
            self.s.sleep(self.cfg.settle_s)
            return
        if step.action == "manage_app":
            self.s.device.launch(self.pkg)
            self.s.sleep(self.cfg.settle_s * 2.5)
            return
        screen = self._screen()
        if step.action == "swipe":
            lists = [e for e in screen.actionable if e.scrollable]
            if not lists:
                raise _Blocked("Artemis scrolled, but nothing scrolls here")
            el, kind, extra = _nearest(lists, step.point, screen) or lists[0], "scroll", \
                {"direction": "up" if step.direction == "down" else "down"}   # finger down = content up
        elif step.action in ("click", "input_text"):
            el = locate(screen, step)
            if el is None:
                raise _Blocked(f"Artemis' target {step.label or step.text or step.rid or step.describe!r} "
                               "is not on screen any more")
            kind = "type" if step.action == "input_text" else "tap"
            extra = {"text": step.text} if kind == "type" else {}
        else:
            raise _Blocked(f"Artemis' {step.action} cannot be repeated without the model yet")
        cx, cy = el.bounds.center
        op.action = Action(kind=kind, key=el.key, ordinal=el.ordinal, label=(el.label or el.desc or
                           short_id(el.res_id))[:60], in_list=el.in_list, group=el.group, row=el.row,
                           secret=el.password, x=cx, y=cy, **extra)
        if not self.s.perform(op.action, screen):
            raise _Blocked(f"could not {op.action.describe()}")

    def _feature_artemis(self, c: Charter) -> None:
        """Artemis does the feature once with its model; the session is the deterministic re-run of
        what it did, so the result is checked by code and becomes a model-free regression case."""
        self._walk(c)
        run = self.artemis.run(f"{c.goal}. Start from the current screen and stay in this app."
                               + (f" Expected result: {c.expect}" if c.expect else ""), self.pkg)
        if run.status == "error":
            raise _Blocked(f"Artemis: {run.error}")
        if not run.actions:
            if run.status == "failed":
                raise _Failed(Outcome("feature_failed", "medium", f"Artemis could not do it: {c.title}",
                                      run.explanation, suspect=True))
            raise _Blocked("Artemis took no action")
        self.ops, self._snaps = [], {}
        self._walk(c)                                   # from a clean reset again, now without a model
        for step in run.actions:
            if step.action == "wait_for_text":          # Artemis' own check: keep it, as a suspect one
                check = "gone" if step.direction == "disappear" else "visible"
                self._check_op(check, "expectation_not_met", "medium", f'Artemis expected "{step.text}"',
                               text=step.text, contains=True, editable=False, suspect=True)
                continue
            self._do(Op("artemis", arg={"step": step}))
            self._in_app()
            self._screen_ok()
        for t in c.params.get("expect_visible", []):
            self._check_op("visible", "expectation_not_met", "medium", f'Expected "{t}" on screen', text=t,
                           contains=True, editable=False, suspect=True, detail=c.expect)
        if run.status != "completed":                   # Artemis says the app did not do it: a person looks
            raise _Failed(Outcome("feature_failed", "medium", f"Artemis reported a failure: {c.title}",
                                  run.explanation, suspect=True))

    # -- driver ----------------------------------------------------------------------------
    def run(self, charter: Charter) -> SessionResult:
        """One live session. Failures are not confirmed yet: see confirm()."""
        self.ops, self._snaps = [], {}
        try:
            getattr(self, f"_{charter.technique}")(charter)
        except _Blocked as e:
            return SessionResult(charter, "blocked", str(e), ops=self.ops)
        except _Failed as e:
            out = e.outcome
            detail = (out.detail.strip().splitlines() or [""])[0][:120]   # stack traces stay in the report
            return SessionResult(charter, "suspect" if out.suspect else "fail", f"{out.title}: {detail}".strip(": "),
                                 outcome=out, ops=self.ops)
        return SessionResult(charter, "pass", f"{self._count_checks()} check(s) passed", ops=self.ops)

    def _count_checks(self) -> int:
        return sum(1 for op in self.ops if op.kind == "check")

    def replay(self, ops: list[Op]) -> Outcome | None:
        """Run recorded ops again from a clean reset. The outcome of the first failing check."""
        self._snaps = {}
        self.s.reset()
        try:
            for op in ops:
                self._exec(op)
        except _Failed as e:
            return e.outcome
        except _Blocked:
            return None
        return None

    def confirm(self, result: SessionResult) -> SessionResult:
        """Replay a failed session; keep the bug only if the same rule fires again."""
        if result.status != "fail":
            return result
        out = result.outcome
        if out.signature and out.signature in self.known:     # the explorer or an earlier session has it
            result.notes += " (already reported)"
            return result
        again = self.replay(result.ops)
        if again is None or again.rule != out.rule:
            result.status, result.notes = "suspect", f"{result.notes} (seen once, not reproduced on replay)"
            self.log.append(f"{result.charter.title}: {out.title} (seen once, not confirmed)")
            return result
        c = result.charter
        signature = f"tester|{out.signature}" if out.signature else f"tester|{out.rule}|{c.key}"
        if out.signature:
            self.known.add(out.signature)
        acts = [op.action for op in result.ops if op.kind in ("act", "double")]
        fid = f"T{len(self.findings) + 1:02d}"
        screen = _name(self.graph, c.screen)
        result.finding = Finding(
            id=fid, rule=f"tester:{out.rule}", severity=out.severity or "medium",
            title=f'{out.title} ({c.technique.replace("_", " ")} on "{screen}")', detail=out.detail or c.title,
            signature=signature, kind="tester", screen_sig=c.screen, trace=list(c.path), step=0,
            status="confirmed", repro=acts, seen=2)
        result.confirmed = True
        self.findings.append(result.finding)
        self.log.append(f"{fid} confirmed: {result.finding.title}")
        return result

    # -- what goes into the plan -----------------------------------------------------------
    def case(self, result: SessionResult) -> tuple[str, list[str], str, list[str]] | None:
        """(title, steps, expected, tags) for the plan, or None. Never approved here."""
        c = result.charter
        if result.confirmed and result.finding is not None:
            f = result.finding
            steps = result.steps(self.pkg)
            if not op_steps(result.ops[-1], self.pkg) or result.ops[-1].kind != "check":
                gone = _fixed_check(result.outcome, self.pkg)
                if gone is None:                # no assert can see this bug: a repro would pass from day one
                    result.notes += " (no repro case: check by hand)"
                    return None
                steps += _alive(self.pkg) + gone
            return (f"Bug {f.id}: {f.title}"[:120], steps,
                    f"Fixed when this passes. Found: [{f.severity}] {f.detail}"[:300], ["bug", c.technique])
        if result.status == "pass" and result.checks:
            steps = result.steps(self.pkg)
            if not steps[-1].startswith(("device.wait", "assert ")):
                steps += _alive(self.pkg)
            return c.title[:120], steps, EXPECTED.get(c.technique, c.expect or c.title), ["tester", c.technique]
        return None


def _fixed_check(out: Outcome, package: str) -> list[str] | None:
    """Steps that fail while a screen-oracle bug is still there, so its repro case stays red until
    the fix. [] when staying alive is the check (crashes, ANRs); None when no assert can see it."""
    if out.rule in ("forbidden_text", "placeholder_text") and out.elements:
        return [f"assert not device.exists(text={out.elements[0][:40]!r}, contains=True)"]
    if out.rule in ("overlapping_controls", "offscreen_control", "truncated_text"):
        return [f"assert not [p for p in device.layout_problems(package={package!r}) if p[0] == {out.rule!r}], "
                f"{out.title!r}"]
    if out.rule == "no_feedback":
        return None
    return []


EXPECTED = {
    "input_partitions": "The app stays open, shows no new problems, and responds to valid input",
    "persistence": "What was saved is still there after the app restarts",
    "double_submit": "Tapping submit twice quickly saves one item, not two",
    "toggle_state": "The switch keeps its state after leaving the screen and after a restart",
    "back_navigation": "Back returns to the previous screen inside the app",
}
