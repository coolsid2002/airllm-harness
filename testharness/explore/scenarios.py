"""Scenario passes: replay paths from the app map under disruptive conditions.

For a screen S (or an action A from S), each pass resets the app, walks the shortest known path
to S, applies a disruption and runs bugscout's oracles plus a state check:

  process_death  background the app, let the system kill it, return: same screen, same typed text?
  rotation       rotate to landscape and back: no crash, same screen, same typed text?
  offline        internet off, perform A: the app must not crash, freeze or go blank.
  dark_mode      reach S with the system in dark mode: no crash, no new layout problems.
  large_font     reach S with font scale 1.3: no crash, no new overlaps or cut-off controls.
  permissions_denied  start with every runtime permission revoked and answer "Don't allow":
                 the app must not crash on the way to S.

Layout and forbidden-text problems are reported only when they are NEW: a problem the explorer
already saw under normal conditions is not blamed on the disruption.

Like bugscout's judge, nothing is reported until it happens twice: a candidate is re-run once
from a clean install and kept only if the same rule fires again.
"""

from __future__ import annotations

from dataclasses import dataclass

from bugscout.actions import Action
from bugscout.explorer import Finding
from bugscout.graph import ScreenGraph
from bugscout.oracles import check_screen, looks_blank
from bugscout.session import Session

PASSES = ("process_death", "rotation", "offline", "dark_mode", "large_font", "permissions_denied")
CONDITIONS = ("dark_mode", "large_font", "permissions_denied")
CONDITION_LABEL = {"dark_mode": "dark mode", "large_font": "large font", "permissions_denied": "permissions denied"}
SCREEN_RULES = {"placeholder_text", "forbidden_text", "overlapping_controls", "offscreen_control", "truncated_text"}


@dataclass
class Outcome:
    rule: str
    severity: str
    title: str
    detail: str


def same_screen(a, b, overlap: float = 0.7) -> bool:
    """Same place in the app, tolerating dynamic bits (a clock tick, a badge appearing): same
    activity, and either the same title or most of the same controls. Exact structural
    signatures are too strict for this: they flagged an unchanged Clock tab as a different screen."""
    if a.activity != b.activity:
        return False
    if a.title and a.title == b.title:
        return True
    ka, kb = {e.key for e in a.actionable}, {e.key for e in b.actionable}
    if not ka and not kb:
        return True
    return len(ka & kb) / max(1, len(ka | kb)) >= overlap


def _typed(screen) -> dict[str, str]:
    """Text in editable fields, keyed by element key: what a user would lose."""
    return {e.key: e.text for e in screen.elements if e.editable and e.text.strip()}


class ScenarioRunner:
    def __init__(self, session: Session, graph: ScreenGraph, device, cfg, density: int,
                 max_screens: int = 8, max_offline_actions: int = 8, check=check_screen,
                 known_signatures: set[str] | None = None):
        self.s, self.g, self.dev, self.cfg, self.density = session, graph, device, cfg, density
        self.check = check                                   # bugscout's oracle, or the combined one
        self.known = set(known_signatures or ())             # problems already seen in normal conditions
        self.max_screens, self.max_offline_actions = max_screens, max_offline_actions
        self.log: list[str] = []
        self.findings: list[Finding] = []
        self.passed: list[tuple[str, str, list[Action]]] = []   # (pass name, screen, path incl. action)

    # -- navigation ------------------------------------------------------------------------
    def _goto(self, sig: str, path: list[Action]):
        """Reset, then walk `path`. Returns the observation on arrival, or None if lost."""
        self._arrived = False
        self.s.reset()
        for action in path:
            obs = self.s.observe()
            if obs.screen.package != self.cfg.package and not self.s.ensure_in_app():
                return None
            if not self.s.perform(action, obs.screen):
                return None
            if self.s.poll_events():
                return None              # crashed on the way: the explorer already reported that
        obs = self.s.observe()
        self._arrived = obs.screen.signature == sig
        return obs if self._arrived else None

    def _check(self, before, after, events) -> Outcome | None:
        for raw in events:
            return Outcome(raw.rule, raw.severity, raw.title, raw.detail)
        if after.screen.package != self.cfg.package:
            return Outcome("left_app", "high", "The app was not on screen afterwards",
                           f"foreground package: {after.screen.package or 'none'}")
        if looks_blank(after.png, after.screen, self.cfg.package):
            return Outcome("blank_screen", "high", "Blank screen afterwards", "")
        if before is not None:
            if not same_screen(before.screen, after.screen):
                return Outcome("state_lost", "medium", "Returned to a different screen",
                               f'was "{before.screen.title or before.screen.signature}", '
                               f'now "{after.screen.title or after.screen.signature}"')
            lost = {k: v for k, v in _typed(before.screen).items() if _typed(after.screen).get(k) != v}
            if lost:
                return Outcome("state_lost", "medium", "Typed text was lost", f"{len(lost)} field(s) emptied")
        for raw in self.check(after.screen, self.cfg, self.density, set()):
            if raw.rule in SCREEN_RULES and raw.signature not in self.known:
                return Outcome(raw.rule, raw.severity, raw.title, raw.detail)
        return None

    # -- the passes ------------------------------------------------------------------------
    def _process_death(self, sig: str, path: list[Action]) -> Outcome | None:
        before = self._goto(sig, path)
        if before is None:
            return None
        pkg, d = self.cfg.package, self.dev.droid
        d.send_to_background()
        d.kill_in_background(pkg)
        d.wait_process(pkg, running=False, timeout=8)
        d.bring_to_foreground(pkg)
        self.s.sleep(self.cfg.settle_s * 2)
        return self._check(before, self.s.observe(), self.s.poll_events())

    def _rotation(self, sig: str, path: list[Action]) -> Outcome | None:
        before = self._goto(sig, path)
        if before is None:
            return None
        d = self.dev.droid
        try:
            d.rotate(True)
            self.s.sleep(self.cfg.settle_s)
            events = self.s.poll_events()
            if events:
                return self._check(None, self.s.observe(), events)
        finally:
            d.rotate(False)
        self.s.sleep(self.cfg.settle_s)
        return self._check(before, self.s.observe(), self.s.poll_events())

    def _offline(self, sig: str, path: list[Action], action: Action) -> Outcome | None:
        arrived = self._goto(sig, path)
        if arrived is None:
            return None
        d = self.dev.droid
        try:
            d.set_airplane_mode(True)
            d.wait_offline()
            if not self.s.perform(action, arrived.screen):
                return None
            self.s.sleep(self.cfg.settle_s * 2)        # give a network call time to fail
            return self._check(None, self.s.observe(), self.s.poll_events())
        finally:
            d.set_airplane_mode(False)
            d.wait_online()

    def _set(self, name: str, on: bool) -> None:
        d = self.dev.droid
        if name == "dark_mode":
            d.set_dark_mode(on)
        elif name == "large_font":
            d.set_font_scale(1.3 if on else 1.0)

    def _condition(self, name: str, sig: str, path: list[Action]) -> Outcome | None:
        d, pkg, label = self.dev.droid, self.cfg.package, CONDITION_LABEL[name]
        info = self.g.screens[sig]
        denied = name == "permissions_denied"
        self._arrived = False
        try:
            self._set(name, True)
            self.s.reset()                                   # bugscout's reset grants permissions...
            if denied:                                       # ...so take them away again
                d.revoke_runtime_permissions(pkg)
                self.dev.launch(pkg)
                self.s.sleep(self.cfg.settle_s * 2)
                d.answer_permission_prompt(False, timeout=1)
            for action in path:
                obs = self.s.observe()
                if obs.screen.package != pkg:
                    if not (denied and d.answer_permission_prompt(False, timeout=1)) and not self.s.ensure_in_app():
                        return Outcome("unreachable", "medium", f"Could not stay in the app with {label}",
                                       f"left to {obs.screen.package or 'nothing'} before {action.describe()}")
                    obs = self.s.observe()
                if not self.s.perform(action, obs.screen):
                    return Outcome("unreachable", "medium", f"A control on the way is missing with {label}",
                                   f"could not {action.describe()}")
                if denied:
                    d.answer_permission_prompt(False, timeout=1)
                events = self.s.poll_events()
                if events:
                    return Outcome(events[0].rule, events[0].severity, events[0].title, events[0].detail)
            self.s.sleep(self.cfg.settle_s)
            after = self.s.observe()
            out = self._check(None, after, self.s.poll_events())
            if out:
                return out
            if after.screen.activity != info.activity:
                return Outcome("unreachable", "medium", f"Ended on a different screen with {label}",
                               f"expected {info.activity.rsplit('.', 1)[-1]}, got {after.screen.activity.rsplit('.', 1)[-1]}")
            self._arrived = True
            return None
        finally:
            self._set(name, False)
            if denied:
                d.grant_runtime_permissions(pkg)

    # -- driver ----------------------------------------------------------------------------
    def _targets(self) -> list[tuple[str, list[Action]]]:
        screens = sorted(self.g.screens.values(), key=lambda s: s.first_step)
        out = []
        for info in screens:
            path = self.g.shortest_path(info.signature)
            if path is not None:
                out.append((info.signature, path))
        return out[: self.max_screens]

    def _record(self, name: str, sig: str, path: list[Action], outcome: Outcome, rerun) -> None:
        again = rerun()
        if again is None or again.rule != outcome.rule:
            self.log.append(f"{name} on {sig}: {outcome.title} (seen once, not confirmed)")
            return
        info = self.g.screens.get(sig)
        title = (info.title or info.activity.rsplit(".", 1)[-1]) if info else sig
        fid = f"S{len(self.findings) + 1:02d}"
        when = f"with {CONDITION_LABEL[name]}" if name in CONDITION_LABEL else f"after {name.replace('_', ' ')}"
        self.findings.append(Finding(
            id=fid, rule=f"{name}:{outcome.rule}", severity=outcome.severity,
            title=f"{outcome.title} {when} on \"{title}\"",
            detail=outcome.detail, signature=f"{name}|{outcome.rule}|{sig}", kind="scenario",
            screen_sig=sig, trace=list(path), step=0, status="confirmed", repro=list(path)))
        self.log.append(f"{fid} confirmed: {self.findings[-1].title}")

    def run(self, passes: tuple[str, ...] = PASSES) -> list[Finding]:
        targets = self._targets()
        for sig, path in targets:
            if "process_death" in passes:
                out = self._process_death(sig, path)
                if out:
                    self._record("process_death", sig, path, out, lambda: self._process_death(sig, path))
                elif self._arrived:
                    self.passed.append(("process_death", sig, list(path)))
            if "rotation" in passes:
                out = self._rotation(sig, path)
                if out:
                    self._record("rotation", sig, path, out, lambda: self._rotation(sig, path))
                elif self._arrived:
                    self.passed.append(("rotation", sig, list(path)))
            for name in CONDITIONS:
                if name in passes:
                    out = self._condition(name, sig, path)
                    if out:
                        self._record(name, sig, path, out, lambda: self._condition(name, sig, path))
                    elif self._arrived:
                        self.passed.append((name, sig, list(path)))
        if "offline" in passes:
            done = 0
            for sig, path in targets:
                for edge in list(self.g.edges.get(sig, {}).values()):
                    if done >= self.max_offline_actions:
                        break
                    if edge.action.kind != "tap":
                        continue
                    done += 1
                    out = self._offline(sig, path, edge.action)
                    if out:
                        self._record("offline", sig, path + [edge.action], out,
                                     lambda: self._offline(sig, path, edge.action))
                    elif self._arrived:
                        self.passed.append(("offline", sig, path + [edge.action]))
        self.log.append(f"scenario passes {', '.join(passes)} over {len(targets)} screen(s): "
                        f"{len(self.findings)} confirmed finding(s)")
        return self.findings
